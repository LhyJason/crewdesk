"""The guard rules (DESIGN section 6), enforced in code.

Every check is a pure function of the replayed run state, the run's
configuration and what the adapters support on this platform, so a rule
gives the same answer on a resumed run as it did live. A check returns None
when the decision may go ahead, or a ``Trigger`` naming the rule and saying
why it did not:

    reject  the decision goes back to the dispatcher with the reason
    pause   the run waits for the user, who picks one of ``options``
    warn    the decision goes ahead; the warning is recorded

The order of the checks is part of the rules: mistakes the dispatcher can fix
itself are rejected first, then come the limits only the user can lift, and
the approvals come last (the dispatcher giving itself file-changing work,
then the first write) so the user only ever approves a decision that passed
everything else.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from crewdesk.engine.kept import (
    attach_name,
    attachable_names,
    digest,
    keepable,
    kept_in_record,
    latest_in_run,
    left_out_of_record,
    reply_problem,
)
from crewdesk.engine.log import AssignmentState, RunState, UserMessage, limit_key
from crewdesk.protocol import (
    KEEPS_PER_DECISION,
    AssignDecision,
    Billing,
    Choice,
    Decision,
    JsonDict,
    Level,
    Member,
    ProtocolError,
    Rule,
    RunConfig,
    check_id,
    kept_name_key,
    kept_name_problem,
)

# Reads the complete text of a kept reply of the project record (its run's
# log): (text, problem).
KeptReader = Callable[[JsonDict], Tuple[Optional[str], Optional[str]]]


@dataclass(frozen=True)
class Trigger:
    rule: str
    outcome: str  # reject | pause | warn
    reason: str
    options: Tuple[str, ...] = ()
    limit: Optional[JsonDict] = None


@dataclass(frozen=True)
class GuardContext:
    """What the guards need besides the run state."""

    config: RunConfig
    # member id -> levels its adapter enforces on this platform; a member
    # missing here has no usable adapter.
    levels: Mapping[str, Tuple[Level, ...]]
    # Reads a kept reply named in "attach" as "kept:NAME" from the log of
    # the run it came from (None: kept replies of earlier runs cannot be
    # read here, and attaching one is refused).
    kept_text: Optional[KeptReader] = None


def _pause(rule: str, reason: str, options: Sequence[str],
           limit: Optional[JsonDict] = None) -> Trigger:
    return Trigger(rule=rule, outcome="pause", reason=reason, options=tuple(options), limit=limit)


def _reject(rule: str, reason: str) -> Trigger:
    return Trigger(rule=rule, outcome="reject", reason=reason)


# ---------------------------------------------------------------------------
# Spending


@dataclass(frozen=True)
class Spend:
    usd: float  # measured or estimated from token prices; subscription members count 0
    tokens: int  # input + output
    unmeasured: int  # assignments whose cost is unknown


def counts_dollars(member: Optional[Member]) -> bool:
    """Whether the member's dollars count toward dollar budgets: not for a
    member billed by subscription."""
    return member is None or member.billing is not Billing.SUBSCRIPTION


def price_estimate(a: AssignmentState, member: Optional[Member]) -> Optional[float]:
    """USD for the assignment's tokens at the member's prices, or None
    without a price. Input read from or written to the provider's cache is
    priced at ``price_cached`` / ``price_cache_write`` when they are set,
    else at the input price; counts the tool did not report are 0."""
    if member is None or member.price_in is None or member.price_out is None:
        return None
    read = a.cache_read_tokens or 0
    write = a.cache_write_tokens or 0
    uncached = max(0, a.input_tokens - read - write)
    cached = member.price_in if member.price_cached is None else member.price_cached
    writing = member.price_in if member.price_cache_write is None else member.price_cache_write
    return (uncached * member.price_in + read * cached + write * writing
            + a.output_tokens * member.price_out) / 1e6


def assignment_cost(a: AssignmentState, member: Optional[Member]) -> Optional[float]:
    """USD one assignment counts toward dollar budgets: 0 for a member billed
    by subscription; else what the tool reported, else an estimate from the
    member's token prices, else None (unknown)."""
    if not counts_dollars(member):
        return 0.0
    if a.cost_usd is not None:
        return a.cost_usd
    if a.status == "error" and a.events == 0:
        return 0.0  # refused before the tool produced anything
    return price_estimate(a, member)


def spend(state: RunState, config: RunConfig, member_id: Optional[str] = None) -> Spend:
    """What the whole run (or one member) has spent, dispatcher turns included."""
    usd, tokens, unmeasured = 0.0, 0, 0
    for a in state.assignments.values():
        if member_id is not None and a.member != member_id:
            continue
        tokens += a.input_tokens + a.output_tokens
        cost = assignment_cost(a, config.member(a.member))
        if cost is None:
            unmeasured += 1
        else:
            usd += cost
    return Spend(usd=usd, tokens=tokens, unmeasured=unmeasured)


def limit_value(state: RunState, config: RunConfig, name: str,
                member: Optional[str] = None) -> Optional[float]:
    """The limit in force: raised by the user during the run, else configured."""
    key = limit_key(name, member)
    if key in state.limits:
        return state.limits[key]
    g = config.guards
    if name == "max_steps":
        return g.max_steps
    if name == "max_total_usd":
        return g.max_total_usd
    if name == "max_dispatcher_turns":
        return g.max_dispatcher_turns
    m = config.member(member) if member else None
    if name == "member_usd":
        return m.budget_usd if m else None
    if name == "member_tokens":
        return m.budget_tokens if m else None
    raise ValueError(f"unknown limit {name!r}")


