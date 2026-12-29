"""Common parts of the CLI adapters (claude, agy, dsh).

Each real adapter supplies the command line for a turn and a translator that
maps the tool's own output lines to ``AgentEvent`` objects. This module runs
the process, enforces the timeouts, and turns every way a run can go wrong
(bad exit, no final result, truncated output, a timeout, a safety check that
failed) into one ``ErrorEvent``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from crewdesk.adapters.base import MODELS_UNKNOWN, Adapter, Capabilities, Limits, ModelList
from crewdesk.adapters.proc import (
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_TOTAL_TIMEOUT,
    LineProcess,
    looks_like_network_error,
    with_network_hint,
)
from crewdesk.protocol import (
    AgentEvent,
    ErrorCategory,
    ErrorEvent,
    FinalEvent,
    Level,
    Turn,
)

_STDERR_TAIL = 2000


class Abort(Exception):
    """Raised by a translator to stop the tool at once, for example when the
    tool reports a configuration that does not match the requested level."""

    def __init__(self, category: ErrorCategory, message: str) -> None:
        super().__init__(message)
        self.category = category
        self.message = message


def platform_key(platform: Optional[str] = None) -> str:
    """Collapse a ``sys.platform`` value to linux / darwin / win32 / other."""
    value = platform or sys.platform
    if value.startswith("linux"):
        return "linux"
    if value in ("darwin", "win32"):
        return value
    return value


_AUTH_PATTERNS = re.compile(
    r"not logged in|log ?in|sign ?in|signed out|unauthori[sz]ed|authenticat|invalid api key|"
    r"api key|credential|account verification|verify your account|validation_required|"
    r"\b401\b|\b403\b|forbidden",
    re.IGNORECASE,
)
_QUOTA_PATTERNS = re.compile(
    r"usage limit|rate limit|rate_limit|quota|insufficient balance|credit|billing|"
    r"too many requests|\b429\b|\b402\b|limit reached",
    re.IGNORECASE,
)
_DENIED_PATTERNS = re.compile(r"permission denied|not permitted|denied", re.IGNORECASE)


def classify_error(text: str) -> ErrorCategory:
    """Best-effort category for an error message from a tool or API.

    Network first: its patterns name failures where no answer
    came back at all, so a message that has one cannot be the server
    refusing a key or a quota. Callers that hold an HTTP status (the server
    did answer) decide from the status before they get here."""
    if looks_like_network_error(text):
        return ErrorCategory.NETWORK
    if _QUOTA_PATTERNS.search(text):
        return ErrorCategory.QUOTA
    if _AUTH_PATTERNS.search(text):
        return ErrorCategory.AUTH
    if _DENIED_PATTERNS.search(text):
        return ErrorCategory.DENIED
    return ErrorCategory.OTHER


def relative_to(path: str, workdir: str) -> str:
    """``path`` relative to ``workdir`` when it lies inside it, else unchanged.

    When ``workdir`` goes through a symbolic link (for example ``/tmp`` on
    macOS) and the tool reports the resolved path, compare resolved paths as a
    fallback.
    """
    if not path:
        return path
    full = path if os.path.isabs(path) else os.path.join(workdir, path)
    try:
        rel = os.path.relpath(os.path.normpath(full), os.path.normpath(workdir))
    except ValueError:  # different drives on Windows
        return path
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        try:
            real_rel = os.path.relpath(os.path.realpath(full), os.path.realpath(workdir))
        except ValueError:
            return path
        if real_rel == os.pardir or real_rel.startswith(os.pardir + os.sep):
            return path
        return real_rel.replace(os.sep, "/")
    return rel.replace(os.sep, "/")


def short(text: object, limit: int = 160) -> str:
    value = " ".join(str(text).split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def run_quiet(argv: Sequence[str], *, timeout: float = 30.0, cwd: Optional[str] = None,
              env: Optional[Mapping[str, str]] = None) -> Tuple[Optional[int], str, str]:
    """Run a short helper command; returns (exit code or None, stdout, stderr)."""
    try:
        done = subprocess.run(list(argv), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, cwd=cwd, env=None if env is None else dict(env))
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "", str(exc)
    return (done.returncode, done.stdout.decode("utf-8", "replace"),
            done.stderr.decode("utf-8", "replace"))


_HEADERISH = re.compile(r"authori[sz]ation|bearer|api[-_ ]?key", re.IGNORECASE)


def safe_reason(text: str, key: Optional[str], limit: int = 200) -> str:
    """``text`` fit to show as the reason a model list is not live: the key's
    value is taken out, and a text that names a request header or a key
    (an error message that echoes the request) is not shown at all."""
    value = str(text)
    if key:
        value = value.replace(key, "[redacted]")
    if _HEADERISH.search(value):
        return "(the error message is not shown: it may quote the request)"
    return short(value, limit)


def fetch_model_ids(url: str, key_env: str, timeout: float = 10.0
                    ) -> Tuple[Optional[int], Tuple[str, ...], str]:
    """GET an OpenAI-style model list (``{"data": [{"id": ...}]}``) with the
    key from ``key_env``: (HTTP status or None, the ids, and when there are
    no ids why not). The key goes only in the Authorization header; the
    reason never holds it or the header."""
    key = os.environ.get(key_env, "")
    if not key:
        return None, (), f"the server was not asked: the environment variable {key_env} is not set"
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        what = "rejected the key" if exc.code in (401, 403) else "refused the request"
        return exc.code, (), f"the server {what} (HTTP {exc.code})"
    except urllib.error.URLError as exc:
        return None, (), "the request to the server failed: " + safe_reason(exc.reason, key)
    except OSError as exc:
        return None, (), (f"the request to the server failed ({type(exc).__name__}): "
                           + safe_reason(exc, key))
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return status, (), "the server's answer was not JSON"
    rows = data.get("data", []) if isinstance(data, dict) else []
    ids = tuple(str(m["id"]) for m in rows if isinstance(m, dict) and m.get("id"))
    return status, ids, "" if ids else "the server's answer listed no models"


class TtlCache:
    """A single cached value with a time to live; thread safe."""

    def __init__(self, ttl: float) -> None:
        self.ttl = ttl
        self._lock = threading.Lock()
        self._value: object = None
        self._at = 0.0

    def get(self, load: Callable[[], object]) -> object:
        with self._lock:
            if self._value is not None and time.monotonic() - self._at < self.ttl:
                return self._value
        value = load()
        if value:
            with self._lock:
                self._value, self._at = value, time.monotonic()
        return value


@dataclass
class Launch:
    """How to start one turn."""

    argv: List[str]
    env: Dict[str, str]
    input_text: Optional[str] = None
    cleanup: List[Callable[[], None]] = field(default_factory=list)


class Translator:
    """Maps one tool's output lines to events. Subclasses keep per-turn state."""

    def __init__(self, turn: Turn) -> None:
        self.turn = turn
        self.saw_final = False
        self.saw_error = False
        self._recognised = False

    def recognise(self) -> None:
        """Mark the current input line as a known protocol message even when it
        emits no AgentEvent (so it is not reported as unrecognised)."""
        self._recognised = True

    def feed(self, line: str) -> Iterable[AgentEvent]:
        raise NotImplementedError

    def finish(self) -> Iterable[AgentEvent]:
        """Events to emit after stdout closed (before the exit code check)."""
        return ()


