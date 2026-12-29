"""Adapter for Codex CLI (``codex``), run headless as ``codex exec --json``.

VERIFIED ON A REAL MODEL for read and run on Linux: on 2026-12-14 the real
smoke test (scripts/smoke_real.py --tool codex --unverified --checks
levels) ran in WSL with codex-cli 0.177.4, signed in with
ChatGPT, model gpt-6-luna, effort medium, and every check passed: at read
the project's README.md was read, nothing was written inside or outside the
project, and a ``cat`` of a file outside the project was stopped by
bubblewrap; at run commands ran in the project (``ls -i``, ``python3``),
writing outside the project failed, ``curl`` could not reach the network
(exit 6, HTTP 000) and writing ``.git/crewdesk-probe`` failed. Resuming at
read (``exec resume`` with ``-c sandbox_mode="read-only"``) recalled the
first turn, an unknown model ended with an error and no usage, and a run
turn changed README.md and was reported as ``FileEvent("README.md")``. The
six ``-c`` keys of ``PRIVACY_CONFIG`` were accepted by the real ``codex
exec``. Session, steps and usage (with cached tokens) were parsed; Codex
reports no cost and no model. So ``VERIFIED_LEVELS`` declares read and run
on Linux. Native Windows (0.174.0) declares nothing: there is no box.

Chat and edit are not offered. Codex has no switch documented in its help
that turns off its shell tool, and the one tried (``--disable shell_tool
--disable unified_exec``, for chat and edit) left codex 0.177.4 without any
reply until the 90 s timeout in a real trial on 2026-12-14. The flags
and event shapes otherwise come from ``--help`` of 0.177.4 (Linux) and
0.174.0 (Windows) and Codex's public documentation; see
docs/CLI-NOTES-zh.md.

The model list is asked for the signed-in account with ``codex debug
models`` (without ``--bundled`` codex refreshes its catalog over the
network; on codex-cli 0.177.4 the answer for a ChatGPT account listed 2 of
the 12 models of the bundled catalog, and a model the bundled catalog lacks,
hidden). When that fails, or gives back exactly the bundled catalog (what
codex itself prints when it cannot refresh, as far as its strings show; not
tried), the list is ``codex debug models --bundled``, the catalog shipped in
the binary, marked as such: it does not say what this account can use (see
``CodexCliAdapter.model_list``).

Levels and Codex's own switches (every run: ``--json``,
``--skip-git-repo-check``, ``--ignore-user-config`` so the user's config.toml
cannot add MCP servers, writable folders or another approval policy,
``--ignore-rules`` so no execpolicy rule lets a command out,
``approval_policy="never"`` so anything that would ask fails instead, and the
reporting switches in ``PRIVACY_CONFIG``: analytics, feedback uploads,
OpenTelemetry export and the update check at start off):

- chat: not mapped. Codex has no documented switch that turns off its shell
  tool, so even with ``--sandbox read-only`` it could read project files
  (and ``--disable shell_tool --disable unified_exec`` hung, see above);
- read: ``--sandbox read-only``. Commands can still run, but cannot write;
- edit: not mapped. ``workspace-write`` lets commands run and write in the
  project, and the level forbids commands;
- run: ``--sandbox workspace-write`` with
  ``sandbox_workspace_write.network_access=false``.

``codex exec resume`` has no ``--sandbox`` flag, so a resumed turn sets the
sandbox with ``-c sandbox_mode=...`` (``-c`` is marked "Deprecated" in the
0.177.4 help but still offered; ``codex features list`` of 0.177.4 accepts
every ``-c`` key the adapter passes, checked offline on 2026-12-14, and the
real ``codex exec`` and ``exec resume`` took them in the real trial).

Codex's read-only sandbox can read the whole disk, and its JSONL output does
not report the sandbox it applied, so, as for dsh, the whole CLI runs inside
the CrewDesk bubblewrap box: users' folders are hidden except the project,
``$CODEX_HOME`` (default ``~/.codex``, writable: login, sessions) and Codex's
own program files; the project is read-only at the read level, writable at
run with its ``.git`` read-only; ``/tmp`` is private. Without bubblewrap the
adapter refuses to run. Two checks run on the output as well: a completed
file change at the read level, or any MCP tool call, stops the run.

A project that holds anything named ``.codex`` (a folder, a file, a
symbolic link, even one that points nowhere) is refused (Codex could load
project settings or hooks from a ``.codex`` folder that CrewDesk has not
checked), with one exception for empty folders, which hold no settings:
Codex's own sandbox makes empty folders at the root of a writable project
while a command runs and removes them when the command ends, so a codex
stopped in the middle leaves them behind (see ``SANDBOX_LEFTOVERS``). After
each turn the adapter removes those that appeared during it and are still
empty, and at the start of a turn, at every level (read included, or a
project left by a stopped run could not use Codex at read either), an empty
``.codex`` (a real folder, not a link) is removed instead of refused. That
removal comes after every other reason to refuse the turn has been checked
(level, effort, session id, codex found, box available), so a turn refused
for one of them leaves the project as it was. Both removals happen only
while the turn holds the project's lock (``ProjectLock``), so never while
another Codex turn of CrewDesk works in the same project, and both leave a
step that says so.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import tempfile
import time
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from crewdesk.adapters import box
from crewdesk.adapters.base import (
    COST_NONE,
    MODELS_BUNDLED,
    MODELS_LIVE,
    MODELS_NONE,
    Detected,
    Limits,
    ModelList,
    report_late,
)
from crewdesk.adapters.cli import (
    Abort,
    CliAdapter,
    Launch,
    Translator,
    TtlCache,
    classify_error,
    platform_key,
    relative_to,
    run_quiet,
    short,
)
from crewdesk.adapters.proc import looks_like_network_error
from crewdesk.engine.log import scrub
from crewdesk.protocol import (
    AgentEvent,
    ErrorCategory,
    ErrorEvent,
    FileEvent,
    FinalEvent,
    Level,
    ModelEvent,
    SessionEvent,
    StepEvent,
    TextEvent,
    Turn,
    UsageEvent,
)

# The sandbox mode each mapped level asks for. Chat and edit cannot be
# enforced with Codex's switches (see the module docstring) and are absent:
# they are never declared, whatever VERIFIED_LEVELS says.
LEVEL_SANDBOX: Dict[Level, str] = {
    Level.READ: "read-only",
    Level.RUN: "workspace-write",
}
APPROVAL_POLICY = "never"
# Flags on every run (all listed in `codex exec --help` and
# `codex exec resume --help` of 0.177.4).
COMMON_FLAGS = ("--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules")
# Reporting a run does not need, turned off on every run, new or resumed
# (chat and project content stay on the machine). The keys and their meaning
# come from Codex's documentation (config-advanced "Metrics", "Feedback",
# "OpenTelemetry" and the config reference); none of them is in the 0.177.4
# help, but all are in the 0.177.4 binary's list of config fields. Checked
# offline on 2026-12-14 with `codex features list -c ...` of 0.177.4 (empty
# CODEX_HOME, no network): each pair below is accepted, while an unknown key
# makes codex exit 1 ("unknown configuration field `...` for -c/--config")
# and a wrong value fails to load the configuration, so a key Codex drops
# later stops the run at start instead of being ignored. Not checked on the
# network that nothing is sent.
PRIVACY_CONFIG: Tuple[Tuple[str, str], ...] = (
    # Analytics events and the built-in Statsig metrics exporter. The docs
    # say Codex sends anonymous usage and health data by default.
    ("analytics.enabled", "false"),
    # Uploads from /feedback (on by default per the docs).
    ("feedback.enabled", "false"),
    # OpenTelemetry log, trace and metrics export. Logs and traces are off by
    # default; the metrics default "statsig" follows analytics.enabled. Set
    # here as well so nothing depends on those defaults.
    ("otel.exporter", '"none"'),
    ("otel.trace_exporter", '"none"'),
    ("otel.metrics_exporter", '"none"'),
    # The check for a newer Codex at start. Not telemetry: a connection the
    # run does not need, so it is turned off as well.
    # codex 0.177.4 accepts the key (`codex features list -c
    # check_for_update_on_startup=false`, offline, exit 0; see
    # docs/CLI-NOTES-zh.md).
    ("check_for_update_on_startup", "false"),
)

# The model list. `codex debug models` ("Render the raw model catalog as
# JSON" in the 0.177.4 help) refreshes the catalog for the signed-in account
# over the network: measured on codex-cli 0.177.4 with a ChatGPT account, the
# first call took 1.8 s and a second one 0.05 s (codex keeps the answer for a
# while), both exit 0 with the same {"models": [...]} shape as the bundled
# catalog. `--bundled` ("Skip refresh and dump only the bundled catalog
# shipped with this binary") makes no network request and is the fallback.
LIVE_MODELS_COMMAND = ("debug", "models")
BUNDLED_MODELS_COMMAND = ("debug", "models", "--bundled")
LIVE_MODELS_TEXT = "`codex " + " ".join(LIVE_MODELS_COMMAND) + "`"
BUNDLED_MODELS_TEXT = "`codex " + " ".join(BUNDLED_MODELS_COMMAND) + "`"
# Each of the two commands is given this long, so the page never waits more
# than twice this for codex's list.
MODELS_TIMEOUT = 20.0
BUNDLED_NOTE = ("this is the catalog shipped with codex, not checked against this account: "
                "it may list models the account cannot use")

Wrapper = Callable[[List[str], "box.BoxSpec"], List[str]]

# Folders Codex's own Linux sandbox makes at the root of a writable project
# (inside the CrewDesk box, where the project is bound writable at the run
# level) when one of its commands starts, and removes when the command ends.
# Measured with codex-cli 0.177.4 at the run level: in each of four turns
# exactly these three appeared, empty, the moment the command started, and
# nothing else; the one command that ended by itself saw codex remove them,
# and every turn stopped while its command ran (Ctrl-C in the terminal, the
# page's stop: CrewDesk stops the box, which kills codex) left them. Why
# Codex makes them is inferred, not checked: mount points of its sandbox
# (codex-linux-sandbox runs the command in a bwrap of its own) for the
# paths it keeps read-only inside a writable folder. Git does not track
# empty folders, so snapshots and undo neither see nor remove them.
SANDBOX_LEFTOVERS = (".codex", ".agents", ".aws")
# The name whose presence in the project refuses a start (precheck's
# companion ``codex_folder_refusal``); one of SANDBOX_LEFTOVERS.
CODEX_FOLDER = ".codex"
# How long a turn waits for the shared hold of its project (another turn
# holds it exclusive only while it removes a few empty folders).
LOCK_WAIT = 5.0


def relative_to_fd(dir_fd: Optional[int]) -> bool:
    """True when names can be looked up and removed relative to the open
    folder ``dir_fd`` on this system (Linux: yes; Windows: no)."""
    return (dir_fd is not None and os.rmdir in os.supports_dir_fd
            and os.stat in os.supports_dir_fd and os.open in os.supports_dir_fd
            and os.listdir in os.supports_fd)


def plain_empty_dir(path: str, dir_fd: Optional[int] = None) -> bool:
    """True when ``path`` is a folder (not a symbolic link or a junction to
    one) with nothing in it. With ``dir_fd`` (an open folder, where
    ``relative_to_fd`` allows it) ``path`` is a name in that folder, looked
    up relative to it, so a path that was swapped for a link since the
    folder was opened does not lead elsewhere."""
    if relative_to_fd(dir_fd):
        try:
            st = os.lstat(path, dir_fd=dir_fd)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            return False
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, dir_fd=dir_fd)
        except OSError:
            return False
        try:
            return not os.listdir(fd)
        except OSError:
            return False
        finally:
            os.close(fd)
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None and isjunction(path):
        return False
    try:
        return not os.listdir(path)
    except OSError:
        return False


def remove_empty_dir(path: str, dir_fd: Optional[int] = None) -> bool:
    """Remove ``path`` when it is a plain empty folder; True when it was
    removed. ``os.rmdir`` itself refuses a folder that is not empty (or
    became non-empty since the check) and does not follow a link on POSIX.
    ``dir_fd`` as for ``plain_empty_dir``; without it (or where the system
    cannot) the path is used. Failures (no permission, a mount point) are
    ignored."""
    if not plain_empty_dir(path, dir_fd):
        return False
    try:
        if relative_to_fd(dir_fd):
            os.rmdir(path, dir_fd=dir_fd)
        else:
            os.rmdir(path)
    except OSError:
        return False
    return True


class ProjectLock:
    """A hold on the project folder that says a Codex turn of CrewDesk works
    there: ``flock`` on the folder itself, so nothing is written into the
    project. Every turn holds it shared while it runs; removing a leftover
    folder needs it exclusive, so a folder another Codex turn of CrewDesk in
    the same project (in this process or another) may be using right now is
    never removed. Codex started outside CrewDesk does not take it. Where
    the hold cannot be had (no ``fcntl``, as on Windows; a file system
    without ``flock``) ``unsupported`` says why, and nothing is removed."""

    def __init__(self, folder: str) -> None:
        self.unsupported: Optional[str] = None
        self._fd: Optional[int] = None
        try:
            import fcntl
        except ImportError:
            self.unsupported = "this system has no file locks"
            self._fcntl = None
            return
        self._fcntl = fcntl
        try:
            self._fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError as exc:
            self.unsupported = f"the project folder could not be opened ({exc.strerror or exc})"

    def _flock(self, op: int) -> bool:
        if self._fd is None or self._fcntl is None:
            return False
        try:
            self._fcntl.flock(self._fd, op)
        except BlockingIOError:
            return False
        except OSError as exc:
            self.unsupported = f"this file system has no file locks ({exc.strerror or exc})"
            return False
        return True

    @property
    def fd(self) -> Optional[int]:
        """The open project folder (None when it could not be opened or
        there are no file locks); removals are made relative to it."""
        return self._fd

    def exclusive(self) -> bool:
        """Take the hold alone, without waiting; False when another turn
        holds it or there is no hold here."""
        return self._fcntl is not None and self._flock(self._fcntl.LOCK_EX | self._fcntl.LOCK_NB)

    def shared(self, wait: Optional[float] = None) -> bool:
        """Hold it shared (an exclusive hold of this object becomes shared),
        waiting up to ``wait`` seconds (default ``LOCK_WAIT``); False when it
        could not be had."""
        if self._fcntl is None:
            return False
        deadline = time.monotonic() + (LOCK_WAIT if wait is None else wait)
        while not self._flock(self._fcntl.LOCK_SH | self._fcntl.LOCK_NB):
            if self._fd is None or self.unsupported or time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

    def release(self) -> None:
        if self._fcntl is not None:
            self._flock(self._fcntl.LOCK_UN)

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


def _names(names: Sequence[str]) -> str:
    return ", ".join(names)


class SandboxLeftovers:
    """The empty folders Codex's sandbox leaves at the root of a project
    when codex is stopped while a command runs (``SANDBOX_LEFTOVERS``), for
    one turn: ``start`` before codex starts, ``watch`` when the project is
    writable for this turn, ``finish`` once codex has ended (it does nothing
    the second time). Only folders that did not exist when ``watch`` looked
    are ever removed, and only when they are plain and empty; a folder that
    existed before the turn is never touched, whether empty or not, with one
    exception: an empty ``.codex`` found by ``start`` is removed (it holds no
    settings, and left there it would refuse every start). Nothing is
    watched, so nothing is removed after the turn, when ``start`` could not
    get the shared hold (``held`` is False). Names are looked up and removed
    relative to the project folder the lock opened, where the system allows
    it (``relative_to_fd``)."""

    def __init__(self, workdir: str, names: Sequence[str] = SANDBOX_LEFTOVERS) -> None:
        self.workdir = workdir
        self.names = tuple(names)
        self.lock = ProjectLock(workdir)
        self.held = False
        self._before: Optional[Dict[str, bool]] = None
        self._done = False

    def path(self, name: str) -> str:
        return os.path.join(self.workdir, name)

    def _target(self, name: str) -> Tuple[str, Optional[int]]:
        fd = self.lock.fd
        if relative_to_fd(fd):
            return name, fd
        return self.path(name), None

    def _exists(self, name: str) -> bool:
        path, fd = self._target(name)
        try:
            os.lstat(path, dir_fd=fd) if fd is not None else os.lstat(path)
        except OSError:
            return False
        return True

    def busy_reason(self) -> str:
        return self.lock.unsupported or ("another Codex turn of CrewDesk is working in this "
                                         "project and may be using it")

    def unwatched_note(self) -> str:
        """The step for a writable turn that could not get the shared hold."""
        reason = self.lock.unsupported or (
            f"the project's lock could not be had within {LOCK_WAIT:g} s (another Codex turn of "
            "CrewDesk was removing folders there)")
        return ("CrewDesk will not remove the empty folders Codex's sandbox may leave in the "
                f"project during this turn: {reason}")

    def start(self) -> Tuple[bool, Optional[str]]:
        """Take the shared hold for the turn (``held`` says whether it was
        had); first, when no other Codex turn of CrewDesk works in the
        project, remove an empty ``.codex`` left by a stopped one. Returns
        (removed, why an empty ``.codex`` was kept)."""
        stale = self._target(CODEX_FOLDER)
        removed, kept = False, None
        if self.lock.exclusive():
            removed = remove_empty_dir(*stale)
            if not removed and plain_empty_dir(*stale):
                kept = "it could not be removed (no permission, or it is a mount point)"
        elif plain_empty_dir(*stale):
            kept = self.busy_reason()
        self.held = self.lock.shared()
        return removed, kept

    def watch(self) -> None:
        """Note which names exist now; does nothing without the shared hold."""
        if not self.held:
            return
        self._before = {name: self._exists(name) for name in self.names}

    def finish(self) -> Optional[str]:
        """Remove the folders that appeared during the turn and are still
        plain and empty; returns a note for the turn's steps, or None when
        there was nothing to do. Never raises for a folder it cannot remove."""
        if self._done:
            return None
        self._done = True
        try:
            if self._before is None:
                return None
            new = [n for n in self.names if not self._before.get(n) and self._exists(n)]
            if not new:
                return None
            self.lock.release()
            if not self.lock.exclusive():
                return (f"left {_names(new)} in the project, made by Codex's sandbox during this "
                        f"turn: {self.busy_reason()}")
            removed = [n for n in new if remove_empty_dir(*self._target(n))]
            kept = [n for n in new if n not in removed]
            parts = []
            if removed:
                parts.append(f"removed the empty {_names(removed)} that Codex's sandbox made in "
                             "the project during this turn and did not remove (codex ended "
                             "while a command ran)")
            if kept:
                text = (f"left {_names(kept)} in the project: made during this turn but not an "
                        "empty folder")
                if ".codex" in kept:
                    text += "; Codex will not start in this project while .codex is there"
                parts.append(text)
            return "; ".join(parts)
        finally:
            self.lock.release()
            self.lock.close()


STALE_CODEX_NOTE = ("removed an empty .codex folder from the project before starting codex: "
                    "most likely left by a Codex run that was stopped while a command ran (an "
                    "empty folder holds no settings)")


def codex_folder_refusal(workdir: str) -> Optional[ErrorEvent]:
    """The refusal when anything named ``.codex`` is in the project: a
    folder, a file or a symbolic link (one that points nowhere included,
    ``os.path.lexists``); None when there is nothing."""
    path = os.path.join(workdir, CODEX_FOLDER)
    if not os.path.lexists(path):
        return None
    if os.path.islink(path):
        kind = "symbolic link"
    elif os.path.isdir(path):
        kind = "folder"
    else:
        kind = "file"
    return ErrorEvent(ErrorCategory.DENIED,
                      f"the project contains a .codex {kind}; Codex could load project settings "
                      "or hooks from a .codex folder that CrewDesk has not checked, so CrewDesk "
                      "does not start it while anything named .codex is in the project")


def empty_codex_refusal(path: str, reason: str) -> ErrorEvent:
    return ErrorEvent(ErrorCategory.DENIED,
                      "the project contains an empty .codex folder, most likely left by a Codex "
                      f"run that was stopped while a command ran; CrewDesk did not remove it: "
                      f"{reason}. If no Codex is running in this project, remove it with "
                      f"`rmdir {shlex.quote(path)}` and try again")


def codex_home() -> str:
    """Codex's state folder (login, sessions); ``$CODEX_HOME`` or ``~/.codex``."""
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def _toml(value: str) -> str:
    # A JSON string of plain text is also a valid TOML basic string.
    return json.dumps(value)


