"""Append-only JSONL event log, one file per run, and replay into run state.

A record counts as written only once its line, including the trailing
newline, is on disk. A last line without a newline is what a crash mid-write
leaves behind: readers ignore it, and ``EventLog.open`` cuts it off and records
that it did so before appending anything new.
"""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

from crewdesk.protocol import (
    AgentEvent,
    ErrorEvent,
    FileEvent,
    FinalEvent,
    JsonDict,
    Level,
    LogRecord,
    ModelEvent,
    ProtocolError,
    RecordType,
    SessionEvent,
    Source,
    StepEvent,
    TextEvent,
    UsageEvent,
    check_id,
)

LOG_SUFFIX = ".jsonl"


class LogError(Exception):
    """The log cannot be written or read as asked."""


class LogCorruptError(LogError):
    """A complete line in the log is not a valid record."""


class ReplayError(LogError):
    """Records are valid one by one but do not form a consistent run."""


# ---------------------------------------------------------------------------
# Keeping secrets out of the log

REDACTED = "[redacted]"

_SECRET_NAME_PARTS = frozenset(
    {"KEY", "APIKEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PASS", "CREDENTIAL",
     "CREDENTIALS", "COOKIE", "AUTH", "PAT"}
)
_SECRET_FIELD_NAMES = frozenset(
    {"api_key", "apikey", "password", "secret", "token", "access_token", "refresh_token",
     "authorization", "cookie"}
)
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
)
_MIN_SECRET_LEN = 8


def _secret_env_values() -> List[str]:
    # Read on every call: environment changes must take effect without a restart.
    values = set()
    for name, value in os.environ.items():
        parts = re.split(r"[^A-Za-z0-9]+", name.upper())
        if len(value) >= _MIN_SECRET_LEN and any(p in _SECRET_NAME_PARTS for p in parts):
            values.add(value)
    return sorted(values, key=len, reverse=True)


def scrub(value: Any, _env_values: Optional[List[str]] = None) -> Any:
    """Return a copy of ``value`` with likely secrets replaced by ``REDACTED``.

    This is a safety net, not the main rule: the protocol has no field meant
    to carry a secret. It removes values of environment variables whose names
    look secret, common key and token shapes, and values under secret-looking
    field names.
    """
    env_values = _secret_env_values() if _env_values is None else _env_values
    if isinstance(value, str):
        for secret in env_values:
            if secret in value:
                value = value.replace(secret, REDACTED)
        for pattern in _SECRET_PATTERNS:
            value = pattern.sub(REDACTED, value)
        return value
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if isinstance(key, str) and key.lower() in _SECRET_FIELD_NAMES and item is not None:
                out[key] = REDACTED
            else:
                out[key] = scrub(item, env_values)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub(item, env_values) for item in value]
    return value


# ---------------------------------------------------------------------------
# Reading


@dataclass
class ReadResult:
    records: List[LogRecord]
    tail: bytes = b""  # incomplete last line, if any
    complete_size: int = 0  # byte length of the complete lines


def read_log(path: str) -> ReadResult:
    with open(path, "rb") as f:
        blob = f.read()
    end = blob.rfind(b"\n") + 1
    complete, tail = blob[:end], blob[end:]
    records: List[LogRecord] = []
    for lineno, raw in enumerate(complete.split(b"\n")[:-1], start=1):
        where = f"{path}:{lineno}"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise LogCorruptError(f"{where}: not a JSON line ({exc})") from None
        try:
            record = LogRecord.from_json(obj)
        except ProtocolError as exc:
            raise LogCorruptError(f"{where}: {exc}") from None
        expected = len(records) + 1
        if record.seq != expected:
            raise LogCorruptError(f"{where}: expected seq {expected}, got {record.seq}")
        records.append(record)
    return ReadResult(records=records, tail=tail, complete_size=end)


# ---------------------------------------------------------------------------
# Writing


def log_path(runs_dir: str, run_id: str) -> str:
    check_id(run_id, "run_id")
    return os.path.join(runs_dir, run_id + LOG_SUFFIX)


def new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{os.urandom(3).hex()}"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class EventLog:
    """Writer for one run's log. Use ``create`` or ``open``; one writer per file."""

    def __init__(self, path: str, run_id: str, last_seq: int, *, fsync: bool = True,
                 clock: Optional[Callable[[], datetime]] = None) -> None:
        self.path = path
        self.run_id = run_id
        self.last_seq = last_seq
        self._fsync = fsync
        self._clock = clock or _utc_now

    @classmethod
    def create(cls, runs_dir: str, run_id: str, request: str, *, source: Source = Source.USER,
               fsync: bool = True, clock: Optional[Callable[[], datetime]] = None,
               direct: Optional[JsonDict] = None,
               mode: Optional[JsonDict] = None,
               review: Optional[object] = None) -> "EventLog":
        """Create a new log and write its ``run_started`` record. ``direct``
        ({"to": member id, "level": level[, "role": role]}) makes the request
        the user's direct assignment of that member (a first message "@name ...");
        ``mode`` (``ModeRequest.to_json()``) a debate, race or split;
        ``review`` (True or a member id) marks the run as requiring a review."""
        path = log_path(runs_dir, run_id)
        os.makedirs(runs_dir, exist_ok=True)
        try:
            with open(path, "xb"):
                pass
        except FileExistsError:
            raise LogError(f"run log already exists: {path}") from None
        log = cls(path, run_id, 0, fsync=fsync, clock=clock)
        data: JsonDict = {"run_id": run_id, "request": request}
        if direct:
            data.update({"to": direct["to"], "level": direct["level"]})
            if direct.get("role"):
                data["role"] = direct["role"]
        if mode:
            data.update(mode)
        if review is True or (isinstance(review, str) and review):
            data["review"] = review
        log.append(RecordType.RUN_STARTED, source, data)
        return log

    @classmethod
    def open(cls, path: str, *, fsync: bool = True,
             clock: Optional[Callable[[], datetime]] = None) -> "EventLog":
        """Open an existing log for appending, cutting off an incomplete last line."""
        name = os.path.basename(path)
        if not name.endswith(LOG_SUFFIX):
            raise LogError(f"not a run log file name: {path}")
        run_id = check_id(name[: -len(LOG_SUFFIX)], "run_id")
        result = read_log(path)
        log = cls(path, run_id, len(result.records), fsync=fsync, clock=clock)
        if result.tail:
            with open(path, "r+b") as f:
                f.truncate(result.complete_size)
            log.append(RecordType.LOG_RECOVERED, Source.ENGINE, {"dropped_bytes": len(result.tail)})
        return log

    def append(self, record_type: str, source: Source, data: JsonDict) -> LogRecord:
        """Validate, scrub and append one record; return it exactly as stored."""
        record = LogRecord(
            seq=self.last_seq + 1,
            ts=self._clock().isoformat(timespec="milliseconds"),
            type=record_type,
            source=source,
            data=scrub(data),
        )
        line = json.dumps(record.to_json(), ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False)
        stored = LogRecord.from_json(json.loads(line))
        payload = (line + "\n").encode("utf-8")
        with open(self.path, "ab") as f:
            start = f.tell()
            try:
                f.write(payload)
                f.flush()
                if self._fsync:
                    os.fsync(f.fileno())
            except BaseException:
                try:
                    f.truncate(start)
                except OSError:
                    pass
                raise
        self.last_seq = stored.seq
        return stored