class CliAdapter(Adapter):
    """Base class of the real CLI adapters.

    ``command`` replaces the executable (tests point it at a fake CLI); the
    default looks the tool up on PATH each time it is needed.
    """

    kind = "cli"
    executable = ""
    display_name = ""
    # Levels verified on the real tool, per platform_key(). Only these are declared.
    VERIFIED_LEVELS: Dict[str, Tuple[Level, ...]] = {}
    EFFORTS: Tuple[str, ...] = ()
    # What the member cannot do at those levels (docs/CLI-NOTES-zh.md).
    LIMITS = Limits()
    # The tool's own sign-in command, shown when it is not signed in (empty:
    # none). Only the program's name: a command path from the settings may
    # hold a user name. CrewDesk never runs it.
    LOGIN_COMMAND = ""
    # Whether LOGIN_COMMAND was tried on the real tool (docs/CLI-NOTES-zh.md).
    LOGIN_VERIFIED = False

    def __init__(self, command: Optional[Sequence[str]] = None, *,
                 idle_timeout: Optional[float] = DEFAULT_IDLE_TIMEOUT,
                 total_timeout: Optional[float] = DEFAULT_TOTAL_TIMEOUT,
                 exit_timeout: float = 30.0) -> None:
        self.command = list(command) if command else None
        self.idle_timeout = idle_timeout
        self.total_timeout = total_timeout
        self.exit_timeout = exit_timeout
        self.last_process: Optional[LineProcess] = None
        self.last_ignored: List[str] = []

    # -- helpers for subclasses -------------------------------------------

    def base_command(self) -> Optional[List[str]]:
        if self.command:
            return list(self.command)
        found = shutil.which(self.executable)
        return [found] if found else None

    def child_env(self, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
        env = dict(os.environ)  # read at run time, never cached
        if extra:
            env.update(extra)
        return env

    def levels_for(self, platform: Optional[str] = None) -> Tuple[Level, ...]:
        return tuple(self.VERIFIED_LEVELS.get(platform_key(platform), ()))

    def supported_levels(self, platform: Optional[str] = None) -> Tuple[Level, ...]:
        return self.levels_for(platform)

    def platform_notes(self, platform: Optional[str] = None) -> Tuple[str, ...]:
        if not self.levels_for(platform):
            return (f"no level of {self.display_name or self.id} has been verified on "
                    f"{platform_key(platform)}; use Linux or WSL",)
        return ()

    def capabilities(self, platform: Optional[str] = None) -> Capabilities:
        found = self.model_list()
        return Capabilities(levels=self.levels_for(platform), efforts=self.EFFORTS,
                            models=found.models, notes=self.notes(platform),
                            models_source=found.source, models_reason=found.reason,
                            limits=self.LIMITS)

    def model_list(self) -> ModelList:
        """The models and where they came from; adapters that know override it."""
        return ModelList(tuple(self.list_models()), MODELS_UNKNOWN)

    def list_models(self) -> Tuple[str, ...]:
        return ()

    def notes(self, platform: Optional[str] = None) -> Tuple[str, ...]:
        return self.platform_notes(platform)

    def login_hint(self) -> Optional[Dict[str, object]]:
        if not self.LOGIN_COMMAND:
            return None
        return {"kind": "command", "command": self.LOGIN_COMMAND,
                "verified": self.LOGIN_VERIFIED}

    # -- the run loop -------------------------------------------------------

    def launch(self, turn: Turn, command: List[str]) -> Launch:
        raise NotImplementedError

    def translator(self, turn: Turn) -> Translator:
        raise NotImplementedError

    def stderr_says_offline(self, stderr: str) -> bool:
        """True when the tool's stderr says its servers could not be
        reached; adapters that know the tool's own wording extend it."""
        return looks_like_network_error(stderr)

    def precheck(self, turn: Turn) -> Optional[ErrorEvent]:
        """A reason to refuse the turn before starting anything, or None."""
        if turn.effort is not None and turn.effort not in self.EFFORTS:
            allowed = ", ".join(self.EFFORTS) or "none"
            return ErrorEvent(ErrorCategory.OTHER,
                              f"{self.id} does not accept effort {turn.effort!r} "
                              f"(allowed: {allowed})")
        return None

    def _run(self, turn: Turn) -> Iterator[AgentEvent]:
        refusal = self.precheck(turn)
        if refusal is not None:
            yield refusal
            return
        command = self.base_command()
        if command is None:
            yield ErrorEvent(ErrorCategory.OTHER,
                             f"{self.executable!r} was not found on PATH")
            return
        launch = self.launch(turn, command)
        try:
            yield from self._stream(turn, launch)
        finally:
            for step in launch.cleanup:
                try:
                    step()
                except OSError:
                    pass

    def _stream(self, turn: Turn, launch: Launch) -> Iterator[AgentEvent]:
        translator = self.translator(turn)
        ignored: List[str] = []
        self.last_ignored = ignored
        abort: Optional[Abort] = None
        total_timeout = self.total_timeout if turn.timeout_seconds is None else turn.timeout_seconds
        idle_timeout = self.idle_timeout
        if idle_timeout is not None and total_timeout is not None:
            idle_timeout = min(idle_timeout, total_timeout)
        with LineProcess(launch.argv, cwd=turn.workdir, env=launch.env,
                         input_text=launch.input_text, idle_timeout=idle_timeout,
                         total_timeout=total_timeout) as proc:
            self.last_process = proc
            try:
                for line in proc.lines():
                    translator._recognised = False
                    events = list(translator.feed(line))
                    if not events and not translator._recognised and line.strip():
                        ignored.append(line[:200])
                    for event in events:
                        yield from self._note(translator, event)
                for event in translator.finish():
                    yield from self._note(translator, event)
            except Abort as exc:
                abort = exc
                proc.close()
            if abort is not None:
                yield ErrorEvent(abort.category, abort.message)
                return
            code = proc.finish(timeout=self.exit_timeout)
            # Only the tool's own stderr is looked at for network trouble: an
            # unrecognised stdout line may be a member's command output (a
            # test that connects somewhere), not the tool's failure.
            offline = self.stderr_says_offline(proc.stderr_text())
            if proc.timed_out:
                limit = idle_timeout if proc.timed_out == "idle" else total_timeout
                yield from self._note(translator, ErrorEvent(
                    ErrorCategory.NETWORK if offline else ErrorCategory.OTHER,
                    f"{self.executable} was stopped: {proc.timed_out} timeout "
                    f"of {limit:.0f}s exceeded" + self._details(proc, ignored)), force=True)
                return
            if translator.saw_error:
                return
            if code == 0 and translator.saw_final and not proc.incomplete_last_line:
                return
            if code != 0:
                problem = f"{self.executable} exited with code {code}"
            else:
                problem = f"{self.executable} exited without a final result"
            details = self._details(proc, ignored)
            if offline:
                category = ErrorCategory.NETWORK
            elif code != 0:
                category = classify_error(details)
                if category is ErrorCategory.NETWORK:  # matched an unrecognised stdout line
                    category = ErrorCategory.OTHER
            else:
                category = ErrorCategory.OTHER
            yield from self._note(translator, ErrorEvent(category, problem + details))

    @staticmethod
    def _note(translator: Translator, event: AgentEvent,
              force: bool = False) -> Iterator[AgentEvent]:
        if isinstance(event, FinalEvent):
            if translator.saw_final or translator.saw_error:
                return
            translator.saw_final = True
        elif isinstance(event, ErrorEvent):
            if translator.saw_error and not force:
                return
            translator.saw_error = True
            if event.category is ErrorCategory.NETWORK:
                # Every adapter's network error tells the user what to check.
                event = ErrorEvent(event.category, with_network_hint(event.message))
        yield event

    @staticmethod
    def _details(proc: LineProcess, ignored: List[str]) -> str:
        parts = []
        if proc.incomplete_last_line:
            parts.append("output ended with an incomplete line")
        if proc.stopped and not proc.timed_out:
            parts.append("the process was stopped")
        elif proc.killed and not proc.timed_out:
            parts.append("the process was stopped because it did not exit")
        if ignored:
            parts.append(f"{len(ignored)} unrecognised line(s), last: {ignored[-1]!r}")
        stderr = proc.stderr_text().strip()
        if stderr:
            parts.append("stderr: " + stderr[-_STDERR_TAIL:])
        return "; " + "; ".join(parts) if parts else ""
