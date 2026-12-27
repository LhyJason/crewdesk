"""What the dispatcher and the members are told each turn.

The dispatcher starts a fresh session every turn and gets the whole run
rebuilt from the event log: the team, the role library, the playbook, the
rules the engine enforces, and everything that happened so far. Because the
prompt comes only from the log, a resumed run gives the dispatcher exactly
what it would have seen without the interruption.

Members also start fresh every assignment. Their brief carries the user's
request and every answer the user gave, so the user's decisions reach the
member directly, not only through the dispatcher's summary. Earlier members'
replies that the dispatcher names in "attach" are added complete and word for
word, so a plan or a review reaches the next member as written.

The user can also write during the run (DESIGN section 19). A message for the
dispatcher is in its record and listed as new at its next turn; the members'
briefs carry those messages too. A message "@name ..." is the user's own
assignment of that member: its brief is the message with the request, the
answers, the open questions and the user's earlier messages for the
dispatcher. Runs without messages get exactly the prompts they always got.

A message may also be a debate, a race or a split (DESIGN section 19). The
engine runs a debate and a race in fixed steps, each with its own brief
below (``debate_brief``, ``racer_brief``, ``compare_brief``); the dispatcher
takes two kinds of turns of its own for them, as a debate's judge
(``judge_prompt``) and to propose a split (``split_prompt``). Its ordinary
prompt explains these in a few sentences, only in runs that have one.
"""

from __future__ import annotations

import json
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from crewdesk.engine.guards import (
    KeptReader,
    checkers_by_change,
    counts_dollars,
    end_checks,
    fact_text,
    kept_source,
    last_dispatcher_turn,
    limit_value,
    possible_checkers,
    refused_for_checks,
    review_role,
    spend,
    uncovered_writes,
)
from crewdesk.engine.kept import attach_name
from crewdesk.engine.log import (
    AssignmentState,
    ModeState,
    RunState,
    UserMessage,
    describe_changes,
)
from crewdesk.engine.project import prompt_section
from crewdesk.engine.project import summary as record_summary
from crewdesk.protocol import (
    KEEPS_PER_DECISION,
    KEPT_NAME_MAX,
    AssignDecision,
    Billing,
    Choice,
    JsonDict,
    Level,
    LogRecord,
    MAX_QUESTIONS_PER_ASK,
    Member,
    RecordType,
    Rule,
    RunConfig,
)

# Told to the dispatcher after the user chose "back" at a self_assign pause,
# so that it neither asks the user why nor gives itself the
# same work again.
SELF_ASSIGN_BACK = (
    "This was a self_assign pause: the user does not agree to you giving file-changing work "
    "(edit or run) to yourself. Give that work to another member, or do only what your own "
    "read-only turns or a read or chat assignment to yourself can do. Do not ask the user about "
    "this refusal.")

LEVEL_MEANINGS = {
    Level.CHAT: "no tools: reply with text only",
    Level.READ: "read and search files in the project; no changes",
    Level.EDIT: "change files inside the project folder; no commands",
    Level.RUN: "change files and run commands, inside a sandbox",
}


def clip(text: str, limit: int) -> str:
    """``text`` cut to about ``limit`` characters, keeping its start and end."""
    text = text or ""
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    cut = len(text) - head - tail
    return f"{text[:head]}\n[... {cut} characters cut ...]\n{text[-tail:]}"


def _money(value: Optional[float]) -> str:
    return "none" if value is None else f"${value:g}"


def _member_line(config: RunConfig, state: RunState, member: Member,
                 levels: Mapping[str, Tuple[Level, ...]]) -> str:
    usable = [lv.value for lv in levels.get(member.id, ()) if lv.within(member.ceiling)]
    used = spend(state, config, member.id)
    budget = []
    usd = limit_value(state, config, "member_usd", member.id)
    tokens = limit_value(state, config, "member_tokens", member.id)
    counted = counts_dollars(member)
    if usd is not None and counted:
        budget.append(f"${used.usd:.4f} of ${usd:g} spent")
    if tokens is not None:
        budget.append(f"{used.tokens} of {tokens:g} tokens used")
    if not budget:
        budget.append(f"no budget set; {used.tokens} tokens used so far")
    billing = member.billing.value
    if not counted:
        billing += " (counts $0 toward dollar budgets)"
    parts = [
        f"- {member.id} ({member.name})",
        f"vendor: {member.vendor or 'not set'}",
        f"billing: {billing}",
        f"levels you may assign: {', '.join(usable) or 'none (cannot be assigned)'}",
        f"default model: {member.model or 'tool default'}",
        "budget: " + "; ".join(budget),
    ]
    if member.id == config.dispatcher:
        note = ("this is you; work you assign yourself follows the rules below; what you read "
                "in the turns where you decide is not a review or test")
        if config.dispatcher_model or config.dispatcher_effort:
            model, effort = config.dispatcher_turn_model()
            note += (f" (your own dispatcher turns use model {model or 'tool default'}, "
                     f"effort {effort or 'tool default'})")
        parts.append(note)
    line = "; ".join(parts)
    if member.strengths:
        line += f"\n  strengths: {member.strengths}"
    return line


def _rules_text(config: RunConfig, state: RunState) -> str:
    g = config.guards
    approval = {
        "first": "The first file-changing assignment (level edit or run) of the run needs the "
                 "user's approval; the engine asks for it."
                 + (" It has been given." if state.write_approved else " It has not been given yet."),
        "every": "Every file-changing assignment (level edit or run) needs the user's approval; "
                 "the engine asks for it.",
        "off": "File-changing assignments do not need the user's approval in this run.",
    }[g.write_approval]
    vendor = " and from a different vendor" if g.different_vendor_review else ""
    total = limit_value(state, config, "max_total_usd")
    lines = [
        "- Never assign a member a level above its ceiling. Your own turns only talk and read. "
        "You may assign yourself work like any member, but do not prefer yourself for being the "
        "dispatcher; file-changing work (edit or run) you assign yourself pauses the run until "
        "the user allows it, and you cannot approve that yourself."
        + (" The user has allowed it for the rest of this run." if state.self_assign_approved
           else ""),
        "- " + approval,
        "- While a question to the user is unanswered, no file-changing assignment is allowed.",
        "  Decisions that belong to the user (behaviour, naming, language of messages, "
        "trade-offs) must be asked with ask_user, never settled with a default.",
        "- A review or test of a change must be done by a member other than the one who made "
        f"it{vendor}. Use a role marked [checks] for reviews and tests. Without \"covers\" a check "
        "counts for every change made before it, so its member must have made none of the "
        "changes not yet checked; with \"covers\" it counts only for the steps named there, and "
        "only their makers are excluded.",
        "- Only one member changes files at a time.",
        f"- Budgets: at most {limit_value(state, config, 'max_steps'):g} assignments in this run "
        f"({len(state.work())} used); total cost limit {_money(total)}; per-member budgets as "
        "listed. When one is reached the run pauses for the user.",
        "- Giving the same assignment again and again pauses the run.",
        "- \"attach\" may only name members' assignments of this run that finished with a "
        "reply, or kept replies as \"kept:NAME\", each once, at most "
        f"{g.max_attach_chars} characters in all.",
        "- \"keep\" may only name members' assignments of this run that finished with a "
        f"reply, each under a different name (one line, at most {KEPT_NAME_MAX} characters), "
        f"at most {KEEPS_PER_DECISION} in one decision; a bad one rejects the whole decision.",
        "- Before you finish, changes should have been reviewed or tested by another member; "
        "otherwise the user is warned.",
    ]
    lines += _review_rules(config, state)
    lines.append("A decision that breaks a rule is rejected and you are told why.")
    return "\n".join(lines)


