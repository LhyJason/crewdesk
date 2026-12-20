"""How the page groups its runs list.

The list shows runs under their project, and projects either at the top
level or in folders the user made (one level: folders hold projects, not
other folders). The user can also give a run a name, shown instead of its
request. Grouping only: a folder has no instructions, files or settings.

Which project a run belongs to comes from its log (``project_keys``): the
project id the engine records (DESIGN section 18), as ``id:<id>``; a run
without an id (an older log, or outside a git repository) joins the id seen
for its folder when exactly one was, and is otherwise keyed by its folder
path, as ``path:<path>``. A project is listed only while it has runs.

What the user made is kept in one small file in the data folder,
``groups.json`` (next to ``settings.json`` and ``runs/``)::

    {
      "version": 1,
      "folders": [{"id": "f0123456789abcdef", "name": "Work"}],
      "projects": {"id:<project id>": "f0123456789abcdef"},
      "run_names": {"<run id>": "a name"}
    }

Folders are in the order they were made. A project not in ``projects`` is
outside any folder. Entries for runs or projects that are no longer there
are kept as they are (ignored, never removed by themselves).

Changes are operations (make, rename and delete a folder; move a project;
name a run), applied one at a time under a lock: a lock inside the process,
and an operating-system lock (``locks/_groups.lock``, like a run's lock) so
that two servers on one data folder do not either. Each change reads the
file again, applies the operation and writes the whole file to a temporary
file in the same folder, then renames it over the old one, so two tabs never
lose each other's changes and a crash never leaves half a file.

A file that cannot be read or is not valid is never written over: the page
says so and shows the list without folders and names, and every change is
refused until the file is fixed or removed.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from crewdesk.engine.project import PROJECT_ID, path_key
from crewdesk.engine.runlock import RunLock
from crewdesk.protocol import JsonDict, ProtocolError, check_id

GROUPS_FILE = "groups.json"
GROUPS_VERSION = 1
LOCK_NAME = "_groups"  # locks/_groups.lock; never a run id (those start with a letter or digit)
FOLDER_NAME_MAX = 60  # characters
RUN_NAME_MAX = 120  # characters
MAX_FOLDERS = 100
PROJECT_KEY_MAX = 4096
LOCK_WAIT = 2.0  # seconds to wait for another process that is changing the file
_FOLDER_ID = re.compile(r"^f[0-9a-f]{16}$")
# Control characters (line breaks included) and the Unicode line and
# paragraph separators: a name is one line.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f  ]")


class Refused(Exception):
    """A change that is not made; the server answers ``status`` with ``code``."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class Groups:
    """The file's content."""

    def __init__(self, folders: Optional[List[Dict[str, str]]] = None,
                 projects: Optional[Dict[str, str]] = None,
                 run_names: Optional[Dict[str, str]] = None) -> None:
        self.folders: List[Dict[str, str]] = folders or []
        self.projects: Dict[str, str] = projects or {}
        self.run_names: Dict[str, str] = run_names or {}

    def to_json(self) -> JsonDict:
        return {"version": GROUPS_VERSION,
                "folders": [{"id": f["id"], "name": f["name"]} for f in self.folders],
                "projects": dict(self.projects), "run_names": dict(self.run_names)}

    def folder(self, folder_id: str) -> Optional[Dict[str, str]]:
        for f in self.folders:
            if f["id"] == folder_id:
                return f
        return None


# ---------------------------------------------------------------------------
# Checking names, keys and the file


def clean_name(value: Any, what: str, limit: int, allow_empty: bool) -> str:
    """A name as given, trimmed: one line, at most ``limit`` characters."""
    if not isinstance(value, str):
        raise Refused(400, "bad_request", f"\"name\" must be a string ({what})")
    name = value.strip()
    if _CONTROL.search(name):
        raise Refused(400, "bad_name", f"The {what} must be one line, without control characters.")
    if len(name) > limit:
        raise Refused(400, "bad_name", f"The {what} is {len(name)} characters long; at most "
                                       f"{limit} are allowed.")
    if not name and not allow_empty:
        raise Refused(400, "bad_name", f"The {what} must not be empty.")
    return name


