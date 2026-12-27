"""Minimal executor: run one assignment through its adapter and log everything.

Every failure (unknown adapter, level above the member's ceiling, a level the
adapter refuses, an exception from the adapter, a stream without a final
result) becomes a recorded error result rather than an exception.
"""

from __future__ import annotations

import copy
import dataclasses
import threading
from typing import Callable, Mapping, Optional

from crewdesk.adapters.base import Adapter, UnsupportedLevel, late_events
from crewdesk.engine.guards import counts_dollars, limit_value, spend
from crewdesk.engine.log import AssignmentState, EventLog, RunState, replay_file
from crewdesk.protocol import (
    AgentEvent,
    ErrorCategory,
    ErrorEvent,
    FinalEvent,
    JsonDict,
    LogRecord,
    Member,
    RecordType,
    RunConfig,
    Source,
    StepEvent,
    Turn,
    UsageEvent,
)


class Executor:
    """Runs assignments for one run and keeps the live run state.

    The live state is built only by applying the records as they were stored,
    so replaying the log file always gives the same state.
    """

    def __init__(self, log: EventLog, adapters: Mapping[str, Adapter],
                 state: Optional[RunState] = None,
                 on_record: Optional[Callable[[LogRecord], None]] = None,
                 lock=None,
                 config: Optional[RunConfig] = None) -> None:
        """``lock`` is held while a record is written and applied; the engine
        shares its own, so a message the user sends from another thread
        never lands in the middle of one. ``config``, when given, enables
        per-turn step limits and streaming budget circuit breakers."""
        self.log = log
        self.adapters = dict(adapters)
        self.state = state if state is not None else replay_file(log.path)
        self.on_record = on_record
        self.lock = lock if lock is not None else threading.RLock()
        self.config = config

    def run_assignment(self, member: Member, turn: Turn, *,
                       source: Source = Source.DISPATCHER, purpose: str = "work",
                       checks: bool = False,
                       decision: Optional[JsonDict] = None,
                       snapshot: Optional[str] = None,
                       message: Optional[str] = None,
                       brief: Optional[Callable[[], str]] = None,
                       step: Optional[str] = None) -> AssignmentState:
        """Run ``turn`` for ``member``; ``source`` is who made the assignment.

        ``purpose`` is "work" or "dispatch" (the dispatcher's own turn);
        ``checks`` marks a review or test; ``decision`` is the dispatcher
        decision being carried out; ``snapshot`` is the id of the workspace
        snapshot the engine took just before (file-changing assignments);
        ``message`` is the user's message a direct assignment carries out;
        ``step`` the kind of step of the user's debate, race or split
        ``message`` is, when it is one.
        ``brief``, when given, writes the turn's brief right before the
        assignment is recorded as started (under the lock), so it holds
        every record written before that one.
        Returns a copy of the finished assignment.
        """
        if turn.member != member.id:
            raise ValueError(f"turn is for {turn.member!r}, member is {member.id!r}")
        with self.lock:
            if brief is not None:
                turn = dataclasses.replace(turn, brief=brief())
            aid = f"a{len(self.state.assignments) + 1}"
            data: JsonDict = {
                "assignment_id": aid,
                "member": member.id,
                "adapter": member.adapter,
                "turn": turn.to_json(),
            }
            if purpose != "work":
                data["purpose"] = purpose
            if checks:
                data["checks"] = True
            if decision is not None:
                data["decision"] = decision
            if snapshot is not None:
                data["snapshot"] = snapshot
            if message is not None:
                data["message"] = message
            if step is not None:
                data["step"] = step
            self._record(RecordType.ASSIGNMENT_STARTED, source, data)
        try:
            error = self._precheck(member, turn)
            if error is None:
                error = self._stream(aid, member, turn, purpose)
        except BaseException as exc:
            # KeyboardInterrupt and the like: close the assignment, then let it propagate.
            self._finish(aid, ErrorEvent(ErrorCategory.OTHER, f"interrupted: {type(exc).__name__}"))
            raise
        self._finish(aid, error)
        return copy.deepcopy(self.state.assignments[aid])

    def _precheck(self, member: Member, turn: Turn) -> Optional[ErrorEvent]:
        if member.adapter not in self.adapters:
            return ErrorEvent(ErrorCategory.OTHER, f"no adapter registered as {member.adapter!r}")
        if not turn.level.within(member.ceiling):
            return ErrorEvent(
                ErrorCategory.DENIED,
                f"level {turn.level.value!r} exceeds the ceiling {member.ceiling.value!r} "
                f"of member {member.id!r}",
            )
        return None

    def _step_limit(self, purpose: str) -> Optional[int]:
        if self.config is None:
            return None
        g = self.config.guards
        return g.max_dispatcher_turn_steps if purpose == "dispatch" else g.max_work_turn_steps

    def _streaming_budget_hit(self, member: Member) -> Optional[ErrorEvent]:
        if self.config is None:
            return None
        if counts_dollars(member):
            total_limit = limit_value(self.state, self.config, "max_total_usd")
            if total_limit is not None:
                used = spend(self.state, self.config)
                if used.usd >= total_limit:
                    return ErrorEvent(
                        ErrorCategory.OTHER,
                        f"stopped: streaming usage reached the run dollar budget "
                        f"(${used.usd:.4f} / ${total_limit:g})",
                    )
            member_limit = limit_value(self.state, self.config, "member_usd", member.id)
            if member_limit is not None:
                used = spend(self.state, self.config, member.id)
                if used.usd >= member_limit:
                    return ErrorEvent(
                        ErrorCategory.OTHER,
                        f"stopped: streaming usage reached member {member.id!r} dollar budget "
                        f"(${used.usd:.4f} / ${member_limit:g})",
                    )
        token_limit = limit_value(self.state, self.config, "member_tokens", member.id)
        if token_limit is not None:
            used = spend(self.state, self.config, member.id)
            if used.tokens >= token_limit:
                return ErrorEvent(
                    ErrorCategory.OTHER,
                    f"stopped: streaming usage reached member {member.id!r} token budget "
                    f"({used.tokens} / {token_limit:g})",
                )
        return None

    def _stream(self, aid: str, member: Member, turn: Turn,
                purpose: str = "work") -> Optional[ErrorEvent]:
        adapter = self.adapters[member.adapter]
        try:
            events = iter(adapter.run(turn))
        except UnsupportedLevel as exc:
            return ErrorEvent(ErrorCategory.DENIED, str(exc))
        except Exception as exc:
            return ErrorEvent(ErrorCategory.OTHER, _describe(adapter, exc))

        first_error: Optional[ErrorEvent] = None
        saw_final = False
        step_limit = self._step_limit(purpose)
        step_count = 0
        with late_events() as late:
            try:
                while True:
                    # Only exceptions from the adapter are turned into results;
                    # a failure to write the log propagates.
                    try:
                        event = next(events)
                    except StopIteration:
                        break
                    except Exception as exc:
                        return ErrorEvent(ErrorCategory.OTHER, _describe(adapter, exc))
                    if not isinstance(event, AgentEvent) or not event.kind:
                        return ErrorEvent(
                            ErrorCategory.OTHER,
                            f"adapter {adapter.id!r} yielded {type(event).__name__}, not an event",
                        )
                    if isinstance(event, StepEvent):
                        step_count += 1
                        if step_limit is not None and step_count > step_limit:
                            kind = "dispatcher" if purpose == "dispatch" else "work"
                            return ErrorEvent(
                                ErrorCategory.OTHER,
                                f"stopped: {kind} turn exceeded the per-turn step limit "
                                f"of {step_limit} step(s)",
                            )
                    self._record(RecordType.AGENT_EVENT, Source.ENGINE,
                                 {"assignment_id": aid, "event": event.to_json()})
                    if isinstance(event, ErrorEvent) and first_error is None:
                        first_error = event
                    elif isinstance(event, FinalEvent):
                        saw_final = True
                    elif isinstance(event, UsageEvent):
                        hit = self._streaming_budget_hit(member)
                        if hit is not None:
                            return hit
            finally:
                close = getattr(events, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:
                        pass  # the result is already decided; cleanup is best effort
                # What the adapter's cleanup said after the stream could no
                # longer yield (it was closed early, or KeyboardInterrupt went
                # through it). Only notes: they do not change the result.
                for event in late:
                    if isinstance(event, AgentEvent) and not isinstance(
                            event, (ErrorEvent, FinalEvent)):
                        self._record(RecordType.AGENT_EVENT, Source.ENGINE,
                                     {"assignment_id": aid, "event": event.to_json()})
        if first_error is not None:
            return first_error
        if not saw_final:
            return ErrorEvent(ErrorCategory.OTHER,
                              f"adapter {adapter.id!r} ended without a final result")
        return None

    def _finish(self, aid: str, error: Optional[ErrorEvent]) -> None:
        self._record(RecordType.ASSIGNMENT_FINISHED, Source.ENGINE, {
            "assignment_id": aid,
            "status": "ok" if error is None else "error",
            "error": None if error is None else error.payload(),
        })

    def _record(self, record_type: str, source: Source, data: JsonDict) -> LogRecord:
        with self.lock:
            record = self.log.append(record_type, source, data)
            self.state.apply(record)
            if self.on_record is not None:
                self.on_record(record)
            return record


def _describe(adapter: Adapter, exc: BaseException) -> str:
    return f"adapter {adapter.id!r} failed: {type(exc).__name__}: {exc}"
