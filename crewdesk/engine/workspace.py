"""Workspace snapshots (DESIGN section 9).

Before every assignment that may change files (levels edit and run) the
engine records the project folder, and records it again when the assignment
ends. A snapshot is a git tree object in the project's own repository,
kept alive by a hidden ref ``refs/crewdesk/<run id>/<snapshot id>`` (the
snapshots share the repository's object store; they are not in the app data
folder). Nothing the user sees changes:
not HEAD, not a branch, not the index, not the stash, not a reflog of the
user's refs, not the config, not a file or its timestamps in the work tree.

How a snapshot is taken (every git call through ``gitsafe.run_git``, with
``GIT_DIR`` and ``GIT_WORK_TREE`` given explicitly, so ``core.worktree`` or
``core.bare`` in the repository's config cannot point it elsewhere):

1. ``git ls-files -z --cached --others --exclude-standard --full-name``
   (limited to the project folder when it is a subfolder of the repository)
   lists the files: tracked ones and untracked ones that are not ignored.
   Ignore rules are the ``.gitignore`` files and ``.git/info/exclude``;
   ``core.excludesFile`` is replaced by an empty file (the repository's
   setting and the user's global ignore file are not used).
2. Each listed path is looked at on disk (``lstat``): a file missing on disk
   is left out (deleted), a directory is a submodule or nested repository and
   is not covered, a symbolic link is stored as a link (mode 120000, its
   target as content), a regular file with its executable bit (POSIX only,
   and not when the repository says ``core.fileMode = false``, as git does
   on a file system that does not keep the bit).
3. ``git hash-object -w --no-filters --stdin-paths`` stores every file's
   bytes exactly as they are on disk: no clean filter, no line-ending
   conversion, no ``ident``, no ``working-tree-encoding``, whatever the
   attributes or ``core.autocrlf`` say.
4. ``git update-index -z --index-info`` builds a private, temporary index
   (outside the repository) from those entries and ``git write-tree`` turns
   it into a tree. The user's index is only read (step 1), never written.
5. ``git update-ref --no-deref refs/crewdesk/<run>/<id> <tree>`` keeps the
   tree. ``core.logAllRefUpdates`` is off, so no reflog is started.

Restoring is done here in Python, not by git checkout: ``git cat-file
--batch`` gives the stored bytes, each one is checked against its object id
(so an object borrowed from an alternate store or changed on disk is not
trusted), and written to the file with its mode. Nothing is converted on the
way, so a file comes back byte for byte.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from crewdesk.engine.gitsafe import (
    GitError,
    GitResult,
    REF_NAMESPACE,
    Repo,
    check_ref,
    driver_overrides,
    file_mode_kept,
    run_git,
)
from crewdesk.engine.project import find_git_dirs, path_key

JsonDict = Dict[str, object]

SNAPSHOT_TIMEOUT = 300.0  # seconds for one git call of a snapshot (hashing all files)
MODE_FILE = "100644"
MODE_EXEC = "100755"
MODE_LINK = "120000"


class SnapshotError(Exception):
    """A snapshot could not be taken or read (no repository, no usable git,
    a broken repository, a timeout ...). The message says why."""


@dataclass(frozen=True)
class Entry:
    """One file of a snapshot."""

    mode: str
    oid: str


Tree = Dict[bytes, Entry]  # path (git's bytes, "/"-separated, from the top) -> entry


@dataclass
class Capture:
    """The work tree as it was, stored as a tree object (not yet kept by a ref)."""

    tree: str
    files: int
    bytes: int
    not_covered: List[JsonDict] = field(default_factory=list)
    git: JsonDict = field(default_factory=dict)

    def to_json(self) -> JsonDict:
        return {"tree": self.tree, "files": self.files, "bytes": self.bytes,
                "not_covered": list(self.not_covered), "git": dict(self.git)}


def path_text(path: bytes) -> str:
    """A path as shown and logged (names that are not UTF-8 keep their bytes
    as escapes)."""
    return path.decode("utf-8", errors="backslashreplace")


def c_quote(path: bytes) -> bytes:
    """``path`` quoted the way git unquotes a line of ``--stdin-paths``."""
    out = bytearray(b'"')
    for byte in path:
        if byte in (0x22, 0x5C):  # " and \
            out += b"\\" + bytes([byte])
        elif byte < 0x20 or byte == 0x7F:
            out += b"\\%03o" % byte
        else:
            out.append(byte)
    out += b'"'
    return bytes(out)


def _arg(path: bytes) -> str:
    """A snapshot path as a command-line argument (git for Windows takes
    UTF-8; elsewhere the bytes go through unchanged)."""
    return path.decode("utf-8") if os.name == "nt" else os.fsdecode(path)


def _check(result: GitResult, what: str) -> bytes:
    if not result.ok:
        lines = result.error_text().splitlines()
        raise SnapshotError(f"{what} failed: {lines[0] if lines else f'exit code {result.code}'}")
    return result.out


def _digest(data: Optional[bytes]) -> Optional[str]:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _read_bytes(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SnapshotError(f"cannot read {path}: {exc.strerror or exc}") from None


class NoSnapshots:
    """For tests and demos of the engine without a repository: no snapshot
    is ever taken and nothing is recorded about one (the engine then works
    without snapshots). ``crewdesk run`` never uses it."""

    enabled = False


class GitWorkspace:
    """Snapshots of one project folder in its git repository."""

    enabled = True

    def __init__(self, workdir: str, *, git: Optional[str] = None,
                 timeout: float = SNAPSHOT_TIMEOUT) -> None:
        self.workdir = os.path.realpath(workdir)
        self.git = git
        self.timeout = timeout
        self._repo: Optional[Repo] = None
        self.prefix = b""  # the project folder from the top of the work tree, "" or b"a/b"
        self.object_format = "sha1"
        self.exec_bit = False  # whether the executable bit on disk is recorded
        self._trees: Dict[str, Tree] = {}

    # -- the repository -------------------------------------------------------------

    def repo(self) -> Repo:
        """The repository, found by reading ``.git`` and confirmed by git
        itself (git must accept it and place its git folder in the same
        place). Raises SnapshotError otherwise."""
        if self._repo is not None:
            return self._repo
        dirs = find_git_dirs(self.workdir)
        if dirs is None:
            raise SnapshotError(f"{self.workdir} is not inside a git repository")
        try:
            result = run_git(["rev-parse", "--absolute-git-dir", "--git-common-dir",
                              "--show-object-format"], self.workdir, git=self.git)
        except GitError as exc:
            raise SnapshotError(str(exc)) from None
        lines = _check(result, "git rev-parse").decode("utf-8", errors="replace").splitlines()
        if len(lines) < 3:
            raise SnapshotError("git rev-parse gave an unexpected answer")
        git_dir = os.path.realpath(lines[0])
        common = os.path.realpath(os.path.join(self.workdir, lines[1]))
        if path_key(git_dir) != path_key(dirs.git_dir) or path_key(common) != path_key(
                dirs.common_dir):
            raise SnapshotError(f"git places the repository at {git_dir}, not {dirs.git_dir}; "
                                "not taking a snapshot")
        rel = os.path.relpath(self.workdir, dirs.top)
        if rel == os.curdir:
            prefix = ""
        else:
            prefix = rel.replace(os.sep, "/")
            if prefix.split("/")[0].lower() == ".git" or prefix.startswith(".."):
                raise SnapshotError(f"the project folder {self.workdir} is inside the git folder")
        self.prefix = prefix.encode("utf-8") if os.name == "nt" else os.fsencode(prefix)
        self.object_format = lines[2].strip()
        if self.object_format not in ("sha1", "sha256"):
            raise SnapshotError(f"unknown object format {self.object_format!r}")
        repo = Repo(git_dir=dirs.git_dir, common_dir=dirs.common_dir, work_tree=dirs.top)
        try:
            self.exec_bit = os.name != "nt" and file_mode_kept(repo, git=self.git,
                                                                 timeout=self.timeout)
        except GitError as exc:
            raise SnapshotError(str(exc)) from None
        self._repo = repo
        return self._repo

    def _git(self, args: Sequence[str], *, input: Optional[bytes] = None,
             index_file: Optional[str] = None, drivers=None, what: str = "") -> bytes:
        repo = self.repo()
        try:
            result = run_git(args, repo.work_tree, git=self.git, repo=repo, input=input,
                             index_file=index_file, drivers=drivers, timeout=self.timeout)
        except GitError as exc:
            raise SnapshotError(str(exc)) from None
        return _check(result, what or f"git {args[0]}")

    def fs_path(self, path: bytes) -> str:
        """The file on disk for a snapshot path."""
        top = self.repo().work_tree
        text = path.decode("utf-8") if os.name == "nt" else os.fsdecode(path)
        return os.path.join(top, *text.split("/"))

    def in_project(self, path: bytes) -> bool:
        return not self.prefix or path.startswith(self.prefix + b"/")

    # -- taking a snapshot ----------------------------------------------------------

    def capture(self) -> Capture:
        """Store the project folder's files as a tree object. Nothing is kept
        by a ref yet (see ``keep``)."""
        repo = self.repo()
        drivers = self._drivers()
        spec = ["--", _arg(self.prefix)] if self.prefix else []
        listed = self._git(["ls-files", "-z", "--cached", "--others", "--exclude-standard",
                            "--full-name", *spec], what="git ls-files")
        paths: List[bytes] = []
        seen = set()
        for raw in listed.split(b"\0"):
            if raw and raw not in seen:
                seen.add(raw)
                paths.append(raw)
        paths.sort()
        entries: List[Tuple[bytes, str]] = []  # (path, mode) in the order hashed
        to_hash: List[bytes] = []  # what hash-object reads, quoted
        not_covered: List[JsonDict] = []
        total = 0
        scratch = tempfile.mkdtemp(prefix="crewdesk-snap-")
        try:
            for path in paths:
                if path.endswith(b"/"):
                    not_covered.append({"path": path_text(path[:-1]),
                                        "why": "a nested git repository: its files are not "
                                               "in the snapshot"})
                    continue
                full = self.fs_path(path)
                try:
                    st = os.lstat(full)
                except (FileNotFoundError, NotADirectoryError):
                    continue  # deleted: not in the snapshot
                except OSError as exc:
                    raise SnapshotError(f"cannot look at {path_text(path)}: "
                                        f"{exc.strerror or exc}") from None
                if stat.S_ISLNK(st.st_mode):
                    target = os.readlink(full)
                    data = (target.replace("\\", "/").encode("utf-8") if os.name == "nt"
                            else os.fsencode(target))
                    holder = os.path.join(scratch, f"link{len(to_hash)}")
                    with open(holder, "wb") as f:
                        f.write(data)
                    entries.append((path, MODE_LINK))
                    to_hash.append(c_quote(holder.encode("utf-8") if os.name == "nt"
                                           else os.fsencode(holder)))
                    total += len(data)
                elif stat.S_ISREG(st.st_mode):
                    executable = self.exec_bit and bool(st.st_mode & stat.S_IXUSR)
                    entries.append((path, MODE_EXEC if executable else MODE_FILE))
                    to_hash.append(c_quote(path))
                    total += st.st_size
                elif stat.S_ISDIR(st.st_mode):
                    not_covered.append({"path": path_text(path),
                                        "why": "a submodule or nested git repository: its files "
                                               "are not in the snapshot"})
                else:
                    not_covered.append({"path": path_text(path),
                                        "why": "not a regular file or symbolic link"})
            index_file = os.path.join(scratch, "index")
            if entries:
                out = self._git(["hash-object", "-w", "--no-filters", "--stdin-paths"],
                                input=b"\n".join(to_hash) + b"\n", drivers=drivers,
                                what="git hash-object")
                oids = out.decode("ascii", errors="replace").split()
                if len(oids) != len(entries):
                    raise SnapshotError("git hash-object did not hash every file")
                info = b"".join(b"%s %s\t%s\0" % (mode.encode(), oid.encode(), path)
                                for (path, mode), oid in zip(entries, oids))
                self._git(["update-index", "-z", "--index-info"], input=info,
                          index_file=index_file, what="git update-index (private index)")
            tree = self._git(["write-tree"], index_file=index_file,
                             what="git write-tree (private index)").decode().strip()
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return Capture(tree=tree, files=len(entries), bytes=total, not_covered=not_covered,
                       git=self.git_state())

    def keep(self, run_id: str, snapshot_id: str, tree: str) -> str:
        """Keep ``tree`` alive with the ref of this snapshot; returns the ref."""
        try:
            ref = check_ref(f"{REF_NAMESPACE}{run_id}/{snapshot_id}")
        except GitError as exc:
            raise SnapshotError(str(exc)) from None
        self._git(["update-ref", "--no-deref", ref, tree], what="git update-ref")
        return ref

    def git_state(self) -> JsonDict:
        """What the user's own git state looks like, to notice a step that
        committed, moved HEAD, staged files or changed refs: HEAD's commit,
        the current branch, a hash of the index file, a hash of every ref
        outside refs/crewdesk/, a hash of .git/info/exclude."""
        repo = self.repo()
        try:
            head = run_git(["rev-parse", "-q", "--verify", "HEAD"], repo.work_tree, git=self.git,
                           repo=repo)
            branch = run_git(["symbolic-ref", "-q", "HEAD"], repo.work_tree, git=self.git,
                             repo=repo)
            refs = run_git(["for-each-ref", "--format=%(objectname) %(refname)"],
                           repo.work_tree, git=self.git, repo=repo)
        except GitError as exc:
            raise SnapshotError(str(exc)) from None
        _check(refs, "git for-each-ref")
        listed = b"\n".join(line for line in refs.out.splitlines()
                            if not line.split(b" ", 1)[-1].startswith(REF_NAMESPACE.encode()))
        return {
            "head": head.text().strip() if head.ok and head.out.strip() else None,
            "branch": branch.text().strip() if branch.ok and branch.out.strip() else None,
            "index": _digest(_read_bytes(os.path.join(repo.git_dir, "index"))),
            "refs": hashlib.sha256(listed).hexdigest(),
            "exclude": _digest(_read_bytes(os.path.join(repo.common_dir, "info", "exclude"))),
        }

    def _drivers(self):
        try:
            return driver_overrides(self.repo(), git=self.git, timeout=self.timeout)
        except GitError as exc:
            raise SnapshotError(str(exc)) from None

    # -- reading snapshots ----------------------------------------------------------

    def read_tree(self, tree: str) -> Tree:
        """Every file of a snapshot."""
        if tree not in self._trees:
            out = self._git(["ls-tree", "-r", "-z", "--full-tree", tree], what="git ls-tree")
            files: Tree = {}
            for item in out.split(b"\0"):
                if not item:
                    continue
                meta, _, path = item.partition(b"\t")
                mode, kind, oid = meta.decode("ascii").split(" ")
                if kind == "blob":
                    files[path] = Entry(mode, oid)
            self._trees[tree] = files
        return self._trees[tree]

    def changes(self, before: str, after: str) -> List[JsonDict]:
        """What changed from one snapshot to another, renames found by git:
        ``[{"path", "change": added|modified|deleted|renamed, "from"?}]``."""
        out = self._git(["diff-tree", "-r", "-z", "-M", "--raw", before, after],
                        what="git diff-tree")
        items = out.split(b"\0")
        result: List[JsonDict] = []
        i = 0
        while i < len(items):
            meta = items[i]
            if not meta.startswith(b":"):
                i += 1
                continue
            status = meta.split(b" ")[-1].decode("ascii")
            if status[0] in "RC":
                old, new = items[i + 1], items[i + 2]
                i += 3
                if status[0] == "R":
                    result.append({"path": path_text(new), "change": "renamed",
                                   "from": path_text(old)})
                else:
                    result.append({"path": path_text(new), "change": "added"})
                continue
            path = items[i + 1]
            i += 2
            kind = {"A": "added", "D": "deleted"}.get(status[0], "modified")
            result.append({"path": path_text(path), "change": kind})
        return result

    def patch(self, before: str, after: str, paths: Sequence[bytes]) -> bytes:
        """The unified diff of ``paths`` between two snapshots (binary files
        are named, not dumped; that is git's own test)."""
        if not paths:
            return b""
        args = ["diff-tree", "-r", "-p", "-M", before, after, "--"]
        args += [_arg(p) for p in paths]
        return self._git(args, what="git diff-tree -p")

    def blob_sizes(self, oids: Iterable[str]) -> Dict[str, int]:
        wanted = sorted(set(oids))
        if not wanted:
            return {}
        out = self._git(["cat-file", "--batch-check"], input="\n".join(wanted).encode() + b"\n",
                        what="git cat-file --batch-check")
        sizes: Dict[str, int] = {}
        for line in out.decode("ascii", errors="replace").splitlines():
            parts = line.split()
            if len(parts) == 3:
                sizes[parts[0]] = int(parts[2])
        return sizes

    def read_blobs(self, oids: Iterable[str]) -> Dict[str, bytes]:
        """The stored bytes of each blob, each checked against its id."""
        wanted = sorted(set(oids))
        if not wanted:
            return {}
        out = self._git(["cat-file", "--batch"], input="\n".join(wanted).encode() + b"\n",
                        what="git cat-file --batch")
        blobs: Dict[str, bytes] = {}
        pos = 0
        for oid in wanted:
            end = out.index(b"\n", pos)
            header = out[pos:end].decode("ascii", errors="replace").split()
            if len(header) != 3 or header[1] != "blob" or header[0] != oid:
                raise SnapshotError(f"the stored file {oid} is missing or not a file "
                                    f"(git said {' '.join(header)!r})")
            size = int(header[2])
            data = out[end + 1:end + 1 + size]
            pos = end + 1 + size + 1
            algo = hashlib.sha1 if self.object_format == "sha1" else hashlib.sha256
            if algo(b"blob %d\0" % size + data).hexdigest() != oid:
                raise SnapshotError(f"the stored file {oid} does not match its id; not using it")
            blobs[oid] = data
        return blobs

    # -- the refs -------------------------------------------------------------------

    def list_refs(self, run_id: Optional[str] = None) -> List[Tuple[str, str]]:
        """(ref, object id) of the snapshot refs of one run, or of every run."""
        pattern = f"{REF_NAMESPACE}{run_id}/" if run_id else REF_NAMESPACE
        out = self._git(["for-each-ref", "--format=%(refname) %(objectname)", pattern],
                        what="git for-each-ref")
        refs = []
        for line in out.decode("utf-8", errors="replace").splitlines():
            name, _, oid = line.partition(" ")
            if name.startswith(pattern):
                refs.append((name, oid))
        return refs

    def remove_refs(self, refs: Sequence[str]) -> None:
        for ref in refs:
            check_ref(ref)
        if refs:
            self._git(["update-ref", "--stdin"],
                      input="".join(f"delete {ref}\n" for ref in refs).encode(),
                      what="git update-ref --stdin")


def git_changes(before: JsonDict, after: JsonDict) -> List[str]:
    """What happened to the user's git state between two snapshots, in words."""
    notes = []
    if before.get("branch") != after.get("branch"):
        notes.append(f"the current branch changed from {before.get('branch') or 'none (detached)'}"
                     f" to {after.get('branch') or 'none (detached)'}")
    if before.get("head") != after.get("head"):
        notes.append(f"HEAD moved from {before.get('head') or 'no commit'} to "
                     f"{after.get('head') or 'no commit'} (commits were made, or a checkout "
                     "or reset)")
    if before.get("index") != after.get("index"):
        notes.append("the staging area (index) changed")
    if before.get("refs") != after.get("refs"):
        notes.append("branches, tags or the stash changed")
    if before.get("exclude") != after.get("exclude"):
        notes.append("the ignore rules in .git/info/exclude changed: files they now hide are "
                     "not seen by the snapshots")
    return notes


__all__ = ["Capture", "Entry", "GitWorkspace", "MODE_EXEC", "MODE_FILE", "MODE_LINK",
           "NoSnapshots", "SNAPSHOT_TIMEOUT", "SnapshotError", "Tree", "c_quote", "git_changes",
           "path_text"]