def _budget(state: RunState, config: RunConfig, member_ids: Sequence[str],
            has_held: bool) -> Optional[Trigger]:
    """Total cost and the budgets of ``member_ids``."""
    back = (Choice.BACK,) if has_held else ()
    checks: List[Tuple[str, Optional[str]]] = [("max_total_usd", None)]
    for mid in member_ids:
        checks += [("member_usd", mid), ("member_tokens", mid)]
    for name, mid in checks:
        limit = limit_value(state, config, name, mid)
        if limit is None:
            continue
        used = spend(state, config, mid)
        who = f"member {mid!r}" if mid else "the run"
        if name == "member_tokens":
            if used.tokens >= limit:
                return _pause(Rule.BUDGET, f"{who} has used {used.tokens} tokens; its budget is "
                              f"{limit:g}", (Choice.RAISE,) + back + (Choice.STOP,),
                              {"name": name, "member": mid, "limit": limit, "spent": used.tokens})
            continue
        if used.usd >= limit:
            return _pause(Rule.BUDGET, f"{who} has spent ${used.usd:.4f}; the budget is "
                          f"${limit:g}", (Choice.RAISE,) + back + (Choice.STOP,),
                          {"name": name, "member": mid, "limit": limit, "spent": used.usd})
        scope = mid or "total"
        if used.unmeasured and scope not in state.unmeasured_ok:
            return _pause(Rule.BUDGET, f"{who} has a ${limit:g} budget, but the cost of "
                          f"{used.unmeasured} of its turns is unknown (the tool reports no cost "
                          "and no token price is set), so the budget cannot be enforced",
                          (Choice.APPROVE,) + back + (Choice.STOP,),
                          {"name": name, "member": mid, "limit": limit, "spent": used.usd,
                           "unmeasured": True})
    return None


# ---------------------------------------------------------------------------
# Writers and checks


def is_check(config: RunConfig, role: Optional[str]) -> bool:
    """A review or test of changes: the role is in the library and marked so."""
    found = config.role(role)
    return bool(found and found.checks)


def _independent(config: RunConfig, checker: str, writer: str) -> Tuple[bool, str]:
    """Whether ``checker`` may check a change made by ``writer``, and if not, why."""
    if checker == writer:
        return False, f"{checker!r} made that change"
    if config.guards.different_vendor_review:
        a, b = config.member(checker), config.member(writer)
        va = a.vendor if a else None
        vb = b.vendor if b else None
        if not va or not vb:
            missing = checker if not va else writer
            return False, (f"reviews must come from a different vendor and the vendor of "
                           f"{missing!r} is not set")
        if va.strip().lower() == vb.strip().lower():
            return False, f"{checker!r} and {writer!r} are both from {va}"
    return True, ""


def counts_as_change(a: AssignmentState) -> bool:
    """A file-changing work step whose changes are in the project: not
    undone, and not one whose snapshots show it changed nothing."""
    return a.writes and a.undone_by is None and not a.changed_nothing


def covers_change(config: RunConfig, check: AssignmentState, change: AssignmentState) -> bool:
    """Whether ``check`` counts as a review or test of ``change``: a
    successful check, started after the change, by a member independent of
    the one who made it, that either named the change in "covers" or named
    none (then it checks every change before it)."""
    if not (check.checks and check.ok and check.started_seq > change.started_seq):
        return False
    named = check.covers
    if named is not None and change.id not in named:
        return False
    return _independent(config, check.member, change.member)[0]


def uncovered_writes(state: RunState, config: RunConfig) -> List[AssignmentState]:
    """File-changing assignments not yet followed by a successful check from
    an independent member. A write assignment counts as a change, even one
    that reported no file, until the user undoes it: an
    undone step's changes are no longer in the project. One whose snapshots
    before and after are the same changed nothing and does not count;
    without both snapshots it still counts. A racer's
    copy is undone by the race and counts again once it is put back. A check
    that named steps in "covers" covers only those."""
    work = state.work()
    return [w for w in work if counts_as_change(w)
            and not any(covers_change(config, c, w) for c in work)]


def _assignable(config: RunConfig,
                levels: Mapping[str, Tuple[Level, ...]]) -> List[Tuple[str, Level]]:
    """Members that can be given work here, with the highest level each may
    be given (up to its own ceiling), in the team's order, the dispatcher's
    member included."""
    out: List[Tuple[str, Level]] = []
    for m in config.members:
        usable = [lv for lv in levels.get(m.id, ()) if lv.within(m.ceiling)]
        if usable:
            out.append((m.id, max(usable, key=lambda lv: lv.rank)))
    return out


def possible_checkers(state: RunState, config: RunConfig,
                      levels: Mapping[str, Tuple[Level, ...]]) -> List[Tuple[str, Level]]:
    """Members who may still review or test every change not yet checked
    (``writer_reviewer`` would let them, without "covers"), with the highest
    level each may be given here; in the team's order, the dispatcher's
    member included."""
    writes = uncovered_writes(state, config)
    return [(mid, lv) for mid, lv in _assignable(config, levels)
            if all(_independent(config, mid, w.member)[0] for w in writes)]


def checkers_by_change(state: RunState, config: RunConfig,
                       levels: Mapping[str, Tuple[Level, ...]]
                       ) -> List[Tuple[AssignmentState, List[Tuple[str, Level]]]]:
    """Each change not yet checked, with the members who may review or test
    it when a check names it in "covers", as in
    ``possible_checkers``."""
    members = _assignable(config, levels)
    return [(w, [(mid, lv) for mid, lv in members if _independent(config, mid, w.member)[0]])
            for w in uncovered_writes(state, config)]