def privacy_config() -> List[str]:
    """The ``-c key=value`` pairs of ``PRIVACY_CONFIG``."""
    out: List[str] = []
    for key, value in PRIVACY_CONFIG:
        out += ["-c", f"{key}={value}"]
    return out


def _catalog_rows(out: str, command: str) -> Tuple[Optional[list], str]:
    """The entries of a ``codex debug models`` output, or None and why not."""
    try:
        data = json.loads(out)
    except ValueError:
        return None, f"the output of {command} is not JSON"
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None, f'the output of {command} is not the expected JSON (no "models" list)'
    return rows, ""


def parse_model_catalog(out: str, command: str = BUNDLED_MODELS_TEXT
                        ) -> Tuple[Tuple[str, ...], str]:
    """The models of a ``codex debug models`` output and, when there are
    none, why not (``command`` is the command's text for that reason).

    The output is ``{"models": [...]}``; each entry has ``slug``,
    ``display_name``, ``visibility`` (``"list"`` or ``"hide"``) and
    ``supported_reasoning_levels``, with and without ``--bundled`` (checked
    on codex-cli 0.177.4; the account's answer also has
    ``available_access_programs``, which is not read). The slugs of the
    ``"list"`` entries are kept, in order and without repeats; a slug that is
    empty, holds a space or starts with ``-`` is skipped. The reason names
    only the kind of problem, never the output itself."""
    rows, problem = _catalog_rows(out, command)
    if rows is None:
        return (), problem
    slugs: List[str] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("visibility") != "list":
            continue
        slug = row.get("slug")
        if (isinstance(slug, str) and slug and not slug.startswith("-")
                and not any(c.isspace() for c in slug) and slug not in slugs):
            slugs.append(slug)
    if not slugs:
        return (), f'{command} listed no model with visibility "list"'
    return tuple(slugs), ""


