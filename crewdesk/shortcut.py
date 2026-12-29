"""``crewdesk install-shortcut``: put the Windows launcher on the desktop.

Runs inside WSL. It copies the launcher (``windows/crewdesk-launcher.ps1``
and ``windows/crewdesk-wsl.sh`` in this package) and an icon to
``%LOCALAPPDATA%\\crewdesk`` on Windows, then makes two shortcuts with
PowerShell's ``WScript.Shell``:

- ``CrewDesk.lnk`` on the Windows desktop: starts the launcher with no
  console window, for this WSL distribution (``-Distro $WSL_DISTRO_NAME``);
- ``Stop CrewDesk.lnk`` next to the launcher: the same with ``-Stop``.

A shortcut an older version left under the same name in other letter case
(``crewdesk.lnk``) is removed first: Windows would keep the old name for a
file written over.

Windows folders come from ``powershell.exe`` and are turned into WSL paths
with ``wslpath``; both are reached through a :class:`System`, which tests
replace. ``--dry-run`` asks for the folders, prints what would be done and
writes nothing.

The icon comes from ``windows/crewdesk.ico`` (16, 32 and 48 pixel bitmaps
and a 256 pixel PNG: a white rounded square holding three C-shaped arcs in
purple, blue and light blue around an orange rounded square), with a pure
standard-library fallback renderer.
"""

from __future__ import annotations

import base64
import math
import ntpath
import os
import posixpath
import re
import shutil
import struct
import subprocess
import zlib
from dataclasses import dataclass, field
from typing import Callable, List, Mapping, Optional, Sequence, TextIO, Tuple

DEFAULT_PORT = 8787
APP_DIR_NAME = "crewdesk"
LAUNCHER = "crewdesk-launcher.ps1"
WSL_SCRIPT = "crewdesk-wsl.sh"
LAUNCHER_FILES = (LAUNCHER, WSL_SCRIPT)
ICON = "crewdesk.ico"
SHORTCUT = "CrewDesk.lnk"
STOP_SHORTCUT = "Stop CrewDesk.lnk"
PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
WINDOWS_DIR = os.path.join(PACKAGE_DIR, "windows")
POWERSHELL_FALLBACK = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
_DISTRO_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
# PowerShell takes these as single quotes too.
_PS_QUOTES = ("'", "‘", "’", "‚", "‛")


class ShortcutError(Exception):
    """install-shortcut cannot go on (not in WSL, Windows not reachable)."""


