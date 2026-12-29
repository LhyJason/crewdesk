"""Running a whole CLI inside a platform sandbox box.

On Linux the box uses bubblewrap (``bwrap``); on macOS it uses Seatbelt
(``sandbox-exec``). It is for CLIs whose own switches cannot be trusted to keep
them inside their level. The box blocks writes everywhere except what the
caller lists: the tool's own state folders and, for the edit and run levels,
the project folder (plus a private temp folder on macOS). Paths listed as
read-only stay non-writable even inside a writable folder (for example the
project's ``.git``). On Linux ``/tmp`` is a private, empty tmpfs by default.
The network is left open because the tool has to reach its model.

Folders listed as hidden (see ``user_data_paths``: on Linux ``/home``, the
home folder, ``/mnt``, ``/media``, ``/run/media``, ``/run/user``; on macOS
``/Users``, the home folder, ``/Volumes``) cannot be read except for the
listed writable and read-only paths under them. ``prepare_program`` works out
which program files under a hidden folder a command needs and keeps them
readable. Hiding is about reading: system folders and world-readable files
outside the hidden folders stay readable.

There is no fallback: without bubblewrap on Linux, without ``sandbox-exec``
on macOS, or on native Windows, ``wrap`` raises ``BoxUnavailable`` and the
caller must refuse to run.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from crewdesk.adapters.base import AdapterError


class BoxUnavailable(AdapterError):
    """The platform sandbox box cannot be used here; the tool must not be run unboxed."""


@dataclass(frozen=True)
class BoxSpec:
    writable: Tuple[str, ...] = ()
    readonly: Tuple[str, ...] = ()
    private_tmp: bool = True
    hidden: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for path in self.writable + self.readonly + self.hidden:
            if not os.path.isabs(path):
                raise ValueError(f"box paths must be absolute, got {path!r}")


# System files that may be symlinks into a hidden folder (WSL keeps
# /etc/resolv.conf under /mnt/wsl); their targets are bound back read-only.
SYSTEM_LINKS = ("/etc/resolv.conf",)


def _inside(path: str, folders: Sequence[str]) -> bool:
    return any(path == f or path.startswith(f.rstrip("/") + "/") for f in folders)


def _outermost(paths: Sequence[str]) -> Tuple[str, ...]:
    """The paths that are not inside another listed path, in order."""
    out: List[str] = []
    for path in sorted(set(paths), key=len):
        if not _inside(path, out):
            out.append(path)
    return tuple(out)


def user_data_paths(platform: Optional[str] = None) -> Tuple[str, ...]:
    """Folders that hold users' own files, to hide inside the box.

    Linux: ``/home`` and the current home folder, ``/mnt`` and ``/media`` (on
    WSL ``/mnt`` holds the Windows drives, including the Windows user folder),
    ``/run/media`` and ``/run/user`` (per-user runtime files and sockets).
    macOS: ``/Users``, the current home folder, and ``/Volumes``.
    """
    plat = platform or sys.platform
    if plat.startswith("linux"):
        candidates = ["/home", os.path.expanduser("~"), "/mnt", "/media", "/run/media", "/run/user"]
    elif plat == "darwin":
        candidates = ["/Users", os.path.expanduser("~"), "/Volumes"]
    else:
        return ()
    return _outermost([p for p in candidates
                       if os.path.isabs(p) and p != "/" and os.path.isdir(p)])


def _package_root(path: str, stop: Sequence[str]) -> str:
    """Nearest ``node_modules`` ancestor (outermost inside ``stop``), else
    nearest folder above ``path`` with a ``package.json``, else the file's folder."""
    folder = os.path.dirname(path)
    outermost_nm: Optional[str] = None
    probe = folder
    while _inside(probe, stop) and probe not in stop:
        if os.path.basename(probe) == "node_modules":
            outermost_nm = probe
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    if outermost_nm is not None:
        return outermost_nm
    probe = folder
    while _inside(probe, stop) and probe not in stop:
        if os.path.isfile(os.path.join(probe, "package.json")):
            return probe
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    return folder