def _review_rules(config: RunConfig, state: Optional[RunState] = None) -> List[str]:
    """What the dispatcher is told about reviews the user required and
    about its final report."""
    role = review_role(config)
    with_role = f"with the role {role.id}" if role is not None else "with a role marked [checks]"
    then = ("the run then finishes with a warning" if config.guards.finish_check == "warn"
            else "the user is then asked")
    lines = [
        f"- A review the user asks for is an assignment of its own, {with_role}, to the member "
        "the user named. If the user named you (your tool), assign it to your own member "
        f"{config.dispatcher} at level read: reading files in your own dispatcher turn is not a "
        "review. If the member named cannot do it (it made the change, or its level or vendor "
        "does not allow it), ask the user with ask_user; do not choose someone else. If the "
        "user asks for a review without naming who does it, pick a member that can review and "
        "did not make the change yourself; there is no need to ask the user who.",
        "- A review comes after the changes it reviews are done: one assigned before them did "
        "not see them. If files change again after a review, assign another review before you "
        "finish.",
        "- In your final report, say that a member reviewed or tested something only if that "
        "member's step did it. If a review or test failed, or the user did not agree to it, say "
        "so plainly. List the steps your report relies on in \"checks\" of the finish: each "
        "must be a review or test step (assigned by you, or directly by the user with @name and "
        "a [checks] role) that finished well. The engine adds the reviews and tests from the "
        "log under your report.",
    ]
    if state is not None and state.review_required and role is not None:
        if state.review_by is not None:
            lines.append(
                f"- REQUIRED REVIEW: the user required a review by {state.review_by!r} with the "
                f"role {role.id} after the last change. Finishing without one is rejected once; "
                f"if you finish again without it, {then} (along with any other finish checks).")
        else:
            lines.append(
                f"- REQUIRED REVIEW: the user required an independent review with the role "
                f"{role.id} after the last change. Finishing without one is rejected once; if "
                f"you finish again without it, {then} (along with any other finish checks).")
    return lines


_FORMAT = """End your reply with exactly one JSON object and nothing after it (a ```json code
block is fine). The decision is plain text at the end of your reply, not a tool call: there
are no tools named assign, ask_user or finish. Use one of these three shapes. Leave out
optional fields you do not need (never send them as empty strings) and add no other fields;
anything else makes the decision invalid.

{"action": "assign", "say": "<one sentence for the user>", "to": "<member id>",
 "role": "<role id from the library, or a short label>", "brief": "<complete instructions>",
 "level": "chat|read|edit|run", "model": "<optional>", "effort": "<optional>",
 "attach": ["<optional: ids of earlier results, e.g. a2>"],
 "covers": ["<optional, reviews and tests only: ids of the changes it checks, e.g. a7>"],
 "part": <optional, splits only: the approved part it carries out, as a number, e.g. 2>,
 "plan": ["<optional: your next steps>"]}

{"action": "ask_user", "say": "<optional>", "questions": [
  {"question": "<one point to decide>", "options": ["<optional choices>"],
   "why": "<optional: why the user must decide this>"},
  {"question": "<the next point>", "options": ["..."], "why": "..."}]}

{"action": "finish", "say": "<your report to the user: what was done, what was checked>",
 "checks": ["<optional: ids of the review and test steps your report relies on, e.g. a9>"]}

Any of the three may also carry "keep": [{"step": "<id of a member's finished result of this
run, e.g. a3>", "name": "<a short name, e.g. spec>"}]. It keeps that complete reply under the
name for later runs of this project: their dispatchers see it (shortened) in the project
record and can attach it with "kept:NAME". Keep only what later work will need word for word,
such as an agreed spec, a plan or a design; a later keep under the same name replaces the
earlier one. Leave "keep" out when there is nothing to keep. Keeping is your own job, done
with "keep" in a decision after the step has finished: never ask a member to keep, save or
name its reply, and do not mention keeping in its brief. Just ask it for the content, and say
that the reply should stand on its own, since it may be reused.

ask_user pauses the run once for all its questions (at most {max_questions}); the user
answers them one by one and may leave some for later. Put each point in its own entry
with its own options and why. A single question may also be written without the list:
{"action": "ask_user", "question": "...", "options": ["..."], "why": "..."}; never use
"question" and "questions" together.

The member sees only its brief, the user's request and the user's answers, not this
conversation, so put everything it needs into "brief". To hand it earlier results word for
word (a plan or spec to implement, review comments to address), list their ids in "attach"
instead of retyping them: the engine adds each complete reply, even one shortened in your
view above, labelled with who wrote it. A reply kept under a name (in this run or listed in
the project record) is attached as "kept:NAME". Write "say", the questions and the report in
the language the user wrote in."""


def _assignment_summary(a: AssignmentState, limit: int, counted: bool = True) -> str:
    head = f"{a.id} by {a.member}"
    if a.ok:
        lines = [f"{head} finished."]
    else:
        error = a.error or {}
        lines = [f"{head} FAILED ({error.get('category', 'other')}): "
                 f"{error.get('message', 'no reason given')}"]
    lines += files_lines(a)
    used = a.input_tokens + a.output_tokens
    cost = f", ${a.cost_usd:.4f}" if a.cost_usd is not None and counted else ""
    lines.append(f"Usage: {used} tokens{cost}")
    if a.final:
        if len(a.final) > limit:
            lines.append(f"Reply (shortened for you; {len(a.final)} characters in all; attach "
                         f"{a.id} to give a member the full text):\n" + clip(a.final, limit))
        else:
            lines.append("Reply:\n" + a.final)
    elif a.text:
        shortened = (f" (shortened for you; {len(a.text)} characters in all)"
                     if len(a.text) > limit else "")
        lines.append(f"Partial reply{shortened}:\n" + clip(a.text, limit))
    return "\n".join(lines)


def files_lines(a: AssignmentState) -> List[str]:
    """What an assignment changed, for the dispatcher: what the engine's
    snapshots saw when it has them, else what the member reported."""
    lines: List[str] = []
    if a.changes is not None:
        lines.append("Files changed (seen by the engine): " + (
            describe_changes(a.changes) if a.changes else "none"))
        if a.changed_nothing and a.writes:
            lines.append("Its snapshots before and after are the same, so it does not count as "
                         "a change.")
        if a.git_changes:
            lines.append("It also changed git itself: " + "; ".join(a.git_changes))
    elif a.files:
        lines.append("Files changed: " + ", ".join(a.files))
    elif a.writes:
        lines.append("Files changed: none reported")
    if a.writes and a.changes is None and a.snapshot_error:
        lines.append(f"(The engine could not take a snapshot after it: {a.snapshot_error})")
    if a.undone_by:
        lines.append(f"The user later undid its changes ({a.undone_by}).")
    return lines


def _undo_line(state: RunState, d: Dict) -> str:
    u = state.undos.get(d["undo_id"])
    files = ", ".join(u.changed_files) if u is not None and u.changes else "none"
    if d.get("purpose") == "race_restore" and not d.get("error"):
        return (f"The race {d['message_id']} put the project back to its start after "
                f"{d['target']} ({d['undo_id']}); files put back: {files}.")
    if d.get("purpose") == "race_pick" and not d.get("error"):
        return (f"The user picked a copy in the race {d['message_id']}: it was put back "
                f"({d['undo_id']}, an undo of {d['target']}); files changed: {files}. "
                f"Changes back in place: {', '.join(d['restores']) or 'none'}.")
    if d.get("error"):
        return (f"The user tried to undo {d['target']} ({d['undo_id']}), but it stopped part "
                f"way: {d['error']}. Files changed by the attempt: {files}")
    if d["mode"] == "alone":
        what = f"The user undid {d['target']} ({d['undo_id']})"
    else:
        what = f"The user went back to before {d['target']} ({d['undo_id']})"
    parts = [what + "; files put back: " + files + "."]
    if d["undoes"]:
        parts.append("Changes taken back: " + ", ".join(d["undoes"]) + ".")
    if d["restores"]:
        parts.append("Changes that are back in place: " + ", ".join(d["restores"]) + ".")
    if d.get("overwrote"):
        parts.append("It also overwrote changes made outside the steps: "
                     + ", ".join(d["overwrote"]) + ".")
    return " ".join(parts)


