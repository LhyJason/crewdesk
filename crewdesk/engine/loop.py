"""The dispatch loop (DESIGN section 5).

    ask the dispatcher -> read its decision -> guards -> carry it out -> repeat

The loop stops when the run finishes, is stopped, or waits for the user.
The user's reply (``reply`` / ``answer``) is recorded and ``advance`` goes on.

Around every assignment that may change files (levels edit and run) the
engine takes a snapshot of the project folder before it starts and after it
ends, whatever the outcome (``workspace.py``). When the first one
cannot be taken the assignment does not start: the run pauses for the user
with the reason. When the second one cannot be taken that is recorded and
the step's changes are unknown.

Everything the loop knows comes from the run's event log: the engine appends
a record, applies it to the run state, and decides the next step from that
state alone. A run interrupted at any point (crash, Ctrl-C, closed terminal)
can therefore be resumed with ``Engine.resume``; assignments that were still
running are closed as interrupted first.

The user's messages (DESIGN section 19) are records too. ``send_message``
may be called from another thread while the loop works: it never interrupts
a running assignment. A message for the dispatcher is in its record at its
next turn. A message "@name ..." is the user's own assignment of that member
(a direct assignment): it waits in a queue, oldest first, and starts at the
next step boundary, before the dispatcher's next turn or decision, under the
same guards as any assignment. A pause stays as it was: a direct assignment
that only reads may start while the run waits on a pause; one that would
change files, or would itself need the user, waits until the pause is
answered. A run started with "@name" does not call the dispatcher at all; after
each direct assignment it waits for the user's next message (a pause of kind
"message") until the user writes to the dispatcher.

A message may also be a debate, a race or a split (``modes.py``). It waits
in the same queue and starts when the run waits on no pause and no other
mode is going on; while a debate or race (or a split before its parts are
approved) goes on, the engine runs its steps and nothing else starts.
"""

from __future__ import annotations

import os
import threading
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from crewdesk.adapters.base import Adapter
from crewdesk.engine.decision import DecisionError, extract_decision
from crewdesk.engine.executor import Executor
from crewdesk.engine.guards import (
    GuardContext,
    Trigger,
    check_assign,
    check_dispatch,
    check_facts,
    check_finish,
    check_keep,
    is_check,
    member_levels,
    open_parts,
    validate_review_request,
)
from crewdesk.engine.log import (
    EventLog,
    Held,
    RunState,
    UserMessage,
    new_run_id,
    read_log,
    replay,
)
from crewdesk.engine.messages import (
    DEFAULT,
    MAX_MESSAGE_CHARS,
    MessageError,
    ModeRequest,
    Target,
    check_parts,
    direct_target,
    mode_request,
    removed_parts,
)
from crewdesk.engine.kept import DEFAULT_KEPT, DEFAULT_KEPT_CHARS, ReplyReader, latest_in_run
from crewdesk.engine.modes import ModesMixin, good_copies, workspace_problem
from crewdesk.engine.project import DEFAULT_RECORD_RUNS, start_record
from crewdesk.engine.prompts import dispatcher_prompt, member_brief, message_brief
from crewdesk.engine.undo import SnapshotsRemoved, failed_snapshot, snapshot_record
from crewdesk.engine.workspace import GitWorkspace, SnapshotError
from crewdesk.protocol import (
    AskUserDecision,
    AssignDecision,
    Choice,
    ErrorCategory,
    FinishDecision,
    JsonDict,
    Level,
    LogRecord,
    PauseKind,
    ProtocolError,
    RecordType,
    Rule,
    RunConfig,
    Source,
    Turn,
    decision_from_json,
)

# A malformed decision is retried once; the second one in a row pauses.
MALFORMED_DECISIONS_BEFORE_PAUSE = 2

# The reason of the pause of a run started with "@name" (kind "message").
WAITING_FOR_MESSAGE = ("the run was started with a direct assignment (@name), so the "
                       "dispatcher is not called; send your next message: without @ to let the "
                       "dispatcher take over, @name for another direct assignment, or stop the "
                       "run")