def refused_for_checks(state: RunState, config: RunConfig) -> bool:
    """Whether, since the first change not yet checked was made, the guards
    refused a review or test because its member made one of the changes
    (``writer_reviewer``), or stopped the dispatcher finishing with changes
    nobody else checked (``finish_check`` pausing or warning)."""
    writes = uncovered_writes(state, config)
    if not writes:
        return False
    first = min(w.started_seq for w in writes)
    return any(g["seq"] > first and (
        (g["rule"] == Rule.WRITER_REVIEWER and g["outcome"] == "reject")
        or (g["rule"] == Rule.FINISH_CHECK and g["outcome"] in ("pause", "warn")))
        for g in state.guard_events)


def _decision_key(decision: JsonDict) -> Tuple:
    return (decision.get("to"), decision.get("level"), (decision.get("role") or "").strip(),
            " ".join((decision.get("brief") or "").split()), decision.get("model"),
            decision.get("effort"), tuple(decision.get("attach") or ()),
            tuple(decision.get("covers") or ()))


# ---------------------------------------------------------------------------
# Attached replies ("attach" in an assign decision)


def attachable(state: RunState) -> List[AssignmentState]:
    """Assignments whose final reply may be attached: members' work that
    finished with a non-empty reply."""
    return [a for a in state.work() if a.ok and (a.final or "").strip()]


def kept_source(state: RunState, name: str) -> Tuple[Optional[JsonDict], Optional[JsonDict]]:
    """Where "kept:NAME" comes from: (kept in this run, None) or (None, kept
    reply of the project record), or (None, None). A keep in this run is
    newer than anything in the record, so it wins."""
    here = latest_in_run(state, name)
    if here is not None:
        return here, None
    return None, kept_in_record(state, name)


def attached_texts(state: RunState, ctx: "GuardContext", ids: Sequence[str]
                   ) -> Tuple[Dict[str, str], Optional[str]]:
    """The text each "attach" item stands for ({item: text}), or why one of
    them cannot be attached. Steps of this run and kept replies
    ("kept:NAME")."""
    texts: Dict[str, str] = {}
    usable = ", ".join(a.id for a in attachable(state)) or "none yet"
    names = attachable_names(state)
    usable_kept = ", ".join("kept:" + n for n in names) or "none"
    for item in ids:
        name = attach_name(item)
        if name is not None:
            if not name:
                return texts, f"{item!r} names no kept reply (kept replies you can attach: " \
                              f"{usable_kept})"
            here, there = kept_source(state, name)
            if here is not None:
                texts[item] = state.assignments[here["assignment_id"]].final or ""
                continue
            if there is None:
                left = left_out_of_record(state, name)
                if left is not None:
                    return texts, (f"the kept reply {name!r} was over the limit of kept replies "
                                   "given to this run (setting project_record_kept), so it cannot "
                                   f"be attached (kept replies you can attach: {usable_kept})")
                return texts, (f"there is no kept reply named {name!r} (kept replies you can "
                               f"attach: {usable_kept})")
            if ctx.kept_text is None:
                return texts, f"the kept reply {name!r} cannot be read here"
            text, problem = ctx.kept_text(there)
            if text is None:
                return texts, (f"the kept reply {name!r} (run {there['run_id']}, {there['step']}) "
                               f"cannot be read now: {problem}")
            if digest(text) != there["sha256"]:
                return texts, (f"the kept reply {name!r} (run {there['run_id']}, {there['step']}) "
                               "is not the text this run was given (its log changed)")
            texts[item] = text
            continue
        a = state.assignments.get(item)
        if a is None:
            also = f"; kept replies: {usable_kept}" if names else ""
            return texts, (f"there is no assignment {item!r} in this run (results you can "
                           f"attach: {usable}{also})")
        if a.purpose != "work":
            return texts, (f"{item} was one of your own dispatcher turns; only members' results "
                           f"can be attached (results you can attach: {usable})")
        if a.status == "running":
            return texts, f"{item} by {a.member!r} has not finished yet"
        if not a.ok:
            return texts, f"{item} by {a.member!r} failed, so it has no final reply to attach"
        if not (a.final or "").strip():
            return texts, (f"{item} by {a.member!r} finished with an empty reply; there is "
                           "nothing to attach")
        texts[item] = a.final or ""
    return texts, None


def _same_item(a: str, b: str) -> bool:
    na, nb = attach_name(a), attach_name(b)
    if na is not None and nb is not None:
        return kept_name_key(na) == kept_name_key(nb)
    return a == b


def _check_attach(state: RunState, ctx: "GuardContext",
                  decision: AssignDecision) -> Optional[Trigger]:
    """Every attached id names a finished member assignment with a reply,
    or a kept reply ("kept:NAME"), once, and all of them together stay
    within ``max_attach_chars``."""
    if not decision.attach:
        return None
    ids = list(decision.attach)
    for i, aid in enumerate(ids):
        if any(_same_item(aid, other) for other in ids[:i]):
            return _reject(Rule.ATTACH, f"{aid!r} is listed more than once in \"attach\"")
    texts, problem = attached_texts(state, ctx, ids)
    if problem is not None:
        return _reject(Rule.ATTACH, problem)
    total = sum(len(texts[aid]) for aid in ids)
    cap = ctx.config.guards.max_attach_chars
    if total > cap:
        sizes = ", ".join(f"{aid}: {len(texts[aid])}" for aid in ids)
        return _reject(Rule.ATTACH, f"the attached replies are {total} characters in all "
                       f"({sizes}), above the limit of {cap} (setting guards.max_attach_chars); "
                       "attach fewer of them, or put what the member needs into the brief")
    return None


# ---------------------------------------------------------------------------
# Kept replies ("keep" in any decision)