def transcript(records: Iterable[LogRecord], state: RunState, limit: int) -> str:
    """The run so far, as the dispatcher sees it."""
    out: List[str] = []
    pauses: Dict[str, str] = {}  # pause id -> kind
    self_assign_pauses = set()  # pause ids of self_assign pauses of the dispatcher's decisions
    # Members billed by subscription: their turns cost no dollars here.
    subscribed = {m.get("id") for m in (state.config or {}).get("members") or ()
                  if isinstance(m, dict) and m.get("billing") == Billing.SUBSCRIPTION.value}
    for r in records:
        d = r.data
        t = r.type
        if t == RecordType.RUN_STARTED and d.get("mode") in (None, "normal"):
            rev = d.get("review")
            rev_note = (f" (review required by {rev})" if isinstance(rev, str)
                        else " (review required)" if rev is True else "")
            if d.get("to"):
                role_note = f", role {d['role']}" if d.get("role") else ""
                out.append(f"[{r.seq}] The user started the run with a direct assignment of "
                           f"{d['to']} at level {d['level']}{role_note} (message m1){rev_note}:\n"
                           f"{d['request']}")
            else:
                out.append(f"[{r.seq}] The user asked{rev_note}:\n{d['request']}")
        elif t == RecordType.RUN_STARTED and d.get("mode") not in (None, "normal"):
            rev = d.get("review")
            rev_note = (f" (review required by {rev})" if isinstance(rev, str)
                        else " (review required)" if rev is True else "")
            out.append(f"[{r.seq}] The user started the run with a {mode_words(d)} (message "
                       f"m1){rev_note}:\n{d['request']}")
        elif t == RecordType.USER_MESSAGE and d["mode"] != "normal":
            out.append(f"[{r.seq}] The user sent a {mode_words(d)} (message "
                       f"{d['message_id']}):\n{d['text']}")
        elif t == RecordType.MODE:
            line = _mode_line(state, d)
            if line:
                out.append(f"[{r.seq}] {line}")
        elif t == RecordType.USER_MESSAGE:
            if d.get("to"):
                role_note = f", role {d['role']}" if d.get("role") else ""
                out.append(f"[{r.seq}] The user assigned {d['to']} directly at level "
                           f"{d['level']}{role_note} (message {d['message_id']}):\n{d['text']}")
            else:
                out.append(f"[{r.seq}] The user wrote to you (message {d['message_id']}):\n"
                           f"{d['text']}")
        elif t == RecordType.DECISION:
            out.append(f"[{r.seq}] You decided: "
                       + json.dumps(d["decision"], ensure_ascii=False))
        elif t == RecordType.KEPT:
            out.append(f"[{r.seq}] The reply of {d['assignment_id']} by {d['member']} is kept as "
                       f"\"{d['name']}\" (attach it as \"kept:{d['name']}\").")
        elif t == RecordType.GUARD and d.get("message_id"):
            verb = {"reject": "refused", "pause": "paused the run on"}.get(d["outcome"], "warned on")
            out.append(f"[{r.seq}] Guard {d['rule']} {verb} the user's direct assignment "
                       f"{d['message_id']}: {d['reason']}")
        elif t == RecordType.GUARD:
            verb = {"reject": "REJECTED your decision", "retry": "could not read your decision",
                    "pause": "paused the run", "warn": "warned"}[d["outcome"]]
            out.append(f"[{r.seq}] Guard {d['rule']} {verb}: {d['reason']}")
            if d["rule"] == "keep" and d.get("decision"):
                # Refused before it was recorded, so it is shown here.
                out[-1] += ("\nThe rejected decision (nothing of it was done): "
                            + json.dumps(d["decision"], ensure_ascii=False))
        elif t == RecordType.ASSIGNMENT_STARTED and d.get("purpose", "work") == "work":
            turn = d["turn"]
            role = f", role {turn['role']}" if turn.get("role") else ""
            attached = (d.get("decision") or {}).get("attach") or []
            extra = f", with {', '.join(attached)} attached" if attached else ""
            covered = (d.get("decision") or {}).get("covers") or []
            if covered:
                extra += f", checking {', '.join(covered)}"
            if d.get("step"):
                extra += f", {step_words(state, d['assignment_id'])} of message {d['message']}"
            elif d.get("message"):
                extra += f", assigned by the user (message {d['message']})"
            out.append(f"[{r.seq}] {d['assignment_id']} started: {d['member']} at level "
                       f"{turn['level']}{role}{extra}")
        elif t == RecordType.ASSIGNMENT_FINISHED:
            a = state.assignments.get(d["assignment_id"])
            if a is not None and a.purpose == "work":
                out.append(f"[{r.seq}] " + _assignment_summary(a, limit,
                                                                a.member not in subscribed))
            elif a is not None and d["status"] == "error" and a.step is not None:
                out.append(f"[{r.seq}] Your turn {step_words(state, a.id)} of message "
                           f"{a.message} failed: {d['error']['message']}")
            elif a is not None and d["status"] == "error":
                out.append(f"[{r.seq}] Your own turn failed: {d['error']['message']}")
        elif t == RecordType.PAUSED:
            pauses[d["pause_id"]] = d["kind"]
            if d.get("rule") == Rule.SELF_ASSIGN and d.get("message_id") is None:
                self_assign_pauses.add(d["pause_id"])
            if d["kind"] != "guard":  # a guard pause is already told by its guard line
                out.append(f"[{r.seq}] The run paused for the user ({d['kind']}): {d['reason']}")
        elif t == RecordType.ANSWER:
            q = state.questions.get(d["question_id"])
            asked = f" (\"{q.question}\")" if q else ""
            out.append(f"[{r.seq}] The user answered {d['question_id']}{asked}: {d['text']}")
        elif t == RecordType.USER_REPLY:
            note = f" with the note: {d['text']}" if d.get("text") else ""
            value = f" (new limit {d['value']:g})" if d.get("value") is not None else ""
            later = (" (questions left unanswered stay open)"
                     if d["choice"] == "continue" and pauses.get(d["pause_id"]) == "question"
                     else "")
            out.append(f"[{r.seq}] The user chose \"{d['choice']}\"{value}{note}{later}")
            if d["choice"] == Choice.BACK and d["pause_id"] in self_assign_pauses:
                out[-1] += "\n" + SELF_ASSIGN_BACK
        elif t == RecordType.RUN_RESUMED:
            out.append(f"[{r.seq}] The run was resumed after a stop.")
        elif t == RecordType.UNDO:
            out.append(f"[{r.seq}] " + _undo_line(state, d))
        elif t == RecordType.SNAPSHOT and d.get("error") and not d["of"].startswith("u"):
            out.append(f"[{r.seq}] The engine could not take a snapshot after {d['of']}, so "
                       f"its changes are not known: {d['error']}")
    return "\n\n".join(out)


def _files_short(a: AssignmentState) -> str:
    if a.changes is not None:
        return describe_changes(a.changes) if a.changes else "no file changed"
    return ", ".join(a.files) or "files not reported"


