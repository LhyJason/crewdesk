"""Running a CLI as a child process and reading its stdout line by line.

Shared by CLI adapters. Handles the parts every adapter would otherwise get
wrong: UTF-8 decoding regardless of the system code page, draining stderr so
the child never blocks on a full pipe, feeding an optional prompt on stdin,
stopping a child that hangs (overall and idle timeouts), and stopping the
child (and, where the platform allows, its own children) when the reader stops
early.

``StopScope`` lets another thread stop the children started in one thread:
the local server (``crewdesk serve``) drives a run in a thread of its own
and uses it for its stop button and when it shuts down. Outside a scope
nothing changes.
"""

from __future__ import annotations

import os
import queue
import re
import signal
import subprocess
import threading
import time
from typing import Iterator, List, Mapping, Optional, Tuple

from crewdesk.adapters.base import AdapterError

_IS_WINDOWS = os.name == "nt"


# ---------------------------------------------------------------------------
# Telling "could not reach the model" apart from other failures
#
# What each pattern rests on. Only the dsh one was seen on a real machine;
# none of the others has been tried with the network actually cut, so they
# are inferred from documentation and the usual wording of the runtimes the
# tools are built on:
#
# - dsh 0.2.2-rc.5 (measured, docs/CLI-NOTES-zh.md "WSL 与 VPN"): with WSL
#   cut off by a VPN its turn ended with "DeepSeek Messages transport failed
#   (TRANSPORT)" and nothing else.
# - Claude Code (Node.js, Anthropic SDK; inferred): the SDK's connection
#   error says "Connection error." and its timeout "Request timed out.";
#   Claude Code prints them after "API Error:", and also "Unable to connect
#   to API (ECONNREFUSED)" style lines.
# - Node.js in general (dsh, Claude Code, and agy where its errors pass
#   through Node; inferred): fetch failures read "fetch failed" with a cause
#   such as ECONNREFUSED, ECONNRESET, ENOTFOUND, EAI_AGAIN, ETIMEDOUT,
#   ENETUNREACH, EHOSTUNREACH, "getaddrinfo ...", "socket hang up", or
#   undici's UND_ERR_CONNECT_TIMEOUT / UND_ERR_SOCKET.
# - Go and gRPC clients (agy's backend calls may go through one; inferred):
#   "dial tcp ...", "lookup <host>: no such host", "i/o timeout",
#   "connection refused".
# - The system resolver and Python (the openai-compatible adapter, which
#   also checks the exception types; inferred): "Temporary failure in name
#   resolution", "Name or service not known", "Network is unreachable", "No
#   route to host", "Connection refused", "Connection reset by peer",
#   "Connection timed out".
#
# Kept narrow on purpose: words that also describe a server that answered
# (a bare "timeout", "unavailable", "overloaded", an HTTP status) are not
# matched, and adapters never call an error with an HTTP status a network
# error.
_NETWORK_PATTERNS = re.compile(
    r"transport failed|\(TRANSPORT\)"
    r"|connection error|unable to connect|failed to connect|could not connect|cannot connect"
    r"|connection refused|connectionrefused|connection reset|connection timed out"
    r"|connection aborted|connect timeout|request timed out"
    r"|network is unreachable|network error|no route to host"
    r"|temporary failure in name resolution|name or service not known"
    r"|could not resolve host|nodename nor servname|no such host|getaddrinfo"
    r"|fetch failed|socket hang up|dial tcp|i/o timeout"
    r"|\bE(?:CONNREFUSED|CONNRESET|CONNABORTED|NOTFOUND|AI_AGAIN|TIMEDOUT|NETUNREACH"
    r"|NETDOWN|HOSTUNREACH)\b"
    r"|UND_ERR_CONNECT_TIMEOUT|UND_ERR_SOCKET|ERR_INTERNET_DISCONNECTED|ERR_NAME_NOT_RESOLVED",
    re.IGNORECASE,
)