def check_project_key(value: Any) -> str:
    """``id:<project id>`` or ``path:<folder path>``, as ``project_keys`` makes them."""
    if not isinstance(value, str):
        raise Refused(400, "bad_request", "\"project\" must be a project key (a string)")
    if value.startswith("id:") and PROJECT_ID.match(value[3:]):
        return value
    if (value.startswith("path:") and len(value) > 5 and len(value) <= PROJECT_KEY_MAX
            and not _CONTROL.search(value)):
        return value
    raise Refused(400, "bad_request", "\"project\" is not a project key (id:... or path:...)")


def _bad(where: str, why: str) -> ValueError:
    return ValueError(f"{where}: {why}")


def parse(obj: Any) -> Groups:
    """The file's content checked; ValueError says what is wrong. Unknown
    fields, another version and inconsistencies (a project placed in a
    folder that does not exist) all make the file unusable: it is only ever
    written by CrewDesk, so any of them means something is off."""
    if not isinstance(obj, dict):
        raise _bad("the file", "it is not a JSON object")
    unknown = sorted(set(obj) - {"version", "folders", "projects", "run_names"})
    if unknown:
        raise _bad("the file", "unknown field(s) " + ", ".join(unknown))
    if obj.get("version") != GROUPS_VERSION:
        raise _bad("version", f"expected {GROUPS_VERSION}, got {obj.get('version')!r} (written "
                              "by another version of CrewDesk?)")
    folders = obj.get("folders", [])
    if not isinstance(folders, list):
        raise _bad("folders", "not a list")
    if len(folders) > MAX_FOLDERS:
        raise _bad("folders", f"more than {MAX_FOLDERS}")
    out = Groups()
    ids = set()
    names = set()
    for i, f in enumerate(folders):
        where = f"folders[{i}]"
        if not isinstance(f, dict) or set(f) != {"id", "name"}:
            raise _bad(where, "not an object with exactly \"id\" and \"name\"")
        if not isinstance(f["id"], str) or not _FOLDER_ID.match(f["id"]) or f["id"] in ids:
            raise _bad(where, f"bad or repeated id {f['id']!r}")
        try:
            name = clean_name(f["name"], "folder name", FOLDER_NAME_MAX, False)
        except Refused as exc:
            raise _bad(where, str(exc)) from None
        if name != f["name"] or name.casefold() in names:
            raise _bad(where, f"bad or repeated name {f['name']!r}")
        ids.add(f["id"])
        names.add(name.casefold())
        out.folders.append({"id": f["id"], "name": name})
    projects = obj.get("projects", {})
    if not isinstance(projects, dict):
        raise _bad("projects", "not an object")
    for key, folder_id in projects.items():
        try:
            check_project_key(key)
        except Refused:
            raise _bad("projects", f"{key[:80]!r} is not a project key") from None
        if folder_id not in ids:
            raise _bad("projects", f"{key[:80]!r} is in a folder that does not exist "
                                   f"({folder_id!r})")
        out.projects[key] = folder_id
    run_names = obj.get("run_names", {})
    if not isinstance(run_names, dict):
        raise _bad("run_names", "not an object")
    for run_id, name in run_names.items():
        try:
            check_id(run_id, "run id")
            clean = clean_name(name, "run name", RUN_NAME_MAX, False)
        except (ProtocolError, Refused) as exc:
            raise _bad(f"run_names[{run_id[:80]!r}]", str(exc)) from None
        if clean != name:
            raise _bad(f"run_names[{run_id[:80]!r}]", "not trimmed")
        out.run_names[run_id] = name
    return out