# ---------------------------------------------------------------------------
# Replay


@dataclass
class AssignmentState:
    id: str
    member: str
    adapter: str
    turn: JsonDict
    source: str
    status: str = "running"  # running | ok | error
    text: str = ""
    steps: List[str] = field(default_factory=list)
    files: List[str] = field(default_factory=list)
    session_id: Optional[str] = None
    final: Optional[str] = None
    input_tokens: int = 0  # all input, cached or not
    output_tokens: int = 0
    cost_usd: Optional[float] = None
    # Parts of input_tokens the tool reported as written to or read from its
    # prompt cache; None when no usage event of the assignment reported them.
    cache_write_tokens: Optional[int] = None
    cache_read_tokens: Optional[int] = None
    errors: List[JsonDict] = field(default_factory=list)  # error events from the adapter
    error: Optional[JsonDict] = None  # why the assignment failed, if it did
    purpose: str = "work"  # work | dispatch (the dispatcher's own turn)
    checks: bool = False  # a review or test of changes (role marked "checks")
    decision: Optional[JsonDict] = None  # the dispatcher decision it carries out
    started_seq: int = 0
    events: int = 0  # number of adapter events recorded
    # The model the tool reported (the one asked for is turn["model"]).
    # model_reported: True when the tool named its model, False when the
    # adapter said its tool does not report one, None when the log has no
    # model event (logs written before model events existed, or adapters
    # that do not send them).
    reported_model: Optional[str] = None
    model_reported: Optional[bool] = None
    # Snapshots: the snapshots around a file-changing assignment. ``changes``
    # is what the engine saw change between them (None: no snapshot after
    # it, in old logs, when snapshots were off or the snapshot failed).
    snapshot_before: Optional[str] = None
    snapshot_after: Optional[str] = None
    snapshot_error: Optional[str] = None
    snapshot_note: Optional[str] = None
    changes: Optional[List[JsonDict]] = None
    git_changes: List[str] = field(default_factory=list)
    undone_by: Optional[str] = None  # the undo that took its changes back
    # The user's message it carries out: a direct assignment ("@name ...")
    # made by the user, not by the dispatcher; or a step of the user's
    # debate, race or split, whose kind is ``step`` (protocol.MODE_STEPS).
    message: Optional[str] = None
    step: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def seen_by_engine(self) -> bool:
        """Its changes come from the engine's snapshots, not the member's word."""
        return self.changes is not None

    @property
    def changed_files(self) -> List[str]:
        """The files it changed: from the snapshots when there are some, else
        what the member reported (renames give both names)."""
        if self.changes is None:
            return list(self.files)
        return change_paths(self.changes)

    @property
    def changed_nothing(self) -> bool:
        """Its snapshots before and after it are the same: no file changed
        and nothing changed in git. False when there is
        no pair of snapshots to compare (no snapshot after it, it failed, or
        snapshots were off): then it may have changed something."""
        return (self.snapshot_before is not None and self.snapshot_after is not None
                and self.changes == [] and not self.git_changes)

    @property
    def covers(self) -> Optional[List[str]]:
        """The steps a review or test named as the changes it checks
        ("covers" in its decision); None when it named none (old
        logs, and checks without the field): then it checks every change
        made before it by a member it is independent of."""
        named = (self.decision or {}).get("covers")
        return list(named) if named else None

    @property
    def level(self) -> Level:
        return Level(self.turn["level"])

    @property
    def writes(self) -> bool:
        """A work assignment allowed to change files."""
        return self.purpose == "work" and not self.level.within(Level.READ)

    @property
    def interrupted(self) -> bool:
        """True when the assignment ended because the run or engine was interrupted."""
        return (self.status == "error" and isinstance(self.error, dict)
                and str(self.error.get("message") or "").startswith("interrupted:"))


def change_paths(changes: Iterable[JsonDict]) -> List[str]:
    out: List[str] = []
    for c in changes:
        for path in ([c["from"]] if c.get("from") else []) + [c["path"]]:
            if path not in out:
                out.append(path)
    return out


def describe_changes(changes: Iterable[JsonDict]) -> str:
    """"added a.py; modified b.py; renamed c.py -> d.py" or "no change"."""
    parts = []
    for c in changes:
        if c["change"] == "renamed":
            parts.append(f"renamed {c['from']} -> {c['path']}")
        else:
            parts.append(f"{c['change']} {c['path']}")
    return "; ".join(parts) or "no change"


@dataclass
class UndoState:
    """An undo the user made (``crewdesk undo``). It is an operation of its
    own, with a snapshot before (the safety snapshot) and after, so it can
    be undone in turn."""

    id: str
    seq: int  # of its first snapshot
    snapshot_before: str
    snapshot_after: Optional[str] = None
    snapshot_error: Optional[str] = None
    changes: Optional[List[JsonDict]] = None
    done: bool = False  # its undo record was written (False: it never finished)
    target: Optional[str] = None
    mode: Optional[str] = None
    undoes: List[str] = field(default_factory=list)
    restores: List[str] = field(default_factory=list)
    overwrote: List[str] = field(default_factory=list)
    error: Optional[str] = None
    undone_by: Optional[str] = None
    record_seq: int = 0
    # Made by the engine for a race (protocol.UNDO_PURPOSES): putting the
    # project back to its start after a racer, or the chosen copy back.
    purpose: Optional[str] = None
    message: Optional[str] = None

    @property
    def changed_files(self) -> List[str]:
        return change_paths(self.changes or [])


