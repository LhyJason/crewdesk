"""Debates, races and splits in the dispatch loop (DESIGN section 19).

A message of the message box may have a mode. Like "@name", it waits in
the queue and starts at a step boundary, when the run waits on no pause and
no other mode is going on (``mode`` record, event "started"). Then:

- **Debate** (engine-driven): round 1, each ticked member in order, read
  only (chat for a member that can only chat), with no other statement;
  round 2, the same members with every round-1 statement in the brief (cut
  to fit ``max_attach_chars`` when they are longer); then the dispatcher
  judges in a turn of its own (``judge``): a verdict for the user and,
  optionally, questions (a question pause). It assigns no work in that turn.
- **Race** (engine-driven): each ticked member in order does the task at
  the race's level. A file-changing racer has its snapshots like any step;
  right after it the engine undoes it alone (an undo of purpose
  ``race_restore``), so the next racer starts from the same state and the
  project is back at the start after the last one. Then a member who did
  not race compares the copies (read only, ``compare``), and the user picks
  a copy or none (a ``race`` pause). The pick is put back by undoing that
  racer's restore (an undo of purpose ``race_pick``): the conflict rules of
  undo apply, and a refusal brings the choice back with the reason.
- **Split**: the dispatcher proposes the parts in a turn of its own
  (``split_plan``) and the user approves, changes or rejects them (a
  ``split`` pause); or the user wrote the parts. Then the dispatcher carries
  the parts out as ordinary assignments naming their ``part``; the split is
  over when every part is done. A part may be the dispatcher's own member's:
  the user approved (or wrote) it, so carrying out exactly
  that part does not pause on ``self_assign`` (guards.py). A proposed part
  the user leaves empty at approval is removed: it is recorded
  with the approval, and the dispatcher (for the rest of the run) and every
  member's brief after it are told the user does not want that work done.
  This is prompt text with a record, deliberately not a guard.

Every step is an assignment under the same guards as any other (budgets,
first-write approval, the anti-loop check ...). A guard that refuses a step
skips it; one that pauses names the mode's message, and "back" at such a
pause ends the mode. After a mode the run goes back to what it was doing,
as after a direct assignment. Everything is decided from the run state, so
a run resumed after a crash goes on from the log alone.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Dict, List, Optional, Tuple

from crewdesk.engine.decision import DecisionError, extract_object
from crewdesk.engine.guards import check_assign, check_dispatch
from crewdesk.engine.log import AssignmentState, ModeState, describe_changes
from crewdesk.engine.messages import MessageError, check_parts, stance, talk_level
from crewdesk.engine.prompts import (
    compare_brief,
    debate_brief,
    judge_prompt,
    racer_brief,
    split_prompt,
)
from crewdesk.engine.undo import (
    UndoError,
    perform_undo,
    plan_undo,
    refusal_text,
    step_diff,
)
from crewdesk.engine.workspace import SnapshotError
from crewdesk.protocol import (
    AssignDecision,
    Choice,
    JsonDict,
    Level,
    PauseKind,
    ProtocolError,
    RecordType,
    Rule,
    Source,
    Turn,
    UserQuestion,
)

def workspace_problem(ws) -> Optional[str]:
    """Why ``ws`` cannot take snapshots (None: it can)."""
    if not getattr(ws, "enabled", False):
        return "snapshots are off for this run"
    try:
        ws.repo()
    except SnapshotError as exc:
        return str(exc)
    return None


# The comparer's last line "PICK: a2" (or "PICK: none"); Markdown around
# it and words after it are allowed.
PICK_RE = re.compile(r"^[\s*_`>#-]*PICK[\s*_`]*:\s*[*_`]*([A-Za-z]\d+|none)\b", re.IGNORECASE)


def recommendation(state, mode: ModeState) -> Optional[str]:
    """The copy the comparer recommends (its last line "PICK: aN"), if it
    names a good copy of the race; None otherwise ("PICK: none" too)."""
    compares = [state.assignments[a] for a in mode.step_ids("compare", state=state)]
    if not compares or not compares[-1].ok:
        return None
    lines = [x for x in (compares[-1].final or "").splitlines() if x.strip()]
    for line in reversed(lines[-5:]):
        m = PICK_RE.match(line)
        if m:
            pick = m.group(1).lower()
            return pick if pick in good_copies(state, mode) else None
    return None


def good_copies(state, mode: ModeState) -> List[str]:
    """Racers whose copy the user may pick: finished; for a file-changing
    race also seen by the engine (a snapshot after it) and put aside (the
    engine's restore after it)."""
    out = []
    for aid in mode.step_ids("racer", state=state):
        a = state.assignments[aid]
        if not a.ok:
            continue
        if mode.writes and (a.snapshot_after is None or aid not in mode.restores):
            continue
        out.append(aid)
    return out


def parse_verdict(reply: str) -> Tuple[str, List[JsonDict]]:
    """(verdict, questions) from the judge's reply; ValueError says why not."""
    obj = extract_object(reply)
    if obj.get("action") != "verdict":
        raise ValueError(f"the reply must end with {{\"action\": \"verdict\", ...}}, not "
                         f"action {obj.get('action')!r}")
    unknown = sorted(set(obj) - {"action", "say", "questions"})
    if unknown:
        raise ValueError(f"unknown field(s) in the verdict: {', '.join(unknown)}")
    say = obj.get("say")
    if not isinstance(say, str) or not say.strip():
        raise ValueError("the verdict (\"say\") is empty")
    questions = obj.get("questions") or []
    if not isinstance(questions, list):
        raise ValueError("\"questions\" must be a list")
    out = []
    try:
        for item in questions:
            if not isinstance(item, dict):
                raise ValueError("each question is an object")
            extra = sorted(set(item) - {"question", "options", "why"})
            if extra:
                raise ValueError(f"unknown field(s) in a question: {', '.join(extra)}")
            q = UserQuestion(item.get("question"), tuple(item.get("options") or ()),
                             item.get("why"))
            out.append(q.to_json())
    except ProtocolError as exc:
        raise ValueError(str(exc)) from None
    if len(out) > 10:
        raise ValueError("at most 10 questions")
    return say, out


def own_parts(parts, dispatcher: str) -> List[int]:
    """The numbers (from 1) of the parts given to the dispatcher's member."""
    return [i for i, p in enumerate(parts or [], start=1) if p.get("member") == dispatcher]


def parse_split(reply: str, config, levels) -> Tuple[str, Optional[List[JsonDict]], str]:
    """("split", parts, say) or ("no_split", None, say) from the dispatcher's
    proposal; ValueError says why it cannot be used."""
    obj = extract_object(reply)
    action = obj.get("action")
    say = obj.get("say") or ""
    if not isinstance(say, str):
        raise ValueError("\"say\" must be text")
    if action == "no_split":
        if not say.strip():
            raise ValueError("no_split needs \"say\": why the task cannot be split")
        return "no_split", None, say
    if action != "split":
        raise ValueError(f"the reply must end with {{\"action\": \"split\", ...}} or "
                         f"{{\"action\": \"no_split\", ...}}, not action {action!r}")
    raw = obj.get("parts")
    if not isinstance(raw, list):
        raise ValueError("\"parts\" must be a list of {\"to\", \"part\"}")
    parts = []
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"to", "part"}:
            raise ValueError("each part is {\"to\": <member id>, \"part\": <what to do>}")
        parts.append({"member": item.get("to"), "text": item.get("part")})
    try:
        checked = check_parts(parts, config, levels)
    except MessageError as exc:
        raise ValueError(str(exc)) from None
    if len(checked) != len(parts):
        raise ValueError("a part is empty")
    return "split", [{"member": m, "text": t} for m, t in checked], say