def load(path: str) -> Tuple[Optional[Groups], Optional[str]]:
    """(groups, problem): an empty Groups when there is no file yet; None and
    why when the file exists but cannot be used."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return Groups(), None
    except OSError as exc:
        return None, f"cannot read it: {exc.strerror or exc}"
    try:
        return parse(json.loads(raw.decode("utf-8"))), None
    except UnicodeDecodeError as exc:
        return None, f"not UTF-8 text ({exc})"
    except ValueError as exc:
        return None, str(exc)


def write(path: str, groups: Groups) -> None:
    """Write the whole file in one step: a temporary file in the same
    folder, flushed to disk, then renamed over the old one."""
    text = json.dumps(groups.to_json(), ensure_ascii=False, indent=2) + "\n"
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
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


# ---------------------------------------------------------------------------
# The operations (each changes a Groups in place)


def create_folder(groups: Groups, name: Any) -> Dict[str, str]:
    name = clean_name(name, "folder name", FOLDER_NAME_MAX, False)
    if len(groups.folders) >= MAX_FOLDERS:
        raise Refused(409, "too_many", f"There are already {MAX_FOLDERS} folders.")
    _unique(groups, name, None)
    folder_id = "f" + secrets.token_hex(8)
    while groups.folder(folder_id) is not None:  # pragma: no cover - 64 random bits
        folder_id = "f" + secrets.token_hex(8)
    folder = {"id": folder_id, "name": name}
    groups.folders.append(folder)
    return dict(folder)


def rename_folder(groups: Groups, folder_id: str, name: Any) -> Dict[str, str]:
    folder = _folder(groups, folder_id)
    name = clean_name(name, "folder name", FOLDER_NAME_MAX, False)
    _unique(groups, name, folder_id)
    folder["name"] = name
    return dict(folder)


def delete_folder(groups: Groups, folder_id: str) -> List[str]:
    """Remove a folder; its projects go back outside. Returns their keys.
    No run and no project is touched."""
    folder = _folder(groups, folder_id)
    groups.folders.remove(folder)
    moved = [k for k, v in groups.projects.items() if v == folder_id]
    for key in moved:
        del groups.projects[key]
    return moved


def move_project(groups: Groups, key: str, folder_id: Optional[str]) -> None:
    """Put a project in a folder, or outside (``folder_id`` None)."""
    if folder_id is None:
        groups.projects.pop(key, None)
        return
    _folder(groups, folder_id)
    groups.projects[key] = folder_id


def name_run(groups: Groups, run_id: str, name: Any) -> str:
    """Give a run a name; an empty name (after trimming) removes it."""
    name = clean_name(name, "run name", RUN_NAME_MAX, True)
    if name:
        groups.run_names[run_id] = name
    else:
        groups.run_names.pop(run_id, None)
    return name


def _folder(groups: Groups, folder_id: str) -> Dict[str, str]:
    folder = groups.folder(folder_id) if isinstance(folder_id, str) else None
    if folder is None:
        raise Refused(404, "no_folder", f"There is no folder {folder_id!r} (perhaps it was "
                                        "deleted in another tab).")
    return folder


def _unique(groups: Groups, name: str, other_than: Optional[str]) -> None:
    for f in groups.folders:
        if f["id"] != other_than and f["name"].casefold() == name.casefold():
            raise Refused(409, "duplicate_name", f"There is already a folder named {f['name']!r}.")


# ---------------------------------------------------------------------------
# The store: the file, read and changed under a lock


class GroupsStore:
    def __init__(self, home: str, runs_dir: str) -> None:
        self.path = os.path.join(home, GROUPS_FILE)
        self.runs_dir = runs_dir
        self._lock = threading.Lock()

    def view(self) -> JsonDict:
        """What the page needs: the file's content, or why it cannot be used."""
        with self._lock:  # never read while this process replaces the file
            groups, problem = load(self.path)
        return self._view(groups, problem)

    def _view(self, groups: Optional[Groups], problem: Optional[str]) -> JsonDict:
        out: JsonDict = {"ok": problem is None, "file": self.path,
                         "limits": {"folder_name": FOLDER_NAME_MAX, "run_name": RUN_NAME_MAX,
                                    "folders": MAX_FOLDERS}}
        g = groups if groups is not None else Groups()
        out.update(folders=[dict(f) for f in g.folders], projects=dict(g.projects),
                   run_names=dict(g.run_names))
        if problem is not None:
            out["error"] = problem
        return out

    def change(self, operation: Callable[[Groups], Any]) -> Tuple[Any, JsonDict]:
        """Apply ``operation`` to the file as it is now and write the result
        (only when something changed). Returns what the operation returned
        and the new view. Refused when the file cannot be used."""
        with self._lock:
            lock = RunLock(self.runs_dir, LOCK_NAME)
            deadline = time.monotonic() + LOCK_WAIT
            while not lock.acquire():
                if time.monotonic() >= deadline:
                    raise Refused(409, "busy", "Another CrewDesk process is changing the "
                                               f"folders and names ({self.path}); try again.")
                time.sleep(0.05)
            try:
                groups, problem = load(self.path)
                if groups is None:
                    raise Refused(409, "groups_unreadable",
                                  f"{self.path} cannot be used ({problem}). It was left as it "
                                  "is; fix it or remove it (the folders and names in it are "
                                  "lost then). Until then nothing can be changed here.")
                before = groups.to_json()
                result = operation(groups)
                if groups.to_json() != before:
                    write(self.path, groups)
                return result, self._view(groups, None)
            finally:
                lock.release()