def dispatcher_prompt(config: RunConfig, state: RunState, records: Iterable[LogRecord],
                      levels: Mapping[str, Tuple[Level, ...]]) -> str:
    me = config.member(config.dispatcher)
    team = "\n".join(_member_line(config, state, m, levels) for m in config.members)
    roles = "\n".join(
        f"- {r.id}{' [checks]' if r.checks else ''}"
        + (f" (also: {', '.join(r.aliases)})" if r.aliases else "") + f": {r.prompt}"
        for r in config.roles) or "- (no roles defined; write the whole brief yourself)"
    open_qs = state.open_questions()
    questions = ("\n".join(f"- {q.id}: {q.question}" for q in open_qs)
                 if open_qs else "- none")
    unchecked = uncovered_writes(state, config)
    changes = ("\n".join(f"- {w.id} by {w.member}: {_files_short(w)}" for w in unchecked)
               if unchecked else "- none")
    if unchecked and refused_for_checks(state, config):
        changes += "\n\n" + checkers_hint(config, state, levels)
    messages: List[str] = []
    if state.messages:
        # Only runs with messages get these sections, so the prompts of
        # every other run stay as they were.
        last = last_dispatcher_turn(state)
        new = [m for m in state.messages if m.seq > last]
        listed = "\n".join(_message_line(m, state) for m in new) or "- none"
        intro = ("## Messages from the user\nThe user can write while the run goes on. A message "
                 "without a member's name is for you: take it into account in your next decision; "
                 "it may change the plan or answer something. A message starting with @name is the "
                 "user's own assignment of that member: the engine carries it out under the same "
                 "rules, it counts as a step, and its result is in the run like any other; do not "
                 "repeat it unless the user asks. The user may also name you this way (@"
                 f"{config.dispatcher}): then your member does that work as a member, in a "
                 "session of its own, by the user's choice, not yours; its step reads like any "
                 "other member's.")
        if any(m.mode != "normal" for m in state.messages):
            intro += "\n\n" + MODES_NOTE
        messages = [intro, "## New messages since your last decision\n" + listed]
        split = _split_section(state, config.dispatcher)
        if split:
            messages.append(split)
    removed = removed_section(state)
    if removed:
        # Also after the split has ended.
        messages.append(removed)
    sections = [
        f"You are {me.name if me else config.dispatcher}, the dispatcher of a team of AI "
        "assistants working on one task for a user. You decide, one step at a time, who does "
        "what. You never change files in your own turns. The user makes every decision that "
        "belongs to the user.",
    ]
    if state.project_record is not None:
        # Fixed when the run started and the same every turn, so it comes
        # before the parts that change from turn to turn.
        sections.append(prompt_section(state.project_record))
    sections += [
        "## Team\n" + team,
        "## Role library\nA role's text is added to the member's brief.\n" + roles,
        "## Playbook (advice, not a rule)\n" + (config.playbook.strip() or "(none)"),
        "## Rules the engine enforces\n" + _rules_text(config, state),
        "## Run so far\n" + transcript(records, state, config.max_result_chars),
    ]
    sections += messages
    sections += [
        "## Open questions to the user\n" + questions,
        "## Changes not yet reviewed or tested by another member\n" + changes,
        "## Your reply\nThink briefly, then decide the single next step.\n\n"
        + _FORMAT.replace("{max_questions}", str(MAX_QUESTIONS_PER_ASK)),
    ]
    return "\n\n".join(sections) + "\n"


def checkers_hint(config: RunConfig, state: RunState,
                  levels: Mapping[str, Tuple[Level, ...]]) -> str:
    """What to do after the guards refused a review or test by a member who
    made one of the changes, or stopped a finish with changes nobody else
    checked (in a real run a dispatcher gave up after one such refusal
    although a read-only member could still review). Who may check which
    change is listed too, so the checking can be split with "covers"."""
    def named(pairs: List[Tuple[str, Level]], sep: str) -> str:
        return sep.join(f"{mid} (up to {lv.value}{', you' if mid == config.dispatcher else ''})"
                        for mid, lv in pairs)

    def changes(ws: List[AssignmentState]) -> str:
        makers: List[str] = []
        for w in ws:
            if w.member not in makers:
                makers.append(w.member)
        return f"{', '.join(w.id for w in ws)} (by {' and '.join(makers)})"

    who = possible_checkers(state, config, levels)
    common = {mid for mid, _ in who}
    groups: List[Tuple[List[Tuple[str, Level]], List[AssignmentState]]] = []
    nobody: List[AssignmentState] = []
    for w, pairs in checkers_by_change(state, config, levels):
        if not pairs:
            nobody.append(w)
            continue
        extra = [p for p in pairs if p[0] not in common]
        if not extra:
            continue
        for g in groups:
            if g[0] == extra:
                g[1].append(w)
                break
        else:
            groups.append((extra, [w]))
    head = ("A review or test of these changes, or your finish, was refused because of them. "
            "Before you finish and ask the user to run the checks themselves, look for a member "
            "that may still review or test them: one that made none of these changes (for "
            "example a read-only member, or one whose steps changed nothing).")
    if not who and not groups:
        return (head + " No member of the team may do it now: each one made one of these "
                "changes, or cannot work here. Then finish, and say in your report which changes "
                "nobody else checked, so the user can check them.")
    parts = [head]
    if who:
        parts.append(f"Members who may: {named(who, ', ')}.")
    if groups:
        parts.append("A check may also name the changes it checks in \"covers\", so different "
                     "members can check different changes: " + "; ".join(
                         f"{named(extra, ' or ')} may check {changes(ws)}"
                         for extra, ws in groups) + ".")
    if nobody:
        parts.append(f"Nobody may check {changes(nobody)}; say so in your report, so the user "
                     "can check it.")
    parts.append("Give each check a role marked [checks] at a level its member may use; a "
                 "read-only member can still review the changes and read the tests.")
    return " ".join(parts)


def _message_line(m: UserMessage, state: Optional[RunState] = None) -> str:
    if m.mode != "normal":
        mode = state.modes.get(m.id) if state is not None else None
        what = ("waiting for its turn" if mode is None else
                "going on" if mode.running else _mode_outcome(state, mode))
        return f"- {m.id}, a {mode_words(m)} ({what}): {m.text}"
    if m.direct:
        what = {"queued": "waiting for its turn", "started": f"carried out as {m.assignment}",
                "refused": f"refused by a guard: {m.reason}",
                "dropped": "dropped by the user"}.get(m.status, m.status)
        role_note = f", role {m.role}" if m.role else ""
        return (f"- {m.id}, a direct assignment of {m.to} at level {m.level}{role_note} ({what}): "
                f"{m.text}")
    return f"- {m.id}: {m.text}"


def _kept_attachment(config: RunConfig, state: RunState, item: str, name: str,
                     kept_text: Optional[KeptReader]) -> str:
    """A kept reply named in "attach" as "kept:NAME", complete, labelled
    with where it comes from. The guards have checked that it can be read."""
    here, there = kept_source(state, name)
    if here is not None:
        a = state.assignments[here["assignment_id"]]
        label = (f"{item}: the reply of {a.id} by {_who(config, a.member)} in this run, kept "
                 f"as \"{here['name']}\"")
        text = a.final or ""
    else:
        assert there is not None and kept_text is not None  # checked by the guards
        text, _problem = kept_text(there)
        label = (f"{item}: the reply of {there['step']} by {_who(config, there['member'])} in "
                 f"an earlier run ({there['run_id']}), kept as \"{there['name']}\" on "
                 f"{there['at'][:10]}; it may be out of date, the code in the project is what "
                 "counts")
    return f"### {label}\n----- start of {item} -----\n{text}\n----- end of {item} -----"


def _who(config: RunConfig, member_id: str) -> str:
    member = config.member(member_id)
    return f"{member.name} ({member_id})" if member else member_id


def _attachments(config: RunConfig, state: RunState, ids: Iterable[str],
                 kept_text: Optional[KeptReader] = None) -> str:
    """The replies named in "attach", complete and in the order given. The
    guards have checked that each one is a finished member result or a
    kept reply that can be read."""
    work = state.work()
    ids = list(ids)
    kept = any(attach_name(aid) is not None for aid in ids)
    steps = any(attach_name(aid) is None for aid in ids)
    what = ("replies from earlier steps of this run" if not kept else
            "kept replies" if not steps else
            "replies from earlier steps of this run and kept replies")
    blocks = ["## Earlier results attached by the dispatcher\n"
              f"These are {what}, complete and word for word. "
              "Use them as material for your assignment below."]
    for aid in ids:
        name = attach_name(aid)
        if name is not None:
            blocks.append(_kept_attachment(config, state, aid, name, kept_text))
            continue
        a = state.assignments[aid]
        member = config.member(a.member)
        who = f"{member.name} ({a.member})" if member else a.member
        role = a.turn.get("role")
        label = f"{aid}, step {work.index(a) + 1}, by {who}, " + (
            f"role {role}" if role else "no role given")
        blocks.append(f"### {label}\n----- start of {aid} -----\n{a.final}\n"
                      f"----- end of {aid} -----")
    return "\n\n".join(blocks)


