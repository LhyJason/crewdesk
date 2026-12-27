"""Chat-only adapter for OpenAI-compatible chat completion APIs.

Standard library only (``urllib``), streaming with server-sent events. It has
no tools at all, so it offers only the ``chat`` level, on every platform.

Configuration holds the base URL, the default model and the NAME of the
environment variable with the key. The key itself is read from the
environment at the start of every run and is only ever put in the
Authorization header: never stored on the adapter, logged, or included in an
event or error message.

Resume: the API keeps no conversation, so the adapter keeps the messages of
each session in memory, keyed by a session id it makes up. A session cannot be
resumed after the process that ran it has exited.
"""

from __future__ import annotations

import errno
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

from crewdesk.adapters.base import (
    COST_ESTIMATE,
    MODELS_CONFIGURED,
    MODELS_LIVE,
    Adapter,
    Capabilities,
    Detected,
    Limits,
    ModelList,
)
from crewdesk.adapters.cli import TtlCache, classify_error, fetch_model_ids
from crewdesk.adapters.proc import looks_like_network_error, with_network_hint
from crewdesk.protocol import (
    AgentEvent,
    ErrorCategory,
    ErrorEvent,
    FinalEvent,
    Level,
    ModelEvent,
    SessionEvent,
    StepEvent,
    TextEvent,
    Turn,
    UsageEvent,
)


@dataclass(frozen=True)
class ApiConfig:
    base_url: str
    model: str
    key_env: str
    efforts: Tuple[str, ...] = ()
    system_prompt: Optional[str] = None
    idle_timeout: float = 300.0
    total_timeout: float = 1800.0
    max_error_bytes: int = 4000
    extra_models: Tuple[str, ...] = field(default=())


# Chat only, so the run-level fields stay None (not applicable); there are
# no tools, so nothing ever asks for approval. The API reports tokens, not
# cost: CrewDesk estimates it from the member's prices in the settings.
LIMITS = Limits(run_network=None, run_writes_git=None, approval_ends_turn=None,
                cost=COST_ESTIMATE)


def _network_error(exc: BaseException) -> bool:
    """The request never got an answer from the server: name resolution,
    connecting, or the connection itself failed, or nothing came back in
    time. Decided from the exception type first (``urllib`` wraps socket
    errors in ``URLError``); the text only as a fallback. None of this was
    tried with the network really cut (2026-12-14): it rests on the
    documented exception types of ``urllib`` and ``socket``."""
    if isinstance(exc, urllib.error.HTTPError):  # the server answered
        return False
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, (socket.gaierror, socket.timeout, TimeoutError, ConnectionError)):
        return True
    if isinstance(reason, OSError) and getattr(reason, "errno", None) is not None:
        if reason.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN,
                            errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT):
            return True
    return looks_like_network_error(str(reason))


