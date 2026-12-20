"""Looking at and undoing the steps of a run.

A step that may change files (an edit or run assignment) has a snapshot of
the project folder from before it and from after it (``workspace.py``); what
differs between the two is that step's changes, as the engine saw them, not
as the member reported them. Changes made between two steps (by the user, an
editor, another program) are in no step: they are never put on a member's
account and never taken back by an undo.

Two kinds of undo, both commands of the user:

- **One step alone** puts back the files that step changed, as they were
  before it. Only when every one of those files is still exactly as the step
  left it: if a later step, the user or anything else has changed one since,
  nothing is changed and the files in the way are listed, with the command
  to go back to before the step instead.
- **Back to before a step** (``and_later``) puts the files that this step and
  every later step changed back as they were before this step. A file among
  them that was also changed outside the steps (by the user, between steps or
  since the last one) is not overwritten unless the user asks for it
  (``overwrite_other``); without that the undo is refused and those files are
  listed. Files that only the user changed are never touched.

Either way, the current files are recorded in a snapshot before anything is
changed (the undo's own "before" snapshot), so an undo is an operation like
a step and can itself be undone. An undo changes only files in the work
tree: never the index, never a commit or a branch. When a step made commits
or changed the index (the run level can), the undo says so and leaves them.
A file on disk that no snapshot covers (an ignored file, a folder, a link
in the path) is never overwritten or removed: it blocks the undo instead.

Every undo is written to the run's log (source ``user``): the snapshots, and
an ``undo`` record naming the steps it undid and the ones whose changes came
back. Replaying the log therefore shows the undone steps on paused and
finished runs alike.

A race (DESIGN section 19) uses the same undos, made by the engine (source
``engine``, with a ``purpose``): after each racer the engine undoes that
racer alone, which puts the project back to the race's start
(``race_restore``); the copy the user picks is put back by undoing that
undo (``race_pick``). So putting a copy back follows the same conflict
rules as any undo of one step alone (refused, nothing changed, when a file
it would write was changed since), and it can itself be undone.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from crewdesk.engine.log import (
    AssignmentState,
    EventLog,
    RunState,
    UndoState,
    describe_changes,
    read_log,
    replay,
)
from crewdesk.engine.workspace import (
    Entry,
    GitWorkspace,
    MODE_EXEC,
    MODE_LINK,
    SnapshotError,
    Tree,
    git_changes,
    path_text,
)
from crewdesk.protocol import JsonDict, RecordType, Source

MAX_DIFF_FILE_BYTES = 256 * 1024  # a changed file bigger than this is named, not shown


class UndoError(Exception):
    """The undo was refused or could not be done; the message says why and
    what to do instead. ``conflicts`` lists the files in the way.
    ``can_go_back``: one step alone was refused because of later changes, so
    going back to before it is the way on. ``can_overwrite``: going back was
    refused only because of changes made outside the steps, so asking for
    them to be overwritten would let it go ahead. ``recorded``: the undo was
    started and failed part way (it is in the log); otherwise nothing was
    changed or recorded."""

    def __init__(self, message: str, conflicts: Sequence["Conflict"] = (), *,
                 can_go_back: bool = False, can_overwrite: bool = False,
                 recorded: bool = False) -> None:
        super().__init__(message)
        self.conflicts = list(conflicts)
        self.can_go_back = can_go_back
        self.can_overwrite = can_overwrite
        self.recorded = recorded


@dataclass(frozen=True)
class Conflict:
    path: str
    why: str


@dataclass
class UndoResult:
    undo_id: str
    target: str
    mode: str
    undoes: List[str]
    restores: List[str]
    changes: List[JsonDict]
    overwrote: List[str]
    safety_snapshot: str
    notes: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Snapshots as log records


class SnapshotsRemoved(SnapshotError):
    """The run's log says its snapshot refs were removed, so it takes no
    more snapshots: replay refuses a snapshot after that record."""


def snapshot_record(ws: GitWorkspace, state: RunState, of: str, kind: str, *,
                    before: Optional[str] = None, note: Optional[str] = None,
                    capture=None) -> JsonDict:
    """Take (or use ``capture``), keep and describe a snapshot as the data of
    a ``snapshot`` record. ``before`` is the snapshot id the changes of an
    "after" snapshot are counted from.

    Raises SnapshotsRemoved, before anything is taken, when the log already
    records the removal of the run's snapshot refs (``snapshots --remove``
    refuses a run that has not ended since 2026-12-07; older versions did
    not): a snapshot record then would make the log unreadable."""
    if state.snapshots_removed is not None:
        raise SnapshotsRemoved(
            "the snapshot refs of this run were removed (crewdesk snapshots --remove) before it "
            "ended, so the engine takes no more snapshots in this run and no step of it may "
            "change files; go back so the dispatcher decides again (a read-only step still "
            "works), or end the run and start a new one in the same project")
    sid = f"s{len(state.snapshots) + 1}"
    cap = capture if capture is not None else ws.capture()
    ref = ws.keep(state.run_id or "run", sid, cap.tree)
    data: JsonDict = {"snapshot_id": sid, "of": of, "kind": kind, "ref": ref}
    data.update(cap.to_json())
    if kind == "after":
        assert before is not None
        prior = state.snapshots[before]
        data["changes"] = ws.changes(prior["tree"], cap.tree)
        data["git_changes"] = git_changes(prior["git"], cap.git)
    if note:
        data["note"] = note
    return data


def failed_snapshot(of: str, error: str, note: Optional[str] = None) -> JsonDict:
    data: JsonDict = {"of": of, "kind": "after", "error": error}
    if note:
        data["note"] = note
    return data


# ---------------------------------------------------------------------------
# Helpers over the replayed state


def _tree(ws: GitWorkspace, state: RunState, sid: Optional[str]) -> Optional[Tree]:
    if sid is None:
        return None
    return ws.read_tree(state.snapshots[sid]["tree"])


def _diff(a: Tree, b: Tree) -> Set[bytes]:
    return {p for p in set(a) | set(b) if a.get(p) != b.get(p)}


def _who(state: RunState, op_id: str) -> str:
    a = state.assignments.get(op_id)
    if a is not None and not op_id.startswith("u"):
        return f"{op_id} ({a.member})"
    return f"undo {op_id}"


def undo_label(u: UndoState) -> str:
    """What an undo was, in words (an undo of the user, or one the engine
    made for a race)."""
    if u.purpose == "race_restore":
        return (f"the race {u.message} put the project back to its start after {u.target}")
    if u.purpose == "race_pick":
        return f"the copy you picked in the race {u.message} was put back (undo of {u.target})"
    what = "alone" if u.mode == "alone" else "and every later step"
    return f"the user's undo of {u.target} {what}"


def _op_label(state: RunState, op_id: str) -> str:
    op = state.operation(op_id)
    if isinstance(op, AssignmentState):
        role = op.turn.get("role") or (f"assigned by you, {op.message}" if op.message
                                       else "no role")
        return f"{op_id} by {op.member} ({role}, level {op.turn['level']})"
    if isinstance(op, UndoState):
        return f"{op_id}: {undo_label(op)}"
    return op_id


def effect(state: RunState, target: str, mode: str) -> Tuple[List[str], List[str]]:
    """Which operations an undo takes back (``undoes``) and which ones'
    changes come back with it (``restores``, when an earlier undo is
    undone). Undoing an operation reverses its effect; going back to before
    an operation undoes every later one, the latest first."""
    active = {op: state.operation(op).undone_by is None for op in state.operations}
    effects: Dict[str, Tuple[List[str], List[str]]] = {
        u.id: (u.undoes, u.restores) for u in state.undos.values() if u.done}

    def revert(op_id: str) -> None:
        if not active[op_id]:
            return
        active[op_id] = False
        undid, restored = effects.get(op_id, ([], []))
        for other in undid:
            active[other] = True
        for other in restored:
            active[other] = False

    if mode == "alone":
        revert(target)
    else:
        for op_id in reversed(state.operations[state.operations.index(target):]):
            revert(op_id)
    before = {op: state.operation(op).undone_by is None for op in state.operations}
    undoes = [op for op in state.operations if before[op] and not active[op]]
    restores = [op for op in state.operations if not before[op] and active[op]]
    return undoes, restores


# ---------------------------------------------------------------------------
# Planning an undo


@dataclass
class Plan:
    target: str
    mode: str
    writes: Dict[bytes, Optional[Entry]]  # path -> what to put there (None: remove it)
    conflicts: List[Conflict]
    needs_overwrite: List[Conflict]  # other people's changes the undo would overwrite
    undoes: List[str]
    restores: List[str]
    notes: List[str]


def _later_ops_touching(ws: GitWorkspace, state: RunState, after_op: str,
                        path: bytes) -> List[str]:
    out = []
    ops = state.operations
    for op_id in ops[ops.index(after_op) + 1:]:
        op = state.operation(op_id)
        if op.snapshot_after is None:
            continue
        if _tree(ws, state, op.snapshot_before).get(path) != _tree(
                ws, state, op.snapshot_after).get(path):
            out.append(_who(state, op_id))
    return out


def _git_notes(state: RunState, op_ids: Iterable[str]) -> List[str]:
    notes = []
    for op_id in op_ids:
        a = state.assignments.get(op_id)
        if a is not None and a.git_changes and not op_id.startswith("u"):
            notes.append(f"{op_id} ({a.member}) also changed git itself: "
                         + "; ".join(a.git_changes) + ". An undo changes only files in the work "
                         "tree; it does not touch commits, branches or the index. Use git "
                         "yourself if you want to change those.")
    return notes


def plan_undo(state: RunState, ws: GitWorkspace, target: str, current: Tree, *,
              and_later: bool = False, overwrite_other: bool = False) -> Plan:
    """What an undo would change and what stands in its way. ``current`` is
    the snapshot of the files now. Pure apart from reading snapshots and
    looking at the disk; changes nothing."""
    if state.snapshots_removed is not None:
        raise UndoError("the snapshots of this run were removed, so nothing can be undone")
    op = state.operation(target)
    if op is None:
        known = ", ".join(state.operations) or "none"
        raise UndoError(f"{target} is not a step of this run with snapshots (steps that can be "
                        f"undone or gone back to: {known})")
    conflicts: List[Conflict] = []
    needs_overwrite: List[Conflict] = []
    writes: Dict[bytes, Optional[Entry]] = {}
    mode = "and_later" if and_later else "alone"
    if not and_later:
        if op.undone_by is not None:
            raise UndoError(f"{target} is already undone (by {op.undone_by}). To bring its "
                            f"changes back, undo {op.undone_by}.")
        if op.snapshot_after is None:
            why = op.snapshot_error or "it did not end while the engine was watching"
            raise UndoError(f"the engine has no snapshot from after {target} ({why}), so its "
                            "changes are not known and it cannot be undone alone; go back to "
                            "before it instead")
        before = _tree(ws, state, op.snapshot_before)
        after = _tree(ws, state, op.snapshot_after)
        for path in sorted(_diff(before, after)):
            if current.get(path) != after.get(path):
                later = _later_ops_touching(ws, state, target, path)
                who = (f"changed since by {', '.join(later)}" if later else
                       "changed since outside any step (by you or another program)")
                conflicts.append(Conflict(path_text(path), who))
            writes[path] = before.get(path)
    else:
        ops = state.operations
        base = _tree(ws, state, op.snapshot_before)
        by_ops: Set[bytes] = set()
        outside: Dict[bytes, str] = {}
        prev: Optional[Tree] = None
        prev_label = ""
        for op_id in ops[ops.index(target):]:
            step = state.operation(op_id)
            b = _tree(ws, state, step.snapshot_before)
            if prev is not None:
                for path in _diff(prev, b):
                    outside.setdefault(path, f"changed outside any step {prev_label}, before "
                                             f"{op_id} (by you or another program)")
            if step.snapshot_after is not None:
                a = _tree(ws, state, step.snapshot_after)
                by_ops |= _diff(b, a)
                prev, prev_label = a, f"after {op_id}"
            else:
                prev, prev_label = b, (f"during or after {op_id} (the engine has no snapshot "
                                       "from after it, so these changes are not known to be "
                                       "its own)")
        for path in _diff(prev, current):
            outside.setdefault(path, f"changed outside any step {prev_label} (by you or "
                                     "another program)")
        unknown = {p for p, why in outside.items() if "not known to be its own" in why}
        for path in sorted(by_ops | unknown):
            if current.get(path) == base.get(path):
                continue
            writes[path] = base.get(path)
            if path in outside:
                needs_overwrite.append(Conflict(path_text(path), outside[path]))
        if needs_overwrite and not overwrite_other:
            conflicts.extend(needs_overwrite)
    conflicts.extend(_disk_conflicts(ws, writes, current))
    undoes, restores = effect(state, target, mode)
    notes = _git_notes(state, undoes)
    for sid in (op.snapshot_before, op.snapshot_after):
        for item in (state.snapshots.get(sid) or {}).get("not_covered", []) if sid else []:
            notes.append(f"not covered by the snapshots, so not undone: {item['path']} "
                         f"({item['why']})")
    return Plan(target=target, mode=mode, writes=writes, conflicts=conflicts,
                needs_overwrite=needs_overwrite, undoes=undoes, restores=restores, notes=notes)


def _disk_conflicts(ws: GitWorkspace, writes: Dict[bytes, Optional[Entry]],
                    current: Tree) -> List[Conflict]:
    """Things on disk an undo must not overwrite: files no snapshot covers
    (ignored files, say), folders, links in the path."""
    out: List[Conflict] = []
    removing = {p for p, e in writes.items() if e is None and p in current}
    top = ws.repo().work_tree
    for path, entry in sorted(writes.items()):
        name = path_text(path)
        if not _plain_path(path):
            out.append(Conflict(name, "not a path the undo will write"))
            continue
        parts = path.split(b"/")
        for i in range(1, len(parts)):
            parent = b"/".join(parts[:i])
            full = ws.fs_path(parent)
            if os.path.islink(full):
                out.append(Conflict(name, f"{path_text(parent)} is a symbolic link now"))
                break
            if os.path.lexists(full) and not os.path.isdir(full) and parent not in removing:
                out.append(Conflict(name, f"{path_text(parent)} is a file now, not a folder"))
                break
        full = ws.fs_path(path)
        if not os.path.lexists(full):
            continue
        if os.path.isdir(full) and not os.path.islink(full):
            if entry is None or not _only_removed_files(full, path, removing):
                out.append(Conflict(name, "a folder is there now; move it away first"))
            continue
        if path not in current:
            out.append(Conflict(name, "a file is there that the snapshots do not cover (it may "
                                      "be ignored by git); move it away first"))
    if not os.path.isdir(top):
        out.append(Conflict(top, "the project folder is missing"))
    return out


def _plain_path(path: bytes) -> bool:
    parts = path.split(b"/")
    return all(p and p not in (b".", b"..") and p.lower() != b".git" and b"\\" not in p
               and b"\0" not in p for p in parts) and not path.startswith(b"/")


def _only_removed_files(folder: str, path: bytes, removing: Set[bytes]) -> bool:
    """Whether everything under ``folder`` is a file the undo removes anyway."""
    for root, dirs, files in os.walk(folder):
        rel = os.path.relpath(root, folder)
        base = path if rel == os.curdir else path + b"/" + os.fsencode(rel).replace(
            os.sep.encode(), b"/")
        for name in files:
            if base + b"/" + os.fsencode(name) not in removing:
                return False
        for name in dirs:
            if os.path.islink(os.path.join(root, name)):
                return False
    return True


# ---------------------------------------------------------------------------
# Changing the files


def _umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


def apply_writes(ws: GitWorkspace, writes: Dict[bytes, Optional[Entry]]) -> None:
    """Put the files back: removals first, then the files, each written to
    a temporary file next to it and moved into place. Folders that only held
    removed files are removed; other folders are left as they are."""
    blobs = ws.read_blobs(e.oid for e in writes.values() if e is not None)
    stop = {os.path.normcase(os.path.realpath(ws.workdir)),
            os.path.normcase(os.path.realpath(ws.repo().work_tree))}
    for path in sorted((p for p, e in writes.items() if e is None), reverse=True):
        full = ws.fs_path(path)
        if os.path.lexists(full) and not (os.path.isdir(full) and not os.path.islink(full)):
            os.remove(full)
        parent = os.path.dirname(full)
        while os.path.normcase(os.path.realpath(parent)) not in stop:
            try:
                os.rmdir(parent)
            except OSError:
                break
            parent = os.path.dirname(parent)
    mask = _umask()
    for path in sorted(p for p, e in writes.items() if e is not None):
        entry = writes[path]
        assert entry is not None
        full = ws.fs_path(path)
        data = blobs[entry.oid]
        if os.path.isdir(full) and not os.path.islink(full):
            for root, dirs, _ in os.walk(full, topdown=False):
                for name in dirs:
                    os.rmdir(os.path.join(root, name))
            os.rmdir(full)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        if entry.mode == MODE_LINK:
            if os.path.lexists(full):
                os.remove(full)
            target = data.decode("utf-8") if os.name == "nt" else os.fsdecode(data)
            os.symlink(target, full)
            continue
        tmp = f"{full}.crewdesk-{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.chmod(tmp, (0o777 if entry.mode == MODE_EXEC else 0o666) & ~mask)
        os.replace(tmp, full)


# ---------------------------------------------------------------------------
# The undo command


def undo(path: str, target: str, *, and_later: bool = False, overwrite_other: bool = False,
         workspace: Optional[GitWorkspace] = None, fsync: bool = True) -> UndoResult:
    """Undo ``target`` (a step like ``a3`` or an undo like ``u1``) of the run
    whose log is ``path``: alone, or with every later step (``and_later``).
    Raises UndoError when it is refused (nothing changed, nothing recorded)
    or fails part way (recorded; the message says how to get back)."""
    records = read_log(path).records
    state = replay(records)
    if state.config is None or state.workdir is None:
        raise UndoError(f"{path} is not a dispatch run")
    ws = workspace or GitWorkspace(state.workdir)
    try:
        current_capture = ws.capture()
        current = ws.read_tree(current_capture.tree)
        plan = plan_undo(state, ws, target, current, and_later=and_later,
                         overwrite_other=overwrite_other)
    except SnapshotError as exc:
        raise UndoError(f"cannot read the snapshots or the files now: {exc}") from None
    run_id = state.run_id
    if plan.conflicts:
        only_overwrites = {c.path for c in plan.conflicts} <= {c.path for c in plan.needs_overwrite}
        raise UndoError(refusal_text(run_id, target, plan, and_later), plan.conflicts,
                        can_go_back=not and_later, can_overwrite=and_later and only_overwrites)

    log = EventLog.open(path, fsync=fsync)
    state = replay(read_log(path).records)

    def record(record_type: str, data: JsonDict) -> None:
        rec = log.append(record_type, Source.USER, data)
        state.apply(rec)

    return perform_undo(ws, state, record, plan, current_capture,
                        overwrite_other=overwrite_other)


def refusal_text(run_id: Optional[str], target: str, plan: Plan, and_later: bool) -> str:
    """Why an undo was refused, and what to do instead."""
    go_back = f"crewdesk undo {run_id} {target} --and-later"
    if and_later:
        msg = (f"Nothing was changed: going back to before {target} would overwrite "
               "changes made outside the run's steps, or something is in the way. "
               "Files in the way:")
    else:
        msg = (f"Nothing was changed: {target} cannot be undone alone, because files it "
               "changed have been changed since. Files in the way:")
    lines = [msg] + [f"  {c.path}: {c.why}" for c in plan.conflicts]
    only_overwrites = {c.path for c in plan.conflicts} <= {c.path for c in plan.needs_overwrite}
    if and_later and only_overwrites:
        lines.append("To put these back as well (what they hold now stays in the undo's "
                     "safety snapshot): add --overwrite-other-changes")
    elif not and_later:
        lines.append(f"To go back to before {target} instead (this undoes {target} and "
                     f"every later step): {go_back}")
    return "\n".join(lines)


def perform_undo(ws: GitWorkspace, state: RunState, record, plan: Plan, current_capture, *,
                 overwrite_other: bool = False, purpose: Optional[str] = None,
                 message_id: Optional[str] = None) -> UndoResult:
    """Carry out a planned undo without conflicts: the safety snapshot, the
    files, the snapshot after and the ``undo`` record, each written with
    ``record(record_type, data)`` (which also applies it to ``state``).
    Raises UndoError (``recorded``) when it fails part way. ``purpose`` and
    ``message_id``: an undo the engine makes for a race."""
    run_id = state.run_id
    target = plan.target
    undo_id = f"u{len(state.undos) + 1}"
    try:
        first = snapshot_record(ws, state, undo_id, "before", capture=current_capture,
                                note=f"the files before undo {undo_id}")
    except SnapshotError as exc:
        raise UndoError(f"cannot keep the safety snapshot, so nothing was changed: {exc}") from None
    record(RecordType.SNAPSHOT, first)
    error: Optional[str] = None
    try:
        apply_writes(ws, plan.writes)
    except (OSError, SnapshotError) as exc:
        error = f"the undo stopped part way: {exc}"
    try:
        last = snapshot_record(ws, state, undo_id, "after", before=first["snapshot_id"])
    except SnapshotError as exc:
        last = failed_snapshot(undo_id, str(exc))
        error = error or f"no snapshot could be taken after the undo: {exc}"
    record(RecordType.SNAPSHOT, last)
    data: JsonDict = {"undo_id": undo_id, "target": target, "mode": plan.mode,
                      "undoes": [] if error else plan.undoes,
                      "restores": [] if error else plan.restores,
                      "overwrote": sorted(c.path for c in plan.needs_overwrite) if overwrite_other
                      else []}
    if error:
        data["error"] = error
    if purpose is not None:
        data["purpose"] = purpose
        data["message_id"] = message_id
    record(RecordType.UNDO, data)
    changes = last.get("changes") or []
    if error:
        raise UndoError(f"{error}. The files as they were before this attempt are in snapshot "
                        f"{first['snapshot_id']} ({first['ref']}); to put them back: crewdesk "
                        f"undo {run_id} {undo_id}", recorded=True)
    notes = list(plan.notes)
    planned = {path_text(p) for p in plan.writes}
    seen = {c["path"] for c in changes} | {c["from"] for c in changes if c.get("from")}
    if seen != planned:
        notes.append("the files changed by the undo differ from what was planned (were files "
                     "changed while it ran?): planned " + (", ".join(sorted(planned)) or "none")
                     + "; changed " + (", ".join(sorted(seen)) or "none"))
    return UndoResult(undo_id=undo_id, target=target, mode=plan.mode, undoes=plan.undoes,
                      restores=plan.restores, changes=changes, overwrote=data["overwrote"],
                      safety_snapshot=first["snapshot_id"], notes=notes)


# ---------------------------------------------------------------------------
# Looking at the steps


def step_entries(state: RunState, ws: Optional[GitWorkspace]) -> List[JsonDict]:
    """The steps of a run that may change files, in order, as data: one
    entry per operation (``kind`` "step" for an assignment, "undo" for an
    undo), with ``ws`` also "between" entries for what changed between two
    operations outside any step, and at the end "unfinished_undo" entries.
    ``steps_text`` writes the same as lines; the local web page shows it."""
    entries: List[JsonDict] = []
    prev_tree: Optional[str] = None
    prev_label = ""
    for op_id in state.operations:
        op = state.operation(op_id)
        before = state.snapshots.get(op.snapshot_before or "", {})
        if ws is not None and prev_tree and before.get("tree") and state.snapshots_removed is None:
            try:
                between = ws.changes(prev_tree, before["tree"])
            except SnapshotError:
                between = []
            if between:
                entries.append({"kind": "between", "after": prev_label, "before": op_id,
                                "changes": between})
        entry: JsonDict = {"id": op_id, "undone_by": op.undone_by, "changes": op.changes,
                           "changes_unknown": None}
        if op.changes is None:
            entry["changes_unknown"] = (op.snapshot_error
                                        or "the engine has no snapshot from after it")
        if isinstance(op, AssignmentState):
            entry.update({"kind": "step", "member": op.member, "role": op.turn.get("role"),
                          "message": op.message, "level": op.turn["level"], "status": op.status,
                          "git_changes": list(op.git_changes),
                          # Same snapshots before and after: not counted as
                          # a change.
                          "not_a_change": op.writes and op.changed_nothing,
                          # The changes a test at a file-changing level was
                          # asked to check ("covers").
                          "covers": op.covers if op.checks else None})
        else:
            entry.update({"kind": "undo", "target": op.target, "mode": op.mode,
                          "error": op.error, "undoes": list(op.undoes),
                          "restores": list(op.restores), "overwrote": list(op.overwrote),
                          "purpose": op.purpose, "message": op.message})
        entries.append(entry)
        after = state.snapshots.get(op.snapshot_after or "", {})
        prev_tree = after.get("tree") or before.get("tree")
        prev_label = op_id
    for u in state.undos.values():
        if not u.done:
            entries.append({"kind": "unfinished_undo", "id": u.id,
                            "snapshot_before": u.snapshot_before})
    return entries


def steps_text(state: RunState, ws: Optional[GitWorkspace]) -> List[str]:
    """The steps of a run that may change files, with what each changed;
    with ``ws``, also what changed between them outside any step."""
    lines: List[str] = []
    for e in step_entries(state, ws):
        if e["kind"] == "between":
            lines.append(f"  (between {e['after']} and {e['before']}, outside any step: "
                         f"{describe_changes(e['changes'])})")
            continue
        if e["kind"] == "unfinished_undo":
            lines.append(f"{e['id']}  an undo that did not finish (the engine stopped while "
                         f"undoing); the files from before it are in snapshot "
                         f"{e['snapshot_before']}")
            continue
        undone = f"  [undone by {e['undone_by']}]" if e["undone_by"] else ""
        if e["kind"] == "step":
            status = e["status"] if e["status"] != "running" else "not ended"
            role = e["role"] or (f"assigned by you ({e['message']})" if e.get("message")
                                 else "no role")
            head = f"{e['id']}  {e['member']}, {role}, level " \
                   f"{e['level']}, {status}{undone}"
        elif e.get("purpose") == "race_restore":
            head = (f"{e['id']}  the race {e['message']} put the project back to its start "
                    f"after {e['target']}{undone}")
        elif e.get("purpose") == "race_pick":
            head = (f"{e['id']}  you picked the copy of {e['target']}'s racer in the race "
                    f"{e['message']}: put back{undone}")
        else:
            what = "alone" if e["mode"] == "alone" else "and every later step"
            head = f"{e['id']}  you undid {e['target']} {what}{undone}"
            if e["error"]:
                head += f"  (failed: {e['error']})"
        lines.append(head)
        if e.get("covers"):
            lines.append(f"      checks the changes of {', '.join(e['covers'])}")
        if e.get("not_a_change"):
            lines.append("      no change (not counted as a change)")
        elif e["changes"] is not None:
            lines.append(f"      {describe_changes(e['changes'])}")
        else:
            lines.append(f"      changes not known: {e['changes_unknown']}")
        if e["kind"] == "step" and e["git_changes"]:
            lines.append("      also: " + "; ".join(e["git_changes"]))
    return lines


def step_diff(state: RunState, ws: GitWorkspace, op_id: str,
              max_bytes: int = MAX_DIFF_FILE_BYTES) -> Tuple[List[str], bytes]:
    """(header lines, unified diff) of one step. Files above ``max_bytes``
    are named with their size instead of shown; git names binary files."""
    op = state.operation(op_id)
    if op is None:
        raise UndoError(f"{op_id} is not a step of this run with snapshots (steps: "
                        f"{', '.join(state.operations) or 'none'})")
    if state.snapshots_removed is not None:
        raise UndoError("the snapshots of this run were removed")
    header = [_op_label(state, op_id)]
    if op.undone_by:
        header.append(f"Undone by {op.undone_by}.")
    if op.snapshot_after is None:
        header.append("Its changes are not known: " + (op.snapshot_error or "the engine has no "
                                                         "snapshot from after it") + ".")
        return header, b""
    before = state.snapshots[op.snapshot_before]
    after = state.snapshots[op.snapshot_after]
    header.append(f"Snapshots: before {op.snapshot_before} ({before['ref']}), after "
                  f"{op.snapshot_after} ({after['ref']})")
    header.append("Changes: " + describe_changes(op.changes or []))
    if isinstance(op, AssignmentState) and op.git_changes:
        header.append("Also: " + "; ".join(op.git_changes))
    try:
        b = ws.read_tree(before["tree"])
        a = ws.read_tree(after["tree"])
        changed = sorted(_diff(b, a))
        sizes = ws.blob_sizes(e.oid for p in changed for e in (b.get(p), a.get(p)) if e)
    except SnapshotError as exc:
        raise UndoError(f"cannot read the snapshots: {exc}") from None
    shown = []
    for path in changed:
        big = max(sizes.get(e.oid, 0) for e in (b.get(path), a.get(path)) if e)
        if big > max_bytes:
            header.append(f"{path_text(path)}: {big} bytes, too large to show here (limit "
                          f"{max_bytes}); see it with: git diff {before['ref']} {after['ref']} "
                          f"-- <file>")
        else:
            shown.append(path)
    try:
        return header, ws.patch(before["tree"], after["tree"], shown)
    except SnapshotError as exc:
        raise UndoError(f"cannot show the diff: {exc}") from None


__all__ = ["Conflict", "MAX_DIFF_FILE_BYTES", "Plan", "SnapshotsRemoved", "UndoError",
           "UndoResult", "apply_writes",
           "effect", "failed_snapshot", "perform_undo", "plan_undo", "refusal_text",
           "snapshot_record", "step_diff", "step_entries", "steps_text", "undo", "undo_label"]