@dataclass
class Question:
    id: str
    question: str
    options: List[str]
    why: Optional[str]
    asked_seq: int
    answer: Optional[str] = None

    @property
    def open(self) -> bool:
        return self.answer is None


@dataclass
class Pause:
    id: str
    kind: str
    reason: str
    options: List[str]
    source: str
    seq: int
    rule: Optional[str] = None
    # The questions a question pause asks (one or several, from one ask_user).
    question_ids: List[str] = field(default_factory=list)
    limit: Optional[JsonDict] = None
    # The user's message whose direct assignment waits on this pause.
    message_id: Optional[str] = None


# What became of a message of the user (DESIGN section 19):
#   noted    a message for the dispatcher (no member named)
#   queued   a direct assignment waiting for its turn
#   started  its assignment started (``assignment``)
#   refused  a guard refused it (``reason``)
#   dropped  the user dropped it at a pause ("back")
MESSAGE_STATUSES = ("noted", "queued", "started", "refused", "dropped")


@dataclass
class UserMessage:
    id: str
    text: str
    seq: int
    to: Optional[str] = None  # the member of a direct assignment
    level: Optional[str] = None  # of a direct assignment, or of a race
    role: Optional[str] = None  # optional [checks] role of a direct assignment
    mode: str = "normal"
    status: str = "noted"
    assignment: Optional[str] = None
    reason: Optional[str] = None
    approved: List[str] = field(default_factory=list)  # rules the user waived for it
    # A debate or race: the members ticked, in order; a race's comparer
    # (None: nobody compares); a split: who writes the parts, and the parts
    # the user wrote ({"member", "text"}).
    members: List[str] = field(default_factory=list)
    comparer: Optional[str] = None
    split: Optional[str] = None
    parts: List[JsonDict] = field(default_factory=list)

    @property
    def direct(self) -> bool:
        return self.to is not None

    @property
    def plain(self) -> bool:
        """A message for the dispatcher (no member named, no mode)."""
        return self.to is None and self.mode == "normal"


@dataclass
class ModeState:
    """A debate, race or split the engine has started (DESIGN section 19).
    Everything comes from records, so a resumed run goes on where it was.

    status: running | done | stopped | failed. ``steps`` are its
    assignments in order (each has ``step``); ``refused`` the steps a guard
    refused ({"step", "member", "reason"}). A race: ``restores`` maps each
    racer's assignment to the engine's undo that put the project back to the
    start after it; ``picked`` is the user's choice not yet carried out (an
    assignment id, or "none"); ``pick`` the copy kept when it ended;
    ``putback`` the undo that put it back. A split: ``proposed`` are the
    dispatcher's parts waiting for the user; ``parts`` the approved ones,
    each with ``done_by`` (the assignment that carried it out); ``removed``
    the proposed parts the user left empty at approval, as proposed
    ({"member", "text"}): work the user does not want done."""

    message: str
    mode: str
    members: List[str] = field(default_factory=list)
    level: Optional[str] = None
    comparer: Optional[str] = None
    split: Optional[str] = None
    status: str = "running"
    reason: Optional[str] = None
    started_seq: int = 0
    ended_seq: Optional[int] = None
    steps: List[str] = field(default_factory=list)
    refused: List[JsonDict] = field(default_factory=list)
    retries: int = 0  # "retry" or "continue" answers at its pauses
    cancel: bool = False  # the user chose "back" at one of its pauses
    # debate
    verdict: Optional[JsonDict] = None
    question_ids: List[str] = field(default_factory=list)
    # race
    restores: Dict[str, str] = field(default_factory=dict)
    picked: Optional[str] = None
    pick: Optional[str] = None
    putback: Optional[str] = None
    refusals: List[JsonDict] = field(default_factory=list)
    restore_failed: Dict[str, str] = field(default_factory=dict)  # racer -> why
    # split
    proposed: Optional[List[JsonDict]] = None
    proposal_say: str = ""
    parts: List[JsonDict] = field(default_factory=list)
    approved: bool = False
    removed: List[JsonDict] = field(default_factory=list)

    @property
    def running(self) -> bool:
        return self.status == "running"

    @property
    def writes(self) -> bool:
        """A race that changes files (levels edit and run)."""
        return self.mode == "race" and self.level is not None and \
            not Level(self.level).within(Level.READ)

    @property
    def phase(self) -> str:
        """Of a split: proposing (the dispatcher's turn), approving (the
        user's card), working (the dispatcher carries out the parts)."""
        if self.approved:
            return "working"
        return "approving" if self.proposed is not None else "proposing"

    @property
    def engine_driven(self) -> bool:
        """Whether the engine runs its steps itself (a debate, a race, and a
        split until its parts are approved); the dispatcher carries out an
        approved split."""
        return self.running and not (self.mode == "split" and self.approved)

    def step_ids(self, *kinds: str, state: "RunState") -> List[str]:
        return [aid for aid in self.steps if state.assignments[aid].step in kinds]


@dataclass
class Held:
    """A decision waiting to be carried out (it may be paused on a guard)."""

    decision: JsonDict
    seq: int
    approved: List[str] = field(default_factory=list)  # rules the user waived for it


