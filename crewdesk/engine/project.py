"""The project record (DESIGN section 18, step 1).

When a run starts, the engine works out which project the folder belongs to,
reads the logs of earlier runs of that project and records what each one did:
the request, every question the user answered (question and answer word for
word), the files changed, the dispatcher's final report and how the run
ended. No AI is involved and nothing is written into the user's files. The
record is not kept in a file of its own: it is computed from the logs in the
app data folder and written into the new run's log (record
``project_record``), so the run's prompt is rebuilt from its own log alone
and stays the same after a resume, whatever happens to other logs later.

Which project a folder belongs to:

- In a git repository, a random id in ``<common git dir>/crewdesk-project-id``
  (not in the work tree, never tracked, not shown by ``git status``). It is
  written at the first run there. Runs with the same id are the same project,
  so renaming or moving the folder keeps the history, linked worktrees of one
  repository share it (the common git dir), and a clone is a new project.
- Logs written before ids existed have none, only the folder path in
  ``run_config``. Such a log belongs to a project if it ran in a folder where
  that project has been seen: the current folder, or the folder of any run
  that recorded the project's id.
- Outside a git repository (or when the id cannot be read or written), runs
  are matched by folder path, and the record says so.

Reading the id needs no git process: the ``.git`` file or folder and the
``commondir`` file are read directly. Writing a new id is done only after git
(run through ``gitsafe``) confirms the same common git dir.

Step 2 (``kept.py``): the record also lists the project's kept
replies, newest first: members' complete replies kept under a name by a
dispatcher ("keep") or by the user. A later keep under the same name wins;
a removal by the user hides the one kept at that time. At most
``project_record_kept`` (default 10) are given to the dispatcher, each
shortened to ``project_record_kept_chars`` (default 1500); the rest are
named as left out. A kept reply whose log is gone or unreadable is skipped
and named. Records of projects without kept replies are as in step 1.
"""

from __future__ import annotations

import copy
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from crewdesk.engine.gitsafe import GitError, run_git
from crewdesk.engine.guards import end_checks, fact_text, uncovered_writes
from crewdesk.engine.kept import (
    DEFAULT_KEPT,
    DEFAULT_KEPT_CHARS,
    MAX_ENTRIES,
    PREVIEW_CHARS,
    Entry,
    Kept,
    KeptData,
    KeptStore,
    Refused,
    ReplyReader,
    clean_name,
    digest,
    kept_file,
    log_keeps,
    now_ts,
    reply_problem,
)
from crewdesk.engine.kept import load as load_kept
from crewdesk.engine.kept import when as kept_when
from crewdesk.engine.log import LOG_SUFFIX, LogError, RunState, read_log, replay, scrub
from crewdesk.protocol import (
    JsonDict,
    LogRecord,
    ProtocolError,
    RecordType,
    RunConfig,
    check_id,
    kept_name_key,
)

ID_FILE = "crewdesk-project-id"
PROJECT_ID = re.compile(r"^[0-9a-f]{32}$")
DEFAULT_RECORD_RUNS = 5  # earlier runs shown in full; older ones get one line
ONE_LINE_CHARS = 120  # a one-line entry keeps this much of the request
_HEAD_LINES = 3  # run_started, run_config, project_record
_TAIL_BYTES = 256 * 1024
_ID_MAX_BYTES = 256


# ---------------------------------------------------------------------------
# Finding the git folders without running git


@dataclass(frozen=True)
class GitDirs:
    top: str  # the folder that holds .git
    git_dir: str  # .git, or the worktree's own folder for a linked worktree
    common_dir: str  # shared by all worktrees of the repository


def git_ceilings() -> Set[str]:
    """The folders named in ``GIT_CEILING_DIRECTORIES``, as path keys."""
    out = set()
    for item in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep):
        if item and os.path.isabs(item):
            out.add(path_key(os.path.realpath(item)))
    return out


def _is_git_dir(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "HEAD"))


def _read_small(path: str, limit: int = 4096) -> str:
    with open(path, "rb") as f:
        return f.read(limit).decode("utf-8")


def find_git_dirs(path: str) -> Optional[GitDirs]:
    """The git folders of the repository ``path`` is in, read from the files
    git keeps for this (``.git``, a ``.git`` file's ``gitdir:`` line, a
    worktree's ``commondir``). None outside a repository or for a layout this
    does not recognise. Honours ``GIT_CEILING_DIRECTORIES`` like git."""
    ceilings = git_ceilings()
    current = os.path.realpath(path)
    while True:
        dot_git = os.path.join(current, ".git")
        if os.path.isdir(dot_git):
            git_dir: Optional[str] = dot_git
        elif os.path.isfile(dot_git):
            try:
                text = _read_small(dot_git).strip()
            except (OSError, UnicodeDecodeError):
                return None
            if not text.startswith("gitdir:"):
                return None
            git_dir = os.path.normpath(os.path.join(current, text[len("gitdir:"):].strip()))
        else:
            git_dir = None
        if git_dir is not None:
            if not _is_git_dir(git_dir):
                return None
            common = git_dir
            commondir_file = os.path.join(git_dir, "commondir")
            if os.path.isfile(commondir_file):
                try:
                    common = os.path.normpath(os.path.join(git_dir,
                                                           _read_small(commondir_file).strip()))
                except (OSError, UnicodeDecodeError):
                    return None
            if not os.path.isdir(os.path.join(common, "objects")):
                return None
            return GitDirs(top=current, git_dir=os.path.realpath(git_dir),
                           common_dir=os.path.realpath(common))
        parent = os.path.dirname(current)
        if parent == current or path_key(parent) in ceilings:
            return None
        current = parent