class System:
    """The calls into Windows. Tests give a stand-in with the same methods."""

    def __init__(self, timeout: float = 60.0) -> None:
        self.timeout = timeout

    def powershell(self, script: str) -> str:
        """Run ``script`` in Windows PowerShell; return what it printed."""
        exe = shutil.which("powershell.exe")
        if exe is None and os.path.exists(POWERSHELL_FALLBACK):
            exe = POWERSHELL_FALLBACK
        if exe is None:
            raise ShortcutError("powershell.exe cannot be started from WSL (is Windows interop "
                                "turned off in /etc/wsl.conf?)")
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        # A Windows folder as the working folder: Windows programs warn about
        # a Linux one.
        cwd = "/mnt/c" if os.path.isdir("/mnt/c") else None
        try:
            done = subprocess.run(
                [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-EncodedCommand", encoded],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=self.timeout, cwd=cwd)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ShortcutError(f"powershell.exe failed: {exc}") from None
        text = done.stdout.decode("utf-8", errors="replace").replace("﻿", "")
        if done.returncode != 0:
            detail = (done.stderr.decode("utf-8", errors="replace").strip() or text.strip())
            raise ShortcutError(f"powershell.exe failed (exit code {done.returncode}): "
                                f"{detail[-2000:]}")
        return text

    def wslpath(self, windows_path: str) -> str:
        """The WSL path of a Windows path (``wslpath -u``)."""
        try:
            done = subprocess.run(["wslpath", "-u", windows_path], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=self.timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ShortcutError(f"wslpath failed: {exc}") from None
        if done.returncode != 0:
            raise ShortcutError(f"wslpath cannot convert {windows_path}: "
                                f"{done.stderr.decode('utf-8', errors='replace').strip()}")
        return done.stdout.decode("utf-8", errors="replace").strip()


def ps_quote(text: str) -> str:
    """``text`` as a PowerShell single-quoted string."""
    for quote in _PS_QUOTES:
        text = text.replace(quote, quote + quote)
    return "'" + text + "'"


def _read_osrelease() -> str:
    try:
        with open("/proc/sys/kernel/osrelease", encoding="ascii", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def wsl_distro(environ: Optional[Mapping[str, str]] = None,
               osrelease: Optional[str] = None) -> str:
    """The name of the WSL distribution this runs in, or ShortcutError."""
    env = os.environ if environ is None else environ
    release = _read_osrelease() if osrelease is None else osrelease
    name = env.get("WSL_DISTRO_NAME", "").strip()
    if "microsoft" not in release.lower() or not name:
        raise ShortcutError(
            "install-shortcut runs inside WSL: it puts a launcher on the Windows desktop that "
            "starts CrewDesk in the WSL distribution it was run in. Run it in a WSL terminal, "
            "where CrewDesk is installed (on Windows itself there is nothing to install)")
    if not _DISTRO_NAME.match(name):
        raise ShortcutError(f"the WSL distribution name {name!r} has characters the shortcut "
                            "cannot pass on; only letters, digits, '.', '_' and '-' work")
    return name


def source_root(package_dir: str = PACKAGE_DIR) -> Optional[str]:
    """The source folder this CrewDesk runs from, or None when it is an
    installed package (no pyproject.toml next to it)."""
    root = os.path.dirname(package_dir)
    if (os.path.isfile(os.path.join(root, "pyproject.toml"))
            and os.path.isfile(os.path.join(package_dir, "server.py"))):
        return root
    return None


@dataclass
class Shortcut:
    path: str  # Windows path of the .lnk
    arguments: str  # for powershell.exe
    description: str


@dataclass
class Plan:
    distro: str
    app_dir: str  # Windows path
    app_dir_wsl: str
    copies: List[Tuple[str, str, str]] = field(default_factory=list)  # source, WSL, Windows
    icon: str = ""  # Windows path
    icon_wsl: str = ""
    shortcuts: List[Shortcut] = field(default_factory=list)
    source: Optional[str] = None  # the -Source given to the launcher

    def launcher(self) -> str:
        return ntpath.join(self.app_dir, LAUNCHER)


FOLDERS_SCRIPT = """\
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
[Environment]::GetFolderPath('LocalApplicationData')
[Environment]::GetFolderPath('Desktop')
"""


def windows_folders(system) -> Tuple[str, str]:
    """``%LOCALAPPDATA%`` and the desktop, as Windows paths."""
    text = system.powershell(FOLDERS_SCRIPT).replace("\ufeff", "")
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    if len(lines) != 2 or not all(re.match(r"^(?:[A-Za-z]:\\|\\\\)", line) for line in lines):
        raise ShortcutError("could not read the Windows folders (local application data, "
                            f"desktop) from powershell.exe; it printed: {lines!r}")
    return lines[0], lines[1]


def _quote_argument(text: str) -> str:
    if '"' in text:
        raise ShortcutError(f"a path with a double quote cannot go into the shortcut: {text}")
    return '"' + text + '"' if (not text or re.search(r"\s", text)) else text


def launcher_arguments(launcher: str, distro: str, port: int = DEFAULT_PORT,
                       source: Optional[str] = None, stop: bool = False) -> str:
    """The command line the shortcut gives powershell.exe."""
    parts = ["-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
             "-File", _quote_argument(launcher), "-Distro", distro]
    if port != DEFAULT_PORT:
        parts += ["-Port", str(port)]
    if source:
        parts += ["-Source", _quote_argument(source)]
    if stop:
        parts.append("-Stop")
    return " ".join(parts)


def make_plan(system, port: int = DEFAULT_PORT, *,
              environ: Optional[Mapping[str, str]] = None, osrelease: Optional[str] = None,
              package_dir: str = PACKAGE_DIR,
              have_command: Optional[Callable[[str], Optional[str]]] = None) -> Plan:
    """What install-shortcut will do. Asks Windows for its folders; writes
    nothing."""
    if not 1 <= port <= 65535:
        raise ShortcutError(f"--port must be from 1 to 65535, not {port}")
    distro = wsl_distro(environ, osrelease)
    local, desktop = windows_folders(system)
    app_dir = ntpath.join(local, APP_DIR_NAME)
    app_dir_wsl = posixpath.join(system.wslpath(local), APP_DIR_NAME)
    plan = Plan(distro=distro, app_dir=app_dir, app_dir_wsl=app_dir_wsl)
    windows_dir = os.path.join(package_dir, "windows")
    for name in LAUNCHER_FILES:
        plan.copies.append((os.path.join(windows_dir, name), posixpath.join(app_dir_wsl, name),
                            ntpath.join(app_dir, name)))
    plan.icon = ntpath.join(app_dir, ICON)
    plan.icon_wsl = posixpath.join(app_dir_wsl, ICON)
    # Run from a source folder with no crewdesk command installed: the
    # launcher falls back on this folder.
    which = have_command or shutil.which
    root = source_root(package_dir)
    if root is not None and which("crewdesk") is None:
        plan.source = root
    plan.shortcuts.append(Shortcut(
        path=ntpath.join(desktop, SHORTCUT),
        arguments=launcher_arguments(plan.launcher(), distro, port, plan.source),
        description="CrewDesk"))
    plan.shortcuts.append(Shortcut(
        path=ntpath.join(app_dir, STOP_SHORTCUT),
        arguments=launcher_arguments(plan.launcher(), distro, port, plan.source, stop=True),
        description="Stop CrewDesk"))
    return plan


def shortcut_script(plan: Plan) -> str:
    """The PowerShell that makes the shortcuts."""
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "$ProgressPreference = 'SilentlyContinue'",
        "$powershell = Join-Path $env:SystemRoot 'System32\\WindowsPowerShell\\v1.0\\powershell.exe'",
        "$shell = New-Object -ComObject WScript.Shell",
    ]
    for item in plan.shortcuts:
        folder, name = ntpath.split(item.path)
        lines += [
            # The same name in other letter case (an older version's
            # shortcut): Windows would keep that name when the file is
            # written over, so it goes first.
            f"Get-ChildItem -LiteralPath {ps_quote(folder)} -Force -ErrorAction SilentlyContinue"
            f" | Where-Object {{ $_.Name -ieq {ps_quote(name)} -and $_.Name -cne {ps_quote(name)} }}"
            " | Remove-Item -Force",
            f"$link = $shell.CreateShortcut({ps_quote(item.path)})",
            "$link.TargetPath = $powershell",
            f"$link.Arguments = {ps_quote(item.arguments)}",
            f"$link.WorkingDirectory = {ps_quote(plan.app_dir)}",
            f"$link.IconLocation = {ps_quote(plan.icon + ',0')}",
            f"$link.Description = {ps_quote(item.description)}",
            "$link.WindowStyle = 7",  # minimized: no console flashes up
            "$link.Save()",
        ]
    return "\n".join(lines) + "\n"


def describe(plan: Plan, port: int) -> List[str]:
    lines = [f"crewdesk install-shortcut: WSL distribution {plan.distro}, port {port}"]
    for source, _wsl, windows in plan.copies:
        lines.append(f"  copy      {source}")
        lines.append(f"         -> {windows}")
    lines.append(f"  icon      {plan.icon}")
    for item in plan.shortcuts:
        lines.append(f"  shortcut  {item.path}")
        lines.append(f"            powershell.exe {item.arguments}")
    if plan.source:
        lines.append(f"  (no crewdesk command found: the launcher runs python3 -m crewdesk in "
                     f"{plan.source})")
    return lines


def install_shortcut(out: TextIO, port: int = DEFAULT_PORT, dry_run: bool = False, *,
                     system=None, environ: Optional[Mapping[str, str]] = None,
                     osrelease: Optional[str] = None, package_dir: str = PACKAGE_DIR,
                     have_command: Optional[Callable[[str], Optional[str]]] = None) -> None:
    """``crewdesk install-shortcut``. Raises ShortcutError."""
    system = system or System()
    plan = make_plan(system, port, environ=environ, osrelease=osrelease,
                     package_dir=package_dir, have_command=have_command)

    def say(text: str) -> None:
        out.write(text + "\n")
        out.flush()

    for line in describe(plan, port):
        say(line)
    for source, _wsl, _windows in plan.copies:
        if not os.path.isfile(source):
            raise ShortcutError(f"{source} is missing from the crewdesk package; reinstall "
                                "crewdesk")
    if dry_run:
        say("Dry run: nothing was written.")
        return
    try:
        os.makedirs(plan.app_dir_wsl, exist_ok=True)
        for source, wsl, _windows in plan.copies:
            shutil.copyfile(source, wsl)
        with open(plan.icon_wsl, "wb") as f:
            f.write(icon_bytes())
    except OSError as exc:
        raise ShortcutError(f"cannot write to {plan.app_dir}: {exc}") from None
    system.powershell(shortcut_script(plan))
    say(f"Done. Double-click CrewDesk on the desktop to start it; the server's output goes to "
        f"serve.log in the CrewDesk data folder in WSL (~/.crewdesk by default). To stop the "
        f"server: {plan.shortcuts[1].path}")


# The icon ------------------------------------------------------------------

_WHITE = (0xF7, 0xF8, 0xFB)
_PURPLE = (0x8B, 0x5E, 0xEC)
_BLUE = (0x48, 0x5B, 0xE6)
_LIGHT_BLUE = (0x6E, 0x82, 0xF5)
_ORANGE = (0xF6, 0xA3, 0x2B)
ICON_SIZES = (16, 32, 48, 256)
ICON_FILE = os.path.join(WINDOWS_DIR, ICON)


def _in_round_rect(x: float, y: float, left: float, top: float, width: float, height: float,
                   radius: float) -> bool:
    if x < left or x > left + width or y < top or y > top + height:
        return False
    cx = min(max(x, left + radius), left + width - radius)
    cy = min(max(y, top + radius), top + height - radius)
    return (x - cx) ** 2 + (y - cy) ** 2 <= radius * radius


def _colour(x: float, y: float) -> Optional[Tuple[int, int, int]]:
    """Fallback drawing of the icon (a 16 by 16 grid); None outside it."""
    if not _in_round_rect(x, y, 0.7, 0.7, 14.6, 14.6, 3.4):
        return None
    if _in_round_rect(x, y, 6.1, 6.1, 3.8, 3.8, 0.9):
        return _ORANGE
    dx, dy = x - 8.0, y - 8.0
    dist = math.hypot(dx, dy)
    if 3.6 <= dist <= 5.8:
        deg = math.degrees(math.atan2(dy, dx))
        if -130.0 <= deg <= -32.0:
            return _PURPLE
        if deg >= 138.0 or deg <= -138.0:
            return _BLUE
        if 32.0 <= deg <= 130.0:
            return _LIGHT_BLUE
    return _WHITE


def icon_pixels(size: int) -> List[List[Tuple[int, int, int, int]]]:
    """Rows of (r, g, b, a), top row first, smoothed by sampling each pixel
    several times."""
    samples = 2 if size > 64 else 4
    scale = 16.0 / size
    rows = []
    for py in range(size):
        row = []
        for px in range(size):
            r = g = b = hits = 0
            for sy in range(samples):
                for sx in range(samples):
                    colour = _colour((px + (sx + 0.5) / samples) * scale,
                                     (py + (sy + 0.5) / samples) * scale)
                    if colour is not None:
                        r += colour[0]
                        g += colour[1]
                        b += colour[2]
                        hits += 1
            if hits:
                row.append((r // hits, g // hits, b // hits, 255 * hits // (samples * samples)))
            else:
                row.append((0, 0, 0, 0))
        rows.append(row)
    return rows


def _bmp_entry(size: int) -> bytes:
    rows = icon_pixels(size)
    mask_stride = ((size + 31) // 32) * 4
    pixels = bytearray()
    mask = bytearray()
    for row in reversed(rows):  # bottom-up
        bits = bytearray(mask_stride)
        for x, (r, g, b, a) in enumerate(row):
            pixels += bytes((b, g, r, a))
            if a == 0:
                bits[x // 8] |= 0x80 >> (x % 8)
        mask += bits
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0,
                         len(pixels) + len(mask), 0, 0, 0, 0)
    return header + bytes(pixels) + bytes(mask)


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def _png_entry(size: int) -> bytes:
    raw = bytearray()
    for row in icon_pixels(size):
        raw.append(0)  # no filter
        for pixel in row:
            raw += bytes(pixel)
    return (b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + _png_chunk(b"IEND", b""))


def icon_bytes(sizes: Sequence[int] = ICON_SIZES) -> bytes:
    """The ICO file: bundled asset for the standard sizes, else rendered."""
    if tuple(sizes) == ICON_SIZES and os.path.isfile(ICON_FILE):
        with open(ICON_FILE, "rb") as f:
            return f.read()
    images = [_png_entry(size) if size > 48 else _bmp_entry(size) for size in sizes]
    head = struct.pack("<HHH", 0, 1, len(images))
    offset = len(head) + 16 * len(images)
    entries = b""
    for size, image in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(image),
                               offset)
        offset += len(image)
    return head + entries + b"".join(images)


__all__ = ["DEFAULT_PORT", "ICON", "LAUNCHER", "LAUNCHER_FILES", "Plan", "SHORTCUT",
           "STOP_SHORTCUT", "Shortcut", "ShortcutError", "System", "WSL_SCRIPT",
           "icon_bytes", "install_shortcut", "launcher_arguments", "make_plan", "ps_quote",
           "shortcut_script", "source_root", "windows_folders", "wsl_distro"]
