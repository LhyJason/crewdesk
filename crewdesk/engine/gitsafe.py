"""Running git from the engine without running anything from the project.

Members can write into the project's ``.git`` (Claude's run level can), so
the project's git configuration is not trusted: it may name hooks, an
fsmonitor program, a pager, credential helpers, filter drivers, aliases.
``run_git`` runs git so that none of these is executed:

- Only the subcommands in ``SAFE_SUBCOMMANDS``, all built in (git never lets
  an alias replace a built-in command, and nothing else is let through, so
  aliases never run). Each one is checked for the arguments that could make
  it write somewhere or run something (see below).
- The system and global config are not read (``GIT_CONFIG_NOSYSTEM``,
  ``GIT_CONFIG_GLOBAL``). The repository's own config cannot be switched off,
  so every setting that names a program is overridden through
  ``GIT_CONFIG_COUNT`` (command-line scope, which wins over every config
  file, included files too): hooks point at an empty folder made for this
  call (that covers ``reference-transaction`` and ``post-index-change``),
  fsmonitor is off, credential helpers and askpass are cleared, all network
  protocols are refused (and lazy fetches of a partial clone with them), no
  gpg, no automatic gc or maintenance, no submodule recursion.
  ``core.excludesFile`` and ``core.attributesFile`` point at an empty file of
  the call's own, so a setting in the repository cannot make git read a file
  elsewhere as ignore or attribute rules.
- Filter, diff and merge drivers named in the repository's config are cleared
  before a subcommand that may run them on file contents (``status``,
  ``diff-tree``, ``hash-object``, ``cat-file``). Their names are read with
  ``git config --list --name-only``, run the same way. ``diff-tree`` also
  always gets ``--no-ext-diff --no-textconv --no-color``; ``hash-object`` must
  be given ``--no-filters``; ``cat-file`` may not use ``--filters`` or
  ``--textconv``.
- The environment is rebuilt: none of the caller's ``GIT_*`` variables
  (``GIT_DIR``, ``GIT_INDEX_FILE``, ``GIT_CONFIG_PARAMETERS`` ...) gets
  through except ``GIT_CEILING_DIRECTORIES``. ``GIT_OPTIONAL_LOCKS=0`` keeps
  ``status`` from rewriting the index; ``GIT_TERMINAL_PROMPT=0``, stdin closed
  (or fed with the call's own input) and ``--no-pager`` mean nothing waits for
  a person. Pathspecs are literal (``GIT_LITERAL_PATHSPECS``).
- A timeout ends the process.
- git is looked up in the absolute folders of PATH only, never in the current
  folder (on Windows a ``git.exe`` in the project could otherwise be found).
- git 2.32 or newer is needed (``GIT_CONFIG_GLOBAL``); older git is refused.

What the subcommands may change (workspace snapshots):

- Read only: ``version``, ``rev-parse``, ``status``, ``ls-files``,
  ``ls-tree``, ``cat-file``, ``diff-tree`` (``--output`` refused),
  ``for-each-ref``, ``symbolic-ref -q HEAD`` (the reading form only).
- ``hash-object -w --no-filters`` adds objects to the object store. Objects
  are content-addressed: adding one changes no branch, index or config.
- ``update-index`` and ``write-tree`` only on a private index: the caller must
  give ``index_file``, and it may not be inside the repository's git folders
  or its work tree. The user's index is never written.
- ``update-ref`` only on refs under ``refs/crewdesk/`` (one ref, or deletes
  of such refs on stdin). ``core.logAllRefUpdates`` is off, so no reflog is
  started for them; HEAD and the user's refs and their reflogs are untouched.

These subcommands that write (and the snapshot code in ``workspace.py``) are
always given the repository explicitly (``repo``: ``GIT_DIR`` and
``GIT_WORK_TREE``), never found by searching from a folder, so
``core.worktree`` or ``core.bare`` in the repository's config cannot point git
at another folder.

``init_repo`` is the one exception to "no user config": it runs ``git init``
in a folder that is not a repository yet (only when the user said yes at the
prompt), and lets git read the user's own global config there, so the user's
default branch name and template apply. There is no project config yet to
distrust; hooks, pager and prompts are still off.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

# Read-only subcommands, and the ones that write in the bounded ways listed
# in the module docstring.
READ_SUBCOMMANDS = frozenset({"version", "rev-parse", "status", "ls-files", "ls-tree",
                              "cat-file", "diff-tree", "for-each-ref", "symbolic-ref"})
WRITE_SUBCOMMANDS = frozenset({"hash-object", "update-index", "write-tree", "update-ref"})
SAFE_SUBCOMMANDS = READ_SUBCOMMANDS | WRITE_SUBCOMMANDS
# Subcommands that may run filter, diff or textconv drivers on file contents.
_CONTENT_SUBCOMMANDS = frozenset({"status", "diff-tree", "hash-object", "cat-file"})
_PRIVATE_INDEX = frozenset({"update-index", "write-tree"})

REF_NAMESPACE = "refs/crewdesk/"
MIN_GIT_VERSION = (2, 32)
DEFAULT_TIMEOUT = 20.0

# Settings that would run a program (or reach the network, or write files
# of the user's), overridden for every call. The hooks folder and the empty
# rules file are added per call.
_OVERRIDES: Tuple[Tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    ("core.askPass", ""),
    ("credential.helper", ""),
    ("core.sshCommand", ""),
    ("core.gitProxy", ""),
    ("protocol.allow", "never"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    ("submodule.recurse", "false"),
    ("diff.ignoreSubmodules", "all"),
    ("status.submoduleSummary", "false"),
    ("log.showSignature", "false"),
    ("commit.gpgSign", "false"),
    ("tag.gpgSign", "false"),
    ("core.alternateRefsCommand", ""),
    ("core.splitIndex", "false"),
    ("core.untrackedCache", "false"),
    ("core.logAllRefUpdates", "false"),
    ("color.ui", "false"),
)
_DRIVER_KEY = re.compile(r"^(filter|diff|merge)\.(.+)\.(clean|smudge|process|textconv|command"
                         r"|driver|required)$", re.IGNORECASE)

# Environment variables passed through (compared upper-case; Windows names
# are case-insensitive). Everything else, every GIT_* variable included, is
# dropped.
_KEEP_ENV = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "GIT_CEILING_DIRECTORIES",
})


class GitError(Exception):
    """git could not be run as asked (timeout, refused subcommand ...)."""


class GitUnavailable(GitError):
    """No usable git: not found on PATH, or too old."""


@dataclass(frozen=True)
class GitResult:
    code: int
    out: bytes
    err: bytes

    @property
    def ok(self) -> bool:
        return self.code == 0

    def text(self) -> str:
        return os.fsdecode(self.out)

    def error_text(self) -> str:
        return self.err.decode("utf-8", errors="replace").strip()


@dataclass(frozen=True)
class Repo:
    """A repository given to git explicitly: its own git folder (a linked
    worktree's own folder), the common git folder all worktrees share, and
    the work tree (the folder that holds ``.git``)."""

    git_dir: str
    common_dir: str
    work_tree: str


def find_git(path: Optional[str] = None) -> Optional[str]:
    """The git executable in the absolute folders of ``path`` (default: PATH),
    never in the current folder."""
    names = ("git.exe",) if os.name == "nt" else ("git",)
    for folder in (os.environ.get("PATH", "") if path is None else path).split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder):
            continue
        for name in names:
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def safe_env(hooks_dir: str, extra: Sequence[Tuple[str, str]] = (), *,
             empty_file: Optional[str] = None, user_config: bool = False) -> Dict[str, str]:
    """The environment of a safe git call: a few system variables, no GIT_*
    variables of the caller, and the overrides above as command-line config.
    ``user_config`` (``init_repo`` only) lets git read the user's global and
    system config."""
    env = {k: v for k, v in os.environ.items() if k.upper() in _KEEP_ENV}
    env.update({
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_LITERAL_PATHSPECS": "1",
        "LC_ALL": "C",
        "LANGUAGE": "C",
    })
    if not user_config:
        env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    pairs = list(_OVERRIDES) + [("core.hooksPath", hooks_dir)]
    if empty_file is not None:
        pairs += [("core.excludesFile", empty_file), ("core.attributesFile", empty_file)]
    pairs += list(extra)
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def _exec(git: str, args: Sequence[str], cwd: str, timeout: float,
          extra: Sequence[Tuple[str, str]] = (), *, repo: Optional[Repo] = None,
          index_file: Optional[str] = None, input: Optional[bytes] = None,
          user_config: bool = False) -> GitResult:
    scratch = tempfile.mkdtemp(prefix="crewdesk-git-")
    try:
        hooks_dir = os.path.join(scratch, "hooks")
        os.mkdir(hooks_dir)
        empty = os.path.join(scratch, "empty")
        with open(empty, "wb"):
            pass
        pairs = list(extra)
        env = safe_env(hooks_dir, pairs if repo is None else pairs + [("core.bare", "false")],
                       empty_file=empty, user_config=user_config)
        if repo is not None:
            env["GIT_DIR"] = repo.git_dir
            env["GIT_WORK_TREE"] = repo.work_tree
        if index_file is not None:
            env["GIT_INDEX_FILE"] = index_file
        try:
            proc = subprocess.run([git, "--no-pager", *args], cwd=cwd, env=env,
                                  input=input if input is not None else b"",
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            raise GitError(f"git {args[0]} did not finish within {timeout:g} seconds") from None
        except OSError as exc:
            raise GitUnavailable(f"cannot run {git}: {exc}") from None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return GitResult(proc.returncode, proc.stdout, proc.stderr)


_checked: Dict[str, Tuple[int, ...]] = {}


def git_version(git: str, timeout: float = DEFAULT_TIMEOUT) -> Tuple[int, ...]:
    if git not in _checked:
        result = _exec(git, ["version"], tempfile.gettempdir(), timeout)
        match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", result.text())
        if not result.ok or match is None:
            raise GitUnavailable(f"{git} did not report its version")
        _checked[git] = tuple(int(n) for n in match.groups() if n is not None)
    return _checked[git]


def file_mode_kept(repo: Repo, *, timeout: float = DEFAULT_TIMEOUT,
                   git: Optional[str] = None) -> bool:
    """Whether the repository trusts the executable bit on disk: False when
    its config says ``core.fileMode = false`` (git sets that at ``git init``
    on a file system that does not keep the bit, such as a Windows drive
    seen from WSL). Only reads the config files; runs nothing they name."""
    exe = require_git(git, timeout)
    result = _exec(exe, ["config", "--type=bool", "--get", "core.fileMode"], repo.work_tree,
                   timeout, repo=repo)
    return not (result.ok and result.text().strip() == "false")


def _driver_overrides(git: str, cwd: str, timeout: float,
                      repo: Optional[Repo] = None) -> List[Tuple[str, str]]:
    """Empty values for every filter, diff and merge driver the repository's
    config names, so none of them runs."""
    result = _exec(git, ["config", "--list", "--name-only", "-z"], cwd, timeout, repo=repo)
    if not result.ok:
        raise GitError(f"git config --list failed: {result.error_text()}")
    out: List[Tuple[str, str]] = []
    for raw in result.out.split(b"\0"):
        name = os.fsdecode(raw).strip()
        match = _DRIVER_KEY.match(name)
        if not match:
            continue
        if any(c in name for c in "\n\r="):
            raise GitError(f"the repository's config has an unusual key {name!r}; not running git")
        section, sub, _ = match.groups()
        prefix = f"{section}.{sub}"
        for key in ((f"{prefix}.clean", ""), (f"{prefix}.smudge", ""), (f"{prefix}.process", ""),
                    (f"{prefix}.required", "false")) if section.lower() == "filter" else (
                        (f"{prefix}.textconv", ""), (f"{prefix}.command", ""),
                        (f"{prefix}.driver", "")):
            if key not in out:
                out.append(key)
    return out


def check_ref(name: str) -> str:
    """``name`` if it is a ref CrewDesk may write: under ``refs/crewdesk/``,
    plain characters only."""
    if (not name.startswith(REF_NAMESPACE) or ".." in name or "//" in name
            or name.endswith(("/", ".lock", ".")) or "/." in name
            or not re.fullmatch(r"[A-Za-z0-9_./-]+", name)):
        raise GitError(f"CrewDesk only writes refs under {REF_NAMESPACE} with plain names, "
                       f"not {name!r}")
    return name


def _inside(path: str, folder: str) -> bool:
    path = os.path.normcase(os.path.realpath(path))
    folder = os.path.normcase(os.path.realpath(folder))
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _check_args(args: Sequence[str], repo: Optional[Repo], index_file: Optional[str],
                input: Optional[bytes]) -> None:
    """Refuse argument forms of the allowed subcommands that could write
    outside their bounds or run something."""
    sub, rest = args[0], list(args[1:])

    def refuse(why: str) -> GitError:
        return GitError(f"git {sub}: {why}")

    if sub in WRITE_SUBCOMMANDS and repo is None:
        raise refuse("needs the repository given explicitly (repo=...)")
    if sub in _PRIVATE_INDEX:
        if index_file is None:
            raise refuse("only runs on a private index (index_file=...)")
        assert repo is not None
        for folder in (repo.git_dir, repo.common_dir, repo.work_tree):
            if _inside(index_file, folder):
                raise refuse(f"the private index {index_file} may not be inside {folder}")
    if sub == "symbolic-ref" and rest != ["-q", "HEAD"]:
        raise refuse("only the reading form 'symbolic-ref -q HEAD' is allowed")
    if sub == "diff-tree" and any(a.startswith(("--output", "--ext-diff", "--textconv"))
                                  for a in rest):
        raise refuse("--output, --ext-diff and --textconv are not allowed")
    if sub == "cat-file" and any(a.startswith(("--filters", "--textconv", "--path"))
                                 for a in rest):
        raise refuse("--filters, --textconv and --path are not allowed")
    if sub == "hash-object":
        if "--no-filters" not in rest or any(a.startswith("--path") for a in rest):
            raise refuse("must be run with --no-filters and without --path")
    if sub == "update-index" and rest != ["-z", "--index-info"]:
        raise refuse("only '-z --index-info' is allowed")
    if sub == "write-tree" and rest:
        raise refuse("takes no arguments here")
    if sub == "update-ref":
        if rest == ["--stdin"]:
            for line in (input or b"").decode("utf-8", errors="replace").splitlines():
                parts = line.split(" ")
                if len(parts) != 2 or parts[0] != "delete":
                    raise refuse(f"only 'delete <ref>' lines are allowed on stdin, not {line!r}")
                check_ref(parts[1])
            return
        positional = [a for a in rest if a != "--no-deref"]
        if positional[:1] == ["-d"]:
            positional = positional[1:]
            if len(positional) not in (1, 2):
                raise refuse("expected '-d <ref> [<old>]'")
        elif len(positional) not in (2, 3):
            raise refuse("expected '<ref> <new> [<old>]'")
        if any(a.startswith("-") for a in positional):
            raise refuse(f"unexpected option in {positional}")
        check_ref(positional[0])


def run_git(args: Sequence[str], cwd: str, *, timeout: float = DEFAULT_TIMEOUT,
            git: Optional[str] = None, repo: Optional[Repo] = None,
            index_file: Optional[str] = None, input: Optional[bytes] = None,
            drivers: Optional[Sequence[Tuple[str, str]]] = None) -> GitResult:
    """Run ``git <args>`` in ``cwd`` without executing anything the project
    configures. ``args[0]`` must be one of ``SAFE_SUBCOMMANDS``, used in the
    forms the module docstring allows. ``repo`` gives git the repository
    explicitly instead of letting it search from ``cwd`` (required for the
    subcommands that write); ``index_file`` is a private index; ``input`` is
    fed to stdin; ``drivers`` are the driver overrides when the caller has
    already read them (otherwise they are read here when needed).

    A non-zero exit is returned, not raised; a timeout, a refused subcommand
    or a missing or too old git raise ``GitError``."""
    args = list(args)
    if not args or args[0] not in SAFE_SUBCOMMANDS:
        raise GitError(f"git subcommand {args[0] if args else None!r} is not allowed here "
                       f"(allowed: {', '.join(sorted(SAFE_SUBCOMMANDS))})")
    _check_args(args, repo, index_file, input)
    if args[0] == "diff-tree":
        args[1:1] = ["--no-ext-diff", "--no-textconv", "--no-color"]
    exe = require_git(git, timeout)
    extra: List[Tuple[str, str]] = []
    if args[0] in _CONTENT_SUBCOMMANDS:
        extra = list(drivers) if drivers is not None else _driver_overrides(exe, cwd, timeout,
                                                                             repo)
    return _exec(exe, args, cwd, timeout, extra, repo=repo, index_file=index_file, input=input)


def require_git(git: Optional[str] = None, timeout: float = DEFAULT_TIMEOUT) -> str:
    """The git executable to use; raises ``GitUnavailable`` when there is none
    or it is older than ``MIN_GIT_VERSION``."""
    exe = git or find_git()
    if exe is None:
        raise GitUnavailable("git was not found on PATH")
    version = git_version(exe, timeout)
    if version[:2] < MIN_GIT_VERSION:
        raise GitUnavailable(f"git {'.'.join(map(str, version))} is too old; CrewDesk needs "
                             f"{'.'.join(map(str, MIN_GIT_VERSION))} or newer to run it safely")
    return exe


def driver_overrides(repo: Repo, *, timeout: float = DEFAULT_TIMEOUT,
                     git: Optional[str] = None) -> List[Tuple[str, str]]:
    """The driver overrides of ``repo``, to pass as ``drivers`` to several
    calls in a row."""
    return _driver_overrides(require_git(git, timeout), repo.work_tree, timeout, repo)


def init_repo(folder: str, *, timeout: float = DEFAULT_TIMEOUT,
              git: Optional[str] = None) -> GitResult:
    """``git init`` in ``folder``, which must not be inside a repository yet.
    The user's own global config is read (default branch, template); hooks,
    pager and prompts stay off. Only for an explicit yes from the user."""
    exe = require_git(git, timeout)
    return _exec(exe, ["init", "-q"], folder, timeout, user_config=True)


__all__ = ["DEFAULT_TIMEOUT", "GitError", "GitResult", "GitUnavailable", "MIN_GIT_VERSION",
           "READ_SUBCOMMANDS", "REF_NAMESPACE", "Repo", "SAFE_SUBCOMMANDS", "WRITE_SUBCOMMANDS",
           "check_ref", "driver_overrides", "file_mode_kept", "find_git", "git_version",
           "init_repo", "require_git", "run_git", "safe_env"]