def path_key(path: str) -> str:
    """How folder paths are compared."""
    return os.path.normcase(os.path.normpath(path))


# ---------------------------------------------------------------------------
# The project id


@dataclass(frozen=True)
class ProjectIdentity:
    workdir: str
    id: Optional[str]  # None: runs are matched by folder path
    note: str  # how the project was identified, for the user
    created: bool = False

    @property
    def match(self) -> str:
        return "id" if self.id else "path"

    def to_json(self) -> JsonDict:
        return {"id": self.id, "match": self.match, "note": self.note, "created": self.created}


def read_project_id(common_dir: str) -> Tuple[Optional[str], Optional[str]]:
    """(id, problem): the id stored in ``common_dir``; both None when there is
    none yet; a problem when the file exists but is not a valid id."""
    path = os.path.join(common_dir, ID_FILE)
    if not os.path.lexists(path):
        return None, None
    try:
        if not os.path.isfile(path) or os.path.islink(path):
            return None, "it is not a regular file"
        with open(path, "rb") as f:
            raw = f.read(_ID_MAX_BYTES + 1)
    except OSError as exc:
        return None, f"cannot read it: {exc.strerror or exc}"
    text = raw.decode("ascii", errors="replace").strip()
    if len(raw) > _ID_MAX_BYTES or not PROJECT_ID.match(text):
        return None, "it does not hold a CrewDesk project id"
    return text, None