def _covered(state: RunState, ids: Iterable[str]) -> str:
    """The changes a review or test was asked to check ("covers"), with
    the files each one changed. The guards have checked the ids."""
    lines = []
    for aid in ids:
        a = state.assignments.get(aid)
        if a is not None:
            lines.append(f"- {aid} by {a.member}: {_files_short(a)}")
    return ("## The changes you are asked to check\n" + "\n".join(lines) + "\n"
            "Check these changes. Changes other members made, or you made in other steps, are not "
            "yours to certify here (others check them). You may still run the whole test suite; "
            "report anything else you notice, saying which change it comes from if you can tell.")


def _changed_files(state: RunState) -> List[str]:
    files: List[str] = []
    for a in state.work():
        if a.undone_by is not None:
            continue
        for path in a.changed_files:
            if path not in files:
                files.append(path)
    return files


def _user_parts(state: RunState, skip_request: bool = False) -> List[str]:
    """What the user said, for a member: the request, the answers, the open
    questions and the messages the user wrote to the dispatcher."""
    answered = [q for q in state.questions.values() if not q.open]
    open_qs = state.open_questions()
    parts = []
    if not skip_request:
        parts.append("## The user's request\n" + (state.request or ""))
    if answered:
        parts.append("## Decisions the user has made\n" + "\n".join(
            f"- {q.question}\n  Answer: {q.answer}" for q in answered))
    if open_qs:
        parts.append("## Questions the user has not answered yet\nDo not settle these "
                     "yourself; if one blocks you, say so in your reply.\n" + "\n".join(
                         f"- {q.question}" for q in open_qs))
    plain = state.plain_messages()
    if plain:
        parts.append("## Messages the user wrote during the run (in order)\n" + "\n".join(
            f"- {m.text}" for m in plain))
    return parts


def member_brief(config: RunConfig, state: RunState, decision: AssignDecision,
                 kept_text: Optional[KeptReader] = None) -> str:
    member = config.member(decision.to)
    name = member.name if member else decision.to
    role = config.role(decision.role)
    files = _changed_files(state)
    parts = [
        f"You are {name}, one member of a team of AI assistants working on a task for a user. "
        "A dispatcher hands out the work; this is your part.",
    ]
    if role is not None:
        parts.append(f"## Role: {role.id}\n{role.prompt}")
    elif decision.role:
        parts.append(f"## Role: {decision.role}")
    parts.append(f"## Permission level: {decision.level.value}\n{LEVEL_MEANINGS[decision.level]}. "
                 "The engine enforces this; do not try to work around it.")
    parts += _user_parts(state)
    removed = removed_note(state)
    if removed:
        parts.append(removed)
    if files:
        parts.append("## Files changed earlier in this run\n" + ", ".join(files))
    if decision.attach:
        parts.append(_attachments(config, state, decision.attach, kept_text))
    if decision.covers:
        parts.append(_covered(state, decision.covers))
    parts.append("## Your assignment\n" + decision.brief)
    parts.append("When you are done, reply with a short report: what you did, what you found, "
                 "and anything the user still has to decide.")
    return "\n\n".join(parts) + "\n"


def message_brief(config: RunConfig, state: RunState, message: UserMessage) -> str:
    """The brief of the user's direct assignment ("@name ..."): the message
    itself, with the request, the answers, the open questions and the
    user's messages to the dispatcher. The request is left out when it is
    this very message (a run started with "@name")."""
    member = config.member(message.to or "")
    name = member.name if member else message.to
    level = Level(message.level)
    role = config.role(message.role) if message.role else None
    first = message.seq == 1  # the run's own request
    parts = [
        f"You are {name}, one member of a team of AI assistants working on a task for a user. "
        "The user wrote to you directly (not through the dispatcher); this is your part.",
    ]
    if role is not None:
        parts.append(f"## Role: {role.id}\n{role.prompt}")
    elif message.role:
        parts.append(f"## Role: {message.role}")
    parts.append(f"## Permission level: {level.value}\n{LEVEL_MEANINGS[level]}. "
                 "The engine enforces this; do not try to work around it.")
    parts += _user_parts(state, skip_request=first)
    removed = removed_note(state, by_user=True)
    if removed:
        parts.append(removed)
    files = _changed_files(state)
    if files:
        parts.append("## Files changed earlier in this run\n" + ", ".join(files))
    parts.append("## The user's message to you\n" + message.text)
    parts.append("When you are done, reply with a short report: what you did, what you found, "
                 "and anything the user still has to decide.")
    return "\n\n".join(parts) + "\n"


# -- debates, races and splits (DESIGN section 19) ---------------------------

MODES_NOTE = (
    "A message may also be a debate, a race or a split. In a debate the engine has the "
    "members the user ticked argue the question in two rounds (for, against, neutral) and "
    "then asks you, in a turn of its own, to judge it; your verdict is in the run. In a race "
    "the engine has each ticked member do the same task from the same starting point, one "
    "after another, puts the project back to that start after each, lets a member who did "
    "not race compare the copies, and the user picks one copy (or none), which is put back; "
    "a copy kept this way is that racer's change and still needs a review or test by another "
    "member. The user may tick your member as a racer (never as a debater, since you judge); "
    "its racer step is then work done as a member, by the user's choice. A split is the "
    "user's decision on who does which part, your member included: when one is going on, its "
    "parts and how to carry them out are listed below. The members of a debate or race and "
    "the user's choices are the user's; do not repeat them unless the user asks.")

STANCE_TEXT = {
    "for": "FOR: make the strongest honest case for it",
    "against": "AGAINST: make the strongest honest case against it",
    "neutral": "NEUTRAL: weigh both sides and say what the answer depends on",
}


def mode_words(d) -> str:
    """"debate of ann, bob" / "race of ann, bob at level edit" / "split"."""
    get = d.get if isinstance(d, dict) else lambda k, default=None: getattr(d, k, default)
    mode = get("mode")
    members = ", ".join(get("members") or [])
    if mode == "debate":
        return f"debate of {members}"
    if mode == "race":
        comparer = get("comparer")
        return (f"race of {members} at level {get('level')}"
                + (f", compared by {comparer}" if comparer else ", with nobody to compare"))
    if mode == "split":
        if get("split") == "user":
            parts = get("parts") or []
            return "split written by the user (" + "; ".join(
                f"{p['member']}: {clip(p['text'], 200)}" for p in parts) + ")"
        return "split to be proposed by you"
    return str(mode)


def step_words(state: RunState, aid: str) -> str:
    """"debate round 1 (for)", "racer 2 of 3", "comparison", "judge", ..."""
    a = state.assignments[aid]
    mode = state.modes.get(a.message or "")
    if a.step in ("debate1", "debate2") and mode is not None:
        i = mode.members.index(a.member) if a.member in mode.members else 0
        from crewdesk.engine.messages import stance
        return f"debate round {a.step[-1]} ({stance(i)})"
    if a.step == "racer" and mode is not None:
        i = mode.members.index(a.member) + 1 if a.member in mode.members else 0
        return f"racer {i} of {len(mode.members)}"
    return {"compare": "comparing the race's copies", "judge": "as the judge of the debate",
            "split_plan": "proposing the split"}.get(a.step or "", a.step or "")


