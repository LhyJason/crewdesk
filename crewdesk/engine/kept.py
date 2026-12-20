"""Kept replies (DESIGN section 18, step 2).

A member's complete final reply can be kept under a name (such as "spec")
so that later runs of the same project see it:

- the dispatcher keeps one with "keep" in any of its decisions; the run's
  log then holds a ``kept`` record naming the step, its member and the name
  (a reference only: the text stays in the step's own records);
- the user keeps one, or stops keeping one, in the page or with
  ``crewdesk record``. Those are written to a small file in the data folder,
  ``kept.json`` (next to ``groups.json``), because an ended run's log is
  never written again. A user's removal hides the reply kept under that name
  at that time, whoever kept it; a later keep under the name shows again.

Nothing is copied: when a run starts, the engine finds the project's kept
replies in the logs and the file, reads each text from the log of the run it
came from and freezes what the dispatcher is shown into the new run's
``project_record`` record (``project.py``). A reply whose log is gone or
unreadable is skipped and named. "attach": ["kept:NAME"] gives a member the
full text, read again from that log (checked against the digest frozen at
the start).

This module holds the name rules, the file (read and changed under a lock,
written in one step, never written over when it cannot be read), finding
the dispatcher's keeps in a log, and reading a kept text.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from crewdesk.engine.log import LOG_SUFFIX, LogError, RunState, read_log, replay
from crewdesk.engine.runlock import RunLock
from crewdesk.protocol import (
    KEPT_NAME_MAX,
    KEPT_PREFIX,
    JsonDict,
    LogRecord,
    ProtocolError,
    RecordType,
    check_id,
    kept_name_key,
    kept_name_problem,
)

KEPT_FILE = "kept.json"
KEPT_VERSION = 1
DEFAULT_KEPT = 10  # kept replies a run's dispatcher is given (newest first)
DEFAULT_KEPT_CHARS = 1500  # characters of each the dispatcher sees
MIN_KEPT_CHARS = 200
MAX_ENTRIES = 2000  # the user's keeps, and the user's removals, in the file
LOCK_NAME = "_kept"  # locks/_kept.lock; never a run id (those start with a letter or digit)
LOCK_WAIT = 2.0  # seconds to wait for another process that is changing the file
PREVIEW_CHARS = 400  # the start of a kept reply in lists
_KEPT_MARK = b'"type":"kept"'  # how a kept record looks in a log line


class Refused(Exception):
    """A keep or removal that is not made; the server answers ``status``
    with ``code`` (the command line prints the message)."""

    def __init__(self, status: int, code: str, message: str,
                 extra: Optional[JsonDict] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = extra or {}


def kept_file(runs_dir: str) -> str:
    """The file next to the runs folder (the data folder)."""
    return os.path.join(os.path.dirname(os.path.abspath(runs_dir)), KEPT_FILE)


def now_ts() -> str:
    """A timestamp in the form the run logs use."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def when(ts: str) -> datetime:
    """A stored timestamp as an aware datetime (the oldest time if broken)."""
    try:
        out = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    return out if out.tzinfo is not None else out.replace(tzinfo=timezone.utc)


def clean_name(value: Any) -> str:
    """A name the user typed, trimmed; Refused when it cannot be used."""
    if not isinstance(value, str):
        raise Refused(400, "bad_request", "\"name\" must be a string")
    name = value.strip()
    problem = kept_name_problem(name)
    if problem is not None:
        raise Refused(400, "bad_name", problem[0].upper() + problem[1:] + ".")
    return name


def attach_name(item: str) -> Optional[str]:
    """The name in an "attach" item "kept:NAME", or None for a step id."""
    if item.startswith(KEPT_PREFIX):
        return item[len(KEPT_PREFIX):].strip()
    return None


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Which step of a run may be kept, and its text


def reply_problem(state: RunState, step: str) -> Optional[str]:
    """Why the reply of ``step`` in ``state``'s run cannot be kept, or None
    when it is a member's work step that finished with a non-empty reply."""
    a = state.assignments.get(step)
    if a is None:
        return f"there is no step {step!r} in run {state.run_id}"
    if a.purpose != "work":
        return f"{step} is a dispatcher turn, not a member's work"
    if a.status == "running":
        return f"{step} by {a.member!r} has not finished yet"
    if not a.ok:
        return f"{step} by {a.member!r} failed, so it has no final reply"
    if not (a.final or "").strip():
        return f"{step} by {a.member!r} finished with an empty reply"
    return None