# Appended to the message of every network error, so that the page, the
# terminal and the dispatcher all see what to check.
NETWORK_HINT = ("Check this computer's network connection. In WSL behind a VPN that cuts WSL "
                "off (such as a full-tunnel corporate or campus VPN), start wsl-vpnkit, then "
                "retry.")


def looks_like_network_error(text: str) -> bool:
    """True when ``text`` (an error message or a tool's stderr) says the
    model's servers could not be reached. Best effort; see the notes above
    for what each pattern rests on."""
    return bool(text) and _NETWORK_PATTERNS.search(text) is not None


def with_network_hint(message: str) -> str:
    """``message`` with ``NETWORK_HINT`` after it (once)."""
    if NETWORK_HINT in message:
        return message
    return f"{message.rstrip()} -- {NETWORK_HINT}"

# Defaults for a whole CLI turn. A coding CLI may legitimately stay silent while
# one of its tools runs (Claude Code allows a single command up to 10 minutes),
# so the idle limit is above that; the overall limit stops a turn that keeps
# producing output forever. Adapters may pass other values.
DEFAULT_IDLE_TIMEOUT = 15 * 60.0
DEFAULT_TOTAL_TIMEOUT = 60 * 60.0

_EOF = object()
_current = threading.local()


class StopScope:
    """Child processes that ``LineProcess`` starts in the thread that has
    entered this scope (``with scope:``) can be stopped from any thread with
    ``stop``; one started after ``stop`` is stopped at once. The reader of a
    stopped child sees its output end, as when it is stopped for a timeout."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: List["LineProcess"] = []
        self.stopped = False
        self._outer: Optional["StopScope"] = None

    def __enter__(self) -> "StopScope":
        self._outer = getattr(_current, "scope", None)
        _current.scope = self
        return self

    def __exit__(self, *exc_info: object) -> None:
        _current.scope = self._outer

    def stop(self) -> None:
        with self._lock:
            self.stopped = True
            procs = list(self._procs)
        for proc in procs:
            proc._stop()

    def _add(self, proc: "LineProcess") -> bool:
        """Track ``proc``; False when the scope is already stopped."""
        with self._lock:
            if self.stopped:
                return False
            self._procs.append(proc)
            return True

    def _remove(self, proc: "LineProcess") -> None:
        with self._lock:
            if proc in self._procs:
                self._procs.remove(proc)



class LineProcess:
    """One child process whose stdout is read as lines of UTF-8 text.

    Use as a context manager; leaving the block stops the child if it is
    still running. ``idle_timeout`` is the longest wait for the next stdout
    line, ``total_timeout`` the longest the whole read may take (seconds; None
    means no limit). When either is exceeded the child is stopped, ``lines``
    ends and ``timed_out`` says which limit was hit.
    """

    def __init__(self, argv: List[str], *, cwd: str, env: Optional[Mapping[str, str]] = None,
                 input_text: Optional[str] = None, stderr_limit: int = 64 * 1024,
                 kill_grace: float = 3.0, idle_timeout: Optional[float] = DEFAULT_IDLE_TIMEOUT,
                 total_timeout: Optional[float] = DEFAULT_TOTAL_TIMEOUT) -> None:
        self.argv = list(argv)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.input_text = input_text
        self.stderr_limit = stderr_limit
        self.kill_grace = kill_grace
        self.idle_timeout = idle_timeout
        self.total_timeout = total_timeout
        self.incomplete_last_line = False
        self.killed = False
        self.stopped = False
        self.timed_out: Optional[str] = None  # "idle" | "total"
        self._proc: Optional[subprocess.Popen] = None
        self._started_at = 0.0
        self._stderr = bytearray()
        self._stderr_dropped = 0
        self._stderr_lock = threading.Lock()
        self._threads: List[threading.Thread] = []
        self._lines: "queue.Queue[object]" = queue.Queue()
        self._scope: Optional[StopScope] = getattr(_current, "scope", None)

    def __enter__(self) -> "LineProcess":
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc else None

    @property
    def returncode(self) -> Optional[int]:
        return self._proc.poll() if self._proc else None

    def start(self) -> None:
        kwargs = {}
        if not _IS_WINDOWS:
            kwargs["start_new_session"] = True
        stdin = subprocess.DEVNULL if self.input_text is None else subprocess.PIPE
        try:
            self._proc = subprocess.Popen(
                self.argv, cwd=self.cwd, env=self.env, stdin=stdin,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs,
            )
        except OSError as exc:
            raise AdapterError(f"could not start {self.argv[0]!r} in {self.cwd!r}: {exc}") from None
        self._started_at = time.monotonic()
        if self._scope is not None and not self._scope._add(self):
            self._stop()
        self._spawn(self._drain_stderr)
        self._spawn(self._read_stdout)
        if self.input_text is not None:
            self._spawn(self._write_stdin)

    def lines(self) -> Iterator[str]:
        """Yield stdout lines without their line ending. Undecodable bytes
        become U+FFFD. A last line cut off without a newline is still yielded,
        and ``incomplete_last_line`` is set. Stops early (and stops the child)
        when a timeout is exceeded."""
        assert self._proc is not None
        while True:
            wait, which = self._next_wait()
            try:
                item = self._lines.get(timeout=wait)
            except queue.Empty:
                self.timed_out = which
                self._kill()
                return
            if item is _EOF:
                return
            raw = item  # type: ignore[assignment]
            if not raw.endswith(b"\n"):
                self.incomplete_last_line = True
            yield raw.decode("utf-8", errors="replace").rstrip("\r\n")

    def _next_wait(self) -> Tuple[Optional[float], Optional[str]]:
        limits = []
        if self.idle_timeout is not None:
            limits.append((self.idle_timeout, "idle"))
        if self.total_timeout is not None:
            remaining = self.total_timeout - (time.monotonic() - self._started_at)
            limits.append((max(remaining, 0.0), "total"))
        if not limits:
            return None, None
        return min(limits)

    def finish(self, timeout: float = 10.0) -> int:
        """Wait for the child to exit after its stdout closed; stop it if it
        does not exit within ``timeout`` seconds. Returns the exit code."""
        assert self._proc is not None
        try:
            code = self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._kill()
            code = self._proc.wait()
        self._join_threads()
        return code

    def stderr_text(self) -> str:
        with self._stderr_lock:
            text = bytes(self._stderr).decode("utf-8", errors="replace")
            dropped = self._stderr_dropped
        return f"[{dropped} earlier bytes dropped]\n{text}" if dropped else text

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if self._scope is not None:
            self._scope._remove(self)
        if proc.poll() is None:
            self._kill()
        try:
            proc.wait(timeout=self.kill_grace + 5)
        except subprocess.TimeoutExpired:
            pass
        self._join_threads()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def _spawn(self, target) -> None:
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        self._threads.append(thread)

    def _stop(self) -> None:
        self.stopped = True
        self._kill()

    def _kill(self) -> None:
        proc = self._proc
        assert proc is not None
        if proc.poll() is not None:
            return
        self.killed = True
        if _IS_WINDOWS:
            try:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
            if proc.poll() is None:
                proc.kill()
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            proc.kill()
            return
        try:
            proc.wait(timeout=self.kill_grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()

    def _read_stdout(self) -> None:
        stream = self._proc.stdout if self._proc else None
        try:
            if stream is not None:
                for raw in stream:
                    self._lines.put(raw)
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(_EOF)

    def _write_stdin(self) -> None:
        stream = self._proc.stdin if self._proc else None
        if stream is None:
            return
        try:
            stream.write((self.input_text or "").encode("utf-8"))
            stream.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def _drain_stderr(self) -> None:
        stream = self._proc.stderr if self._proc else None
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read1(8192)
                if not chunk:
                    break
                with self._stderr_lock:
                    self._stderr += chunk
                    excess = len(self._stderr) - self.stderr_limit
                    if excess > 0:
                        del self._stderr[:excess]
                        self._stderr_dropped += excess
        except (OSError, ValueError):
            pass

    def _join_threads(self) -> None:
        for thread in self._threads:
            thread.join(timeout=5)