def _mode_outcome(state: RunState, mode: ModeState) -> str:
    if mode.status == "done":
        if mode.mode == "race":
            return ("done: the user kept the copy of " + mode.pick if mode.pick
                    else "done: the user kept none of the copies")
        return "done"
    return f"{mode.status}" + (f": {mode.reason}" if mode.reason else "")


def _mode_line(state: RunState, d: Dict) -> str:
    mid = d["message_id"]
    event = d["event"]
    if event == "started":
        return f"The engine started {mid}."
    if event == "verdict":
        asks = d.get("questions") or []
        extra = (" It asks the user: " + " | ".join(q["question"] for q in asks)) if asks else ""
        return f"Your verdict as the judge of the debate {mid}:\n{d['say']}{extra}"
    if event == "split_plan":
        return (f"You proposed this split for {mid}: " + "; ".join(
            f"{p['member']}: {p['text']}" for p in d["parts"]))
    if event == "pick_refused":
        return (f"The copy of {d['pick']} picked in the race {mid} could not be put back: "
                f"{d['reason']}")
    outcome = d["outcome"]
    reason = f" ({d['reason']})" if d.get("reason") else ""
    if outcome == "done" and state.modes.get(mid) is not None \
            and state.modes[mid].mode == "race":
        kept = (f"the user kept the copy of {d['pick']}" if d.get("pick")
                else "the user kept none of the copies; the project is as it was before it")
        return f"The race {mid} is over: {kept}{reason}."
    kind = state.modes[mid].mode if state.modes.get(mid) is not None else "mode"
    return f"The {kind} {mid} is over: {outcome}{reason}."


def _split_section(state: RunState, dispatcher: Optional[str] = None) -> str:
    mode = state.active_mode()
    if mode is None or mode.mode != "split" or not mode.approved:
        return ""
    lines = []
    own = []
    for i, p in enumerate(mode.parts, start=1):
        done = f"done ({p['done_by']})" if p["done_by"] else "not done"
        mine = ", you" if p["member"] == dispatcher else ""
        if mine:
            own.append(str(i))
        lines.append(f"- part {i}, {p['member']}{mine} [{done}]: {p['text']}")
    who = "the user wrote" if mode.split == "user" else "the user approved"
    note = ""
    if own:
        note = (f" Part{'s' if len(own) > 1 else ''} {', '.join(own)} {'are' if len(own) > 1 else 'is'} "
                "yours: the user's approval of the split covers it, so assigning it to yourself "
                "with its number does not pause the run; other file-changing work you give "
                "yourself still does.")
    return (f"## The split {who} (message {mode.message})\nThis is the user's decision. Give "
            "each part to its member as an assignment with \"part\": <its number> (one after "
            "another), then have the changes tested and reviewed as usual. Every part needs its "
            "number, whichever member it belongs to: work assigned without it does not count "
            "for the part, which stays \"not done\" until an assignment with its number "
            "finishes." + note + "\n"
            + "\n".join(lines))


def _removed_head(removed: List[JsonDict]) -> str:
    ids = list(dict.fromkeys(p["message"] for p in removed))
    return f"message{'s' if len(ids) > 1 else ''} {', '.join(ids)}"


def removed_section(state: RunState) -> str:
    """For the dispatcher (every later turn of the run, the split over or
    not): the parts the user removed from the split it proposed.
    Prompt text with a record, deliberately not a guard."""
    removed = state.removed_parts()
    if not removed:
        return ""
    return ("## Parts the user removed from your split\nThe user removed these parts from the "
            f"split you proposed ({_removed_head(removed)}):\n"
            + "\n".join(f"- {p['member']}: {p['text']}" for p in removed) + "\n"
            "The user does not want this work done in this task: do not assign it, to anyone, "
            "as a part or as ordinary work, even though the original request mentions it, "
            "unless an approved part's text, the user's note when approving, or a later message "
            "from the user asks for it. In your finish report, report what was actually done: "
            "say that a removed part was left out at the user's choice only if it was in the end "
            "not done. If the user later asked for it (in a message to you or in the note when "
            "approving) and it was done, or it was folded into another part that was done, "
            "report it as done, by whom, and do not call it left out.")


def removed_note(state: RunState, by_user: bool = False) -> str:
    """For a member's brief: the work the user removed from the task with a
    split. ``by_user``: the brief of the user's own "@name"."""
    removed = state.removed_parts()
    if not removed:
        return ""
    unless = "the user's message to you below" if by_user else "your assignment below"
    return ("## Work the user removed from the task\nThe user removed this work from the task; "
            f"do not do it even if it seems to be missing, unless {unless} asks for it:\n"
            + "\n".join(f"- {p['text']} (proposed for {p['member']})" for p in removed))


def share(texts: List[str], cap: int) -> Tuple[List[str], bool]:
    """``texts`` cut so that together they stay within ``cap`` characters:
    short ones stay whole, long ones share what is left equally."""
    if sum(len(t) for t in texts) <= cap:
        return list(texts), False
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    out = list(texts)
    left = cap
    for n, i in enumerate(order):
        each = left // (len(order) - n)
        if len(texts[i]) > each:
            out[i] = clip(texts[i], max(each, 100))
        left -= len(out[i]) if len(texts[i]) <= each else each
    return out, True


def _statements(state: RunState, mode: ModeState, steps: Iterable[str], cap: int,
                what: str) -> str:
    """The finished statements of a debate, labelled, within ``cap``."""
    from crewdesk.engine.messages import stance
    items = []
    for aid in steps:
        a = state.assignments[aid]
        if not a.ok or not (a.final or "").strip():
            continue
        i = mode.members.index(a.member) if a.member in mode.members else 0
        items.append((f"{aid}, round {a.step[-1]}, {a.member} ({stance(i)})", a.final or ""))
    if not items:
        return f"## {what}\n(none: every statement failed)"
    texts, cut = share([t for _, t in items], cap)
    head = (f"## {what}\n" + ("Word for word." if not cut else
                              f"Shortened to fit the limit of {cap} characters in all "
                              "(guards.max_attach_chars)."))
    blocks = [head] + [f"### {label}\n----- start -----\n{text}\n----- end -----"
                       for (label, _), text in zip(items, texts)]
    return "\n\n".join(blocks)


def _level_part(level: Level) -> str:
    return (f"## Permission level: {level.value}\n{LEVEL_MEANINGS[level]}. "
            "The engine enforces this; do not try to work around it.")


def _mode_user_parts(state: RunState, mode: ModeState) -> List[str]:
    m = state.message(mode.message)
    return _user_parts(state, skip_request=m is not None and m.seq == 1)


def debate_brief(config: RunConfig, state: RunState, mode: ModeState, member_id: str,
                 round_no: int, level: Level) -> str:
    from crewdesk.engine.messages import stance
    member = config.member(member_id)
    name = member.name if member else member_id
    m = state.message(mode.message)
    i = mode.members.index(member_id)
    others = ", ".join(x for x in mode.members if x != member_id)
    parts = [
        f"You are {name}, one member of a team of AI assistants. The user asked the team to "
        f"debate the question below (message {mode.message}): {len(mode.members)} members "
        f"(you and {others}), two rounds, then the dispatcher judges. "
        f"Your stance: {STANCE_TEXT[stance(i)]}.",
        _level_part(level),
    ]
    parts += _mode_user_parts(state, mode)
    parts.append("## The question to debate\n" + (m.text if m else ""))
    if round_no == 1:
        parts.append("This is round 1: you speak on your own and do not see the others' "
                     "statements. Make your case in a few short points.")
    else:
        parts.append(_statements(state, mode, mode.step_ids("debate1", state=state),
                                 config.guards.max_attach_chars, "Round 1 statements"))
        parts.append("This is round 2: answer the strongest points of the other side, admit "
                     "what is right in them, keep your stance, and be brief.")
    parts.append("Do not change any files.")
    return "\n\n".join(parts) + "\n"