@dataclass
class RunState:
    run_id: Optional[str] = None
    request: Optional[str] = None
    last_seq: int = 0
    assignments: Dict[str, AssignmentState] = field(default_factory=dict)
    sessions: Dict[str, str] = field(default_factory=dict)  # member id -> latest session id
    recoveries: int = 0
    # The dispatch loop. All of it comes from records, so a resumed
    # run picks up exactly where it stopped.
    config: Optional[JsonDict] = None
    workdir: Optional[str] = None
    pending: Optional[Pause] = None
    held: Optional[Held] = None
    questions: Dict[str, Question] = field(default_factory=dict)
    write_approved: bool = False
    # The user chose "approve_run" at a self_assign pause: the dispatcher may
    # give its own member file-changing work for the rest of this run.
    # Only a user_reply sets it, never a decision.
    self_assign_approved: bool = False
    # The user chose to finish anyway at a report_check pause (a review was
    # asked for and none was done): that rule does not stop a finish again
    # in this run. Only a user_reply sets it.
    report_check_approved: bool = False
    # Structured review requirement set on run_started (true or member id).
    review_required: bool = False
    review_by: Optional[str] = None
    limits: Dict[str, float] = field(default_factory=dict)  # raised limits, see limit_key
    unmeasured_ok: List[str] = field(default_factory=list)  # "total" or member ids
    invalid_streak: int = 0  # malformed decisions in a row
    reject_streak: int = 0  # rejected decisions in a row
    plan: List[str] = field(default_factory=list)
    pauses: int = 0
    guard_events: List[JsonDict] = field(default_factory=list)
    end: Optional[JsonDict] = None  # run_finished data
    resumes: int = 0
    # Earlier runs of the same project, fixed when the run started
    # (project_record data); None in logs written before it existed.
    project_record: Optional[JsonDict] = None
    # Snapshots and undo: snapshot id -> snapshot data; the undos; the operations that
    # changed files (file-changing assignments with a snapshot, and
    # finished undos) in the order they happened; removed snapshot refs.
    snapshots: Dict[str, JsonDict] = field(default_factory=dict)
    undos: Dict[str, UndoState] = field(default_factory=dict)
    operations: List[str] = field(default_factory=list)
    snapshots_removed: Optional[JsonDict] = None
    # The message box (DESIGN section 19): the user's messages in order (a
    # list, so a reader never sees it change size under it), and whether the
    # run only carries out the user's direct assignments: true for a run
    # started with "@name" until the user sends a message for the dispatcher.
    messages: List[UserMessage] = field(default_factory=list)
    direct_only: bool = False
    # Debates, races and splits by message id, in the order they started.
    modes: Dict[str, ModeState] = field(default_factory=dict)
    # Replies the dispatcher kept in this run with "keep" (DESIGN section
    # 18, step 2), in order: {"name", "assignment_id", "member", "seq", "ts"}.
    kept: List[JsonDict] = field(default_factory=list)

    @property
    def status(self) -> str:
        """running | waiting | finished | stopped"""
        if self.end is not None:
            return self.end["status"]
        if self.pending is not None:
            return "waiting"
        return "running"

    def open_questions(self) -> List[Question]:
        return [q for q in self.questions.values() if q.open]

    def message(self, message_id: Optional[str]) -> Optional[UserMessage]:
        for m in self.messages:
            if m.id == message_id:
                return m
        return None

    def queued_messages(self) -> List[UserMessage]:
        """Direct assignments of the user still waiting, oldest first."""
        return [m for m in self.messages if m.status == "queued"]

    def plain_messages(self) -> List[UserMessage]:
        """The user's messages for the dispatcher, in order."""
        return [m for m in self.messages if m.plain]

    def active_mode(self) -> Optional[ModeState]:
        """The debate, race or split that has started and not ended (at most
        one at a time)."""
        for mode in self.modes.values():
            if mode.running and self.end is None:
                return mode
        return None

    def removed_parts(self) -> List[JsonDict]:
        """The parts the user removed from the dispatcher's proposed splits
        of this run at approval, in order, each with its split's message id
        ({"member", "text", "message"}). Only an approval
        removes anything: a split sent back removed nothing, and a split
        proposed again later counts with its own approval."""
        return [dict(p, message=mode.message) for mode in self.modes.values()
                if mode.mode == "split" and mode.approved for p in mode.removed]

    def work(self) -> List[AssignmentState]:
        return [a for a in self.assignments.values() if a.purpose == "work"]

    def operation(self, op_id: str):
        """The assignment or undo with this id (an operation), or None."""
        if op_id in self.undos and self.undos[op_id].done:
            return self.undos[op_id]
        a = self.assignments.get(op_id)
        if a is not None and a.snapshot_before is not None:
            return a
        return None

    def snapshot(self) -> "RunState":
        return copy.deepcopy(self)

    def apply(self, record: LogRecord) -> None:
        def fail(message: str) -> ReplayError:
            return ReplayError(f"record {record.seq} ({record.type}): {message}")

        if record.seq != self.last_seq + 1:
            raise fail(f"expected seq {self.last_seq + 1}")
        data = record.data
        if self.run_id is None and record.type != RecordType.RUN_STARTED:
            raise fail("the first record must be run_started")
        if self.end is not None and record.type not in _AFTER_END:
            raise fail("the run has already ended")

        handler = _HANDLERS.get(record.type)
        if handler is None:
            raise fail("unknown record type")
        handler(self, record, data, fail)
        self.last_seq = record.seq

    # -- handlers, one per record type ------------------------------------------

    def _on_run_started(self, record: LogRecord, data: JsonDict, fail) -> None:
        if self.run_id is not None:
            raise fail("run already started")
        self.run_id = data["run_id"]
        self.request = data["request"]
        review = data.get("review")
        if isinstance(review, str) and review:
            self.review_required = True
            self.review_by = review
        elif review is True:
            self.review_required = True
            self.review_by = None
        if data.get("to") is not None:
            # The first message was "@name ...": the request is message m1,
            # a direct assignment, and no dispatcher turn follows it.
            self.messages.append(UserMessage(id="m1", text=data["request"], seq=record.seq,
                                             to=data["to"], level=data["level"],
                                             role=data.get("role"), status="queued"))
            self.direct_only = True
        elif data.get("mode") not in (None, "normal"):
            # The first message was a debate, race or split: message m1. A
            # debate or race runs without the dispatcher, like "@name"; a
            # split needs it, like a message without a name.
            self.messages.append(_mode_message("m1", data, record.seq))
            self.direct_only = data["mode"] != "split"

    def _on_assignment_started(self, record: LogRecord, data: JsonDict, fail) -> None:
        aid = data["assignment_id"]
        if aid in self.assignments:
            raise fail(f"assignment {aid!r} already exists")
        a = AssignmentState(
            id=aid, member=data["member"], adapter=data["adapter"],
            turn=copy.deepcopy(data["turn"]), source=record.source.value,
            purpose=data.get("purpose") or "work", checks=bool(data.get("checks")),
            decision=copy.deepcopy(data.get("decision")), started_seq=record.seq,
            message=data.get("message"),
        )
        a.step = data.get("step")
        if a.message is not None and a.step is not None:
            # A step of the user's debate, race or split.
            mode = self.modes.get(a.message)
            if mode is None or not mode.running:
                raise fail(f"{a.message!r} is not a debate, race or split that is going on")
            if a.member not in _step_members(self, mode, a.step):
                raise fail(f"{a.member!r} takes no {a.step} step in {a.message}")
            mode.steps.append(aid)
        elif a.message is not None:
            # The user's own assignment: a decision of the dispatcher that
            # waits (held) stays as it is.
            m = self.message(a.message)
            if m is None or m.status != "queued" or m.mode != "normal":
                raise fail(f"{a.message!r} is not a message waiting for its turn")
            if m.to != a.member:
                raise fail(f"message {m.id} is for {m.to!r}, not {a.member!r}")
            m.status = "started"
            m.assignment = aid
        self.assignments[aid] = a
        if a.purpose == "work" and a.message is None:
            self.held = None
            self.reject_streak = 0
        sid = data.get("snapshot")
        if sid is not None:
            snap = self.snapshots.get(sid)
            if snap is None or snap["kind"] != "before" or snap["of"] != aid:
                raise fail(f"{sid!r} is not the snapshot taken before {aid}")
            if not a.writes:
                raise fail("only a file-changing assignment has a snapshot")
            a.snapshot_before = sid
            self.operations.append(aid)

    def _on_agent_event(self, record: LogRecord, data: JsonDict, fail) -> None:
        a = self._running(data["assignment_id"], fail)
        a.events += 1
        self._apply_event(a, AgentEvent.from_json(data["event"]))

    def _on_assignment_finished(self, record: LogRecord, data: JsonDict, fail) -> None:
        a = self._running(data["assignment_id"], fail)
        a.status = data["status"]
        a.error = copy.deepcopy(data.get("error"))
        part = (a.decision or {}).get("part") if a.message is None else None
        mode = self.active_mode()
        if (a.ok and a.purpose == "work" and part is not None and mode is not None
                and mode.mode == "split" and mode.approved and part <= len(mode.parts)
                and mode.parts[part - 1]["done_by"] is None):
            # A part of the approved split is done.
            mode.parts[part - 1]["done_by"] = a.id

    def _on_log_recovered(self, record: LogRecord, data: JsonDict, fail) -> None:
        self.recoveries += 1

    def _on_run_config(self, record: LogRecord, data: JsonDict, fail) -> None:
        if self.config is not None:
            raise fail("the run is already configured")
        if self.assignments:
            raise fail("run_config must come before any assignment")
        self.config = copy.deepcopy(data["config"])
        self.workdir = data["workdir"]

    def _on_decision(self, record: LogRecord, data: JsonDict, fail) -> None:
        self._need_config(fail)
        if self.pending is not None:
            raise fail("a decision while the run waits for the user")
        if self.held is not None:
            raise fail("a new decision while another one is held")
        aid = data["assignment_id"]
        a = self.assignments.get(aid)
        if a is None or a.purpose != "dispatch":
            raise fail(f"{aid!r} is not a dispatcher turn")
        decision = copy.deepcopy(data["decision"])
        self.invalid_streak = 0
        if decision["action"] == "ask_user":
            # Each question is tracked on its own: q1, q2, ... in order.
            for item in decision.get("questions") or [decision]:
                qid = f"q{len(self.questions) + 1}"
                self.questions[qid] = Question(
                    id=qid, question=item["question"], options=list(item.get("options", [])),
                    why=item.get("why"), asked_seq=record.seq)
            self.reject_streak = 0
        else:
            self.held = Held(decision=decision, seq=record.seq)
            if decision["action"] == "assign" and decision.get("plan"):
                self.plan = list(decision["plan"])

    def _on_guard(self, record: LogRecord, data: JsonDict, fail) -> None:
        self._need_config(fail)
        entry = {"seq": record.seq, "rule": data["rule"], "outcome": data["outcome"],
                 "reason": data["reason"]}
        self.guard_events.append(entry)
        if data["rule"] == "decision_format":
            self.invalid_streak += 1
        if data.get("message_id") is not None:
            m = self.message(data["message_id"])
            mode = self.modes.get(data["message_id"])
            if mode is not None:
                # A guard checked a step of the user's debate, race or split.
                if not mode.running:
                    raise fail(f"{mode.message} has ended")
                if data["outcome"] == "reject":
                    mode.refused.append({"step": data.get("step"), "reason": data["reason"],
                                         "member": (data.get("decision") or {}).get("to")})
                return
            # A guard checked the user's direct assignment.
            if m is None or m.status != "queued":
                raise fail(f"{data['message_id']!r} is not a message waiting for its turn")
            if data["outcome"] == "reject":
                m.status = "refused"
                m.reason = data["reason"]
            return
        if data["outcome"] == "reject":
            if self.held is None:
                # A decision whose "keep" is refused is rejected before it is
                # recorded, so nothing is held then.
                if data["rule"] != "keep":
                    raise fail("a rejection without a held decision")
            self.held = None
            self.reject_streak += 1

    def _on_paused(self, record: LogRecord, data: JsonDict, fail) -> None:
        self._need_config(fail)
        if self.pending is not None:
            raise fail(f"already waiting on {self.pending.id!r}")
        qids = list(data.get("question_ids") or ())
        if data.get("question_id") is not None:
            qids = [data["question_id"]]
        for qid in qids:
            if qid not in self.questions:
                raise fail(f"unknown question {qid!r}")
        mid = data.get("message_id")
        if mid is not None:
            m = self.message(mid)
            mode = self.modes.get(mid)
            if mode is not None:
                if not mode.running:
                    raise fail(f"{mid} has ended")
            elif m is None or m.status != "queued":
                raise fail(f"{mid!r} is not a message waiting for its turn")
            if data["kind"] in ("race", "split") and (mode is None or mode.mode != data["kind"]):
                raise fail(f"{mid} is not a {data['kind']}")
        self.pauses += 1
        self.pending = Pause(
            id=data["pause_id"], kind=data["kind"], reason=data["reason"],
            options=list(data["options"]), source=record.source.value, seq=record.seq,
            rule=data.get("rule"), question_ids=qids, limit=copy.deepcopy(data.get("limit")),
            message_id=mid)

    def _on_answer(self, record: LogRecord, data: JsonDict, fail) -> None:
        q = self.questions.get(data["question_id"])
        if q is None:
            raise fail(f"unknown question {data['question_id']!r}")
        if not q.open:
            raise fail(f"question {q.id!r} is already answered")
        q.answer = data["text"]

    def _on_user_reply(self, record: LogRecord, data: JsonDict, fail) -> None:
        p = self.pending
        if p is None or p.id != data["pause_id"]:
            raise fail(f"no pause {data['pause_id']!r} is waiting")
        choice = data["choice"]
        if choice not in p.options:
            raise fail(f"choice {choice!r} is not one of {p.options}")
        if choice == "approve_run" and (p.rule != "self_assign" or p.message_id is not None):
            raise fail("\"approve_run\" answers only a self_assign pause of a dispatcher decision")
        self.pending = None
        if p.message_id is not None:
            self._message_reply(p, choice, data, fail)
            return
        self.invalid_streak = 0
        self.reject_streak = 0
        if choice == "stop":
            self.held = None
            self.end = {"status": "stopped", "say": data.get("text") or ""}
        elif choice in ("approve", "approve_run"):
            if p.rule == "write_approval":
                self.write_approved = True
            if p.rule == "self_assign":
                # Allowing the dispatcher's own file-changing assignment is
                # also that decision's write approval: never two pauses.
                self.write_approved = True
                if self.held is not None and "write_approval" not in self.held.approved:
                    self.held.approved.append("write_approval")
                if choice == "approve_run":
                    self.self_assign_approved = True
            if p.rule == "report_check":
                self.report_check_approved = True
                # A report_check pause also includes any finish_check problems,
                # so approving it approves finishing past both without a second pause.
                if self.held is not None and "finish_check" not in self.held.approved:
                    self.held.approved.append("finish_check")
            if p.limit is not None and p.limit.get("unmeasured"):
                scope = p.limit.get("member") or "total"
                if scope not in self.unmeasured_ok:
                    self.unmeasured_ok.append(scope)
            if self.held is not None and p.rule is not None and p.rule not in self.held.approved:
                self.held.approved.append(p.rule)
        elif choice == "raise":
            if p.limit is None:
                raise fail("nothing to raise")
            self.limits[limit_key(p.limit["name"], p.limit.get("member"))] = data["value"]
        elif choice in ("back", "continue"):
            self.held = None
        # "retry": the dispatcher is asked again; nothing else changes.

    def _message_reply(self, p: Pause, choice: str, data: JsonDict, fail) -> None:
        """The user's reply to a pause about their own direct assignment (or
        their debate, race or split). A decision of the dispatcher that
        waits stays as it is."""
        m = self.message(p.message_id)
        assert m is not None  # checked when the pause was recorded
        mode = self.modes.get(m.id)
        if mode is not None and choice != "stop":
            self._mode_reply(mode, m, p, choice, data, fail)
            return
        if choice == "stop":
            self.held = None
            self.end = {"status": "stopped", "say": data.get("text") or ""}
        elif choice == "approve":
            if p.rule == "write_approval":
                self.write_approved = True
            if p.limit is not None and p.limit.get("unmeasured"):
                scope = p.limit.get("member") or "total"
                if scope not in self.unmeasured_ok:
                    self.unmeasured_ok.append(scope)
            if p.rule is not None and p.rule not in m.approved:
                m.approved.append(p.rule)
        elif choice == "raise":
            if p.limit is None:
                raise fail("nothing to raise")
            self.limits[limit_key(p.limit["name"], p.limit.get("member"))] = data["value"]
        elif choice == "back":
            if m.status == "queued":
                m.status = "dropped"
        # "continue" and "retry": the message stays queued and is checked again.

    def _mode_reply(self, mode: ModeState, m: UserMessage, p: Pause, choice: str,
                    data: JsonDict, fail) -> None:
        """A reply at a pause of a debate, race or split that is going on."""
        if choice == "approve":
            if p.kind == "split":
                if mode.proposed is None and not data.get("parts"):
                    raise fail("there are no parts to approve")
                parts = data.get("parts") or mode.proposed or []
                mode.parts = [{"member": x["member"], "text": x["text"], "done_by": None}
                              for x in parts]
                # Absent in logs written before 2026-12-13: nothing removed.
                mode.removed = [{"member": x["member"], "text": x["text"]}
                                for x in data.get("removed") or []]
                mode.approved = True
                return
            if p.rule == "write_approval":
                self.write_approved = True
            if p.limit is not None and p.limit.get("unmeasured"):
                scope = p.limit.get("member") or "total"
                if scope not in self.unmeasured_ok:
                    self.unmeasured_ok.append(scope)
            if p.rule is not None and p.rule not in m.approved:
                m.approved.append(p.rule)
        elif choice == "raise":
            if p.limit is None:
                raise fail("nothing to raise")
            self.limits[limit_key(p.limit["name"], p.limit.get("member"))] = data["value"]
        elif choice == "back":
            mode.cancel = True
        elif choice == "pick":
            if p.kind != "race":
                raise fail("a copy is picked only at a race's choice")
            racer = self.assignments.get(data["pick"])
            if racer is None or racer.id not in mode.steps or racer.step != "racer":
                raise fail(f"{data['pick']!r} is not a copy of this race")
            mode.picked = racer.id
        elif choice == "none":
            if p.kind != "race":
                raise fail("\"none\" is a race's choice")
            mode.picked = "none"
        elif p.kind == "mode":  # "continue" and "retry": the step is tried again
            mode.retries += 1
        # "continue" or "retry" at a guard pause: the step is checked again.

    def _on_mode(self, record: LogRecord, data: JsonDict, fail) -> None:
        self._need_config(fail)
        mid = data["message_id"]
        event = data["event"]
        m = self.message(mid)
        if m is None or m.mode == "normal":
            raise fail(f"{mid!r} is not a debate, race or split")
        if event == "started":
            if m.status != "queued" or mid in self.modes:
                raise fail(f"{mid} has already started")
            if self.active_mode() is not None:
                raise fail(f"{self.active_mode().message} is still going on")
            if self.pending is not None:
                raise fail("a debate, race or split starts only when the run waits for nothing")
            m.status = "started"
            mode = ModeState(message=mid, mode=m.mode, members=list(m.members), level=m.level,
                             comparer=m.comparer, split=m.split, started_seq=record.seq)
            if m.mode == "split" and m.split == "user":
                # The user wrote the parts: approved as they are.
                mode.parts = [{"member": x["member"], "text": x["text"], "done_by": None}
                              for x in m.parts]
                mode.approved = True
            self.modes[mid] = mode
            return
        mode = self.modes.get(mid)
        if mode is None or not mode.running:
            raise fail(f"{mid} is not going on")
        if event == "verdict":
            if mode.mode != "debate" or mode.verdict is not None:
                raise fail(f"{mid} takes no verdict now")
            judge = self.assignments.get(data["assignment_id"])
            if judge is None or judge.id not in mode.steps or judge.step != "judge":
                raise fail(f"{data['assignment_id']!r} is not the judge's turn of {mid}")
            mode.verdict = {"assignment_id": judge.id, "say": data["say"],
                            "questions": copy.deepcopy(data.get("questions") or [])}
            for item in data.get("questions") or []:
                qid = f"q{len(self.questions) + 1}"
                self.questions[qid] = Question(
                    id=qid, question=item["question"], options=list(item.get("options", [])),
                    why=item.get("why"), asked_seq=record.seq)
                mode.question_ids.append(qid)
        elif event == "split_plan":
            if mode.mode != "split" or mode.approved:
                raise fail(f"{mid} takes no proposed parts now")
            turn = self.assignments.get(data["assignment_id"])
            if turn is None or turn.id not in mode.steps or turn.step != "split_plan":
                raise fail(f"{data['assignment_id']!r} is not the proposal of {mid}")
            mode.proposed = copy.deepcopy(data["parts"])
            mode.proposal_say = data.get("say") or ""
        elif event == "pick_refused":
            if mode.mode != "race" or mode.picked != data["pick"]:
                raise fail(f"{data['pick']!r} was not picked in {mid}")
            mode.refusals.append({"pick": data["pick"], "reason": data["reason"],
                                  "conflicts": copy.deepcopy(data.get("conflicts") or [])})
            mode.picked = None
        elif event == "restore_failed":
            if mode.mode != "race":
                raise fail(f"{mid} is not a race")
            mode.restore_failed[data["racer"]] = data["reason"]
        else:  # ended
            mode.status = data["outcome"]
            mode.reason = data.get("reason") or None
            mode.pick = data.get("pick")
            mode.ended_seq = record.seq
            mode.picked = None

    def _on_user_message(self, record: LogRecord, data: JsonDict, fail) -> None:
        self._need_config(fail)
        mid = data["message_id"]
        expected = f"m{len(self.messages) + 1}"
        if mid != expected:
            raise fail(f"expected message id {expected!r}, got {mid!r}")
        to = data.get("to")
        if data["mode"] != "normal":
            msg = _mode_message(mid, data, record.seq)
        else:
            msg = UserMessage(id=mid, text=data["text"], seq=record.seq, to=to,
                              level=data.get("level"), role=data.get("role"),
                              mode=data["mode"],
                              status="queued" if to is not None else "noted")
        self.messages.append(msg)
        if msg.plain or msg.mode == "split":
            # A message for the dispatcher (or a split, which it carries
            # out): from now on it decides again.
            self.direct_only = False
        if self.pending is not None and self.pending.kind == "message":
            # The run was waiting for exactly this.
            self.pending = None

    def _on_run_resumed(self, record: LogRecord, data: JsonDict, fail) -> None:
        self.resumes += 1

    def _on_run_finished(self, record: LogRecord, data: JsonDict, fail) -> None:
        if self.pending is not None:
            raise fail("cannot finish while waiting for the user")
        self.held = None
        self.end = {"status": data["status"], "say": data.get("say") or ""}
        if data.get("checks"):
            # The reviews and tests the engine recorded with the report.
            self.end["checks"] = copy.deepcopy(data["checks"])

    def _on_project_record(self, record: LogRecord, data: JsonDict, fail) -> None:
        self._need_config(fail)
        if self.project_record is not None:
            raise fail("the run already has its project record")
        if self.assignments:
            raise fail("project_record must come before any assignment")
        self.project_record = copy.deepcopy(data)

    def _on_kept(self, record: LogRecord, data: JsonDict, fail) -> None:
        """The dispatcher kept a member's reply of this run under a name."""
        self._need_config(fail)
        aid = data["assignment_id"]
        a = self.assignments.get(aid)
        if a is None or a.purpose != "work":
            raise fail(f"{aid!r} is not a member's work step")
        if not a.ok or not (a.final or "").strip():
            raise fail(f"{aid} has no final reply to keep")
        if a.member != data["member"]:
            raise fail(f"{aid} is {a.member!r}'s, not {data['member']!r}'s")
        self.kept.append({"name": data["name"], "assignment_id": aid, "member": a.member,
                          "seq": record.seq, "ts": record.ts})

    def _on_snapshot(self, record: LogRecord, data: JsonDict, fail) -> None:
        self._need_config(fail)
        of, kind = data["of"], data["kind"]
        sid = data.get("snapshot_id")
        undo = of.startswith("u")
        if self.end is not None and not undo:
            raise fail("after the run ended only an undo takes snapshots")
        if sid is not None:
            if sid in self.snapshots:
                raise fail(f"snapshot {sid!r} already exists")
            if self.snapshots_removed is not None:
                raise fail("the run's snapshots were removed")
            self.snapshots[sid] = copy.deepcopy(data)
        if undo:
            u = self.undos.get(of)
            if kind == "before":
                if u is not None:
                    raise fail(f"undo {of!r} already has its first snapshot")
                self.undos[of] = UndoState(id=of, seq=record.seq, snapshot_before=sid)
                return
            if u is None or u.done or u.snapshot_after is not None or u.snapshot_error:
                raise fail(f"no undo {of!r} is waiting for its last snapshot")
            u.snapshot_after = sid
            u.snapshot_error = data.get("error")
            u.changes = copy.deepcopy(data.get("changes"))
            return
        if kind == "before":
            if of in self.assignments:
                raise fail(f"{of} has already started")
            return
        a = self.assignments.get(of)
        if a is None or a.snapshot_before is None:
            raise fail(f"{of} has no snapshot from before it")
        if a.status == "running":
            raise fail(f"{of} is still running")
        if a.snapshot_after is not None or a.snapshot_error is not None:
            raise fail(f"{of} already has its snapshot from after it")
        a.snapshot_after = sid
        a.snapshot_error = data.get("error")
        a.snapshot_note = data.get("note")
        if sid is not None:
            a.changes = copy.deepcopy(data["changes"])
            a.git_changes = list(data["git_changes"])

    def _on_undo(self, record: LogRecord, data: JsonDict, fail) -> None:
        self._need_config(fail)
        u = self.undos.get(data["undo_id"])
        if u is None or u.done or (u.snapshot_after is None and u.snapshot_error is None):
            raise fail(f"undo {data['undo_id']!r} has no snapshots before and after it")
        if self.operation(data["target"]) is None:
            raise fail(f"{data['target']!r} is not a step that changed files")
        for op_id in data["undoes"]:
            op = self.operation(op_id)
            if op is None or op.undone_by is not None:
                raise fail(f"{op_id!r} is not a step whose changes are in place")
        for op_id in data["restores"]:
            op = self.operation(op_id)
            if op is None or op.undone_by is None:
                raise fail(f"{op_id!r} is not an undone step")
        u.done = True
        u.record_seq = record.seq
        u.target = data["target"]
        u.mode = data["mode"]
        u.undoes = list(data["undoes"])
        u.restores = list(data["restores"])
        u.overwrote = list(data["overwrote"])
        u.error = data.get("error")
        u.purpose = data.get("purpose")
        u.message = data.get("message_id")
        if u.purpose is not None:
            mode = self.modes.get(u.message or "")
            if mode is None or mode.mode != "race":
                raise fail(f"{u.message!r} is not a race")
            if u.purpose == "race_restore" and not u.error:
                mode.restores[u.target] = u.id
            elif u.purpose == "race_pick" and not u.error:
                mode.putback = u.id
        for op_id in u.undoes:
            self.operation(op_id).undone_by = u.id
        for op_id in u.restores:
            self.operation(op_id).undone_by = None
        self.operations.append(u.id)

    def _on_snapshots_removed(self, record: LogRecord, data: JsonDict, fail) -> None:
        self._need_config(fail)
        self.snapshots_removed = copy.deepcopy(data)

    # -- helpers ------------------------------------------------------------------

    def _need_config(self, fail) -> None:
        if self.config is None:
            raise fail("the run has no run_config")

    def _running(self, aid: str, fail: Callable[[str], ReplayError]) -> AssignmentState:
        a = self.assignments.get(aid)
        if a is None:
            raise fail(f"unknown assignment {aid!r}")
        if a.status != "running":
            raise fail(f"assignment {aid!r} already finished")
        return a

    def _apply_event(self, a: AssignmentState, event: AgentEvent) -> None:
        if isinstance(event, SessionEvent):
            a.session_id = event.session_id
            self.sessions[a.member] = event.session_id
        elif isinstance(event, TextEvent):
            a.text += event.text
        elif isinstance(event, StepEvent):
            a.steps.append(event.text)
        elif isinstance(event, FileEvent):
            if event.path not in a.files:
                a.files.append(event.path)
        elif isinstance(event, UsageEvent):
            a.input_tokens += event.input_tokens
            a.output_tokens += event.output_tokens
            if event.cost_usd is not None:
                a.cost_usd = (a.cost_usd or 0.0) + event.cost_usd
            if event.cache_write_tokens is not None:
                a.cache_write_tokens = (a.cache_write_tokens or 0) + event.cache_write_tokens
            if event.cache_read_tokens is not None:
                a.cache_read_tokens = (a.cache_read_tokens or 0) + event.cache_read_tokens
        elif isinstance(event, ErrorEvent):
            a.errors.append(event.payload())
        elif isinstance(event, FinalEvent):
            a.final = event.text
        elif isinstance(event, ModelEvent):
            if event.model is not None:
                a.reported_model = event.model
                a.model_reported = True
            elif a.model_reported is None:
                a.model_reported = False