def check_keep(state: RunState, decision: Decision) -> Optional[Trigger]:
    """Each item of "keep" names a member's finished step of this run with a
    reply, under a usable name, each name once, at most
    ``KEEPS_PER_DECISION`` of them. Checked before the decision is recorded;
    a bad one rejects the whole decision."""
    keep = list(getattr(decision, "keep", ()) or ())
    if not keep:
        return None
    if len(keep) > KEEPS_PER_DECISION:
        return _reject(Rule.KEEP, f"\"keep\" lists {len(keep)} replies; at most "
                       f"{KEEPS_PER_DECISION} in one decision")
    usable = ", ".join(keepable(state)) or "none yet"
    seen: Dict[str, str] = {}
    for item in keep:
        name = item.name.strip()
        problem = kept_name_problem(name)
        if problem is not None:
            return _reject(Rule.KEEP, f"\"keep\" cannot use the name {item.name!r}: {problem}")
        key = kept_name_key(name)
        if key in seen:
            return _reject(Rule.KEEP, f"the name {name!r} is given twice in \"keep\" (names are "
                           "compared without regard to case)")
        seen[key] = item.step
        problem = reply_problem(state, item.step)
        if problem is not None:
            problem = problem.replace(f" in run {state.run_id}", " in this run")
            return _reject(Rule.KEEP, f"\"keep\" cannot keep {item.step}: {problem} (replies you "
                           f"can keep: {usable})")
    return None


# ---------------------------------------------------------------------------
# The checks


def check_dispatch(state: RunState, ctx: GuardContext) -> Optional[Trigger]:
    """Before each dispatcher turn: loops and budgets."""
    config = ctx.config
    g = config.guards
    if state.reject_streak >= g.max_rejections_in_a_row:
        return _pause(Rule.ANTI_LOOP, f"the dispatcher's last {state.reject_streak} decisions "
                      "were all rejected by the guards", (Choice.RETRY, Choice.STOP))
    turns = sum(1 for a in state.assignments.values() if a.purpose == "dispatch")
    limit = limit_value(state, config, "max_dispatcher_turns")
    if limit is not None and turns >= limit:
        return _pause(Rule.ANTI_LOOP, f"the dispatcher has taken {turns} turns in this run "
                      f"(limit {limit:g})", (Choice.RAISE, Choice.STOP),
                      {"name": "max_dispatcher_turns", "limit": limit, "spent": turns})
    return _budget(state, config, [config.dispatcher], has_held=False)


def check_assign(state: RunState, ctx: GuardContext, decision: AssignDecision,
                 approved: Sequence[str] = (), *,
                 by_dispatcher: bool = True) -> Optional[Trigger]:
    """Before carrying out an ``assign`` decision. ``approved`` lists rules the
    user has already waived for this very decision. ``by_dispatcher`` is
    False for assignments the user made (a message "@name", a step of the
    user's debate, race or split): only a decision of the dispatcher can
    trigger ``self_assign``."""
    config = ctx.config
    g = config.guards
    member = config.member(decision.to)
    if member is None:
        names = ", ".join(m.id for m in config.members)
        return _reject(Rule.UNKNOWN_MEMBER, f"there is no member {decision.to!r} "
                       f"(members: {names})")
    levels = ctx.levels.get(member.id)
    if levels is None:
        return _reject(Rule.UNKNOWN_MEMBER, f"member {member.id!r} has no usable adapter "
                       f"({member.adapter!r})")

    # Level ceiling: the member's own, the dispatcher's member too.
    if not decision.level.within(member.ceiling):
        return _reject(Rule.LEVEL_CEILING, f"level {decision.level.value!r} is above the "
                       f"ceiling {member.ceiling.value!r} of {member.id!r}")
    if decision.level not in levels:
        names = ", ".join(lv.value for lv in levels) or "none"
        return _reject(Rule.LEVEL_CEILING, f"the adapter of {member.id!r} cannot enforce level "
                       f"{decision.level.value!r} on this system (it can: {names})")

    writes = not decision.level.within(Level.READ)

    # One writer at a time.
    if writes:
        running = [a for a in state.work() if a.writes and a.status == "running"]
        if running:
            return _reject(Rule.ONE_WRITER, f"{running[0].member!r} is still changing files "
                           f"({running[0].id}); only one writer at a time")

    # Writer and reviewer must differ.
    trigger = _check_writer_reviewer(state, config, decision)
    if trigger is not None:
        return trigger

    # Attached replies must exist, be members' finished results or kept
    # replies, and fit.
    trigger = _check_attach(state, ctx, decision)
    if trigger is not None:
        return trigger

    # A part of the approved split goes to the member it was approved for.
    trigger = _check_part(state, decision)
    if trigger is not None:
        return trigger

    # The user's decisions are the user's.
    if writes:
        open_qs = state.open_questions()
        if open_qs:
            listed = "; ".join(f"{q.id}: {q.question}" for q in open_qs)
            return _pause(Rule.UNANSWERED_QUESTION, "no file-changing assignment while a "
                          f"question to the user is unanswered ({listed})",
                          (Choice.CONTINUE, Choice.STOP))

    # Budgets: steps, total cost, the member's own budget.
    steps = len(state.work())
    limit = limit_value(state, config, "max_steps")
    if limit is not None and steps >= limit:
        return _pause(Rule.BUDGET, f"the run has used {steps} of its {limit:g} steps",
                      (Choice.RAISE, Choice.BACK, Choice.STOP),
                      {"name": "max_steps", "limit": limit, "spent": steps})
    trigger = _budget(state, config, [member.id], has_held=True)
    if trigger is not None:
        return trigger

    # Anti-loop: the same assignment again and again.
    if Rule.ANTI_LOOP not in approved:
        need = g.identical_assignments - 1
        recent = state.work()[-need:]
        key = _decision_key(decision.to_json())
        if len(recent) == need and all(
                not a.interrupted and a.decision is not None and _decision_key(a.decision) == key
                for a in recent):
            return _pause(Rule.ANTI_LOOP, f"this would be the same assignment to {member.id!r} "
                          f"{g.identical_assignments} times in a row",
                          (Choice.APPROVE, Choice.BACK, Choice.STOP))

    # The dispatcher gives its own member file-changing work: only the user
    # may let that through, for this decision or for the rest of the run.
    # Allowing it also counts as this decision's write approval (log.py).
    # A part of a split the user approved (or wrote) for the dispatcher's
    # member is the user's own choice: approving the split was
    # the approval, so it does not pause here. Only an assignment carrying
    # that part's number counts: ``_check_part`` above has refused any
    # "part" that is not an approved, unfinished part of this very member,
    # and the parts come from the log (what the user approved), so nothing
    # the dispatcher writes can widen it.
    split_part = decision.part is not None
    if (writes and by_dispatcher and member.id == config.dispatcher and not split_part
            and Rule.SELF_ASSIGN not in approved and not state.self_assign_approved):
        return _pause(Rule.SELF_ASSIGN, f"the dispatcher {member.id!r} assigns file-changing "
                      f"work to itself at level {decision.level.value!r}; only you can allow "
                      "this (the dispatcher cannot approve it for itself)",
                      (Choice.APPROVE, Choice.APPROVE_RUN, Choice.BACK, Choice.STOP))

    # The user approves the first file-changing assignment (or every one).
    if writes and Rule.WRITE_APPROVAL not in approved:
        if g.write_approval == "every" or (g.write_approval == "first"
                                           and not state.write_approved):
            which = "every" if g.write_approval == "every" else "the first"
            return _pause(Rule.WRITE_APPROVAL, f"{which} file-changing assignment of a run needs "
                          f"your approval: {member.id!r} at level {decision.level.value!r}",
                          (Choice.APPROVE, Choice.BACK, Choice.STOP))
    return None