# The same for a run started with a debate or a race: it names the mode
# instead of saying "a direct assignment (@name)".
_STARTED_WITH = {"debate": "a debate", "race": "a race"}


def waiting_for_message(state: RunState) -> str:
    """The reason of the pause of a run that waits for the user's next
    message, saying how the run was started (message m1)."""
    first = state.message("m1")
    how = _STARTED_WITH.get(first.mode) if first is not None else None
    if how is None:
        return WAITING_FOR_MESSAGE
    return (f"the run was started with {how}, so the dispatcher is not called; send your next "
            "message: without @ to let the dispatcher take over, @name for a direct "
            "assignment, or stop the run")


def question_pause_reason(decision: AskUserDecision, qids: Sequence[str]) -> str:
    """The reason of a question pause: the question itself when there is one,
    otherwise how many there are and each one with its id."""
    if len(decision.questions) == 1:
        q = decision.questions[0]
        return q.question + (f" (why: {q.why})" if q.why else "")
    listed = "; ".join(f"{qid}: {q.question}" for qid, q in zip(qids, decision.questions))
    return f"{len(decision.questions)} questions: {listed}"


class EngineError(Exception):
    """The engine cannot do what was asked (bad reply, wrong kind of run)."""


class Engine(ModesMixin):
    def __init__(self, log: EventLog, config: RunConfig, adapters: Mapping[str, Adapter], *,
                 records: Optional[Sequence[LogRecord]] = None, platform: Optional[str] = None,
                 on_record: Optional[Callable[[LogRecord], None]] = None,
                 workspace=None) -> None:
        """``workspace`` takes the snapshots; by default a ``GitWorkspace``
        of the run's folder. Tests of the loop alone pass
        ``workspace.NoSnapshots()``."""
        self.log = log
        self._workspace = workspace
        self.config = config
        self.adapters = dict(adapters)
        self.records: List[LogRecord] = list(records if records is not None
                                             else read_log(log.path).records)
        self.state: RunState = replay(self.records)
        self.on_record = on_record
        self.ctx = GuardContext(config=config,
                                levels=member_levels(config, self.adapters, platform),
                                kept_text=self._kept_text)
        # Kept replies of earlier runs read for "attach": "kept:NAME"
        # ((run id, step) -> (text, problem)), read once per engine.
        self._kept_cache: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str]]] = {}
        # Held while a record is written and applied and while the loop
        # decides from the state, so a message sent from another thread
        # (``send_message``) lands between two steps, never inside one.
        self.lock = threading.RLock()
        self.executor = Executor(log, self.adapters, state=self.state, on_record=self._seen,
                                 lock=self.lock, config=self.config)

    # -- creating and resuming runs ---------------------------------------------

    @classmethod
    def start(cls, runs_dir: str, request: str, config: RunConfig,
              adapters: Mapping[str, Adapter], workdir: str, *, run_id: Optional[str] = None,
              fsync: bool = True, record_runs: int = DEFAULT_RECORD_RUNS,
              kept_limit: int = DEFAULT_KEPT, kept_chars: int = DEFAULT_KEPT_CHARS,
              direct: Optional[Target] = None, mode: Optional[ModeRequest] = None,
              review: Union[bool, str, None] = None,
              **kwargs) -> "Engine":
        """Create a run. Its project record (earlier runs of the same project,
        ``record_runs`` of them in full; the project's kept replies, at most
        ``kept_limit``, each shortened to ``kept_chars``) is computed now,
        before the run's own log exists, and written into the log right after
        ``run_config``; at the first run in a git repository this writes the
        project id into the repository's common git dir (never into the work
        tree).

        ``direct`` makes the request the user's direct assignment of a
        member (a first message "@name ..."); it is checked against the
        settings before anything is written. ``mode`` makes it a debate,
        race or split (message m1), checked the same way. ``review`` marks
        the run as requiring a review (True for any independent member, or a
        member id)."""
        if direct is not None and mode is not None:
            raise EngineError("a run starts with a direct assignment or a mode, not both")
        try:
            checked_review = validate_review_request(config, review)
        except ProtocolError as exc:
            raise EngineError(str(exc)) from None
        if mode is not None:
            levels = member_levels(config, adapters, kwargs.get("platform"))
            ws = kwargs.get("workspace")
            try:
                mode = mode_request(
                    request, mode.mode, config, levels, members=list(mode.members) or None,
                    level=mode.level.value if mode.level is not None else None,
                    comparer=(mode.comparer or "") if mode.mode == "race" else DEFAULT,
                    split=mode.split,
                    parts=[{"member": m, "text": t} for m, t in mode.parts] or None,
                    snapshot_problem=lambda: workspace_problem(
                        ws if ws is not None else GitWorkspace(workdir)))
            except MessageError as exc:
                raise EngineError(str(exc)) from None
        if direct is not None:
            levels = member_levels(config, adapters, kwargs.get("platform"))
            try:
                checked = direct_target(request, config, levels, member=direct.member,
                                        level=direct.level.value, role=direct.role)
            except MessageError as exc:
                raise EngineError(str(exc)) from None
            if checked is None:  # pragma: no cover - a member was given
                raise EngineError("a direct assignment needs a member")
            direct = checked
        run_id = run_id or new_run_id()
        project_record = start_record(runs_dir, workdir, record_runs, run_id,
                                      kept_limit=kept_limit, kept_chars=kept_chars)
        direct_data = None
        if direct is not None:
            direct_data = {"to": direct.member, "level": direct.level.value}
            if direct.role:
                direct_data["role"] = direct.role
        log = EventLog.create(runs_dir, run_id, request, source=Source.USER, fsync=fsync,
                              direct=direct_data,
                              mode=None if mode is None else mode.to_json(),
                              review=checked_review)
        engine = cls(log, config, adapters, **kwargs)
        on_record = engine.on_record
        if on_record is not None:
            for record in engine.records:
                on_record(record)
        engine._record(RecordType.RUN_CONFIG, Source.ENGINE,
                       {"config": config.to_json(), "workdir": workdir})
        engine._record(RecordType.PROJECT_RECORD, Source.ENGINE, project_record)
        return engine

    @classmethod
    def resume(cls, path: str, adapters: Mapping[str, Adapter], *, fsync: bool = True,
               **kwargs) -> "Engine":
        """Reopen a run. The configuration comes from the log, not from the
        current settings, so the run keeps the limits it started with."""
        log = EventLog.open(path, fsync=fsync)
        records = read_log(path).records
        state = replay(records)
        if state.config is None:
            raise EngineError(f"{path} is not a dispatch run (it has no run_config record)")
        config = RunConfig.from_json(state.config)
        engine = cls(log, config, adapters, records=records, **kwargs)
        if engine.state.end is None:
            engine._record(RecordType.RUN_RESUMED, Source.USER, {})
            for a in list(engine.state.assignments.values()):
                if a.status == "running":
                    engine._record(RecordType.ASSIGNMENT_FINISHED, Source.ENGINE, {
                        "assignment_id": a.id, "status": "error",
                        "error": {"category": ErrorCategory.OTHER.value,
                                  "message": "interrupted: the engine stopped before this "
                                             "assignment finished; its changes, if any, were "
                                             "not checked"},
                    })
            # A file-changing assignment whose end the engine did not see
            # gets its second snapshot now.
            for a in list(engine.state.assignments.values()):
                if (a.snapshot_before is not None and a.snapshot_after is None
                        and a.snapshot_error is None and engine.workspace.enabled):
                    engine._snapshot_after(a.id, note="taken when the run was resumed: it also "
                                                      "holds any change made after the engine "
                                                      "stopped")
        return engine

    @property
    def workdir(self) -> str:
        assert self.state.workdir is not None
        return self.state.workdir

    @property
    def workspace(self):
        if self._workspace is None:
            self._workspace = GitWorkspace(self.workdir)
        return self._workspace

    # -- the loop ------------------------------------------------------------------

    def advance(self) -> str:
        """Run until the run finishes, stops or waits for the user; return its status."""
        while True:
            state = self.state
            if state.end is not None:
                return state.status
            mode = state.active_mode()
            if mode is not None and mode.engine_driven:
                # A debate or race (or a split being proposed) runs its own
                # steps; nothing else starts until it ends.
                if state.pending is not None:
                    return state.status
                self._mode_step(mode)
                continue
            if mode is not None and not open_parts(state):
                # Every part of the approved split is done.
                self._end_mode(mode, "done")
                continue
            # The user's direct assignments come first, oldest first.
            queued = state.queued_messages()
            if queued and self._run_message(queued[0]):
                continue
            if state.pending is not None:
                return state.status
            if state.held is not None:
                self._carry_out(state.held)
            elif state.direct_only:
                with self.lock:
                    # Under the lock: a message sent just now is seen first.
                    if not self.state.queued_messages() and self.state.pending is None:
                        self._pause(PauseKind.MESSAGE, Source.ENGINE,
                                    waiting_for_message(self.state),
                                    (Choice.STOP,))
            else:
                self._dispatcher_turn()

    def can_advance(self) -> bool:
        """Whether ``advance`` would do anything now: the run has not ended
        and does not wait for the user, or a direct assignment of the user
        can start (or be refused) while it waits."""
        with self.lock:
            state = self.state
            if state.end is not None:
                return False
            if state.pending is None:
                return True
            queued = state.queued_messages()
            return bool(queued) and self._message_check(queued[0])[0]

    # -- the user's messages ---------------------------------------------------------

    def _message_check(self, msg: UserMessage):
        """(can go on, decision, trigger) for the oldest queued message. It
        cannot go on while the run waits on a pause if it would change files
        or would itself need the user. A debate, race or split starts only
        when the run waits on nothing and no other one is going on; a direct
        assignment waits while a debate or race goes on."""
        mode = self.state.active_mode()
        if msg.mode != "normal":
            return self.state.pending is None and mode is None, None, None
        if mode is not None and mode.engine_driven:
            return False, None, None
        decision = AssignDecision(to=msg.to, brief=msg.text, level=Level(msg.level),
                                  role=msg.role)
        # The user's own assignment, never the dispatcher's (no self_assign).
        trigger = check_assign(self.state, self.ctx, decision, msg.approved, by_dispatcher=False)
        if self.state.pending is not None:
            if not decision.level.within(Level.READ):
                return False, decision, trigger
            if trigger is not None and trigger.outcome == "pause":
                return False, decision, trigger
        return True, decision, trigger

    def _run_message(self, msg: UserMessage) -> bool:
        """Start, refuse or pause on the user's direct assignment; False when
        it has to wait for the pause the run is on."""
        go, decision, trigger = self._message_check(msg)
        if not go:
            return False
        if msg.mode != "normal":
            self._start_mode(msg)
            return True
        if trigger is not None:
            self._trigger(trigger, decision=decision.to_json(), message=msg.id)
            return True
        self._run_work(decision, message=msg)
        return True

    def send_message(self, text: str, member: Optional[str] = None,
                     level: Optional[str] = None, mode: str = "normal", *,
                     role: Optional[str] = None,
                     members=None, comparer=DEFAULT, split: Optional[str] = None,
                     parts=None) -> UserMessage:
        """Record a message of the user (it may come from another thread
        while the loop works). Everything is checked before it is written;
        ``MessageError`` / ``EngineError`` say why it was not. ``role`` gives
        a direct assignment an optional [checks] role. ``mode``
        "debate", "race" or "split" takes its members from ``members`` (the
        ticks); a race also ``level`` and ``comparer`` (None: nobody
        compares), a split ``split`` and, written by the user, ``parts``."""
        if len(text) > MAX_MESSAGE_CHARS:
            raise MessageError(f"The message is {len(text)} characters long; at most "
                               f"{MAX_MESSAGE_CHARS} can be sent at once.", "too_long")
        extra: JsonDict = {}
        if mode == "normal":
            if (members is not None or comparer is not DEFAULT or split is not None
                    or parts is not None):
                raise MessageError("Members, a comparer and parts go with a debate, race or "
                                   "split, not with a normal message.", "bad_request")
            target = direct_target(text, self.config, self.ctx.levels, member=member,
                                   level=level, role=role)
            if target is not None:
                extra = {"to": target.member, "level": target.level.value}
                if target.role:
                    extra["role"] = target.role
        else:
            if member is not None:
                raise MessageError(f"A {mode} takes its members from the ticks, not from "
                                   "@name; nothing was sent.", "mode_with_name")
            if role is not None and role != "":
                raise MessageError("A role only goes with a direct assignment (@name).",
                                   "role_without_member")
            request = mode_request(text, mode, self.config, self.ctx.levels, members=members,
                                   level=level, comparer=comparer, split=split, parts=parts,
                                   snapshot_problem=self._snapshot_problem)
            extra = request.to_json()
        with self.lock:
            if self.state.end is not None:
                raise EngineError(f"the run has already {self.state.end['status']}")
            data: JsonDict = {"message_id": f"m{len(self.state.messages) + 1}", "text": text,
                              "mode": mode}
            data.update(extra)
            self._record(RecordType.USER_MESSAGE, Source.USER, data)
            return self.state.messages[-1]

    def _dispatcher_turn(self) -> None:
        trigger = check_dispatch(self.state, self.ctx)
        if trigger is not None:
            self._trigger(trigger)
            return
        config = self.config
        member = config.member(config.dispatcher)
        assert member is not None  # RunConfig checks it
        # The dispatcher's own turn: dispatcher_level (chat or read), never
        # above the member's own ceiling (a member that may only chat).
        level = config.dispatcher_level
        if not level.within(member.ceiling):
            level = member.ceiling
        if level not in self.ctx.levels.get(member.id, ()):
            self._pause(PauseKind.DISPATCHER_ERROR, Source.ENGINE,
                        f"the dispatcher {member.id!r} cannot run at level {level.value!r} on "
                        "this system; change dispatcher_level or the dispatcher in the settings",
                        (Choice.RETRY, Choice.STOP))
            return
        # The dispatcher's own model and effort (dispatcher_model /
        # dispatcher_effort), else the member's.
        model, effort = config.dispatcher_turn_model()
        turn = Turn(member=member.id, brief="(written when the turn starts)", level=level,
                    workdir=self.workdir, role="dispatcher", model=model, effort=effort,
                    timeout_seconds=config.guards.dispatcher_timeout_seconds)
        # The prompt is written under the lock right before the turn is
        # recorded as started, so every message sent before is in it.
        result = self.executor.run_assignment(
            member, turn, source=Source.ENGINE, purpose="dispatch",
            brief=lambda: dispatcher_prompt(config, self.state, self.records, self.ctx.levels))
        if not result.ok:
            error = result.error or {}
            self._pause(PauseKind.DISPATCHER_ERROR, Source.ENGINE,
                        f"the dispatcher's turn failed ({error.get('category', 'other')}): "
                        f"{error.get('message', 'no reason given')}",
                        (Choice.RETRY, Choice.STOP))
            return
        try:
            decision = extract_decision(result.final or "")
        except DecisionError as exc:
            reason = f"the reply did not end with a valid decision: {exc}"
            if self.state.invalid_streak + 1 >= MALFORMED_DECISIONS_BEFORE_PAUSE:
                self._trigger(Trigger(Rule.DECISION_FORMAT, "pause",
                                      reason + "; this happened twice in a row, so the run "
                                      "waits for you instead of guessing",
                                      (Choice.RETRY, Choice.STOP)), assignment_id=result.id)
            else:
                self._trigger(Trigger(Rule.DECISION_FORMAT, "retry",
                                      reason + "; the dispatcher is asked once more"),
                              assignment_id=result.id)
            return
        # "keep" is checked first: a bad one rejects the whole decision, so a
        # decision is never half carried out.
        trigger = check_keep(self.state, decision)
        if trigger is not None:
            self._trigger(trigger, decision=decision.to_json(), assignment_id=result.id)
            return
        asked_before = len(self.state.questions)
        self._record(RecordType.DECISION, Source.DISPATCHER,
                     {"assignment_id": result.id, "decision": decision.to_json()})
        # The replies to keep are kept as soon as the decision is read, even
        # when what it asks for is refused afterwards by another check.
        for item in decision.keep:
            step = self.state.assignments[item.step]
            name = item.name.strip()
            last = latest_in_run(self.state, name)
            if last is not None and last["name"] == name and last["assignment_id"] == item.step:
                continue  # kept already under this name; nothing changes
            self._record(RecordType.KEPT, Source.DISPATCHER,
                         {"name": name, "assignment_id": item.step, "member": step.member})
        if isinstance(decision, AskUserDecision):
            # One pause for all the questions of the decision.
            qids = list(self.state.questions)[asked_before:]
            self._pause(PauseKind.QUESTION, Source.DISPATCHER,
                        question_pause_reason(decision, qids), (Choice.CONTINUE, Choice.STOP),
                        question_ids=qids)

    def _carry_out(self, held: Held) -> None:
        decision = decision_from_json(held.decision)
        if isinstance(decision, AssignDecision):
            trigger = check_assign(self.state, self.ctx, decision, held.approved,
                                   by_dispatcher=True)
            if trigger is not None:
                self._trigger(trigger, decision=held.decision)
                return
            self._run_work(decision)
        elif isinstance(decision, FinishDecision):
            with self.lock:
                # Under the lock: a message the user sends now is either seen
                # by the check (the dispatcher decides again) or refused
                # because the run has ended.
                approved = list(held.approved)
                while True:
                    trigger = check_finish(self.state, self.ctx, approved, decision.checks)
                    if trigger is None:
                        break
                    self._trigger(trigger, decision=held.decision)
                    if trigger.outcome in ("pause", "reject"):
                        return
                    # A warning is recorded and the next check runs.
                    approved.append(trigger.rule)
                    if trigger.rule == Rule.REPORT_CHECK and Rule.FINISH_CHECK not in approved:
                        # A report_check warning also merges finish_check problems.
                        approved.append(Rule.FINISH_CHECK)
                data: JsonDict = {"status": "finished", "say": decision.say}
                # The reviews and tests as the log has them, shown under the
                # report (none: nothing is added).
                facts = check_facts(self.state, self.config)
                if facts:
                    data["checks"] = facts
                self._record(RecordType.RUN_FINISHED, Source.DISPATCHER, data)
        else:  # pragma: no cover - ask_user is never held
            raise EngineError(f"cannot carry out {decision.action!r}")

    def _run_work(self, decision: AssignDecision, message: Optional[UserMessage] = None, *,
                  step: Optional[str] = None,
                  brief: Optional[Callable[[], str]] = None) -> None:
        """Carry out an assignment: the dispatcher's decision, or the user's
        direct assignment ``message``, or a ``step`` of the user's debate,
        race or split ``message`` (with its own ``brief``)."""
        member = self.config.member(decision.to)
        assert member is not None  # the guards checked it
        snapshot = None
        aid = f"a{len(self.state.assignments) + 1}"  # what the executor will call it
        if not decision.level.within(Level.READ) and self.workspace.enabled:
            try:
                data = snapshot_record(self.workspace, self.state, aid, "before")
            except SnapshotError as exc:
                # Trying again cannot help when the run's snapshots were removed.
                options = ((Choice.BACK, Choice.STOP) if isinstance(exc, SnapshotsRemoved)
                           else (Choice.RETRY, Choice.BACK, Choice.STOP))
                self._pause(PauseKind.SNAPSHOT, Source.ENGINE,
                            f"no snapshot of the project folder could be taken before "
                            f"{member.id} could change files (level {decision.level.value}), so "
                            f"the assignment was not started: {exc}", options,
                            message=message.id if message is not None else None)
                return
            self._record(RecordType.SNAPSHOT, Source.ENGINE, data)
            snapshot = data["snapshot_id"]
        if brief is not None:
            pass
        elif message is not None:
            brief = lambda: message_brief(self.config, self.state, message)  # noqa: E731
        else:
            brief = lambda: member_brief(self.config, self.state, decision,  # noqa: E731
                                         self._kept_text)
        turn = Turn(member=member.id, brief="(written when the assignment starts)",
                    level=decision.level, workdir=self.workdir, role=decision.role,
                    model=decision.model or member.model,
                    effort=decision.effort or member.effort,
                    timeout_seconds=self.config.guards.work_timeout_seconds)
        try:
            self.executor.run_assignment(
                member, turn, source=Source.USER if message is not None else Source.DISPATCHER,
                purpose="work",
                # A step of a mode never counts as a review or test.
                checks=step is None and is_check(self.config, decision.role),
                decision=decision.to_json(), snapshot=snapshot,
                message=message.id if message is not None else None, brief=brief, step=step)
        finally:
            a = self.state.assignments.get(aid)
            if snapshot is not None and a is not None and a.status != "running":
                self._snapshot_after(aid)

    def _snapshot_after(self, aid: str, note: Optional[str] = None) -> None:
        a = self.state.assignments[aid]
        try:
            data = snapshot_record(self.workspace, self.state, aid, "after",
                                   before=a.snapshot_before, note=note)
        except SnapshotError as exc:
            data = failed_snapshot(aid, str(exc), note)
        self._record(RecordType.SNAPSHOT, Source.ENGINE, data)

    # -- the user's side ---------------------------------------------------------

    def answer(self, question_id: str, text: str) -> None:
        q = self.state.questions.get(question_id)
        if q is None:
            raise EngineError(f"there is no question {question_id!r}")
        if not q.open:
            raise EngineError(f"question {question_id!r} is already answered")
        if not text.strip():
            raise EngineError("an answer must not be empty")
        self._record(RecordType.ANSWER, Source.USER, {"question_id": question_id, "text": text})

    def reply(self, choice: str, text: Optional[str] = None, value: Optional[float] = None, *,
              pick: Optional[str] = None, parts=None) -> None:
        """Answer the pause the run is waiting on. ``pick``: the copy chosen
        at a race's choice; ``parts``: the parts of a split as the user
        approves them (changed or not)."""
        pause = self.state.pending
        if pause is None:
            raise EngineError("the run is not waiting for you")
        if choice not in pause.options:
            raise EngineError(f"choose one of: {', '.join(pause.options)}")
        data: JsonDict = {"pause_id": pause.id, "choice": choice}
        if choice == Choice.PICK:
            mode = self.state.modes.get(pause.message_id or "")
            good = good_copies(self.state, mode) if mode is not None else []
            if pick not in good:
                raise EngineError(f"pick one of the copies: {', '.join(good) or 'none left'}")
            data["pick"] = pick
        elif pick is not None:
            raise EngineError("a copy is picked only at a race's choice")
        if parts is not None:
            if choice != Choice.APPROVE or pause.kind != PauseKind.SPLIT:
                raise EngineError("parts go only with approving a split")
            mode = self.state.modes.get(pause.message_id or "")
            proposed = (mode.proposed if mode is not None else None) or []
            try:
                # A row left empty removes that part of the proposal: the
                # dispatcher and the members are told the user does not
                # want that work done (prompt text, not a guard).
                removed = removed_parts(proposed, parts)
                checked = check_parts(parts, self.config, self.ctx.levels)
            except MessageError as exc:
                raise EngineError(str(exc)) from None
            data["parts"] = [{"member": m, "text": t} for m, t in checked]
            if removed:
                data["removed"] = removed
        if text:
            data["text"] = text
        if choice == Choice.RAISE:
            if value is None:
                raise EngineError("give the new limit")
            spent = pause.limit["spent"] if pause.limit else 0
            if value <= spent:
                raise EngineError(f"the new limit must be above what is already used ({spent:g})")
            data["value"] = value
        with self.lock:
            if choice == Choice.STOP:
                # A debate, race or split going on ends with the run; a race
                # first puts the project back to its start.
                self._close_mode("you stopped the run")
            self._record(RecordType.USER_REPLY, Source.USER, data)

    def stop(self, text: str = "") -> None:
        """End the run now, whether or not it waits for the user."""
        if self.state.end is not None:
            return
        if self.state.pending is not None and Choice.STOP in self.state.pending.options:
            self.reply(Choice.STOP, text or None)
            return
        if self.state.pending is not None:
            raise EngineError("this pause cannot be stopped")
        with self.lock:
            self._close_mode("you stopped the run")
            if self.state.pending is not None:  # pragma: no cover - closing never pauses
                raise EngineError("this pause cannot be stopped")
            data: JsonDict = {"status": "stopped", "say": text}
            facts = check_facts(self.state, self.config)
            if facts:
                data["checks"] = facts
            self._record(RecordType.RUN_FINISHED, Source.USER, data)

    # -- kept replies --------------------------------------------------------------

    def _kept_text(self, kept: JsonDict) -> Tuple[Optional[str], Optional[str]]:
        """The complete text of a kept reply of the project record, read
        from the log of the run it came from (in the same folder as this
        run's log): (text, problem)."""
        key = (kept["run_id"], kept["step"])
        if key not in self._kept_cache:
            reader = ReplyReader(os.path.dirname(os.path.abspath(self.log.path)))
            _member, text, problem = reader.reply(*key)
            self._kept_cache[key] = (text, problem)
        return self._kept_cache[key]

    # -- recording ---------------------------------------------------------------

    def _trigger(self, trigger: Trigger, *, decision: Optional[JsonDict] = None,
                 assignment_id: Optional[str] = None, message: Optional[str] = None,
                 step: Optional[str] = None) -> None:
        """Record what a guard did; ``message``: about the user's direct
        assignment (or a ``step`` of their debate, race or split), not a
        decision of the dispatcher."""
        data: JsonDict = {"rule": trigger.rule, "outcome": trigger.outcome,
                          "reason": trigger.reason}
        if decision is not None:
            data["decision"] = decision
        if assignment_id is not None:
            data["assignment_id"] = assignment_id
        if message is not None:
            data["message_id"] = message
        if step is not None:
            data["step"] = step
        self._record(RecordType.GUARD, Source.GUARD, data)
        if trigger.outcome == "pause":
            options = list(trigger.options)
            if message is not None and Choice.BACK not in options:
                # The user can always drop their own assignment.
                options.insert(options.index(Choice.STOP) if Choice.STOP in options
                               else len(options), Choice.BACK)
            self._pause(PauseKind.GUARD, Source.GUARD, trigger.reason, options,
                        rule=trigger.rule, limit=trigger.limit, message=message)

    def _pause(self, kind: str, source: Source, reason: str, options: Sequence[str], *,
               rule: Optional[str] = None, question_ids: Sequence[str] = (),
               limit: Optional[JsonDict] = None, message: Optional[str] = None) -> None:
        data: JsonDict = {"pause_id": f"p{self.state.pauses + 1}", "kind": kind,
                          "reason": reason, "options": list(options)}
        if message is not None:
            data["message_id"] = message
        if rule is not None:
            data["rule"] = rule
        if len(question_ids) == 1:
            data["question_id"] = question_ids[0]
        elif question_ids:
            data["question_ids"] = list(question_ids)
        if limit is not None:
            data["limit"] = {k: v for k, v in limit.items() if v is not None}
        self._record(RecordType.PAUSED, source, data)

    def _record(self, record_type: str, source: Source, data: JsonDict) -> LogRecord:
        with self.lock:
            record = self.log.append(record_type, source, data)
            self.state.apply(record)
            self._seen(record)
            return record

    def _seen(self, record: LogRecord) -> None:
        self.records.append(record)
        if self.on_record is not None:
            self.on_record(record)


__all__ = ["Engine", "EngineError", "MALFORMED_DECISIONS_BEFORE_PAUSE", "WAITING_FOR_MESSAGE",
           "question_pause_reason", "waiting_for_message"]
