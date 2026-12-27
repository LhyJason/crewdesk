"""Adapter for tests/fake_clis/fake_cli.py. Test-only; not part of the package.

It follows the pattern real CLI adapters will use: launch the tool with
``LineProcess``, map each JSON line of the tool's own format to an
``AgentEvent``, skip lines it does not understand, and turn a bad exit (non-zero
code, no final result, truncated output) into an ``ErrorEvent``.
"""

import json
import os
import subprocess
import sys
from typing import Iterator, List, Optional, Sequence

from crewdesk.adapters.base import Adapter, Capabilities, Detected
from crewdesk.adapters.proc import LineProcess
from crewdesk.protocol import (
    AgentEvent,
    ErrorCategory,
    ErrorEvent,
    FileEvent,
    FinalEvent,
    Level,
    ProtocolError,
    SessionEvent,
    StepEvent,
    TextEvent,
    Turn,
    UsageEvent,
)

FAKE_CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_cli.py")

_ERROR_CATEGORIES = {
    "unauthenticated": ErrorCategory.AUTH,
    "rate_limited": ErrorCategory.QUOTA,
    "permission_denied": ErrorCategory.DENIED,
}
_STDERR_TAIL = 2000


class FakeCliAdapter(Adapter):
    id = "fake-cli"
    kind = "cli"

    def __init__(self, scenario: str = "ok", *,
                 levels: Sequence[Level] = (Level.CHAT, Level.READ, Level.EDIT),
                 script: str = FAKE_CLI, signed_in: bool = True,
                 exit_timeout: float = 10.0, output: Optional[str] = None) -> None:
        self.scenario = scenario
        self.output = output  # the file the edit-file scenario writes
        self.levels = tuple(levels)
        self.script = script
        self.signed_in = signed_in
        self.exit_timeout = exit_timeout
        self.last_process: Optional[LineProcess] = None
        self.last_ignored: List[str] = []

    def _child_env(self):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _call(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, self.script, *args], capture_output=True,
                              timeout=30, env=self._child_env())

    def detect(self) -> Detected:
        if not os.path.isfile(self.script):
            return Detected(installed=False, signed_in=None, detail=f"not found: {self.script}")
        try:
            version = self._call("--version")
            status = self._call("status", *(() if self.signed_in else ("--signed-out",)))
        except (OSError, subprocess.SubprocessError) as exc:
            return Detected(installed=True, signed_in=None, detail=f"could not run: {exc}")
        version_text = version.stdout.decode("utf-8", "replace").strip() or None
        try:
            signed_in = json.loads(status.stdout.decode("utf-8"))["signed_in"]
            if not isinstance(signed_in, bool):
                raise ValueError("signed_in is not a boolean")
        except (ValueError, KeyError, TypeError) as exc:
            return Detected(installed=True, signed_in=None, version=version_text,
                            detail=f"unreadable status: {exc}")
        return Detected(installed=True, signed_in=signed_in, version=version_text)

    def capabilities(self, platform: Optional[str] = None) -> Capabilities:
        return Capabilities(
            levels=self.levels,
            efforts=("low", "high"),
            models=("fake-small", "fake-large"),
            notes=("test double, not shipped",),
        )

    def _run(self, turn: Turn) -> Iterator[AgentEvent]:
        argv = [sys.executable, self.script, "run", f"--scenario={self.scenario}",
                f"--level={turn.level.value}", f"--prompt={turn.brief}"]
        if turn.model:
            argv.append(f"--model={turn.model}")
        if turn.effort:
            argv.append(f"--effort={turn.effort}")
        if turn.resume_session:
            argv.append(f"--resume={turn.resume_session}")
        if self.output:
            argv.append(f"--output={self.output}")

        ignored: List[str] = []
        self.last_ignored = ignored
        saw_final = saw_error = False
        with LineProcess(argv, cwd=turn.workdir, env=self._child_env()) as proc:
            self.last_process = proc
            for line in proc.lines():
                event = self._translate(line)
                if event is None:
                    if line.strip():
                        ignored.append(line[:200])
                    continue
                saw_final = saw_final or isinstance(event, FinalEvent)
                saw_error = saw_error or isinstance(event, ErrorEvent)
                yield event
            code = proc.finish(timeout=self.exit_timeout)

            if saw_error:
                return  # the tool already said what went wrong
            if code == 0 and saw_final and not proc.incomplete_last_line:
                return
            if code != 0:
                problem = f"fake-cli exited with code {code}"
            else:
                problem = "fake-cli exited without a final result"
            yield ErrorEvent(ErrorCategory.OTHER, problem + self._details(proc, ignored))

    @staticmethod
    def _details(proc: LineProcess, ignored: List[str]) -> str:
        parts = []
        if proc.incomplete_last_line:
            parts.append("output ended with an incomplete line")
        if getattr(proc, "stopped", False):
            parts.append("the process was stopped")
        elif proc.killed:
            parts.append("the process was stopped because it did not exit")
        if ignored:
            parts.append(f"{len(ignored)} unrecognised line(s), last: {ignored[-1]!r}")
        stderr = proc.stderr_text().strip()
        if stderr:
            parts.append("stderr: " + stderr[-_STDERR_TAIL:])
        return "; " + "; ".join(parts) if parts else ""

    @staticmethod
    def _translate(line: str) -> Optional[AgentEvent]:
        try:
            obj = json.loads(line)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        kind = obj.get("type")
        try:
            if kind == "session.started":
                return SessionEvent(session_id=obj["id"])
            if kind == "progress":
                return StepEvent(text=obj["message"])
            if kind == "delta":
                return TextEvent(text=obj["text"])
            if kind == "file.changed":
                return FileEvent(path=obj["path"])
            if kind == "usage":
                return UsageEvent(input_tokens=obj["input"], output_tokens=obj["output"],
                                  cost_usd=obj.get("cost"))
            if kind == "error":
                code = obj.get("code")
                category = _ERROR_CATEGORIES.get(code, ErrorCategory.OTHER)
                message = obj.get("message") or "unknown error"
                if code:
                    message = f"{message} ({code})"
                return ErrorEvent(category=category, message=message)
            if kind == "result":
                return FinalEvent(text=obj["text"])
        except (KeyError, TypeError, ProtocolError):
            return None
        return None