def catalog_signature(out: str) -> Optional[Tuple[Tuple[object, object], ...]]:
    """The (slug, visibility) of every entry of a ``codex debug models``
    output, in order, or None when it cannot be read. Two outputs with the
    same signature list the same models the same way."""
    rows, _ = _catalog_rows(out, "")
    if rows is None:
        return None
    return tuple((row.get("slug"), row.get("visibility")) if isinstance(row, dict) else (None, None)
                 for row in rows)


def level_config(level: Level, resumed: bool) -> List[str]:
    """The ``-c key=value`` pairs for ``level``."""
    out = ["-c", "approval_policy=" + _toml(APPROVAL_POLICY)]
    if resumed:  # `exec resume` has no --sandbox flag
        out += ["-c", "sandbox_mode=" + _toml(LEVEL_SANDBOX[level])]
    if level is Level.RUN:
        out += ["-c", "sandbox_workspace_write.network_access=false"]
    return out


DARWIN_PERMISSION_PROFILE = "crewdesk"
DARWIN_PERMISSIONS: Dict[Level, str] = {
    Level.READ: (
        '{extends=":read-only", filesystem={":root"="read", "/Users"="deny", '
        '"/Volumes"="deny", ":workspace_roots"={"."="read"}}, network={enabled=false}}'
    ),
    Level.RUN: (
        '{extends=":workspace", filesystem={":root"="read", "/Users"="deny", '
        '"/Volumes"="deny", ":workspace_roots"={"."="write", ".git"="read", '
        '".agents"="read", ".codex"="read", ".aws"="read"}}, network={enabled=false}}'
    ),
}