def _not_a_change(state: RunState, aid: str) -> Optional[str]:
    """Why ``aid`` cannot be named in "covers", or None when it is a
    member's step whose changes count now."""
    a = state.assignments.get(aid)
    if a is None:
        u = state.undos.get(aid)
        if u is not None and u.done and u.purpose == "race_pick":
            kept = [x for x in u.restores if x in state.assignments] or ["the racer's step"]
            return (f"{aid} put back the copy picked in the race {u.message}; that copy counts "
                    f"as the change of {', '.join(kept)}, so name {', '.join(kept)} instead")
        if u is not None:
            return f"{aid} is an undo, not a member's step"
        return f"there is no step {aid!r} in this run"
    if a.purpose != "work":
        return f"{aid} was one of your own dispatcher turns"
    if not a.writes:
        return (f"{aid} by {a.member!r} worked at level {a.level.value!r}, so it changed no "
                "files")
    if a.status == "running":
        return f"{aid} by {a.member!r} has not finished yet"
    if a.undone_by is not None:
        u = state.undos.get(a.undone_by)
        if u is not None and u.purpose == "race_restore":
            return (f"{aid} by {a.member!r} is a copy from the race {u.message} that is not in "
                    "the project (the race put the project back after it)")
        return f"the changes of {aid} by {a.member!r} were undone ({a.undone_by})"
    if a.changed_nothing:
        return (f"{aid} by {a.member!r} changed nothing (its snapshots before and after are "
                "the same)")
    return None


def _check_writer_reviewer(state: RunState, config: RunConfig,
                           decision: AssignDecision) -> Optional[Trigger]:
    """A review or test is done by a member who did not make the changes it
    checks: the steps named in "covers", or (without it) every change not
    yet checked. "covers" on an assignment that is not a review or test is
    refused."""
    checking = is_check(config, decision.role)
    ids = list(decision.covers)
    if ids and not checking:
        what = (f"role {decision.role!r} is not marked [checks]" if decision.role
                else "the assignment has no role")
        return _reject(Rule.WRITER_REVIEWER, "\"covers\" names the changes a review or test "
                       f"checks, but {what}; use a role marked [checks], or leave \"covers\" out")
    if not checking:
        return None
    if not ids:
        for w in uncovered_writes(state, config):
            ok, why = _independent(config, decision.to, w.member)
            if not ok:
                return _reject(Rule.WRITER_REVIEWER, f"{decision.to!r} cannot review or test the "
                               f"change of {w.id} by {w.member!r}: {why}")
        return None
    for aid in ids:
        if ids.count(aid) > 1:
            return _reject(Rule.WRITER_REVIEWER, f"{aid!r} is listed more than once in "
                           "\"covers\"")
    for aid in ids:
        why = _not_a_change(state, aid)
        if why is not None:
            listed = ", ".join(f"{w.id} by {w.member}" for w in state.work()
                               if counts_as_change(w)) or "none"
            return _reject(Rule.WRITER_REVIEWER, f"\"covers\" cannot name {aid}: {why} "
                           f"(changes that may be named: {listed})")
    for aid in ids:
        w = state.assignments[aid]
        ok, why = _independent(config, decision.to, w.member)
        if not ok:
            return _reject(Rule.WRITER_REVIEWER, f"{decision.to!r} cannot review or test the "
                           f"change of {aid} by {w.member!r}: {why}")
    return None


def _check_part(state: RunState, decision: AssignDecision) -> Optional[Trigger]:
    """``part`` names a part of the split the user approved, not yet done,
    and the assignment goes to that part's member."""
    if decision.part is None:
        return None
    mode = state.active_mode()
    if mode is None or mode.mode != "split" or not mode.approved:
        return _reject(Rule.SPLIT, "there is no approved split going on, so leave \"part\" out")
    n = decision.part
    if n > len(mode.parts):
        return _reject(Rule.SPLIT, f"the split {mode.message} has {len(mode.parts)} parts, not "
                       f"{n}")
    part = mode.parts[n - 1]
    if part["member"] != decision.to:
        return _reject(Rule.SPLIT, f"part {n} of the split {mode.message} is {part['member']}'s "
                       f"(the user approved it so), not {decision.to}'s")
    if part["done_by"] is not None:
        return _reject(Rule.SPLIT, f"part {n} of the split {mode.message} is already done "
                       f"({part['done_by']}); for more work on it, leave \"part\" out")
    return None