class OpenAICompatibleAdapter(Adapter):
    kind = "api"

    def __init__(self, config: ApiConfig, adapter_id: str = "openai-compatible") -> None:
        self.id = adapter_id
        self.config = config
        self._sessions: Dict[str, List[Dict[str, str]]] = {}
        self._lock = threading.Lock()
        self._models = TtlCache(3600)

    # -- helpers -----------------------------------------------------------

    def _url(self, path: str) -> str:
        return self.config.base_url.rstrip("/") + path

    def _key(self) -> Optional[str]:
        value = os.environ.get(self.config.key_env, "")
        return value or None

    def _scrub(self, text: str, key: Optional[str]) -> str:
        if key:
            text = text.replace(key, "[redacted]")
        return text

    def _fetch_models(self) -> Tuple[Optional[int], Tuple[str, ...], str]:
        """(HTTP status or None, model ids, why there are none)."""
        return fetch_model_ids(self._url("/models"), self.config.key_env)

    # -- interface ------------------------------------------------------------

    def login_hint(self) -> Optional[Dict[str, object]]:
        return {"kind": "env", "env": self.config.key_env}

    def detect(self) -> Detected:
        if self._key() is None:
            return Detected(installed=True, signed_in=False,
                            detail=f"environment variable {self.config.key_env} is not set")
        status, _, _ = self._fetch_models()
        if status == 200:
            return Detected(installed=True, signed_in=True,
                            detail="key accepted by the model list endpoint")
        if status in (401, 403):
            return Detected(installed=True, signed_in=False,
                            detail=f"key rejected (HTTP {status})")
        return Detected(installed=True, signed_in=None,
                        detail="key is set but the model list endpoint could not be checked")

    def model_list(self) -> ModelList:
        """The server's list when it gives one (kept for an hour); else the
        settings' ``model`` and ``extra_models``, with the reason."""
        why: List[str] = []

        def load() -> Tuple[str, ...]:
            _, ids, reason = self._fetch_models()
            why.append(reason)
            return ids
        models = self._models.get(load)
        if models:
            return ModelList(tuple(models), MODELS_LIVE)
        fallback = (self.config.model,) + tuple(self.config.extra_models)
        return ModelList(fallback, MODELS_CONFIGURED, why[0] if why else "no answer")

    def capabilities(self, platform: Optional[str] = None) -> Capabilities:
        found = self.model_list()
        return Capabilities(levels=(Level.CHAT,), efforts=self.config.efforts,
                            models=found.models, models_source=found.source,
                            models_reason=found.reason, limits=LIMITS,
                            notes=("chat only: no file or command tools",
                                   "sessions are kept in memory and end with the process"))

    def supported_levels(self, platform: Optional[str] = None) -> Tuple[Level, ...]:
        return (Level.CHAT,)

    def _run(self, turn: Turn) -> Iterator[AgentEvent]:
        if turn.effort is not None and turn.effort not in self.config.efforts:
            allowed = ", ".join(self.config.efforts) or "none"
            yield ErrorEvent(ErrorCategory.OTHER,
                             f"{self.id} does not accept effort {turn.effort!r} (allowed: {allowed})")
            return
        key = self._key()
        if key is None:
            yield ErrorEvent(ErrorCategory.AUTH,
                             f"environment variable {self.config.key_env} is not set")
            return
        with self._lock:
            if turn.resume_session is not None:
                history = self._sessions.get(turn.resume_session)
                if history is None:
                    yield ErrorEvent(ErrorCategory.OTHER,
                                     f"unknown session {turn.resume_session!r} (sessions are "
                                     "kept in memory only)")
                    return
                session_id = turn.resume_session
                messages = list(history)
            else:
                session_id = "api-" + uuid.uuid4().hex
                messages = []
                if self.config.system_prompt:
                    messages.append({"role": "system", "content": self.config.system_prompt})
        messages.append({"role": "user", "content": turn.brief})
        yield SessionEvent(session_id)

        model = turn.model or self.config.model
        body: Dict[str, object] = {
            "model": model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if turn.effort:
            body["reasoning_effort"] = turn.effort
        request = urllib.request.Request(
            self._url("/chat/completions"),
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                     "Accept": "text/event-stream"},
            method="POST",
        )
        yield StepEvent(f"asked for model {model}"
                        + (f", effort {turn.effort}" if turn.effort else ""))
        parts: List[str] = []
        reported = False
        usage: Optional[UsageEvent] = None
        total_timeout = (self.config.total_timeout if turn.timeout_seconds is None
                         else turn.timeout_seconds)
        idle_timeout = min(self.config.idle_timeout, total_timeout)
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=idle_timeout) as response:
                for raw in response:
                    if time.monotonic() - started > total_timeout:
                        yield ErrorEvent(ErrorCategory.OTHER,
                                         f"stopped: total timeout of "
                                         f"{total_timeout:.0f}s exceeded")
                        return
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    # Each chunk names the model that answers; report the first.
                    named = chunk.get("model")
                    if not reported and isinstance(named, str) and named.strip():
                        reported = True
                        yield ModelEvent(named)
                    if isinstance(chunk.get("error"), dict):
                        message = self._scrub(str(chunk["error"].get("message", "error")), key)
                        category = classify_error(message)
                        if category is ErrorCategory.NETWORK:
                            # The server answered with an error, so it was reached.
                            category = ErrorCategory.OTHER
                        yield ErrorEvent(category, message)
                        return
                    if isinstance(chunk.get("usage"), dict):
                        u = chunk["usage"]
                        usage = UsageEvent(int(u.get("prompt_tokens") or 0),
                                           int(u.get("completion_tokens") or 0))
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") if isinstance(choice, dict) else None
                        if isinstance(delta, dict) and isinstance(delta.get("content"), str) \
                                and delta["content"]:
                            parts.append(delta["content"])
                            yield TextEvent(delta["content"])
        except urllib.error.HTTPError as exc:
            yield self._http_error(exc, key)
            return
        except (socket.timeout, TimeoutError):
            # Connecting and every read share the idle limit, so this is
            # either a connection that never came up or a server gone quiet;
            # both are reported as network trouble.
            yield ErrorEvent(ErrorCategory.NETWORK, with_network_hint(
                f"stopped: no data for {idle_timeout:.0f}s"))
            return
        except (OSError, ValueError) as exc:
            message = self._scrub(f"request failed: {type(exc).__name__}: {exc}", key)
            if isinstance(exc, OSError) and _network_error(exc):
                yield ErrorEvent(ErrorCategory.NETWORK, with_network_hint(message))
            else:
                yield ErrorEvent(ErrorCategory.OTHER, message)
            return
        if not reported:
            yield ModelEvent(None)
        if usage is not None:
            yield usage
        text = "".join(parts)
        with self._lock:
            self._sessions[session_id] = messages + [{"role": "assistant", "content": text}]
        yield FinalEvent(text)

    def _http_error(self, exc: urllib.error.HTTPError, key: str) -> ErrorEvent:
        try:
            raw = exc.read(self.config.max_error_bytes).decode("utf-8", "replace")
        except OSError:
            raw = ""
        message = raw
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                message = str(parsed["error"].get("message") or raw)
        except ValueError:
            pass
        message = self._scrub(f"HTTP {exc.code}: {message.strip() or exc.reason}", key)
        if exc.code in (401, 403):
            category = ErrorCategory.AUTH
        elif exc.code in (402, 429):
            category = ErrorCategory.QUOTA
        else:
            category = classify_error(message)
            # The server answered: never "denied" (no tools) or "network".
            if category in (ErrorCategory.DENIED, ErrorCategory.NETWORK):
                category = ErrorCategory.OTHER
        return ErrorEvent(category, message)