def _write_project_id(common_dir: str) -> str:
    """Create the id file without ever replacing an existing one; return the
    id now in the file (another run may have written it first)."""
    path = os.path.join(common_dir, ID_FILE)
    new_id = uuid.uuid4().hex
    tmp = os.path.join(common_dir, f"{ID_FILE}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp, "x", encoding="ascii", newline="\n") as f:
        f.write(new_id + "\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        try:
            os.link(tmp, path)  # fails if the file exists, even as a dangling link
        except FileExistsError:
            pass
        except OSError:
            # No hard links on this file system: exclusive create instead.
            try:
                with open(path, "x", encoding="ascii", newline="\n") as f:
                    f.write(new_id + "\n")
            except FileExistsError:
                pass
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    found, problem = read_project_id(common_dir)
    if found is None:
        raise OSError(problem or "the id file was not written")
    return found


def _git_common_dir(workdir: str) -> str:
    """The common git dir as git itself sees it, run safely."""
    result = run_git(["rev-parse", "--git-common-dir"], workdir)
    if not result.ok:
        message = result.error_text().splitlines()
        raise GitError(message[0] if message else f"exit code {result.code}")
    return os.path.realpath(os.path.join(workdir, result.text().strip()))


def identify(workdir: str, *, create: bool) -> ProjectIdentity:
    """Which project ``workdir`` is. With ``create``, a repository without an
    id gets one (only a starting run does this; showing the record never
    writes anything)."""
    workdir = os.path.realpath(workdir)
    dirs = find_git_dirs(workdir)
    by_path = "earlier runs are matched by the folder path"
    if dirs is None:
        return ProjectIdentity(workdir, None, f"not inside a git repository; {by_path}")
    id_file = os.path.join(dirs.common_dir, ID_FILE)
    found, problem = read_project_id(dirs.common_dir)
    if found:
        return ProjectIdentity(workdir, found, f"project id read from {id_file}")
    if problem:
        return ProjectIdentity(workdir, None, f"{id_file} was left as it is because {problem}; "
                                              f"{by_path}")
    if not create:
        return ProjectIdentity(workdir, None, f"this repository has no project id yet (the "
                                              f"first run writes one to {id_file}); {by_path}")
    try:
        seen_by_git = _git_common_dir(workdir)
    except GitError as exc:
        return ProjectIdentity(workdir, None, f"no project id written: git could not confirm "
                                              f"the repository ({exc}); {by_path}")
    if path_key(seen_by_git) != path_key(dirs.common_dir):
        return ProjectIdentity(workdir, None, f"no project id written: git places the "
                                              f"repository at {seen_by_git}, not "
                                              f"{dirs.common_dir}; {by_path}")
    try:
        new_id = _write_project_id(dirs.common_dir)
    except OSError as exc:
        return ProjectIdentity(workdir, None, f"no project id written to {id_file} "
                                              f"({exc.strerror or exc}); {by_path}")
    return ProjectIdentity(workdir, new_id, f"new project id written to {id_file}", created=True)


# ---------------------------------------------------------------------------
# Scanning the logs of earlier runs


@dataclass
class RunHead:
    """What the first records of a log say: enough to match it to a project."""

    run_id: str
    path: str
    started: str  # UTC timestamp of run_started
    request: str
    workdir: str
    project_id: Optional[str]


@dataclass
class Scan:
    heads: List[RunHead] = field(default_factory=list)
    skipped: List[JsonDict] = field(default_factory=list)  # {"file", "reason"}
    other: int = 0  # logs that are not dispatch runs (no run_config)


def _parse_line(raw: bytes, where: str, seq: int) -> LogRecord:
    try:
        record = LogRecord.from_json(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, ValueError) as exc:
        raise LogError(f"{where}: line {seq} is not a valid record ({exc})") from None
    if record.seq != seq:
        raise LogError(f"{where}: line {seq} has seq {record.seq}")
    return record


def read_head(path: str) -> Optional[RunHead]:
    """The head of one log; None for a log that is not a dispatch run.
    Raises LogError (or OSError) for a log that cannot be used."""
    name = os.path.basename(path)
    records: List[LogRecord] = []
    with open(path, "rb") as f:
        for seq in range(1, _HEAD_LINES + 1):
            raw = f.readline()
            if not raw.endswith(b"\n"):
                if seq == 1:
                    raise LogError("the log is empty or its first line is half-written")
                break
            records.append(_parse_line(raw, name, seq))
    first = records[0]
    if first.type != RecordType.RUN_STARTED:
        raise LogError("the first record is not run_started")
    if len(records) < 2 or records[1].type != RecordType.RUN_CONFIG:
        if len(records) < 2:
            raise LogError("the log ends before its run_config record (half-written)")
        return None
    project_id = None
    if len(records) > 2 and records[2].type == RecordType.PROJECT_RECORD:
        project_id = records[2].data["project"]["id"]
    return RunHead(run_id=first.data["run_id"], path=path, started=first.ts,
                   request=first.data["request"], workdir=records[1].data["workdir"],
                   project_id=project_id)


def scan_runs(runs_dir: str, exclude: Sequence[str] = ()) -> Scan:
    scan = Scan()
    try:
        names = sorted(n for n in os.listdir(runs_dir) if n.endswith(LOG_SUFFIX))
    except FileNotFoundError:
        return scan
    except OSError as exc:
        scan.skipped.append({"file": runs_dir, "reason": f"cannot list the folder: {exc}"})
        return scan
    for name in names:
        if name[: -len(LOG_SUFFIX)] in exclude:
            continue
        path = os.path.join(runs_dir, name)
        try:
            head = read_head(path)
        except (LogError, OSError, ProtocolError, KeyError, TypeError) as exc:
            scan.skipped.append({"file": name, "reason": _reason(exc)})
            continue
        if head is None:
            scan.other += 1
        elif head.run_id != name[: -len(LOG_SUFFIX)]:
            scan.skipped.append({"file": name, "reason": f"it names itself {head.run_id!r}"})
        else:
            scan.heads.append(head)
    return scan


def _reason(exc: BaseException) -> str:
    if isinstance(exc, OSError):
        return f"cannot read it: {exc.strerror or exc}"
    return str(exc) or type(exc).__name__


def same_project(identity: ProjectIdentity, heads: Sequence[RunHead]) -> List[RunHead]:
    """The earlier runs of ``identity``'s project, oldest first."""
    here = path_key(identity.workdir)
    if identity.id is None:
        chosen = [h for h in heads if path_key(h.workdir) == here]
    else:
        # Folders this project has been seen in: id-less logs (written before
        # ids existed, or outside git) there belong to it.
        seen = {here} | {path_key(h.workdir) for h in heads if h.project_id == identity.id}
        chosen = [h for h in heads if h.project_id == identity.id
                  or (h.project_id is None and path_key(h.workdir) in seen)]
    return sorted(chosen, key=lambda h: (h.started, h.run_id))


# ---------------------------------------------------------------------------
# One run's entry


def run_entry(state: RunState) -> JsonDict:
    """What one finished, stopped or unfinished run did, from its replay."""
    answers = [{"id": q.id, "question": q.question, "answer": q.answer}
               for q in state.questions.values() if not q.open]
    unanswered = [{"id": q.id, "question": q.question} for q in state.open_questions()]
    files: List[str] = []
    unreported = 0
    undone: List[JsonDict] = []
    for a in state.work():
        if a.undone_by is not None:
            undone.append({"assignment": a.id, "member": a.member, "by": a.undone_by,
                           "files": a.changed_files})
            continue
        for path in a.changed_files:
            if path not in files:
                files.append(path)
        if a.writes and not a.files and a.changes is None:
            unreported += 1
    unreviewed: List[JsonDict] = []
    if state.config is not None:
        try:
            config = RunConfig.from_json(state.config)
        except ProtocolError:
            config = None
        if config is not None:
            unreviewed = [{"assignment": w.id, "member": w.member, "files": w.changed_files}
                          for w in uncovered_writes(state, config)]
    status = state.status
    entry: JsonDict = {
        "run_id": state.run_id, "started": "", "workdir": state.workdir or "",
        "request": state.request or "", "end": status if status != "running" else "unfinished",
        "answers": answers, "unanswered": unanswered, "files": files,
        "unreported_writes": unreported, "unreviewed": unreviewed,
    }
    if state.end is not None and state.end.get("say"):
        entry["report" if status == "finished" else "stop_note"] = state.end["say"]
    if state.end is not None:
        facts = end_checks(state)
        if facts:
            # Kept next to the report (or stop note), so later runs see what
            # the log says about reviews and tests, not only the report words.
            entry["checks"] = copy.deepcopy(facts)
    if state.pending is not None:
        entry["waiting_for"] = state.pending.reason
    if undone:
        entry["undone"] = undone
    return entry


def _tail_status(path: str) -> str:
    """finished / stopped / unfinished from the last records of a log, or
    unknown when they cannot be read."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - _TAIL_BYTES))
            blob = f.read()
    except OSError:
        return "unknown"
    lines = blob[: blob.rfind(b"\n") + 1].split(b"\n")[:-1]
    if size > _TAIL_BYTES and lines:
        lines = lines[1:]  # the first one may be cut
    for raw in reversed(lines):
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "unknown"
        kind = obj.get("type") if isinstance(obj, dict) else None
        if kind == RecordType.LOG_RECOVERED:
            continue
        if kind == RecordType.RUN_FINISHED:
            status = (obj.get("data") or {}).get("status")
            return status if status in ("finished", "stopped") else "unknown"
        return "unfinished"
    return "unknown"


def one_line(head: RunHead, end: str) -> JsonDict:
    request = " ".join((head.request or "").split())
    if len(request) > ONE_LINE_CHARS:
        request = request[: ONE_LINE_CHARS - 3] + "..."
    return {"run_id": head.run_id, "started": head.started, "request": request, "end": end}


# ---------------------------------------------------------------------------
# The record


# ---------------------------------------------------------------------------
# Kept replies (step 2)


@dataclass
class KeptFound:
    """The project's kept replies in force, newest first (not read yet), or
    why the user's file of keeps and removals cannot be used (then none)."""

    active: List[Kept]
    problem: Optional[str]
    file: str


def _belongs(entry: Entry, identity: ProjectIdentity, matched_ids: Set[str],
             readable_ids: Set[str], seen_folders: Set[str]) -> bool:
    """Whether a keep or removal of the user is about this project: its run
    is one of the project's; or that run's log is gone or unreadable and the
    entry was made for this project (same id, or a folder it ran in)."""
    if entry.run_id in matched_ids:
        return True
    if entry.run_id in readable_ids:
        return False
    if identity.id is not None and entry.project_id == identity.id:
        return True
    return path_key(entry.workdir) in seen_folders


def find_kept(runs_dir: str, identity: ProjectIdentity, heads: Sequence[RunHead],
              matched: Sequence[RunHead], data: Optional[KeptData] = None) -> KeptFound:
    """Which kept replies are in force for the project: the dispatchers'
    keeps in the logs of its runs (``matched``) and the user's keeps in the
    file; for each name the latest keep, unless the user removed that name
    at the same time or later. ``heads`` are all readable runs."""
    path = kept_file(runs_dir)
    problem = None
    if data is None:
        data, problem = load_kept(path)
    if data is None:
        return KeptFound([], problem, path)
    matched_ids = {h.run_id for h in matched}
    readable = {h.run_id for h in heads}
    seen = {path_key(identity.workdir)} | {path_key(h.workdir) for h in matched}
    candidates: List[Kept] = []
    for h in matched:
        candidates.extend(log_keeps(h.path, h.run_id))
    for e in data.kept:
        if _belongs(e, identity, matched_ids, readable, seen):
            candidates.append(Kept(name=e.name, run_id=e.run_id, step=e.step, at=e.at, by="user"))
    removals = [e for e in data.removed if _belongs(e, identity, matched_ids, readable, seen)]
    latest: Dict[str, Kept] = {}
    for c in sorted(candidates, key=lambda c: kept_when(c.at)):  # stable: file order on ties
        latest[c.key] = c
    active = [c for c in latest.values()
              if not any(r.key == c.key and kept_when(r.at) >= kept_when(c.at) for r in removals)]
    active.sort(key=lambda c: kept_when(c.at), reverse=True)
    return KeptFound(active, None, path)


def _kept_part(runs_dir: str, found: KeptFound, limit: int, chars: int,
               full: bool) -> Tuple[JsonDict, List[JsonDict]]:
    """(fields of the record, skipped notes): the newest ``limit`` kept
    replies that can be read, each shortened to ``chars`` (unless ``full``);
    those over the limit by reference only; unreadable ones skipped (the
    next older one takes the place)."""
    if found.problem is not None:
        return {}, [{"file": os.path.basename(found.file),
                     "reason": f"cannot be used ({found.problem}); no kept reply is given until "
                               "it is fixed or removed"}]
    if not found.active:
        return {}, []
    reader = ReplyReader(runs_dir)
    given: List[JsonDict] = []
    left: List[JsonDict] = []
    skipped: List[JsonDict] = []
    for c in found.active:
        if len(given) >= limit:
            left.append(c.ref())
            continue
        member, text, problem = reader.reply(c.run_id, c.step)
        if problem is not None or member is None or text is None:
            skipped.append({"file": c.run_id + LOG_SUFFIX, "kept": c.name,
                            "reason": f"kept reply {c.name!r} ({c.step}): {problem}"})
            continue
        cut = not full and len(text) > chars
        given.append(dict(c.ref(), member=member, chars=len(text), sha256=digest(text),
                          text=text[:chars] if cut else text, cut=cut))
    out: JsonDict = {"kept": given, "kept_limit": limit, "kept_chars": chars}
    if left:
        out["kept_left_out"] = left
    return out, skipped


def build_record(runs_dir: str, identity: ProjectIdentity, full_runs: int = DEFAULT_RECORD_RUNS,
                 *, exclude: Sequence[str] = (), all_full: bool = False,
                 kept_limit: int = DEFAULT_KEPT, kept_chars: int = DEFAULT_KEPT_CHARS) -> JsonDict:
    """The project record as written into a new run's log (``project_record``
    data): the identity, the most recent ``full_runs`` earlier runs in full,
    older ones one line each, the project's kept replies (step 2; only when
    it has some) and the logs that had to be skipped. A log that cannot be
    read is skipped and named, never fatal. Scrubbed of secrets."""
    scan = scan_runs(runs_dir, exclude)
    skipped = list(scan.skipped)
    runs: List[JsonDict] = []
    older: List[JsonDict] = []
    matched = same_project(identity, scan.heads)
    # Newest first: replay until enough full entries; a log that fails to
    # replay is skipped and the next older one takes its place.
    remaining = list(reversed(matched))
    while remaining and (all_full or len(runs) < full_runs):
        head = remaining.pop(0)
        try:
            state = replay(read_log(head.path).records)
            entry = run_entry(state)
        except (LogError, OSError, ProtocolError, KeyError, TypeError, ValueError) as exc:
            name = os.path.basename(head.path)
            skipped.append({"file": name, "reason": _reason(exc).replace(head.path, name)})
            continue
        entry["started"] = head.started
        runs.append(entry)
    for head in remaining:
        older.append(one_line(head, _tail_status(head.path)))
    runs.reverse()
    older.reverse()
    kept, kept_skipped = _kept_part(runs_dir, find_kept(runs_dir, identity, scan.heads, matched),
                                    kept_limit, kept_chars, all_full)
    record: JsonDict = {"project": identity.to_json(), "workdir": identity.workdir,
                        "full_runs": full_runs, "runs": runs, "older": older,
                        "skipped": skipped + kept_skipped}
    record.update(kept)
    return scrub(record)


def start_record(runs_dir: str, workdir: str, full_runs: int, run_id: str, *,
                 kept_limit: int = DEFAULT_KEPT,
                 kept_chars: int = DEFAULT_KEPT_CHARS) -> JsonDict:
    """The record for a run that is about to start (``run_id``, not part of
    its own record). Writes the project id at the first run in a repository."""
    identity = identify(workdir, create=True)
    return build_record(runs_dir, identity, full_runs, exclude=(run_id,),
                        kept_limit=kept_limit, kept_chars=kept_chars)


# ---------------------------------------------------------------------------
# Showing the record


def when(ts: str) -> str:
    """'2026-12-06 12:52 UTC' from a stored UTC timestamp."""
    return (ts[:10] + " " + ts[11:16] + " UTC") if len(ts) >= 16 else ts


_END_TEXT = {
    "finished": "finished",
    "stopped": "ended by the user",
    "waiting": "unfinished: still paused, waiting for the user",
    "unfinished": "unfinished: interrupted or still running",
    "unknown": "end not known (the end of its log could not be read)",
}


def end_text(entry: JsonDict) -> str:
    text = _END_TEXT.get(entry["end"], entry["end"])
    if "unreviewed" not in entry:  # a one-line entry
        return text
    if entry["unreviewed"]:
        listed = "; ".join(f"{u['assignment']} by {u['member']}"
                           + (f" ({', '.join(u['files'])})" if u["files"] else "")
                           for u in entry["unreviewed"])
        return f"{text}; with changes not reviewed or tested by another member: {listed}"
    return f"{text}; no unreviewed changes"


def _block(label: str, text: str) -> str:
    return f"----- start of {label} -----\n{text}\n----- end of {label} -----"


def _entry_text(entry: JsonDict) -> str:
    lines = [f"### Run {entry['run_id']} (started {when(entry['started'])})",
             "How it ended: " + end_text(entry),
             "The user asked:\n" + _block("request", entry["request"])]
    if entry["answers"]:
        lines.append("The user's answers:\n" + "\n".join(
            f"- {a['id']}: {a['question']}\n  Answer: {a['answer']}" for a in entry["answers"]))
    if entry["unanswered"]:
        lines.append("Questions never answered:\n" + "\n".join(
            f"- {q['id']}: {q['question']}" for q in entry["unanswered"]))
    files = ", ".join(entry["files"]) or "none reported"
    if entry["unreported_writes"]:
        files += (f" (plus {entry['unreported_writes']} file-changing step(s) that did not "
                  "report their files)")
    lines.append("Files changed: " + files)
    for u in entry.get("undone", []):
        lines.append(f"The user undid {u['assignment']} by {u['member']} ({u['by']}); its "
                     "changes are not in the project: " + (", ".join(u["files"]) or "no files"))
    if entry.get("waiting_for"):
        lines.append("It was waiting for the user: " + entry["waiting_for"])
    if entry.get("report"):
        lines.append("The dispatcher's final report:\n" + _block("report", entry["report"]))
    if entry.get("checks"):
        lines.append("Reviews and tests recorded by the engine from the log:\n" + "\n".join(
            "- " + fact_text(f) for f in entry["checks"]))
    if entry.get("stop_note"):
        lines.append("The user's note when ending it:\n" + _block("note", entry["stop_note"]))
    return "\n".join(lines)


def _older_line(entry: JsonDict) -> str:
    return (f"- Run {entry['run_id']} (started {when(entry['started'])}, "
            f"{_END_TEXT.get(entry['end'], entry['end'])}): {entry['request']}")


def kept_by(by: str) -> str:
    return "the user" if by == "user" else "a dispatcher"


def _kept_label(k: JsonDict) -> str:
    member = f" by {k['member']}" if k.get("member") else ""
    return (f"\"{k['name']}\": {k['step']}{member} in run {k['run_id']}, kept by "
            f"{kept_by(k['by'])} on {when(k['at'])}")


def _left_out_line(record: JsonDict) -> str:
    return (f"Older kept replies left out (at most {record.get('kept_limit', 0)} are given to "
            "you; these cannot be attached in this run): " + "; ".join(
                _kept_label(k) for k in record.get("kept_left_out") or []))


def kept_section(record: JsonDict) -> Optional[str]:
    """The kept replies as the dispatcher sees them (step 2); None when the
    record has none, so step 1's text is unchanged."""
    kept = record.get("kept")
    left = record.get("kept_left_out") or []
    skipped = [s for s in record["skipped"] if s.get("kept")]
    if kept is None and not left and not skipped:
        return None
    lines = ["### Kept replies\nComplete replies of members that a dispatcher or the user kept "
             "under a name in earlier runs of this project, newest first; a later keep under the "
             "same name replaced the earlier one. Each was right when it was kept and may be out "
             "of date now: where a kept reply and the code disagree, trust the code. To give a "
             "member the full text, put \"kept:NAME\" in \"attach\" (members never see this "
             "record)."]
    for k in kept or []:
        size = f"{k['chars']} characters"
        if k["cut"]:
            size += (f"; only the first {len(k['text'])} are shown to you; attach "
                     f"\"kept:{k['name']}\" to give a member the full text")
        text = k["text"] + ("\n[... shortened ...]" if k["cut"] else "")
        lines.append(f"#### {_kept_label(k)} ({size})\n" + _block(f"kept reply {k['name']}", text))
    if left:
        lines.append(_left_out_line(record))
    if skipped:
        lines.append("Kept replies that could not be read (skipped): " + "; ".join(
            s["reason"] for s in skipped))
    return "\n\n".join(lines)


def prompt_section(record: JsonDict) -> str:
    """The record as the dispatcher sees it."""
    head = ("## Project record\nEarlier runs in this project, oldest first, taken by the engine "
            "from their logs (no AI wrote this). It may be out of date: the files may have "
            "changed since, by the user or by other tools. The code in the project is what "
            "counts; where this record and the code disagree, trust the code.")
    kept = kept_section(record)
    if not record["runs"] and not record["older"]:
        return head + "\n\nNo earlier runs of this project were found." + (
            "\n\n" + kept if kept else "")
    parts = [head]
    if record["older"]:
        parts.append("Older runs, one line each:\n" + "\n".join(_older_line(e)
                                                                for e in record["older"]))
    if record["runs"]:
        parts.append("The most recent runs, in full:\n\n" + "\n\n".join(
            _entry_text(e) for e in record["runs"]))
    if kept:
        parts.append(kept)
    return "\n\n".join(parts)


def summary(record: JsonDict) -> str:
    """One line for the terminal."""
    project = record["project"]
    how = (f"project id {project['id']}" if project["id"] else "folder path")
    count = len(record["runs"]) + len(record["older"])
    text = (f"{count} earlier run(s) of this project ({len(record['runs'])} in full, "
            f"{len(record['older'])} one line each); matched by {how}: {project['note']}")
    if record.get("kept") is not None:
        text += f"; {len(record['kept'])} kept reply(ies) given to the dispatcher"
        if record.get("kept_left_out"):
            text += f", {len(record['kept_left_out'])} left out (over the limit)"
    if record["skipped"]:
        text += "; skipped unreadable log(s): " + "; ".join(
            f"{s['file']} ({s['reason']})" for s in record["skipped"])
    return text


def terminal_text(record: JsonDict, runs_dir: str) -> str:
    lines = [f"Project folder: {record['workdir']}",
             "Identified by: " + (f"project id {record['project']['id']}"
                                  if record["project"]["id"] else "folder path"),
             f"  ({record['project']['note']})",
             f"Run logs read from: {runs_dir}"]
    for s in record["skipped"]:
        lines.append(f"Skipped {s['file']}: {s['reason']}")
    return "\n".join(lines) + "\n\n" + prompt_section(record).split("\n", 1)[1]


def _quote(text: str) -> str:
    return "\n".join("> " + line if line else ">" for line in text.split("\n"))


def markdown(record: JsonDict, runs_dir: str, exported: str) -> str:
    """The record as a Markdown document (every run in full when built with
    ``all_full``)."""
    project = record["project"]
    out = ["# Project record", "",
           f"- Folder: `{record['workdir']}`",
           "- Identified by: " + (f"project id `{project['id']}`" if project["id"]
                                  else "folder path") + f" ({project['note']})",
           f"- Computed by CrewDesk from the run logs in `{runs_dir}` on {when(exported)}",
           "- It may be out of date; the code in the project is what counts.", ""]
    if record["skipped"]:
        out += ["Logs that could not be read:", ""]
        out += [f"- `{s['file']}`: {s['reason']}" for s in record["skipped"]] + [""]
    if not record["runs"] and not record["older"]:
        out += ["No earlier runs of this project were found.", ""]
    if record["older"]:
        out += ["## Older runs", ""]
        out += [f"- `{e['run_id']}` ({when(e['started'])}, "
                f"{_END_TEXT.get(e['end'], e['end'])}): {e['request']}"
                for e in record["older"]] + [""]
    for e in record["runs"]:
        out += [f"## Run `{e['run_id']}`", "",
                f"- Started: {when(e['started'])}",
                f"- Folder: `{e['workdir']}`",
                f"- How it ended: {end_text(e)}", "", "### Request", "", _quote(e["request"]), ""]
        if e["answers"]:
            out += ["### The user's answers", ""]
            for a in e["answers"]:
                out += [f"**{a['id']}: {a['question']}**", "", _quote(a["answer"]), ""]
        if e["unanswered"]:
            out += ["### Questions never answered", ""]
            out += [f"- {q['id']}: {q['question']}" for q in e["unanswered"]] + [""]
        out += ["### Files changed", ""]
        out += [f"- `{p}`" for p in e["files"]] or ["- none reported"]
        if e["unreported_writes"]:
            out.append(f"- plus {e['unreported_writes']} file-changing step(s) that did not "
                       "report their files")
        out.append("")
        if e.get("undone"):
            out += ["### Undone by the user", ""]
            out += [f"- {u['assignment']} by {u['member']} ({u['by']}): "
                    + (", ".join(f"`{p}`" for p in u["files"]) or "no files")
                    for u in e["undone"]] + [""]
        if e.get("waiting_for"):
            out += ["### Waiting for the user", "", _quote(e["waiting_for"]), ""]
        if e.get("report"):
            out += ["### The dispatcher's final report", "", _quote(e["report"]), ""]
        if e.get("checks"):
            out += ["### Reviews and tests recorded by the engine", ""]
            out += ["- " + fact_text(f) for f in e["checks"]] + [""]
        if e.get("stop_note"):
            out += ["### The user's note when ending it", "", _quote(e["stop_note"]), ""]
    if record.get("kept") or record.get("kept_left_out"):
        out += ["## Kept replies", "",
                "Newest first; each may be out of date, the code in the project is what counts.",
                ""]
        for k in record.get("kept") or []:
            out += [f"### {k['name']}", "",
                    f"- From: `{k['run_id']}`, {k['step']} by {k['member']}",
                    f"- Kept by {kept_by(k['by'])} on {when(k['at'])}",
                    f"- {k['chars']} characters" + (", shortened here" if k["cut"] else ""), "",
                    _quote(k["text"]), ""]
        if record.get("kept_left_out"):
            out += [_left_out_line(record), ""]
    return "\n".join(out).rstrip("\n") + "\n"


# ---------------------------------------------------------------------------
# The user's view of the kept replies, and keeping and removing (step 2)


def run_identity(runs_dir: str, run_id: str) -> Tuple[RunHead, ProjectIdentity]:
    """The head of a run and the project it belongs to: the project id its
    log records; else, while its folder exists, what that folder is now
    (read only, nothing is written); else its folder path."""
    try:
        check_id(run_id, "run id")
    except ProtocolError:
        raise Refused(404, "no_run", f"There is no run {run_id!r}.") from None
    path = os.path.join(runs_dir, run_id + LOG_SUFFIX)
    if not os.path.exists(path):
        raise Refused(404, "no_run", f"There is no run {run_id!r}.")
    try:
        head = read_head(path)
    except (LogError, OSError, ProtocolError, KeyError, TypeError) as exc:
        raise Refused(409, "log_unreadable", f"The log of run {run_id} cannot be read: "
                      f"{_reason(exc)}") from None
    if head is None:
        raise Refused(409, "not_a_run", f"Run {run_id} is not a dispatch run.")
    if head.project_id:
        return head, ProjectIdentity(head.workdir, head.project_id,
                                     "project id recorded in the run's log")
    if os.path.isdir(head.workdir):
        return head, identify(head.workdir, create=False)
    return head, ProjectIdentity(head.workdir, None, "folder path (the folder is gone)")


def _found(runs_dir: str, identity: ProjectIdentity,
           data: Optional[KeptData] = None) -> KeptFound:
    scan = scan_runs(runs_dir)
    return find_kept(runs_dir, identity, scan.heads, same_project(identity, scan.heads), data)


def kept_list(runs_dir: str, identity: ProjectIdentity, limit: int = DEFAULT_KEPT) -> JsonDict:
    """The project's kept replies for the user (the page, ``crewdesk
    record``): newest first, each with where it comes from, its member, its
    length and first characters, whether it would be given to the next run's
    dispatcher (``over_limit``: not, at most ``limit`` are) or why it cannot
    be read (``problem``). When the file cannot be used, ``error`` says why
    and the list is empty."""
    found = _found(runs_dir, identity)
    out: JsonDict = {"ok": found.problem is None, "file": found.file, "limit": limit,
                     "kept": []}
    if found.problem is not None:
        out["error"] = found.problem
        return out
    reader = ReplyReader(runs_dir)
    given = 0
    for c in found.active:
        member, text, problem = reader.reply(c.run_id, c.step)
        item = c.ref()
        if problem is not None or text is None:
            item.update(problem=problem, member=c.member, chars=0, preview="", over_limit=False)
        else:
            item.update(member=member, chars=len(text), preview=text[:PREVIEW_CHARS],
                        over_limit=given >= limit)
            given += 1
        out["kept"].append(item)
    return scrub(out)


def kept_full_text(runs_dir: str, identity: ProjectIdentity, run_id: str, step: str) -> JsonDict:
    """The complete text of a kept reply of the project in force now."""
    found = _found(runs_dir, identity)
    if found.problem is not None:
        raise Refused(409, "kept_unreadable", f"{found.file} cannot be used ({found.problem}).")
    for c in found.active:
        if c.run_id == run_id and c.step == step:
            member, text, problem = ReplyReader(runs_dir).reply(run_id, step)
            if problem is not None:
                raise Refused(409, "unreadable", f"The kept reply {c.name!r} cannot be read: "
                              f"{problem}.")
            return scrub(dict(c.ref(), member=member, chars=len(text or ""), text=text))
    raise Refused(404, "no_kept", f"{step} of run {run_id} is not a kept reply of this project "
                                  "(perhaps it was removed or replaced in another tab).")


def keep_reply(runs_dir: str, run_id: str, step: str, name: Any, *,
               replace: bool = False) -> JsonDict:
    """The user keeps the reply of ``step`` in run ``run_id`` (ended or
    not: nothing is written into its log) under ``name``. Another reply
    already kept under that name is replaced only with ``replace``
    (otherwise Refused, code ``name_used``). The same reply under the same
    name again changes nothing."""
    name = clean_name(name)
    head, identity = run_identity(runs_dir, run_id)
    reader = ReplyReader(runs_dir)
    state, problem = reader.state(run_id)
    if state is None:
        raise Refused(409, "log_unreadable", f"Not kept: {problem}.")
    problem = reply_problem(state, step)
    if problem is not None:
        raise Refused(409, "not_keepable", f"Not kept: {problem}.")
    key = kept_name_key(name)

    def operation(data: KeptData) -> JsonDict:
        current = next((c for c in _found(runs_dir, identity, data).active if c.key == key), None)
        if current is not None and (current.run_id, current.step, current.name) == (
                run_id, step, name):
            return {"unchanged": True, "replaced": None}
        if current is not None and (current.run_id, current.step) != (run_id, step) \
                and not replace:
            raise Refused(409, "name_used",
                          f"There is already a kept reply named {current.name!r} ({current.step} "
                          f"of run {current.run_id}). Keep this one under that name anyway to "
                          "replace it, or choose another name.", {"kept": current.ref()})
        if len(data.kept) >= MAX_ENTRIES:
            raise Refused(409, "too_many", f"There are already {MAX_ENTRIES} kept replies in "
                                           "the file.")
        data.kept.append(Entry(name=name, run_id=run_id, step=step, at=now_ts(),
                               project_id=identity.id, workdir=head.workdir))
        replaced = current.ref() if current is not None and (
            current.run_id, current.step) != (run_id, step) else None
        return {"unchanged": False, "replaced": replaced}

    result = KeptStore(runs_dir).change(operation)
    member = state.assignments[step].member
    return dict(result, kept={"name": name, "run_id": run_id, "step": step, "member": member})


def remove_kept(runs_dir: str, identity: ProjectIdentity, name: Any,
                expect: Optional[Tuple[str, str]] = None) -> JsonDict:
    """The user stops keeping the reply now kept under ``name`` in the
    project, whoever kept it (a later keep under the name shows again).
    ``expect`` (run id, step): only if that is still the one kept under the
    name (Refused, code ``changed``, otherwise)."""
    if not isinstance(name, str) or not name.strip():
        raise Refused(400, "bad_name", "Give the name of the kept reply.")
    key = kept_name_key(name.strip())

    def operation(data: KeptData) -> JsonDict:
        current = next((c for c in _found(runs_dir, identity, data).active if c.key == key), None)
        if current is None:
            raise Refused(404, "no_kept", f"There is no kept reply named {name.strip()!r} in "
                                          "this project (perhaps it was removed in another tab).")
        if expect is not None and (current.run_id, current.step) != tuple(expect):
            raise Refused(409, "changed", f"The reply kept as {current.name!r} is now "
                                          f"{current.step} of run {current.run_id}; look again.")
        if len(data.removed) >= MAX_ENTRIES:
            raise Refused(409, "too_many", f"There are already {MAX_ENTRIES} removals in the "
                                           "file.")
        data.removed.append(Entry(name=current.name, run_id=current.run_id, step=current.step,
                                  at=now_ts(), project_id=identity.id,
                                  workdir=identity.workdir))
        return current.ref()

    return {"removed": KeptStore(runs_dir).change(operation)}


__all__ = [
    "DEFAULT_RECORD_RUNS", "GitDirs", "ID_FILE", "KeptFound", "ProjectIdentity", "RunHead",
    "Scan", "build_record", "end_text", "find_git_dirs", "find_kept", "git_ceilings",
    "identify", "keep_reply", "kept_full_text", "kept_list", "kept_section", "markdown",
    "path_key", "prompt_section", "read_head", "read_project_id", "remove_kept", "run_entry",
    "run_identity", "same_project", "scan_runs", "start_record", "summary", "terminal_text",
    "when",
]