def last_dispatcher_turn(state: RunState) -> int:
    """Where the dispatcher's last ordinary turn started (its turns as the
    judge of a debate or to propose a split do not count)."""
    return max((a.started_seq for a in state.assignments.values()
                if a.purpose == "dispatch" and a.step is None), default=0)


def unseen_messages(state: RunState) -> List[UserMessage]:
    """The user's messages the dispatcher has not seen: direct assignments
    and modes still waiting, and messages for it, debates, races and splits
    sent after its last turn started."""
    last = last_dispatcher_turn(state)
    return [m for m in state.messages
            if m.status == "queued" or (not m.direct and m.seq > last)]


def open_parts(state: RunState) -> List[JsonDict]:
    """Parts of the approved split that is going on and not done yet."""
    mode = state.active_mode()
    if mode is None or mode.mode != "split" or not mode.approved:
        return []
    return [dict(p, number=i + 1) for i, p in enumerate(mode.parts) if p["done_by"] is None]


# ---------------------------------------------------------------------------
# The final report (rule report_check)

# The library role whose steps count as reviews (matched by its id, so its
# aliases count too). A check with any other role, such as test, is a test.
# When the user removes this role, renames it or takes its [checks] mark
# away, a run cannot require a review.
REVIEW_ROLE = "review"

# How the rejection for a missing required review starts; a second finish
# without one in the same run then waits for the user (or warns).
_NO_REVIEW = "the user required a review"
# The most characters of a failed step's error kept in the facts.
_FACT_ERROR_CHARS = 300

# Startup, status and cleanup StepEvent prefixes emitted by adapters that are
# not file-read or tool calls.
_META_STEP_PREFIXES = (
    "permission mode ",
    "sandbox ",
    "effort ",
    "asked for model ",
    "rate limit:",
    "retrying after ",
    "codex error:",
    "codex:",
    "agy auto-denied ",
    "removed an empty ",
    "removed the empty ",
    "left .codex",
    "left .agents",
    "left .aws",
    "crewdesk will not remove ",
    "file change failed:",
)


def validate_review_request(config: RunConfig,
                            review: Union[bool, str, None]) -> Union[bool, str, None]:
    """Validate and normalise the structured ``review`` setting of a run.
    Returns None (not required), True (any independent member), or a member
    id string (that member must finish a review step after the last change).
    Raises ``ProtocolError`` when invalid."""
    if review is None or review is False or review == "":
        return None
    if review is True:
        if review_role(config) is None:
            raise ProtocolError(
                f"review requires a role with id {REVIEW_ROLE!r} marked checks=true in the "
                "settings")
        return True
    if isinstance(review, str):
        rev = check_id(review.strip(), "review")
        if config.member(rev) is None:
            raise ProtocolError(f"review: unknown member {rev!r}")
        if review_role(config) is None:
            raise ProtocolError(
                f"review requires a role with id {REVIEW_ROLE!r} marked checks=true in the "
                "settings")
        return rev
    raise ProtocolError(f"review: expected true, false or a member id, got {type(review).__name__}")


def has_tool_activity(a: AssignmentState) -> bool:
    """True when a step recorded file changes or any non-metadata StepEvent."""
    if a.files:
        return True
    for s in a.steps:
        text = (s or "").strip().lower()
        if text and not text.startswith(_META_STEP_PREFIXES):
            return True
    return False


def review_role(config: RunConfig):
    """The library role whose steps count as reviews, or None when the user
    removed or renamed it or it is not marked [checks]."""
    for role in config.roles:
        if role.id.strip().lower() == REVIEW_ROLE and role.checks:
            return role
    return None


def role_of(a: AssignmentState) -> Optional[str]:
    """The role an assignment was given, as the decision named it."""
    return (a.decision or {}).get("role") or a.turn.get("role")


def is_review(config: RunConfig, a: AssignmentState) -> bool:
    """A review or test step whose role is the review role (or an alias)."""
    role = review_role(config)
    return a.checks and role is not None and config.role(role_of(a)) is role


def reviews_done(state: RunState, config: RunConfig) -> List[AssignmentState]:
    """Review steps (dispatcher-assigned or direct @name with [checks] role)
    that finished well; mode steps never count."""
    return [a for a in state.work() if a.ok and a.step is None and is_review(config, a)]


def last_change(state: RunState) -> Optional[AssignmentState]:
    """The change that counts (``counts_as_change``, as for
    ``uncovered_writes``) started last in this run, or None."""
    changes = [w for w in state.work() if counts_as_change(w)]
    return max(changes, key=lambda w: w.started_seq) if changes else None


def reviews_after_changes(state: RunState, config: RunConfig) -> List[AssignmentState]:
    """The successful review steps that started after the last change that
    counts; every one when the run has no such change. A review done before
    a later change did not see it."""
    last = last_change(state)
    return [a for a in reviews_done(state, config)
            if last is None or a.started_seq > last.started_seq]