def _program_root(path: str, stop: Sequence[str]) -> str:
    folder = os.path.dirname(path)
    if os.path.basename(folder) == "bin":  # an installed runtime: <prefix>/bin/<name>
        return os.path.dirname(folder)
    return _package_root(path, stop)


def _shebang(path: str) -> Optional[List[str]]:
    try:
        with open(path, "rb") as f:
            first = f.readline(256)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    return first[2:].decode("utf-8", "replace").split()


def prepare_program(command: Sequence[str], hidden: Sequence[str],
                    path_env: Optional[str] = None) -> Tuple[List[str], Tuple[str, ...]]:
    """Make ``command`` runnable when its files live under hidden folders.

    Returns the command to run and the folders to bind back read-only. Symlinks
    are resolved; a script started through a ``#!`` line (``#!/usr/bin/env
    node`` included) is run as ``<interpreter> <script>`` so the interpreter is
    not looked up through a hidden PATH entry. For every program file under a
    hidden folder its install root is bound back: ``<prefix>`` for
    ``<prefix>/bin/<name>``, otherwise the nearest folder with a package.json,
    otherwise the file's own folder. Arguments that are not existing files are
    left alone.
    """
    argv = list(command)
    if not argv or not hidden:
        return argv, ()
    exe = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0], path=path_env)
    if exe:
        real = os.path.realpath(exe)
        argv[0] = real
        line = _shebang(real)
        if line:
            interp, extra = line[0], line[1:]
            if os.path.basename(interp) == "env" and extra and not extra[0].startswith("-"):
                interp, extra = shutil.which(extra[0], path=path_env) or extra[0], extra[1:]
            if os.path.isabs(interp):
                argv = [os.path.realpath(interp)] + extra + argv
    roots = []
    for i, arg in enumerate(argv):
        if os.path.isabs(arg) and os.path.isfile(arg):
            real = os.path.realpath(arg)
            argv[i] = real
            if _inside(real, hidden):
                roots.append(_program_root(real, hidden) if i == 0 else _package_root(real, hidden))
    return argv, _outermost(roots)


def find_bwrap(platform: Optional[str] = None) -> Optional[str]:
    """Path of the bwrap executable, or None (always None off Linux)."""
    if not (platform or sys.platform).startswith("linux"):
        return None
    return shutil.which("bwrap")


def find_sandbox_exec(platform: Optional[str] = None) -> Optional[str]:
    """Path of macOS ``sandbox-exec``, or None (always None off macOS)."""
    if (platform or sys.platform) != "darwin":
        return None
    found = shutil.which("sandbox-exec")
    if found:
        return found
    if os.path.isfile("/usr/bin/sandbox-exec"):
        return "/usr/bin/sandbox-exec"
    return None


def find_box(platform: Optional[str] = None) -> Optional[str]:
    """Path of this platform's sandbox box binary, or None."""
    plat = platform or sys.platform
    if plat.startswith("linux"):
        return find_bwrap(plat)
    if plat == "darwin":
        return find_sandbox_exec(plat)
    return None


def require_bwrap(platform: Optional[str] = None, bwrap: Optional[str] = None) -> str:
    plat = platform or sys.platform
    if not plat.startswith("linux"):
        raise BoxUnavailable(f"bubblewrap is only available on Linux, not on {plat}")
    path = bwrap or find_bwrap(plat)
    if not path or not os.path.isfile(path):
        raise BoxUnavailable("bubblewrap (bwrap) is not installed; install the 'bubblewrap' "
                             "package. CrewDesk does not run this tool without it")
    return path


def require_sandbox_exec(platform: Optional[str] = None,
                         sandbox_exec: Optional[str] = None) -> str:
    plat = platform or sys.platform
    if plat != "darwin":
        raise BoxUnavailable(f"sandbox-exec is only available on macOS, not on {plat}")
    path = sandbox_exec or find_sandbox_exec(plat)
    if not path or not os.path.isfile(path):
        raise BoxUnavailable("sandbox-exec is not available on this macOS host; "
                             "CrewDesk does not run this tool without it")
    return path