def judge_prompt(config: RunConfig, state: RunState, mode: ModeState) -> str:
    me = config.member(config.dispatcher)
    name = me.name if me else config.dispatcher
    m = state.message(mode.message)
    parts = [
        f"You are {name}, the dispatcher of a team of AI assistants working on a task for a "
        f"user. The user asked the team to debate a question (message {mode.message}); the "
        "members argued in two rounds, and now you are the judge. In this turn you assign no "
        "work and do not end the run: you give the user your verdict.",
    ]
    parts += _mode_user_parts(state, mode)
    parts.append("## The question\n" + (m.text if m else ""))
    parts.append(_statements(state, mode, mode.step_ids("debate1", "debate2", state=state),
                             config.guards.max_attach_chars, "The statements"))
    parts.append(
        "## Your reply\nBe fair, also to a side you would argue yourself. Sum up the strongest "
        "points of each side, say which way you lean and why, and what would change your mind. "
        "If the user has to choose between ways forward, give the choices as questions (at most "
        f"{MAX_QUESTIONS_PER_ASK}); otherwise give none.\n\n"
        "End your reply with exactly one JSON object and nothing after it (a ```json code block "
        "is fine):\n"
        '{"action": "verdict", "say": "<your verdict for the user>"}\n'
        "or, with choices for the user:\n"
        '{"action": "verdict", "say": "<your verdict>", "questions": [{"question": "<one '
        'point to decide>", "options": ["<choices>"], "why": "<optional>"}]}\n'
        "Write the verdict and the questions in the language the user wrote in.")
    return "\n\n".join(parts) + "\n"


def racer_brief(config: RunConfig, state: RunState, mode: ModeState, member_id: str,
                level: Level) -> str:
    member = config.member(member_id)
    name = member.name if member else member_id
    m = state.message(mode.message)
    k = len(mode.members)
    i = mode.members.index(member_id) + 1
    if not level.within(Level.READ):
        how = ("When you finish, the engine records your changes and puts the project back as it "
               "was for the next member; your copy is kept, and the user may pick it.")
    else:
        how = "This race only reads: answer from reading the project; the user compares answers."
    parts = [
        f"You are {name}, one member of a team of AI assistants working on a task for a user. "
        f"The user started a race (message {mode.message}): {k} members "
        f"({', '.join(mode.members)}) each do the same task below, one after another, each from "
        f"the same state of the project; then the user picks one copy (or none). You are racer "
        f"{i} of {k}. Do the whole task yourself. {how}",
        _level_part(level),
    ]
    parts += _mode_user_parts(state, mode)
    files = _changed_files(state)
    if files:
        parts.append("## Files changed earlier in this run\n" + ", ".join(files))
    parts.append("## The task\n" + (m.text if m else ""))
    parts.append("When you are done, reply with a short report: what you did, what you checked "
                 "(tests run and their results), and anything the user still has to decide.")
    return "\n\n".join(parts) + "\n"


def compare_brief(config: RunConfig, state: RunState, mode: ModeState, level: Level,
                  copies: List[JsonDict]) -> str:
    """``copies``: one per racer, {"id", "member", "ok", "error", "files", "diff", "reply"}
    (``diff`` None for a read-only race)."""
    member = config.member(mode.comparer or "")
    name = member.name if member else mode.comparer
    m = state.message(mode.message)
    cap = config.guards.max_attach_chars
    texts = []
    for c in copies:
        texts.append(c.get("diff") or "")
        texts.append(c.get("reply") or "")
    fitted, cut = share(texts, cap)
    parts = [
        f"You are {name}, one member of a team of AI assistants working on a task for a user. "
        f"The user ran a race (message {mode.message}): {len(mode.members)} members did the "
        "task below one after another, each from the same starting point. You did not race. "
        "Compare the copies and recommend one; the user decides.",
        _level_part(level),
        "## The task\n" + (m.text if m else ""),
    ]
    blocks = ["## The copies" + (f"\nShortened to fit the limit of {cap} characters in all "
                                 "(guards.max_attach_chars)." if cut else "")]
    for n, c in enumerate(copies):
        diff, reply = fitted[2 * n], fitted[2 * n + 1]
        status = "finished" if c["ok"] else f"FAILED: {c.get('error') or 'no reason given'}"
        lines = [f"### Copy {n + 1}: {c['id']} by {c['member']} ({status})"]
        if c.get("files") is not None:
            lines.append("Files changed: " + (c["files"] or "none"))
        if c.get("diff") is not None:
            lines.append("Diff:\n```diff\n" + diff + "\n```" if diff else "Diff: (empty)")
        lines.append("Reply:\n" + (reply or "(none)"))
        blocks.append("\n".join(lines))
    parts.append("\n\n".join(blocks))
    parts.append("## Your reply\nCompare correctness, completeness, code quality and tests, and "
                 "say what each copy does better. Do not change any files. End your reply with "
                 "one line: PICK: <the id of the copy you recommend, such as "
                 f"{copies[0]['id'] if copies else 'a1'}>, or PICK: none if none is good enough.")
    return "\n\n".join(parts) + "\n"


def split_prompt(config: RunConfig, state: RunState, records: Iterable[LogRecord],
                 levels: Mapping[str, Tuple[Level, ...]], mode: ModeState) -> str:
    me = config.member(config.dispatcher)
    name = me.name if me else config.dispatcher
    m = state.message(mode.message)
    team = "\n".join(_member_line(config, state, x, levels) for x in config.members)
    retry = ""
    failed = [aid for aid in mode.step_ids("split_plan", state=state)
              if state.assignments[aid].status != "running"]
    if len(failed) > 0 and mode.retries:
        retry = ("\n\nYour last proposal could not be used (see the run so far); propose "
                 "again.")
    parts = [
        f"You are {name}, the dispatcher of a team of AI assistants working on a task for a "
        f"user. The user wants the task below split into parts (message {mode.message}): one "
        "part per member who gets one, done one after another, each by its member. The user "
        "approves or changes your split before anything starts. In this turn you assign no "
        "work: you propose the split." + retry,
        "## Team\n" + team,
        "## Run so far\n" + transcript(records, state, config.max_result_chars),
    ]
    # An earlier split of the run whose parts the user removed.
    removed = removed_section(state)
    if removed:
        parts.append(removed)
    parts += [
        "## The task to split\n" + (m.text if m else ""),
        "## Your reply\nThink briefly, then propose at least two parts, each for a different "
        "member, each complete enough to do without asking; name the files where you can. You "
        "may give yourself a part like any member, but do not prefer yourself for being the "
        "dispatcher; the user sees which part is yours, and approving the split lets you do "
        "it. List them in the order they should be done; later parts may build on earlier "
        "ones.\n\nEnd your reply with exactly one JSON object and nothing after it (a ```json "
        "code block is fine):\n"
        '{"action": "split", "say": "<one sentence for the user>", "parts": [{"to": "<member '
        'id>", "part": "<what this member does>"}, {"to": "...", "part": "..."}]}\n'
        "If the task cannot sensibly be split, end with:\n"
        '{"action": "no_split", "say": "<why, for the user>"}\n'
        'Write "say" and the parts in the language the user wrote in.',
    ]
    return "\n\n".join(parts) + "\n"


NOT_REPORTED = "not reported by the tool"
NOT_RECORDED = "not recorded in this log"


def reported_model_text(model: Optional[str], reported: Optional[bool]) -> str:
    """What the tool said about its model: the name, or that it named none."""
    if reported and model:
        return f"{model}, reported by the tool"
    return NOT_REPORTED if reported is False else NOT_RECORDED


def model_note(a: AssignmentState) -> str:
    """The model an assignment ran on as the tool reported it, next to the
    model that was asked for. Both are kept; neither is guessed."""
    asked = a.turn.get("model") or "tool default"
    return f"model {reported_model_text(a.reported_model, a.model_reported)}; asked for: {asked}"