# ---------------------------------------------------------------------------
# Which project each run belongs to


def project_keys(rows: Iterable[JsonDict]) -> None:
    """Set ``project`` on each runs-list row (a dict with ``workdir`` and
    ``project_id``): ``id:<id>`` for a run whose log records a project id;
    for a run without one, the id seen in its folder if exactly one was
    (as the project record matches id-less logs), else ``path:<folder>``;
    None for a run without a folder (a log that cannot be read)."""
    rows = list(rows)
    seen: Dict[str, set] = {}
    for r in rows:
        if r.get("project_id") and r.get("workdir"):
            seen.setdefault(path_key(r["workdir"]), set()).add(r["project_id"])
    for r in rows:
        pid, workdir = r.get("project_id"), r.get("workdir")
        if pid:
            r["project"] = "id:" + pid
        elif workdir:
            ids = seen.get(path_key(workdir), set())
            r["project"] = "id:" + next(iter(ids)) if len(ids) == 1 else "path:" + path_key(workdir)
        else:
            r["project"] = None


def projects_json(rows: Iterable[JsonDict]) -> List[JsonDict]:
    """One entry per project that has runs: its key, the folder of its
    newest run and every folder its runs were in (newest first)."""
    by_key: Dict[str, List[JsonDict]] = {}
    for r in rows:
        if r.get("project"):
            by_key.setdefault(r["project"], []).append(r)
    out = []
    for key, runs in by_key.items():
        runs = sorted(runs, key=lambda r: (r.get("started") or "", r.get("run_id") or ""),
                      reverse=True)
        workdirs = list(dict.fromkeys(r["workdir"] for r in runs if r.get("workdir")))
        out.append({"key": key, "workdir": workdirs[0] if workdirs else None,
                    "workdirs": workdirs, "runs": len(runs)})
    return out


__all__ = ["FOLDER_NAME_MAX", "GROUPS_FILE", "GROUPS_VERSION", "Groups", "GroupsStore",
           "MAX_FOLDERS", "RUN_NAME_MAX", "Refused", "check_project_key", "clean_name",
           "create_folder", "delete_folder", "load", "move_project", "name_run", "parse",
           "project_keys", "projects_json", "rename_folder", "write"]