def _not_a_check(state: RunState, config: RunConfig, aid: str) -> Optional[str]:
    """Why ``aid`` cannot be named in a finish's "checks", or None when it
    is a review or test step (dispatcher-assigned or direct @name with a
    [checks] role) that finished well."""
    a = state.assignments.get(aid)
    if a is None:
        return f"there is no step {aid!r} in this run"
    if a.purpose != "work":
        return (f"{aid} was one of your own dispatcher turns; what you read in your own turn is "
                "not a review or test. Assign it to a member with a role marked [checks] (your "
                f"own member {config.dispatcher!r} too, at level read)")
    if a.step is not None:
        mode = state.modes.get(a.message or "")
        what = f"the user's {mode.mode} {mode.message}" if mode is not None else "a mode"
        return (f"{aid} was a step of {what}; steps of a debate, race or split do not count as a "
                "review or test")
    if a.message is not None and not a.checks:
        return (f"{aid} was the user's direct assignment of {a.member!r} (message {a.message}); "
                "it has no [checks] role, so it does not count as a review or test")
    if not a.checks:
        role = role_of(a)
        what = f"its role {role!r} is not marked [checks]" if role else "it has no role"
        return f"{aid} by {a.member!r} is not a review or test: {what}"
    if a.status == "running":
        return f"{aid} by {a.member!r} has not finished yet"
    if not a.ok:
        why = (a.error or {}).get("message") or "no reason given"
        return (f"{aid} by {a.member!r} failed ({why}), so it cannot back your report; leave it "
                "out of \"checks\" and say in the report that it failed, or assign it again")
    return None


def check_report(state: RunState, ctx: GuardContext, checks: Sequence[str] = (),
                 approved: Sequence[str] = ()) -> Optional[Trigger]:
    """The reviews and tests a finish says its report relies on, then a
    structured review requirement that no matching member met after the last
    change (rule ``report_check``).
    The first is always the dispatcher's to fix. The second goes back to
    the dispatcher once; after that it waits for the user like
    ``finish_check`` (or warns, by the same setting), until the user lets
    the run finish anyway."""
    config = ctx.config
    ids = list(checks)
    usable = ", ".join(a.id for a in state.work() if a.checks and a.ok
                       and a.step is None) or "none"
    for i, aid in enumerate(ids):
        if aid in ids[:i]:
            return _reject(Rule.REPORT_CHECK, f"{aid!r} is listed more than once in \"checks\"")
    for aid in ids:
        why = _not_a_check(state, config, aid)
        if why is not None:
            return _reject(Rule.REPORT_CHECK, f"\"checks\" cannot name {aid}: {why} (review and "
                           f"test steps that may be named: {usable})")
    if Rule.REPORT_CHECK in approved or state.report_check_approved:
        return None
    role = review_role(config)
    if role is None or not state.review_required:
        return None
    after = reviews_after_changes(state, config)
    required_by = state.review_by
    matching = [a for a in after if a.member == required_by] if required_by is not None else after
    if matching:
        return None
    done = reviews_done(state, config)
    last = last_change(state)
    if required_by is not None:
        by_done = [a for a in done if a.member == required_by]
        if by_done and last is not None:
            latest = max(by_done, key=lambda a: a.started_seq)
            missing = (f"the review by {required_by!r} was done before the change {last.id}: "
                       f"the last review step (role {role.id!r}) by {required_by!r}, {latest.id}, "
                       f"started before {last.id} by {last.member!r} and did not see it")
        elif after:
            others = ", ".join(f"{a.id} by {a.member!r}" for a in after)
            missing = (f"{required_by!r} has not finished a review step (role {role.id!r}) after "
                       f"the last change (other review steps: {others})")
        else:
            missing = f"{required_by!r} has not finished a review step (role {role.id!r}) in this run"
    elif done and last is not None:
        latest = max(done, key=lambda a: a.started_seq)
        missing = (f"the review was done before the change {last.id}: the last review step "
                   f"(role {role.id!r}), {latest.id} by {latest.member!r}, started before "
                   f"{last.id} by {last.member!r} and did not see it")
    else:
        missing = f"no member has finished a review step (role {role.id!r}) in this run"
    # The rejection below starts with _NO_REVIEW; finding it in the log is
    # how a later finish knows the dispatcher was sent back once already
    # (also after a resume).
    earlier = any(g["rule"] == Rule.REPORT_CHECK and g["outcome"] == "reject"
                  and g["reason"].startswith(_NO_REVIEW) for g in state.guard_events)
    if not earlier:
        then = ("the run then finishes with a warning" if config.guards.finish_check == "warn"
                else "the user is then asked whether to finish anyway")
        if required_by is not None:
            who_msg = (f"Assign the review, after the changes it reviews are done, to "
                       f"{required_by!r} (your own member {config.dispatcher!r} at level read, "
                       f"if that is you); if {required_by!r} cannot do it, ask the user with "
                       "ask_user instead of choosing someone else.")
        else:
            who_msg = ("Assign the review, after the changes it reviews are done, to a member "
                       "who can review and did not make the changes (your own member "
                       f"{config.dispatcher!r} at level read, if independent).")
        return _reject(Rule.REPORT_CHECK, f"{_NO_REVIEW}, but {missing}; what you read in your "
                       f"own turns is not a review. {who_msg} If the review cannot be done, "
                       f"finish again and say so in the report: {then}")
    reason = f"the dispatcher wants to finish, but the user required a review and {missing}"
    if config.guards.finish_check == "warn":
        return Trigger(rule=Rule.REPORT_CHECK, outcome="warn", reason=reason)
    return _pause(Rule.REPORT_CHECK, reason, (Choice.APPROVE, Choice.BACK, Choice.STOP))


def _checked_steps(config: RunConfig, work: Sequence[AssignmentState],
                   c: AssignmentState) -> List[str]:
    """The changes a review or test checks: those it named in "covers",
    else every change made before it by a member it is independent of."""
    if c.covers is not None:
        return list(c.covers)
    return [w.id for w in work if counts_as_change(w) and w.started_seq < c.started_seq
            and _independent(config, c.member, w.member)[0]]