def describe_record(record: LogRecord, state: Optional[RunState] = None) -> Dict[str, str]:
    """A short (who, what) pair for terminal output; empty if not worth showing."""
    d = record.data
    t = record.type
    src = record.source.value
    if t == RecordType.RUN_STARTED and d.get("mode") not in (None, "normal"):
        rev = d.get("review")
        rev_note = (f", review required by {rev}" if isinstance(rev, str)
                    else ", review required" if rev is True else "")
        return {"who": src, "what": f"request (m1, a {mode_words(d)}{rev_note}): {d['request']}"}
    if t == RecordType.RUN_STARTED:
        rev = d.get("review")
        rev_note = (f", review required by {rev}" if isinstance(rev, str)
                    else ", review required" if rev is True else "")
        if d.get("to"):
            role_note = f", role {d['role']}" if d.get("role") else ""
            return {"who": src, "what": f"request (m1, assigned to {d['to']} at level "
                                        f"{d['level']}{role_note}{rev_note}): {d['request']}"}
        return {"who": src, "what": f"request" + (f" ({rev_note[2:]})" if rev_note else "")
                + f": {d['request']}"}
    if t == RecordType.USER_MESSAGE and d["mode"] != "normal":
        return {"who": src, "what": f"message {d['message_id']}, a {mode_words(d)}: {d['text']}"}
    if t == RecordType.MODE:
        if state is None:
            return {"who": src, "what": f"{d['message_id']}: {d['event']}"}
        return {"who": src, "what": _mode_line(state, d)}
    if t == RecordType.USER_MESSAGE:
        if d.get("to"):
            role_note = f", role {d['role']}" if d.get("role") else ""
            return {"who": src, "what": f"message {d['message_id']} to {d['to']} (level "
                                        f"{d['level']}{role_note}): {d['text']}"}
        return {"who": src, "what": f"message {d['message_id']}: {d['text']}"}
    if t == RecordType.DECISION:
        dec = d["decision"]
        say = dec.get("say") or ""
        if dec["action"] == "assign":
            attached = (f", attaching {', '.join(dec['attach'])}" if dec.get("attach") else "")
            if dec.get("covers"):
                attached += f", checking {', '.join(dec['covers'])}"
            what = (f"assign {dec['to']} ({dec.get('role') or 'no role'}, level {dec['level']}"
                    f"{attached})" + (f": {say}" if say else ""))
        elif dec["action"] == "ask_user":
            listed = dec.get("questions")
            if listed:
                what = f"ask the user {len(listed)} questions: " + " | ".join(
                    q["question"] for q in listed)
            else:
                what = f"ask the user: {dec['question']}"
        else:
            what = "finish"
            if dec.get("checks"):
                what += f" (the report relies on {', '.join(dec['checks'])})"
        if dec.get("keep"):
            what += "; keep " + ", ".join(f"{k['step']} as \"{k['name']}\"" for k in dec["keep"])
        return {"who": src, "what": what}
    if t == RecordType.KEPT:
        return {"who": src, "what": f"kept {d['assignment_id']} by {d['member']} as "
                                    f"\"{d['name']}\""}
    if t == RecordType.GUARD:
        about = f" (your message {d['message_id']})" if d.get("message_id") else ""
        return {"who": src, "what": f"[{d['rule']}] {d['outcome']}{about}: {d['reason']}"}
    if t == RecordType.ASSIGNMENT_STARTED:
        step = ""
        if d.get("step") and state is not None and d["assignment_id"] in state.assignments:
            step = f", {step_words(state, d['assignment_id'])} ({d['message']})"
        if d.get("purpose") == "dispatch":
            return {"who": src, "what": f"{d['assignment_id']} dispatcher {d['member']} "
                                        f"thinking{step}"}
        by = step or (f", assigned by you ({d['message']})" if d.get("message") else "")
        covered = (d.get("decision") or {}).get("covers")
        if covered:
            by += f", checking {', '.join(covered)}"
        return {"who": src, "what": f"{d['assignment_id']} {d['member']} starts at level "
                                    f"{d['turn']['level']}{by}"}
    if t == RecordType.ASSIGNMENT_FINISHED:
        a = state.assignments.get(d["assignment_id"]) if state else None
        model = f" ({model_note(a)})" if a is not None else ""
        if d["status"] == "ok":
            extra = ""
            if a is not None and a.purpose == "work":
                extra = (f"; files: {', '.join(a.files)}" if a.files and a.changes is None
                         else "")
                if a.final:
                    extra += "\n" + clip(a.final, 600)
            return {"who": src, "what": f"{d['assignment_id']} done{model}{extra}"}
        return {"who": src, "what": f"{d['assignment_id']} failed{model}: "
                                    f"{d['error']['message']}"}
    if t == RecordType.AGENT_EVENT:
        event = d["event"]
        if event["kind"] == "file":
            return {"who": src, "what": f"{d['assignment_id']} changed {event['path']}"}
        return {}
    if t == RecordType.PAUSED:
        return {"who": src, "what": f"paused ({d['kind']}): {d['reason']}"}
    if t == RecordType.ANSWER:
        return {"who": src, "what": f"answer to {d['question_id']}: {d['text']}"}
    if t == RecordType.USER_REPLY:
        note = f": {d['text']}" if d.get("text") else ""
        value = f" {d['value']:g}" if d.get("value") is not None else ""
        what = f"{d['choice']}{value}{note}"
        if d["choice"] == "stop" and state is not None:
            facts = end_checks(state)
            if facts:
                what += "\nReviews and tests recorded by the engine:\n" + "\n".join(
                    "- " + fact_text(f) for f in facts)
        return {"who": src, "what": what}
    if t == RecordType.RUN_RESUMED:
        return {"who": src, "what": "run resumed"}
    if t == RecordType.RUN_FINISHED:
        what = f"run {d['status']}" + (f": {d['say']}" if d.get("say") else "")
        if d.get("checks"):
            what += "\nReviews and tests recorded by the engine:\n" + "\n".join(
                "- " + fact_text(f) for f in d["checks"])
        return {"who": src, "what": what}
    if t == RecordType.RUN_CONFIG:
        cfg = d["config"]
        own = [f"{key} {cfg[f'dispatcher_{key}']}" for key in ("model", "effort")
               if cfg.get(f"dispatcher_{key}")]
        turns = f" (its own turns: {', '.join(own)})" if own else ""
        return {"who": src, "what": f"team: {', '.join(m['id'] for m in cfg['members'])}; "
                                    f"dispatcher: {cfg['dispatcher']}{turns}; "
                                    f"project: {d['workdir']}"}
    if t == RecordType.LOG_RECOVERED:
        return {"who": src, "what": f"log recovered ({d['dropped_bytes']} bytes dropped)"}
    if t == RecordType.PROJECT_RECORD:
        return {"who": src, "what": "project record for the dispatcher: " + record_summary(d)}
    if t == RecordType.SNAPSHOT:
        return {"who": src, "what": snapshot_text(d)}
    if t == RecordType.UNDO:
        return {"who": src, "what": _undo_line(state, d) if state else
                f"undo {d['undo_id']} of {d['target']}"}
    if t == RecordType.SNAPSHOTS_REMOVED:
        return {"who": src, "what": f"removed {len(d['refs'])} snapshot ref(s) of this run"}
    return {}


def snapshot_text(d: Dict) -> str:
    """One line for a snapshot record in the terminal."""
    if d.get("error"):
        return f"no snapshot after {d['of']}: {d['error']}"
    head = f"snapshot {d['snapshot_id']} {d['kind']} {d['of']} ({d['files']} files)"
    if d["kind"] == "after":
        head += ": " + describe_changes(d["changes"])
        if d.get("git_changes"):
            head += "; also " + "; ".join(d["git_changes"])
    if d.get("not_covered"):
        head += "; not covered: " + ", ".join(f"{n['path']} ({n['why']})"
                                              for n in d["not_covered"])
    if d.get("note"):
        head += f" [{d['note']}]"
    return head