def _sbpl_string(path: str) -> str:
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _unique_real(paths: Sequence[str]) -> Tuple[str, ...]:
    out: List[str] = []
    seen = set()
    for p in paths:
        real = os.path.realpath(p)
        if real not in seen:
            seen.add(real)
            out.append(real)
    return tuple(out)


def _hidden_ancestors(paths: Sequence[str], hidden: Sequence[str]) -> Tuple[str, ...]:
    """Unique ancestor directories of ``paths`` that lie within ``hidden``, sorted."""
    if not hidden:
        return ()
    out = set()
    for p in paths:
        cur = os.path.dirname(p)
        while cur and cur != "/":
            if _inside(cur, hidden):
                out.add(cur)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    return tuple(sorted(out))


def seatbelt_profile(spec: BoxSpec) -> str:
    """Build a macOS Seatbelt (SBPL) profile enforcing ``spec``.

    In SBPL the last matching rule wins, so readonly paths are denied write
    access after writable paths are allowed (keeping ``.git`` non-writable
    inside a writable project).
    """
    hidden = _unique_real(spec.hidden)
    writable = _unique_real(spec.writable)
    readonly = _unique_real(spec.readonly)
    visible = _unique_real(writable + readonly)
    ancestors = _hidden_ancestors(visible, hidden)

    forms = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        '(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty"))',
    ]
    for path in hidden:
        forms.append(f"(deny file-read* (subpath {_sbpl_string(path)}))")
    if ancestors:
        lits = " ".join(f"(literal {_sbpl_string(a)})" for a in ancestors)
        forms.append(f"(allow file-read-metadata {lits})")
    if visible:
        subs = " ".join(f"(subpath {_sbpl_string(p)})" for p in visible)
        forms.append(f"(allow file-read* {subs})")
    if writable:
        subs = " ".join(f"(subpath {_sbpl_string(p)})" for p in writable)
        forms.append(f"(allow file-write* {subs})")
    for path in readonly:
        forms.append(f"(deny file-write* (subpath {_sbpl_string(path)}))")
    return "\n".join(forms)


def wrap(argv: Sequence[str], spec: BoxSpec, *, bwrap: Optional[str] = None,
         sandbox_exec: Optional[str] = None, platform: Optional[str] = None) -> List[str]:
    """The command line that runs ``argv`` inside a box described by ``spec``.

    Writable and read-only paths must exist; a missing one is an error rather
    than silently left out. The working directory of the boxed command is the
    one the caller starts the box in, so it must be visible inside the box.
    """
    plat = platform or sys.platform
    if plat == "darwin":
        exe = require_sandbox_exec(plat, sandbox_exec)
        for path in spec.writable + spec.readonly:
            if not os.path.exists(path):
                raise BoxUnavailable(f"box path does not exist: {path}")
        for path in spec.hidden:
            if not os.path.isdir(path):
                raise BoxUnavailable(f"folder to hide does not exist: {path}")
        return [exe, "-p", seatbelt_profile(spec), *argv]
    if not plat.startswith("linux"):
        raise BoxUnavailable(f"no sandbox box is available on {plat}")
    exe = require_bwrap(plat, bwrap)
    for path in spec.writable + spec.readonly:
        if not os.path.exists(path):
            raise BoxUnavailable(f"box path does not exist: {path}")
    for path in spec.hidden:
        if not os.path.isdir(path):
            raise BoxUnavailable(f"folder to hide does not exist: {path}")
    args = [
        exe,
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
    ]
    if spec.private_tmp:
        args += ["--tmpfs", "/tmp"]
    for path in spec.hidden:
        args += ["--tmpfs", path]
    for path in spec.writable:
        args += ["--bind", path, path]
    for path in spec.readonly:
        args += ["--ro-bind", path, path]
    covered = spec.writable + spec.readonly
    for link in SYSTEM_LINKS:
        target = os.path.realpath(link)
        if (target != link and os.path.exists(target) and _inside(target, spec.hidden)
                and not _inside(target, covered)):
            args += ["--ro-bind", target, target]
    # Read-only last: the paths bound back inside stay as they were bound.
    for path in spec.hidden:
        args += ["--remount-ro", path]
    args.append("--")
    args.extend(argv)
    return args