def keepable(state: RunState) -> List[str]:
    """The steps of a run whose reply may be kept."""
    return [a.id for a in state.work() if reply_problem(state, a.id) is None]


def latest_in_run(state: RunState, name: str) -> Optional[JsonDict]:
    """The latest ``kept`` record of this run under ``name`` (any case)."""
    key = kept_name_key(name)
    for k in reversed(state.kept):
        if kept_name_key(k["name"]) == key:
            return k
    return None


def kept_in_record(state: RunState, name: str) -> Optional[JsonDict]:
    """The kept reply under ``name`` frozen into the run's project record
    (given to its dispatcher), or None."""
    key = kept_name_key(name)
    for k in (state.project_record or {}).get("kept") or []:
        if kept_name_key(k["name"]) == key:
            return k
    return None


def left_out_of_record(state: RunState, name: str) -> Optional[JsonDict]:
    key = kept_name_key(name)
    for k in (state.project_record or {}).get("kept_left_out") or []:
        if kept_name_key(k["name"]) == key:
            return k
    return None


def attachable_names(state: RunState) -> List[str]:
    """The names a member may be given with "kept:NAME" in this run: kept in
    this run, then those of the project record (newest first), once each."""
    out: List[str] = []
    seen = set()
    for k in list(reversed(state.kept)) + list((state.project_record or {}).get("kept") or []):
        key = kept_name_key(k["name"])
        if key not in seen:
            seen.add(key)
            out.append(k["name"])
    return out