def check_facts(state: RunState, config: RunConfig) -> List[JsonDict]:
    """Every review and test step of the run as the log has it, for the
    record of the run's end: the step, who did it (id and name), its role
    (the library id), whether it finished well (a step cut short counts as
    failed, with why) and which changes it checked. When the run has
    changes that count and a step checked none of them, it says so
    (``checked_nothing``). When a successful step had no attached reply and
    no observed file-read/tool activity, it sets ``no_tool_activity``.
    Empty when there were none."""
    work = state.work()
    changed = any(counts_as_change(w) for w in work)
    out: List[JsonDict] = []
    for c in work:
        if not c.checks:
            continue
        member = config.member(c.member)
        found = config.role(role_of(c))
        fact: JsonDict = {"step": c.id, "member": c.member,
                          "name": member.name if member is not None else c.member,
                          "role": found.id if found is not None else (role_of(c) or "?"),
                          "status": "ok" if c.ok else "error",
                          "covers": _checked_steps(config, work, c)}
        if changed and not fact["covers"]:
            fact["checked_nothing"] = True
        if c.ok and not (c.decision or {}).get("attach") and not has_tool_activity(c):
            fact["no_tool_activity"] = True
        if not c.ok:
            why = ("it had not finished when the run ended" if c.status == "running"
                   else (c.error or {}).get("message") or "no reason given")
            # One line: a multi-line error (a tool's stderr) would break the
            # command line, the project record and its Markdown list.
            why = " ".join(why.split()) or "no reason given"
            if len(why) > _FACT_ERROR_CHARS:
                why = why[:_FACT_ERROR_CHARS] + "..."
            fact["error"] = why
        out.append(fact)
    return out


def end_checks(state: RunState, config: Optional[RunConfig] = None) -> List[JsonDict]:
    """The review/test facts of an ended run: what ``run_finished`` recorded
    when present, or computed from the log for a stopped run that lacks
    ``checks`` (such as replying ``stop`` at a pause or an older stopped log)."""
    if state.end is None:
        return []
    if "checks" in state.end:
        return list(state.end["checks"])
    if state.end.get("status") == "stopped":
        cfg = config
        if cfg is None and state.config is not None:
            try:
                cfg = RunConfig.from_json(state.config)
            except ProtocolError:
                cfg = None
        if cfg is not None:
            return check_facts(state, cfg)
    return []


def fact_text(fact: JsonDict) -> str:
    """One review or test of ``check_facts`` in one line:
    "a9 review · Codex (codex) · checks a5 · finished"."""
    text = f"{fact['step']} {fact['role']} · {fact['name']} ({fact['member']})"
    if fact.get("covers"):
        text += " · checks " + ", ".join(fact["covers"])
    elif fact.get("checked_nothing"):
        text += " · checked none of the changes"
    if fact.get("status") == "ok":
        text += " · finished"
        if fact.get("no_tool_activity"):
            text += " · no file-read or tool activity observed"
        return text
    return text + f" · failed ({fact.get('error') or 'no reason given'})"


def _finish_problems(state: RunState, config: RunConfig) -> List[str]:
    problems = []
    unchecked = uncovered_writes(state, config)
    if unchecked:
        who = ", ".join(f"{w.id} by {w.member}" for w in unchecked)
        problems.append(f"changes without a review or test by another member ({who})")
    open_qs = state.open_questions()
    if open_qs:
        problems.append("unanswered questions (" + "; ".join(q.question for q in open_qs) + ")")
    parts = open_parts(state)
    if parts:
        problems.append("parts of the split the user approved that are not done (" + "; ".join(
            f"part {p['number']}: {p['member']}" for p in parts) + ")")
    return problems


def check_finish(state: RunState, ctx: GuardContext,
                 approved: Sequence[str] = (), checks: Sequence[str] = ()) -> Optional[Trigger]:
    """Before ending the run: a message of the user the dispatcher has not
    seen yet (it decides again), then the reviews and tests the report
    relies on (``checks``) and a required review (``report_check``), then
    changes nobody else reviewed or tested, unanswered questions and open
    split parts. When a ``report_check`` pause or warning fires alongside
    ``finish_check`` problems, both are merged into a single pause/warning."""
    unseen = unseen_messages(state)
    if unseen:
        ids = ", ".join(m.id for m in unseen)
        return _reject(Rule.FINISH_CHECK, f"the user sent a message ({ids}) after your turn "
                       "started; read it in the run so far and decide again")
    trigger = check_report(state, ctx, checks, approved)
    if trigger is not None:
        if trigger.outcome in ("pause", "warn") and Rule.FINISH_CHECK not in approved:
            problems = _finish_problems(state, ctx.config)
            if problems:
                reason = trigger.reason + "; also there are " + " and ".join(problems)
                return Trigger(rule=Rule.REPORT_CHECK, outcome=trigger.outcome,
                               reason=reason, options=trigger.options, limit=trigger.limit)
        return trigger
    if Rule.FINISH_CHECK in approved:
        return None
    problems = _finish_problems(state, ctx.config)
    if not problems:
        return None
    reason = "the dispatcher wants to finish, but there are " + " and ".join(problems)
    if ctx.config.guards.finish_check == "warn":
        return Trigger(rule=Rule.FINISH_CHECK, outcome="warn", reason=reason)
    return _pause(Rule.FINISH_CHECK, reason, (Choice.APPROVE, Choice.BACK, Choice.STOP))


def member_levels(config: RunConfig, adapters: Mapping[str, object],
                  platform: Optional[str] = None) -> Dict[str, Tuple[Level, ...]]:
    """Levels each member's adapter enforces on ``platform``."""
    out: Dict[str, Tuple[Level, ...]] = {}
    for member in config.members:
        adapter = adapters.get(member.adapter)
        if adapter is None:
            continue
        try:
            out[member.id] = tuple(adapter.supported_levels(platform))  # type: ignore[attr-defined]
        except Exception:  # a broken adapter is reported as unusable, not raised
            continue
    return out