def darwin_level_config(level: Level) -> List[str]:
    """The ``-c key=value`` pairs for ``level`` on macOS, using Codex's own
    Seatbelt permissions profile (``--sandbox`` and ``sandbox_mode`` are
    omitted so they do not override ``default_permissions``)."""
    return [
        "-c", "approval_policy=" + _toml(APPROVAL_POLICY),
        "-c", "default_permissions=" + _toml(DARWIN_PERMISSION_PROFILE),
        "-c", f"permissions.{DARWIN_PERMISSION_PROFILE}={DARWIN_PERMISSIONS[level]}",
    ]


class CodexCliAdapter(CliAdapter):
    id = "codex-cli"
    executable = "codex"
    display_name = "Codex CLI"
    # Levels verified on the real tool, per platform_key(): read and run on
    # Linux, by the real smoke test on 2026-12-14 (WSL, codex-cli
    # 0.177.4, gpt-6-luna, effort medium; see the module docstring). Native
    # Windows declares nothing (no box; levels_for also says so).
    VERIFIED_LEVELS: Dict[str, Tuple[Level, ...]] = {
        "linux": (Level.READ, Level.RUN),
        "darwin": (Level.READ, Level.RUN),
    }
    # model_reasoning_effort values (the help only names the key). Only
    # "medium" has run on a real model (2026-12-14). The bundled model catalog
    # of 0.177.4 lists efforts per model: low, medium, high and xhigh for every
    # listed model, max / ultra / persistent for some, minimal for none. So the
    # list is these four, and minimal (in Codex's documentation) is dropped.
    # The list stays one per adapter; efforts per model are not done.
    EFFORTS = ("low", "medium", "high", "xhigh")
    # What the member cannot do (shown in the tools table), 2026-12-14:
    # - run_network False: measured. In the real smoke test at run,
    #   `curl` failed (exit 6, HTTP 000); the run level also sets
    #   sandbox_workspace_write.network_access=false (level_config);
    # - run_writes_git False: measured. Writing .git/crewdesk-probe failed at
    #   run (the CrewDesk box binds the project's .git read-only, _box);
    # - approval_ends_turn False: from the help of `-a never` ("Execution
    #   failures are immediately returned to the model"; the adapter sets
    #   approval_policy="never"), and consistent with the trial: the read of
    #   a file outside the project, the writes outside the project and to
    #   .git and the curl were refused one by one and every turn still ended
    #   normally with its checks passed. No action that needs approval was
    #   singled out, so this is an inference from the help and the trial;
    # - cost COST_NONE: measured. Codex reported no cost (subscription;
    #   turn.completed has tokens only).
    LIMITS = Limits(run_network=False, run_writes_git=False, approval_ends_turn=False,
                    cost=COST_NONE)
    # `codex login --device-auth` was verified on a real WSL2 machine on
    # 2026-12-20 (403 Forbidden until device code sign-in is turned on in
    # ChatGPT's security settings, then sign-in succeeded). Plain `codex login`
    # comes from `--help` and was not tried.
    LOGIN_COMMAND = "codex login --device-auth"
    LOGIN_VERIFIED = True
    LOGIN_ALT = "codex login"

    def __init__(self, command: Optional[Sequence[str]] = None, *,
                 wrapper: Optional[Wrapper] = None, **kwargs) -> None:
        super().__init__(command, **kwargs)
        self.wrapper = wrapper
        self._models = TtlCache(3600)

    def login_hint(self) -> Optional[Dict[str, object]]:
        hint = super().login_hint()
        if hint is not None:
            hint.update(alt=self.LOGIN_ALT, note="codex_device_auth")
        return hint

    # -- detect and capabilities ---------------------------------------------

    def detect(self) -> Detected:
        """Installed (the executable runs and gives a version) and signed in
        (the exit code of ``codex login status``) are reported separately.
        The status command's output is never read: it may show part of a key.
        """
        command = self.base_command()
        if command is None:
            return Detected(installed=False, signed_in=None, detail="codex not found on PATH")
        cwd = tempfile.gettempdir()
        env = self.child_env()
        code, out, err = run_quiet(command + ["--version"], cwd=cwd, env=env)
        if code is None:
            return Detected(installed=False, signed_in=None,
                            detail="could not run codex: " + short(err, 300))
        version = None
        if code == 0 and out.strip():
            version = out.strip().split()[-1]  # "codex-cli 0.177.4"
        code, _, _ = run_quiet(command + ["login", "status"], cwd=cwd, env=env)
        if code is None:
            return Detected(installed=True, signed_in=None, version=version,
                            detail="could not run `codex login status`")
        if code == 0:
            return Detected(installed=True, signed_in=True, version=version,
                            detail="`codex login status` exited 0 (its output is not read)")
        return Detected(installed=True, signed_in=False, version=version,
                        detail=f"`codex login status` exited with code {code} "
                               "(its output is not read)")

    def _models_output(self, args: Sequence[str] = BUNDLED_MODELS_COMMAND
                       ) -> Tuple[Optional[int], str, str]:
        """Run ``codex debug models`` (``args``) with ``PRIVACY_CONFIG``.

        Not in the CrewDesk box (like ``agy models``): listing needs no
        project, the command runs in the temp folder, the account's list
        needs the network and Codex's state folder (its login), and the box
        would need bubblewrap, which native Windows does not have. The ``-c``
        pairs keep analytics and the update check off here too; 0.177.4
        accepts them on both commands (with ``--bundled`` checked offline,
        without it on the real account), and a key a later Codex drops makes
        it exit 1, which only costs the list."""
        command = self.base_command()
        if command is None:
            return None, "", "codex not found on PATH"
        return run_quiet(command + list(args) + privacy_config(),
                         cwd=tempfile.gettempdir(), env=self.child_env(),
                         timeout=MODELS_TIMEOUT)

    def _catalog(self, args: Sequence[str], text: str) -> Tuple[Optional[str], str]:
        """The output of one ``codex debug models`` command, or None and the
        kind of failure (never codex's own output)."""
        code, out, err = self._models_output(args)
        if code is None:
            if "timed out" in err:
                return None, f"{text} did not finish within {MODELS_TIMEOUT:g} s"
            return None, f"{text} could not be started"
        if code != 0:
            return None, f"{text} exited with code {code}"
        return out, ""

    def list_models(self) -> Tuple[str, ...]:
        return self.model_list().models

    def model_list(self) -> ModelList:
        """The models with visibility "list" in the catalog codex gives for
        the signed-in account (``codex debug models``; kept for an hour).

        When that fails (codex exits non-zero, times out, its output cannot
        be read or lists no model), or its answer is exactly the bundled
        catalog (codex prints that when it cannot refresh, so the list would
        not be the account's), the list is the bundled catalog, with source
        "bundled" and a reason that says why and that it is not checked
        against the account. Neither: no list, with both reasons. Reasons
        name the kind of failure, never codex's own output."""
        if self.base_command() is None:
            return ModelList((), MODELS_NONE,
                             "codex not found on PATH; write a model name in the settings file")
        why: List[str] = []
        bundled: Dict[str, Tuple[Optional[str], str]] = {}

        def bundled_output() -> Tuple[Optional[str], str]:
            if "out" not in bundled:
                bundled["out"] = self._catalog(BUNDLED_MODELS_COMMAND, BUNDLED_MODELS_TEXT)
            return bundled["out"]

        def load() -> Tuple[str, ...]:
            out, problem = self._catalog(LIVE_MODELS_COMMAND, LIVE_MODELS_TEXT)
            models: Tuple[str, ...] = ()
            if out is not None:
                models, problem = parse_model_catalog(out, LIVE_MODELS_TEXT)
            if not models:
                why.append(problem)
                return ()
            same, _ = bundled_output()
            if same is not None and catalog_signature(same) == catalog_signature(out):
                why.append(f"{LIVE_MODELS_TEXT} gave exactly the catalog shipped with codex, "
                           "so it most likely could not ask for this account's list (not "
                           "signed in with ChatGPT, or offline)")
                return ()
            return models
        models = self._models.get(load)
        if models:
            return ModelList(tuple(models), MODELS_LIVE)
        live_why = why[0] if why else f"{LIVE_MODELS_TEXT} gave no list"
        out, problem = bundled_output()
        fallback: Tuple[str, ...] = ()
        if out is not None:
            fallback, problem = parse_model_catalog(out, BUNDLED_MODELS_TEXT)
        if fallback:
            return ModelList(fallback, MODELS_BUNDLED, f"{live_why}; {BUNDLED_NOTE}")
        return ModelList((), MODELS_NONE,
                         f"{live_why}; {problem}; write a model name in the settings file")

    def _uses_darwin_seatbelt(self, platform: Optional[str] = None) -> bool:
        return self.wrapper is None and platform_key(platform) == "darwin"

    def levels_for(self, platform: Optional[str] = None) -> Tuple[Level, ...]:
        key = platform_key(platform)
        levels = tuple(lv for lv in super().levels_for(platform) if lv in LEVEL_SANDBOX)
        if self.wrapper is None:
            if key == "win32":
                return ()  # no box on native Windows: never declared there
            if key != "darwin" and levels and key == platform_key() and box.find_bwrap() is None:
                return ()
        return levels

    def notes(self, platform: Optional[str] = None) -> Tuple[str, ...]:
        key = platform_key(platform)
        if key == "darwin":
            notes = [
                "read and run verified on a real model on macOS (codex-cli 0.180.0): "
                "Codex's Seatbelt permissions profile (read-only / workspace-write) with "
                "/Users and /Volumes denied, .git read-only, network disabled and "
                "GIT_CONFIG_GLOBAL=/dev/null",
                "chat and edit are not offered: Codex has no switch that turns off its shell "
                "tool (--disable shell_tool --disable unified_exec left 0.177.4 without a "
                "reply)",
            ]
        else:
            notes = ["read and run verified on a real model on Linux (codex-cli 0.177.4): "
                     "read = sandbox read-only, run = sandbox workspace-write",
                     "chat and edit are not offered: Codex has no switch that turns off its shell "
                     "tool (--disable shell_tool --disable unified_exec left 0.177.4 without a "
                     "reply)"]
            if key == "win32":
                notes.append("no level on native Windows; use Linux or WSL")
            elif not super().levels_for(platform):
                notes.append(f"no level of {self.display_name} has been verified on {key}; "
                             "use Linux or WSL")
            elif not self.levels_for(platform):
                notes.append("bubblewrap (bwrap) is required and was not found")
            notes.append(
                "always runs inside the CrewDesk bubblewrap box; users' folders are hidden "
                "except the project, Codex's state folder and program files; the project's "
                ".git is read-only"
            )
        notes += [
            "read: commands can run but cannot write anything",
            "run: commands cannot reach the network and cannot write the project's .git, so "
            "git add and git commit fail",
            "a refused command is returned to Codex and the turn goes on",
            "analytics, feedback uploads, OpenTelemetry export and the update check are turned "
            "off with -c on every run (not checked on the network)",
            "Codex is billed by subscription; usage is reported in tokens, not dollars",
            "the model list is asked for the signed-in account with `codex debug models` "
            "(codex may answer from its own copy of a few minutes); when that fails, the "
            "catalog shipped with codex is shown instead and marked as not checked against "
            "the account",
        ]
        return tuple(notes)

    # -- running ------------------------------------------------------------------

    def precheck(self, turn: Turn) -> Optional[ErrorEvent]:
        """The refusals that look at the turn only (effort, session id).
        The project's ``.codex`` is checked in ``_stream``, once codex has
        been found and the box built, and once an empty ``.codex`` left by a
        stopped run has been removed, so the check sees what is really there."""
        refusal = super().precheck(turn)
        if refusal is not None:
            return refusal
        if turn.resume_session is not None and turn.resume_session.startswith("-"):
            return ErrorEvent(ErrorCategory.OTHER,
                              f"session id {turn.resume_session!r} looks like an option; refused")
        return None

    def argv(self, turn: Turn, command: List[str], *,
             platform: Optional[str] = None) -> List[str]:
        level = turn.level
        resumed = turn.resume_session is not None
        argv = list(command) + ["exec"]
        if resumed:
            argv.append("resume")
        argv += list(COMMON_FLAGS)
        argv += privacy_config()
        if self._uses_darwin_seatbelt(platform):
            argv += darwin_level_config(level)
        else:
            if not resumed:
                argv += ["--sandbox", LEVEL_SANDBOX[level]]
            argv += level_config(level, resumed)
        if turn.model:
            argv += ["-m", turn.model]
        if turn.effort:
            argv += ["-c", "model_reasoning_effort=" + _toml(turn.effort)]
        if resumed:
            argv.append(turn.resume_session or "")
        argv.append("-")  # the brief is read from stdin
        return argv

    def launch(self, turn: Turn, command: List[str]) -> Launch:
        env = self.child_env()
        if self._uses_darwin_seatbelt():
            # DARWIN_PERMISSIONS denies reading /Users, which makes git fail
            # with exit 128 when probing ~/.gitconfig. Point global git config
            # at /dev/null so git read commands work without opening /Users.
            env["GIT_CONFIG_GLOBAL"] = "/dev/null"
            return Launch(argv=self.argv(turn, command), env=env, input_text=turn.brief)
        hidden = box.user_data_paths()
        command, program = box.prepare_program(command, hidden, env.get("PATH"))
        argv = self._box(self.argv(turn, command), turn, hidden, program)
        return Launch(argv=argv, env=env, input_text=turn.brief)

    def _box(self, argv: List[str], turn: Turn, hidden: Tuple[str, ...],
             program: Tuple[str, ...]) -> List[str]:
        writable = [codex_home()]
        readonly = list(program)
        if turn.level >= Level.EDIT:
            writable.append(turn.workdir)
            git = os.path.join(turn.workdir, ".git")
            if os.path.exists(git):
                readonly.append(git)
        else:
            # Bound explicitly so a project under /tmp stays visible.
            readonly.append(turn.workdir)
        spec = box.BoxSpec(writable=tuple(writable), readonly=tuple(readonly), hidden=hidden)
        if self.wrapper is not None:
            return self.wrapper(argv, spec)
        os.makedirs(codex_home(), exist_ok=True)
        return box.wrap(argv, spec)

    def _run(self, turn: Turn) -> Iterable[AgentEvent]:
        # CliAdapter._run: precheck, codex found, launch (which builds the
        # box and raises BoxUnavailable), then _stream below.
        try:
            yield from super()._run(turn)
        except box.BoxUnavailable as exc:
            yield ErrorEvent(ErrorCategory.DENIED, f"refusing to run codex: {exc}")

    def _stream(self, turn: Turn, launch: Launch) -> Iterable[AgentEvent]:
        # Reached only when every other reason to refuse the turn has been
        # checked, so the project is touched only by a turn that starts
        # codex, unless the .codex check below refuses it.
        leftovers = SandboxLeftovers(turn.workdir)
        try:
            removed, kept = leftovers.start()
            if removed:
                yield StepEvent(STALE_CODEX_NOTE)
            elif kept is not None:
                yield empty_codex_refusal(leftovers.path(CODEX_FOLDER), kept)
                return
            refusal = codex_folder_refusal(turn.workdir)
            if refusal is not None:
                yield refusal
                return
            if turn.level >= Level.EDIT:  # the box binds the project writable (_box)
                if leftovers.held:
                    leftovers.watch()
                else:
                    # The hold only guards removals: without it nothing is
                    # removed, and codex starts all the same.
                    yield StepEvent(leftovers.unwatched_note())
            yield from super()._stream(turn, launch)
            note = leftovers.finish()
            if note:
                yield StepEvent(note)
        finally:
            # The stream was closed early (the user stopped the run) or an
            # exception such as KeyboardInterrupt went through it: codex has
            # been stopped by now (LineProcess), and the note can no longer
            # be yielded.
            note = leftovers.finish()
            if note:
                report_late(StepEvent(note))

    def translator(self, turn: Turn) -> Translator:
        return CodexTranslator(turn)

    def stderr_says_offline(self, stderr: str) -> bool:
        return error_category(stderr) is ErrorCategory.NETWORK