class ReplyReader:
    """Reads the final reply of a step from a run's log, replaying each log
    once (a run may hold several kept replies)."""

    def __init__(self, runs_dir: str) -> None:
        self.runs_dir = runs_dir
        self._states: Dict[str, Tuple[Optional[RunState], Optional[str]]] = {}

    def state(self, run_id: str) -> Tuple[Optional[RunState], Optional[str]]:
        if run_id not in self._states:
            self._states[run_id] = self._load(run_id)
        return self._states[run_id]

    def _load(self, run_id: str) -> Tuple[Optional[RunState], Optional[str]]:
        try:
            check_id(run_id, "run id")
        except ProtocolError:
            return None, f"{run_id!r} is not a run id"
        path = os.path.join(self.runs_dir, run_id + LOG_SUFFIX)
        if not os.path.exists(path):
            return None, f"the log of run {run_id} is gone"
        try:
            return replay(read_log(path).records), None
        except (LogError, OSError, ProtocolError, KeyError, TypeError, ValueError) as exc:
            why = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            return None, f"the log of run {run_id} cannot be read ({why.replace(path, run_id)})"

    def reply(self, run_id: str, step: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """(member, text, problem): the step's member and complete reply, or
        why it cannot be had."""
        state, problem = self.state(run_id)
        if state is None:
            return None, None, problem
        problem = reply_problem(state, step)
        if problem is not None:
            return None, None, problem
        a = state.assignments[step]
        return a.member, a.final, None


# ---------------------------------------------------------------------------
# The dispatcher's keeps, found in a log


@dataclass
class Kept:
    """A kept reply: where it comes from, when, by whom; filled in with its
    member and text when read (or the problem)."""

    name: str
    run_id: str
    step: str
    at: str
    by: str  # dispatcher | user
    member: Optional[str] = None
    text: Optional[str] = None
    problem: Optional[str] = None

    @property
    def key(self) -> str:
        return kept_name_key(self.name)

    def ref(self) -> JsonDict:
        return {"name": self.name, "run_id": self.run_id, "step": self.step, "at": self.at,
                "by": self.by}


_SCAN_CACHE: Dict[str, Tuple[int, int, List[Kept]]] = {}
_SCAN_LOCK = threading.Lock()
_SCAN_CACHE_MAX = 4000


def log_keeps(path: str, run_id: str) -> List[Kept]:
    """The dispatcher's keeps recorded in one log, oldest first. Lines are
    only parsed when they look like a kept record, so a log without any is
    read once and nothing else. A line that cannot be read is passed over
    (the record itself names unreadable logs). Remembered while the file's
    size and time stay the same."""
    try:
        st = os.stat(path)
    except OSError:
        return []
    with _SCAN_LOCK:
        hit = _SCAN_CACHE.get(path)
        if hit is not None and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
            return [copy.copy(k) for k in hit[2]]
    try:
        with open(path, "rb") as f:
            blob = f.read()
    except OSError:
        return []
    out: List[Kept] = []
    if _KEPT_MARK in blob:
        for raw in blob.split(b"\n"):
            if _KEPT_MARK not in raw:
                continue
            try:
                record = LogRecord.from_json(json.loads(raw.decode("utf-8")))
            except (UnicodeDecodeError, ValueError):
                continue
            if record.type != RecordType.KEPT:
                continue
            d = record.data
            out.append(Kept(name=d["name"], run_id=run_id, step=d["assignment_id"], at=record.ts,
                            by="dispatcher", member=d["member"]))
    with _SCAN_LOCK:
        if len(_SCAN_CACHE) >= _SCAN_CACHE_MAX:
            _SCAN_CACHE.clear()
        _SCAN_CACHE[path] = (st.st_size, st.st_mtime_ns, out)
    return [copy.copy(k) for k in out]


# ---------------------------------------------------------------------------
# The file of the user's keeps and removals


_ENTRY_FIELDS = {"name", "run_id", "step", "at", "project_id", "workdir"}


@dataclass
class Entry:
    """A keep or a removal made by the user. ``run_id`` and ``step`` name the
    reply (for a removal: the one shown when it was removed); ``project_id``
    and ``workdir`` are the run's project as recorded when this was made,
    so the entry can still be placed when that run's log is gone."""

    name: str
    run_id: str
    step: str
    at: str
    project_id: Optional[str]
    workdir: str

    @property
    def key(self) -> str:
        return kept_name_key(self.name)

    def to_json(self) -> JsonDict:
        return {"name": self.name, "run_id": self.run_id, "step": self.step, "at": self.at,
                "project_id": self.project_id, "workdir": self.workdir}


@dataclass
class KeptData:
    """The file's content."""

    kept: List[Entry] = field(default_factory=list)
    removed: List[Entry] = field(default_factory=list)

    def to_json(self) -> JsonDict:
        return {"version": KEPT_VERSION, "kept": [e.to_json() for e in self.kept],
                "removed": [e.to_json() for e in self.removed]}


def _entry(obj: Any, where: str) -> Entry:
    if not isinstance(obj, dict) or set(obj) != _ENTRY_FIELDS:
        raise ValueError(f"{where}: not an object with exactly "
                         + ", ".join(sorted(_ENTRY_FIELDS)))
    problem = kept_name_problem(obj["name"])
    if problem is not None:
        raise ValueError(f"{where}.name: {problem}")
    try:
        check_id(obj["run_id"], "run_id")
    except ProtocolError as exc:
        raise ValueError(f"{where}.{exc}") from None
    if not isinstance(obj["step"], str) or not obj["step"].strip():
        raise ValueError(f"{where}.step: not a step id")
    if not isinstance(obj["at"], str):
        raise ValueError(f"{where}.at: not a timestamp")
    try:
        datetime.fromisoformat(obj["at"])
    except ValueError:
        raise ValueError(f"{where}.at: not a timestamp") from None
    pid = obj["project_id"]
    if pid is not None and (not isinstance(pid, str) or len(pid) != 32
                            or any(c not in "0123456789abcdef" for c in pid)):
        raise ValueError(f"{where}.project_id: not a project id")
    if not isinstance(obj["workdir"], str) or not os.path.isabs(obj["workdir"]):
        raise ValueError(f"{where}.workdir: not an absolute folder path")
    return Entry(**{k: obj[k] for k in _ENTRY_FIELDS})


def parse(obj: Any) -> KeptData:
    """The file's content checked; ValueError says what is wrong. Like
    ``groups.json``, anything unexpected makes the file unusable."""
    if not isinstance(obj, dict):
        raise ValueError("the file: it is not a JSON object")
    unknown = sorted(set(obj) - {"version", "kept", "removed"})
    if unknown:
        raise ValueError("the file: unknown field(s) " + ", ".join(unknown))
    if obj.get("version") != KEPT_VERSION:
        raise ValueError(f"version: expected {KEPT_VERSION}, got {obj.get('version')!r} "
                         "(written by another version of CrewDesk?)")
    out = KeptData()
    for key in ("kept", "removed"):
        items = obj.get(key, [])
        if not isinstance(items, list):
            raise ValueError(f"{key}: not a list")
        if len(items) > MAX_ENTRIES:
            raise ValueError(f"{key}: more than {MAX_ENTRIES} entries")
        getattr(out, key).extend(_entry(item, f"{key}[{i}]") for i, item in enumerate(items))
    return out


def load(path: str) -> Tuple[Optional[KeptData], Optional[str]]:
    """(data, problem): empty data when there is no file yet; None and why
    when the file exists but cannot be used."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return KeptData(), None
    except OSError as exc:
        return None, f"cannot read it: {exc.strerror or exc}"
    try:
        return parse(json.loads(raw.decode("utf-8"))), None
    except UnicodeDecodeError as exc:
        return None, f"not UTF-8 text ({exc})"
    except ValueError as exc:
        return None, str(exc)


def write(path: str, data: KeptData) -> None:
    """Write the whole file in one step: a temporary file in the same
    folder, flushed to disk, then renamed over the old one."""
    text = json.dumps(data.to_json(), ensure_ascii=False, indent=2) + "\n"
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows refuses while another process has the file open
                # for a moment (a reader, a virus scanner): try again shortly.
                if attempt == 19:
                    raise
                time.sleep(0.05)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class KeptStore:
    """The file, read and changed under a lock (in this process, and
    ``locks/_kept.lock`` against other processes on the same data folder)."""

    _locks: Dict[str, threading.Lock] = {}
    _locks_guard = threading.Lock()

    def __init__(self, runs_dir: str) -> None:
        self.runs_dir = runs_dir
        self.path = kept_file(runs_dir)
        with KeptStore._locks_guard:
            self._lock = KeptStore._locks.setdefault(self.path, threading.Lock())

    def read(self) -> Tuple[Optional[KeptData], Optional[str]]:
        with self._lock:  # never read while this process replaces the file
            return load(self.path)

    def change(self, operation: Callable[[KeptData], Any]) -> Any:
        """Apply ``operation`` to the file as it is now and write the result
        (only when something changed); return what it returned. Refused when
        the file cannot be used: it is never written over."""
        with self._lock:
            lock = RunLock(self.runs_dir, LOCK_NAME)
            deadline = time.monotonic() + LOCK_WAIT
            while not lock.acquire():
                if time.monotonic() >= deadline:
                    raise Refused(409, "busy", "Another CrewDesk process is changing the kept "
                                               f"replies ({self.path}); try again.")
                time.sleep(0.05)
            try:
                data, problem = load(self.path)
                if data is None:
                    raise Refused(409, "kept_unreadable", unreadable_text(self.path, problem))
                before = data.to_json()
                result = operation(data)
                if data.to_json() != before:
                    write(self.path, data)
                return result
            finally:
                lock.release()


def unreadable_text(path: str, problem: Optional[str]) -> str:
    return (f"{path} cannot be used ({problem}). It was left as it is; fix it or remove it (the "
            "replies you kept or removed are lost then). Until then no kept reply is given to a "
            "dispatcher, and none can be kept or removed here.")


__all__ = [
    "DEFAULT_KEPT", "DEFAULT_KEPT_CHARS", "Entry", "KEPT_FILE", "KEPT_NAME_MAX", "Kept",
    "KeptData", "KeptStore", "MAX_ENTRIES", "MIN_KEPT_CHARS", "PREVIEW_CHARS", "Refused",
    "ReplyReader", "attach_name", "attachable_names", "clean_name", "digest", "keepable",
    "kept_file", "kept_in_record", "latest_in_run", "left_out_of_record", "load", "log_keeps",
    "now_ts", "parse", "reply_problem", "unreadable_text", "when", "write",
]