class ModesMixin:
    """The engine's side of debates, races and splits; mixed into
    ``loop.Engine`` (which provides ``state``, ``config``, ``ctx``,
    ``executor``, ``workspace``, ``_record``, ``_pause``, ``_trigger`` and
    ``_run_work``)."""

    # -- starting and ending -------------------------------------------------------

    def _start_mode(self, msg) -> None:
        self._record(RecordType.MODE, Source.ENGINE, {"message_id": msg.id, "event": "started"})

    def _end_mode(self, mode: ModeState, outcome: str, reason: str = "",
                  pick: Optional[str] = None) -> None:
        data: JsonDict = {"message_id": mode.message, "event": "ended", "outcome": outcome}
        if reason:
            data["reason"] = reason
        if pick:
            data["pick"] = pick
        self._record(RecordType.MODE, Source.ENGINE, data)

    def _snapshot_problem(self) -> Optional[str]:
        """Why a file-changing race could not take snapshots here (None: it can)."""
        if self.state.snapshots_removed is not None:
            return "the snapshot refs of this run were removed"
        return workspace_problem(self.workspace)

    def _close_mode(self, why: str) -> None:
        """Before the run ends (stop): a race puts the project back to its
        start if a racer's changes are still in place, and the mode that is
        going on is recorded as stopped."""
        mode = self.state.active_mode()
        if mode is None:
            return
        if mode.mode == "race" and self._restore_needed(mode):
            self._race_restore(mode, self._restore_needed(mode))
        self._end_mode(mode, "stopped", why)

    # -- one step -----------------------------------------------------------------

    def _mode_step(self, mode: ModeState) -> None:
        """Do the next step of a debate, race or split that the engine runs.
        Called when the run waits on no pause."""
        if mode.mode == "race":
            if mode.restore_failed:
                racer, why = next(iter(mode.restore_failed.items()))
                if mode.cancel:
                    self._end_mode(mode, "failed", f"the project could not be put back to the "
                                   f"race's start after {racer}: {why}")
                else:
                    self._pause(PauseKind.MODE, Source.ENGINE,
                                f"the race {mode.message} cannot go on: the project could not be "
                                f"put back to its start after {racer} ({why}). The project may "
                                "still hold that racer's changes; look at the Changes tab (or "
                                "crewdesk steps) and undo there if you want. Back ends the race "
                                "where it is.", (Choice.BACK, Choice.STOP), message=mode.message)
                return
            racer = self._restore_needed(mode)
            if racer is not None:
                self._race_restore(mode, racer)
                return
        if mode.cancel:
            self._end_mode(mode, "stopped", "you ended it at one of its pauses")
            return
        if mode.mode == "debate":
            self._debate_step(mode)
        elif mode.mode == "race":
            self._race_step(mode)
        else:
            self._split_step(mode)

    def _mode_assign(self, mode: ModeState, step: str, member_id: str, level: Level,
                     brief, role: str) -> None:
        """Check and carry out one member's step of a mode."""
        msg = self.state.message(mode.message)
        decision = AssignDecision(to=member_id, brief=msg.text, level=level, role=role)
        # A step the engine runs for the members the user picked: the user's
        # own doing, never the dispatcher's (no self_assign).
        trigger = check_assign(self.state, self.ctx, decision, msg.approved, by_dispatcher=False)
        if trigger is not None:
            if trigger.rule == Rule.WRITE_APPROVAL and mode.mode == "race":
                trigger = dataclasses.replace(trigger, reason=(
                    f"the race {mode.message} lets {', '.join(mode.members)} change files one "
                    f"after another (level {mode.level}), each from the same start; your approval "
                    "now covers the whole race"))
            self._trigger(trigger, decision=decision.to_json(), message=mode.message, step=step)
            return
        self._run_work(decision, message=msg, step=step, brief=brief)

    def _skipped(self, mode: ModeState, step: str) -> List[str]:
        return [x["member"] for x in mode.refused if x["step"] == step]

    def _taken(self, mode: ModeState, step: str) -> List[str]:
        done = [self.state.assignments[a].member for a in mode.step_ids(step, state=self.state)]
        return done + self._skipped(mode, step)

    def _talk(self, member_id: str) -> Level:
        return talk_level(self.config, self.ctx.levels, member_id) or Level.READ

    # -- debate -------------------------------------------------------------------

    def _debate_step(self, mode: ModeState) -> None:
        for step, n in (("debate1", 1), ("debate2", 2)):
            taken = self._taken(mode, step)
            for i, mid in enumerate(mode.members):
                if mid in taken:
                    continue
                level = self._talk(mid)
                self._mode_assign(
                    mode, step, mid, level,
                    lambda mid=mid, n=n, level=level: debate_brief(
                        self.config, self.state, mode, mid, n, level),
                    role=f"debate round {n} ({stance(i)})")
                return
        if mode.verdict is not None:
            # The verdict is given (and its questions, if any, answered or left).
            self._end_mode(mode, "done")
            return
        statements = [a for a in mode.step_ids("debate1", "debate2", state=self.state)
                      if self.state.assignments[a].ok]
        if not statements:
            self._end_mode(mode, "failed", "no debater gave a statement, so there is nothing "
                                           "to judge")
            return
        self._dispatcher_mode_turn(mode, "judge")

    # -- the dispatcher's own turns for a mode (judge, split proposal) -------------

    def _dispatcher_mode_turn(self, mode: ModeState, step: str) -> None:
        turns = [self.state.assignments[a] for a in mode.step_ids(step, state=self.state)]
        what = ("as the judge of the debate" if step == "judge" else "proposing the split")
        if len(turns) > mode.retries:
            self._pause(PauseKind.MODE, Source.ENGINE,
                        f"the dispatcher's turn {what} {mode.message} did not work: "
                        f"{self._turn_problem(turns[-1], step)}. Retry asks it again; back ends "
                        f"the {mode.mode} without it.", (Choice.RETRY, Choice.BACK, Choice.STOP),
                        message=mode.message)
            return
        trigger = check_dispatch(self.state, self.ctx)
        if trigger is not None:
            self._trigger(trigger, message=mode.message, step=step)
            return
        config = self.config
        member = config.member(config.dispatcher)
        level = config.dispatcher_level
        if not level.within(member.ceiling):
            level = member.ceiling
        model, effort = config.dispatcher_turn_model()
        if step == "judge":
            brief = lambda: judge_prompt(config, self.state, mode)  # noqa: E731
        else:
            brief = lambda: split_prompt(config, self.state, self.records,  # noqa: E731
                                         self.ctx.levels, mode)
        turn = Turn(member=member.id, brief="(written when the turn starts)", level=level,
                    workdir=self.workdir, role="dispatcher", model=model, effort=effort,
                    timeout_seconds=config.guards.dispatcher_timeout_seconds)
        result = self.executor.run_assignment(member, turn, source=Source.ENGINE,
                                              purpose="dispatch", message=mode.message,
                                              step=step, brief=brief)
        if not result.ok:
            return  # the next step pauses with the reason
        if step == "judge":
            try:
                say, questions = parse_verdict(result.final or "")
            except (ValueError, DecisionError):
                return
            data: JsonDict = {"message_id": mode.message, "event": "verdict",
                              "assignment_id": result.id, "say": say}
            if questions:
                data["questions"] = questions
            asked = len(self.state.questions)
            self._record(RecordType.MODE, Source.DISPATCHER, data)
            qids = list(self.state.questions)[asked:]
            if qids:
                reason = ("the judge of the debate " + mode.message + " asks: "
                          + "; ".join(self.state.questions[q].question for q in qids))
                self._pause(PauseKind.QUESTION, Source.DISPATCHER, reason,
                            (Choice.CONTINUE, Choice.STOP), question_ids=qids,
                            message=mode.message)
            return
        try:
            kind, parts, say = parse_split(result.final or "", config, self.ctx.levels)
        except (ValueError, DecisionError):
            return
        if kind == "no_split":
            self._end_mode(mode, "failed", f"the dispatcher did not split the task: {say}")
            return
        self._record(RecordType.MODE, Source.DISPATCHER, {
            "message_id": mode.message, "event": "split_plan", "assignment_id": result.id,
            "parts": parts, "say": say})
        self._split_pause(mode)

    def _turn_problem(self, a: AssignmentState, step: str) -> str:
        if not a.ok:
            error = a.error or {}
            return f"it failed ({error.get('category', 'other')}): " \
                   f"{error.get('message', 'no reason given')}"
        try:
            if step == "judge":
                parse_verdict(a.final or "")
            else:
                parse_split(a.final or "", self.config, self.ctx.levels)
        except (ValueError, DecisionError) as exc:
            return f"its reply could not be used ({exc})"
        return "it gave no usable answer"

    # -- split --------------------------------------------------------------------

    def _split_step(self, mode: ModeState) -> None:
        if mode.phase == "approving":
            # The card was not recorded (the engine stopped right after the
            # proposal): show it again.
            self._split_pause(mode)
            return
        self._dispatcher_mode_turn(mode, "split_plan")

    def _split_pause(self, mode: ModeState) -> None:
        parts = mode.proposed or []
        listed = "; ".join(f"{i}. {p['member']}: {p['text']}" for i, p in enumerate(parts, 1))
        say = f" ({mode.proposal_say})" if mode.proposal_say else ""
        own = own_parts(parts, self.config.dispatcher)
        note = ""
        if own:
            # Approving the split is the approval of these parts:
            # the dispatcher then does them itself without a self_assign pause.
            which = ("part " if len(own) == 1 else "parts ") + ", ".join(map(str, own))
            note = (f" {which[0].upper()}{which[1:]} {'is' if len(own) == 1 else 'are'} the "
                    f"dispatcher's own ({self.config.dispatcher}): approving the split also lets "
                    "it do that work itself, file-changing work included, with no second "
                    "question about giving itself work.")
        self._pause(PauseKind.SPLIT, Source.DISPATCHER,
                    f"the dispatcher proposes this split of {mode.message}{say}: {listed}.{note} "
                    "Approve it (you may change the parts first), or back to drop the split.",
                    (Choice.APPROVE, Choice.BACK, Choice.STOP), message=mode.message)

    # -- race -----------------------------------------------------------------------

    def _restore_needed(self, mode: ModeState) -> Optional[str]:
        """A file-changing racer whose changes the engine has not yet taken
        back (it ended, has a snapshot from before it and no restore)."""
        for aid in mode.step_ids("racer", state=self.state):
            a = self.state.assignments[aid]
            if (a.status != "running" and a.snapshot_before is not None
                    and aid not in mode.restores and aid not in mode.restore_failed):
                return aid
        return None

    def _engine_record(self, record_type: str, data: JsonDict) -> None:
        self._record(record_type, Source.ENGINE, data)

    def _race_restore(self, mode: ModeState, racer: str) -> None:
        """Put the project back to the race's start after ``racer``: undo it
        alone; when that cannot be done (no snapshot after it, or its files
        changed since, as only a crash can leave them), go back to before it,
        over anything in the way (the folder belongs to the race)."""
        ws = self.workspace
        try:
            capture = ws.capture()
            current = ws.read_tree(capture.tree)
            try:
                plan = plan_undo(self.state, ws, racer, current)
            except UndoError:
                plan = None
            if plan is None or plan.conflicts:
                plan = plan_undo(self.state, ws, racer, current, and_later=True,
                                 overwrite_other=True)
            if plan.conflicts:
                raise UndoError(refusal_text(self.state.run_id, racer, plan, True))
            perform_undo(ws, self.state, self._engine_record, plan, capture,
                         overwrite_other=True, purpose="race_restore", message_id=mode.message)
        except (UndoError, SnapshotError) as exc:
            self._record(RecordType.MODE, Source.ENGINE, {
                "message_id": mode.message, "event": "restore_failed", "racer": racer,
                "reason": str(exc).splitlines()[0] if str(exc) else type(exc).__name__})

    def _race_step(self, mode: ModeState) -> None:
        level = Level(mode.level)
        taken = self._taken(mode, "racer")
        k = len(mode.members)
        for i, mid in enumerate(mode.members):
            if mid in taken:
                continue
            self._mode_assign(mode, "racer", mid, level,
                              lambda mid=mid: racer_brief(self.config, self.state, mode, mid,
                                                          level),
                              role=f"racer {i + 1} of {k}")
            return
        good = good_copies(self.state, mode)
        if not good:
            self._end_mode(mode, "failed", "no racer finished with a copy that can be kept; "
                                           "the project is as it was before the race")
            return
        if mode.comparer and not self._taken(mode, "compare"):
            level = self._talk(mode.comparer)
            copies = self._copies(mode)
            self._mode_assign(mode, "compare", mode.comparer, level,
                              lambda: compare_brief(self.config, self.state, mode, level, copies),
                              role="comparing the race's copies")
            return
        if mode.picked is None:
            self._race_pause(mode, good)
            return
        if mode.picked == "none":
            self._end_mode(mode, "done", "you kept none of the copies; the project is as it was "
                                         "before the race")
            return
        if not mode.writes:
            self._end_mode(mode, "done", pick=mode.picked)
            return
        self._put_back(mode, mode.picked)

    def _copies(self, mode: ModeState) -> List[JsonDict]:
        """Each racer's copy for the comparer: its diff (from the snapshots)
        and its final reply."""
        out = []
        for aid in mode.step_ids("racer", state=self.state):
            a = self.state.assignments[aid]
            copy: JsonDict = {"id": aid, "member": a.member, "ok": a.ok,
                              "error": (a.error or {}).get("message"), "reply": a.final or "",
                              "files": None, "diff": None}
            if mode.writes:
                copy["files"] = (describe_changes(a.changes) if a.changes is not None
                                 else "not known")
                try:
                    header, patch = step_diff(self.state, self.workspace, aid)
                    notes = [h for h in header[1:] if not h.startswith(
                        ("Undone by", "Snapshots:", "Changes:"))]
                    copy["diff"] = "\n".join(notes + [patch.decode("utf-8", "replace")])
                except (UndoError, SnapshotError) as exc:
                    copy["diff"] = f"(the diff cannot be shown: {exc})"
            out.append(copy)
        return out

    def _race_pause(self, mode: ModeState, good: List[str]) -> None:
        rec = recommendation(self.state, mode)
        parts = [f"the race {mode.message} is done: pick the copy to keep, or none"]
        parts.append("copies that can be kept: " + ", ".join(
            f"{aid} ({self.state.assignments[aid].member})" for aid in good))
        if mode.comparer:
            parts.append(f"{mode.comparer} recommends {rec}" if rec else
                         f"{mode.comparer} recommends none of them (or its comparison failed)")
        else:
            parts.append("nobody compared the copies")
        if mode.refusals:
            last = mode.refusals[-1]
            parts.append(f"your last pick, {last['pick']}, could not be put back: "
                         f"{last['reason']}")
        self._pause(PauseKind.RACE, Source.ENGINE, "; ".join(parts),
                    (Choice.PICK, Choice.NONE, Choice.STOP), message=mode.message)

    def _put_back(self, mode: ModeState, racer: str) -> None:
        """Put the chosen copy back: undo the engine's restore after it, with
        the conflict rules of undo. A refusal (or a failure part way) is
        recorded and brings the choice back."""
        undo_id = mode.restores[racer]
        ws = self.workspace
        try:
            capture = ws.capture()
            current = ws.read_tree(capture.tree)
            plan = plan_undo(self.state, ws, undo_id, current)
        except (UndoError, SnapshotError) as exc:
            self._pick_refused(mode, racer, str(exc), [])
            return
        if plan.conflicts:
            self._pick_refused(
                mode, racer, "files the copy would write were changed since the race ("
                + ", ".join(f"{c.path}: {c.why}" for c in plan.conflicts)
                + "); nothing was changed. Move your changes away and pick again, or keep none",
                [{"path": c.path, "why": c.why} for c in plan.conflicts])
            return
        try:
            perform_undo(ws, self.state, self._engine_record, plan, capture,
                         purpose="race_pick", message_id=mode.message)
        except UndoError as exc:
            self._pick_refused(mode, racer, str(exc), [])
            return
        self._end_mode(mode, "done", pick=racer)

    def _pick_refused(self, mode: ModeState, racer: str, reason: str,
                      conflicts: List[Dict[str, str]]) -> None:
        data: JsonDict = {"message_id": mode.message, "event": "pick_refused", "pick": racer,
                          "reason": reason}
        if conflicts:
            data["conflicts"] = conflicts
        self._record(RecordType.MODE, Source.ENGINE, data)


__all__ = ["ModesMixin", "good_copies", "own_parts", "parse_split", "parse_verdict", "recommendation",
           "workspace_problem"]