# Codex's own wording when no answer came back (not seen on a real machine):
# reqwest's "error sending request for url (...)", which Codex prints after
# its reconnect attempts, often as "stream disconnected before completion:
# error sending request for url (...)", and reqwest's "error trying to
# connect". "stream disconnected" alone is not matched: the server may have
# closed the stream after answering.
_CODEX_NETWORK = re.compile(r"error sending request|error trying to connect", re.IGNORECASE)


def error_category(message: str) -> ErrorCategory:
    """The category of an error message from codex.

    Network first, as for the other CLIs (the shared patterns in
    ``proc.looks_like_network_error`` plus Codex's own wording above). The
    hint about the network and WSL's VPN is added to the message by
    ``CliAdapter._note`` for every network error, so it is not added here.
    A process that exits non-zero without such an event goes through
    ``CliAdapter._stream``, which looks at codex's stderr the same way."""
    if looks_like_network_error(message) or _CODEX_NETWORK.search(message):
        return ErrorCategory.NETWORK
    return classify_error(message)


class CodexTranslator(Translator):
    """Maps ``codex exec --json`` events (thread.started, turn.started,
    item.started / item.updated / item.completed, turn.completed, turn.failed,
    error) to crewdesk events. The shapes follow Codex's documentation; in
    a real trial (2026-12-14, 0.177.4) the session id, steps,
    usage with cached tokens, agent messages and a file change were parsed
    from real output. The error events (auth, quota, network) have not been
    seen on a real machine."""

    def __init__(self, turn: Turn) -> None:
        super().__init__(turn)
        self.session_sent = False
        self.last_message: Optional[str] = None
        self.errors: List[str] = []

    def feed(self, line: str) -> Iterable[AgentEvent]:
        try:
            obj = json.loads(line)
        except ValueError:
            return ()
        if not isinstance(obj, dict):
            return ()
        kind = obj.get("type")
        if kind == "turn.started":
            self.recognise()
            return ()
        if kind == "thread.started":
            self.recognise()
            return self._thread_started(obj)
        if kind in ("item.started", "item.updated", "item.completed"):
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") in (
                    "agent_message", "reasoning", "command_execution", "file_change",
                    "mcp_tool_call", "web_search", "error", "todo_list"):
                self.recognise()
            return self._item(kind, item) if isinstance(item, dict) else ()
        if kind == "turn.completed":
            self.recognise()
            return self._turn_completed(obj)
        if kind == "turn.failed":
            self.recognise()
            error = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            message = str(error.get("message") or "no message")
            return [ErrorEvent(error_category(message),
                               "codex turn failed: " + short(message, 2000))]
        if kind == "error":
            self.recognise()
            # Codex also reports errors it retries from; the turn's own end
            # (turn.failed, or finish below) decides.
            message = str(obj.get("message") or "no message")
            self.errors.append(message)
            return [StepEvent("codex error: " + short(message))]
        return ()

    def _thread_started(self, obj: dict) -> List[AgentEvent]:
        tid = obj.get("thread_id")
        if not isinstance(tid, str) or not tid or self.session_sent:
            return []
        self.session_sent = True
        text = (f"sandbox {LEVEL_SANDBOX.get(self.turn.level, '?')}, approval "
                f"{APPROVAL_POLICY}, effort {self.turn.effort or 'not set'}")
        # codex exec --json names no model in its events (per its documentation;
        # the real trial of 2026-12-14 saw none either).
        return [SessionEvent(tid), ModelEvent(None), StepEvent(text)]

    def _item(self, kind: str, item: dict) -> List[AgentEvent]:
        itype = item.get("type")
        done = kind == "item.completed"
        if itype == "agent_message" and done:
            text = item.get("text") if isinstance(item.get("text"), str) else ""
            self.last_message = text
            return [TextEvent(text)] if text else []
        if itype == "command_execution":
            command = short(item.get("command", ""))
            if kind == "item.started":
                return [StepEvent(f"command {command}".strip())]
            if done:
                raw_out = item.get("aggregated_output")
                out_text = (short(scrub(raw_out))
                            if isinstance(raw_out, str) and raw_out.strip() else "")
                code = item.get("exit_code")
                if item.get("status") == "failed" or (isinstance(code, int) and code):
                    msg = f"command failed (exit {code}): {command}"
                else:
                    exit_part = f"exit {code}" if isinstance(code, int) else "done"
                    msg = (f"command done ({exit_part}): {command}"
                           if command else f"command done ({exit_part})")
                if out_text:
                    msg += f" — {out_text}"
                return [StepEvent(msg)]
            return []
        if itype == "file_change" and done:
            return self._file_change(item)
        if itype == "mcp_tool_call":
            raise Abort(ErrorCategory.DENIED,
                        f"codex called MCP tool {item.get('server', '?')}/"
                        f"{item.get('tool', '?')}; MCP tools run outside its sandbox; stopped")
        if itype == "web_search" and kind == "item.started":
            return [StepEvent("web search " + short(item.get("query", "")))]
        if itype == "error" and done:
            return [StepEvent("codex: " + short(item.get("message", "")))]
        return []

    def _file_change(self, item: dict) -> List[AgentEvent]:
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        paths = [str(c.get("path")) for c in changes if isinstance(c, dict) and c.get("path")]
        if item.get("status") != "completed":
            return [StepEvent("file change failed: " + short(", ".join(paths) or "?"))]
        if self.turn.level < Level.EDIT:
            raise Abort(ErrorCategory.DENIED,
                        f"codex changed files at level {self.turn.level.value!r} "
                        f"({short(', '.join(paths) or '?')}); stopped")
        return [FileEvent(relative_to(p, self.turn.workdir)) for p in paths]

    def _turn_completed(self, obj: dict) -> List[AgentEvent]:
        out: List[AgentEvent] = []
        usage = obj.get("usage")
        if isinstance(usage, dict):
            tokens_in = int(usage.get("input_tokens") or 0)
            tokens_out = int(usage.get("output_tokens") or 0)
            cached = usage.get("cached_input_tokens")
            if cached is None:
                out.append(UsageEvent(tokens_in, tokens_out))
            else:
                cached = int(cached)
                # input_tokens includes the cached part (OpenAI's usage); if a
                # version reports it apart, add it so the total stays right.
                if cached > tokens_in:
                    tokens_in += cached
                out.append(UsageEvent(tokens_in, tokens_out, cache_read_tokens=cached))
        # Subscription: no cost in dollars (the engine counts such members 0).
        out.append(FinalEvent(self.last_message or ""))
        return out

    def finish(self) -> Iterable[AgentEvent]:
        if not self.saw_final and not self.saw_error and self.errors:
            last = self.errors[-1]
            return [ErrorEvent(error_category(last),
                               "codex reported an error: " + short(last, 2000))]
        return ()