def _mode_message(mid: str, data: JsonDict, seq: int) -> UserMessage:
    return UserMessage(id=mid, text=data.get("text", data.get("request", "")), seq=seq,
                       level=data.get("level"), mode=data["mode"], status="queued",
                       members=list(data.get("members") or []), comparer=data.get("comparer"),
                       split=data.get("split"), parts=copy.deepcopy(data.get("parts") or []))


def _step_members(state: "RunState", mode: ModeState, step: str) -> List[str]:
    """Who may take a step of this kind in ``mode``."""
    dispatcher = (state.config or {}).get("dispatcher")
    if step in ("judge", "split_plan"):
        return [dispatcher] if dispatcher else []
    if step == "compare":
        return [mode.comparer] if mode.comparer else []
    return list(mode.members)


def limit_key(name: str, member: Optional[str] = None) -> str:
    """Key of a raised limit in ``RunState.limits``."""
    return f"{name}:{member}" if member else name


_HANDLERS = {
    RecordType.RUN_STARTED: RunState._on_run_started,
    RecordType.ASSIGNMENT_STARTED: RunState._on_assignment_started,
    RecordType.AGENT_EVENT: RunState._on_agent_event,
    RecordType.ASSIGNMENT_FINISHED: RunState._on_assignment_finished,
    RecordType.LOG_RECOVERED: RunState._on_log_recovered,
    RecordType.RUN_CONFIG: RunState._on_run_config,
    RecordType.DECISION: RunState._on_decision,
    RecordType.GUARD: RunState._on_guard,
    RecordType.PAUSED: RunState._on_paused,
    RecordType.ANSWER: RunState._on_answer,
    RecordType.USER_REPLY: RunState._on_user_reply,
    RecordType.RUN_RESUMED: RunState._on_run_resumed,
    RecordType.RUN_FINISHED: RunState._on_run_finished,
    RecordType.PROJECT_RECORD: RunState._on_project_record,
    RecordType.SNAPSHOT: RunState._on_snapshot,
    RecordType.UNDO: RunState._on_undo,
    RecordType.SNAPSHOTS_REMOVED: RunState._on_snapshots_removed,
    RecordType.USER_MESSAGE: RunState._on_user_message,
    RecordType.MODE: RunState._on_mode,
    RecordType.KEPT: RunState._on_kept,
}
# Records that may follow run_finished: the user can still undo steps of a
# finished run and remove its snapshots.
_AFTER_END = (RecordType.LOG_RECOVERED, RecordType.SNAPSHOT, RecordType.UNDO,
              RecordType.SNAPSHOTS_REMOVED)


def replay(records: Iterable[LogRecord]) -> RunState:
    state = RunState()
    for record in records:
        state.apply(record)
    return state


def replay_file(path: str) -> RunState:
    return replay(read_log(path).records)
