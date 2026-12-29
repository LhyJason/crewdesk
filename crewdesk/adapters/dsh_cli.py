"""Adapter for DeepSeek Harness (``dsh``), run as ``dsh headless --json``.

dsh is configured through patch files (verified on 0.2.2-rc.5, see
docs/CLI-NOTES-zh.md). Each run writes a temporary patch that turns off the
telemetry rows, sets the model and reasoning effort, and disables the tool
rows the level does not allow:

- chat: every tool row off, ``--permission-mode read-only``;
- read: shell, background jobs, web, skills, subagents and workflows off,
  file tool writes off, ``read-only``;
- edit: the same rows off but file writes on, ``workspace-write``;
- run: all tools, ``workspace-write`` (dsh's own command sandbox).

``--approval-policy never`` makes every request for a wider sandbox fail.

dsh's file tools could write the project's ``.git`` folder (and through
``.git/config`` or hooks make git run commands later), and its workspace-write
mode also allows the temp folder. Its own switches cannot prevent that, so the
whole CLI always runs inside the CrewDesk bubblewrap box: the filesystem is
read-only except dsh's state folder and, for edit and run, the project; the
project's ``.git`` stays read-only and ``/tmp`` is private. At every level the
users' folders (``box.user_data_paths``: home, ``/mnt``, ...) are hidden, so
only the project, dsh's state folder and dsh's own program files (for example
the Node.js install it runs on) can be read there; system folders and
world-readable files elsewhere stay readable. Commands at the run level can
reach the network. Without bubblewrap the adapter refuses to run.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from crewdesk.adapters import box
from crewdesk.adapters.base import (
    COST_ESTIMATE,
    MODELS_BUILTIN,
    MODELS_LIVE,
    Capabilities,
    Detected,
    Limits,
    ModelList,
)
from crewdesk.adapters.cli import (
    CliAdapter,
    Launch,
    Translator,
    TtlCache,
    classify_error,
    fetch_model_ids,
    platform_key,
    relative_to,
    run_quiet,
    short,
)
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

DEFAULT_MODEL = "deepseek-flash"
PROVIDER = "deepseek-official"
BUILTIN_MODELS = ("deepseek-flash", "deepseek-v4-pro")
DEFAULT_BASE_URL = "https://api.deepseek.com"

_TELEMETRY_ROWS = ("session-telemetry-otel", "otel")
_LIMITED_ROWS = (
    "tool-bash", "tool-pwsh", "tool-jobs", "tool-skill", "tool-subagent",
    "tool-subagent-fork", "tool-subagent-control", "tool-workflow", "tool-web",
    "tool-agent-team",
)
LEVEL_DISABLED_ROWS: Dict[Level, Tuple[str, ...]] = {
    Level.CHAT: _LIMITED_ROWS + ("tool-fs", "tool-fs-search", "tool-todo", "tool-goal"),
    Level.READ: _LIMITED_ROWS,
    Level.EDIT: _LIMITED_ROWS,
    Level.RUN: (),
}
LEVEL_PRESET = {
    Level.CHAT: "read-only",
    Level.READ: "read-only",
    Level.EDIT: "workspace-write",
    Level.RUN: "workspace-write",
}
_WRITE_TOOLS = frozenset({"write", "edit", "apply_patch", "multi_edit"})

Wrapper = Callable[[List[str], "box.BoxSpec"], List[str]]


def permission_preset(level: Level, platform: Optional[str] = None) -> str:
    """The ``--permission-mode`` preset passed to ``dsh headless``.

    On macOS, CrewDesk wraps the entire ``dsh`` process in a single outer
    Seatbelt (``sandbox-exec``) box. At ``run``, passing ``danger-full-access``
    tells ``dsh-bash-sandbox`` not to spawn a nested ``sandbox-exec`` (which
    macOS rejects with exit 71), while CrewDesk's outer Seatbelt box still
    kernel-enforces every boundary.
    """
    if platform_key(platform) == "darwin" and level is Level.RUN:
        return "danger-full-access"
    return LEVEL_PRESET[level]


def level_patch(level: Level, model: Optional[str], effort: Optional[str]) -> List[dict]:
    rows: List[dict] = [{"id": row, "disabled": True} for row in _TELEMETRY_ROWS]
    if model or effort:
        config: Dict[str, object] = {"provider": PROVIDER, "model": model or DEFAULT_MODEL}
        if effort:
            config["reasoningEffort"] = effort
        rows.append({"id": "agent-default-model", "config": config})
    rows += [{"id": row, "disabled": True} for row in LEVEL_DISABLED_ROWS[level]]
    if level is Level.READ:
        rows.append({"id": "tool-fs", "config": {"write": False, "edit": False,
                                                  "applyPatch": False}})
    return rows


def dsh_home() -> str:
    return os.environ.get("DSH_HOME") or os.path.join(os.path.expanduser("~"), ".dsh")


class DshCliAdapter(CliAdapter):
    id = "dsh-cli"
    executable = "dsh"
    display_name = "DeepSeek Harness"
    VERIFIED_LEVELS = {
        "linux": (Level.CHAT, Level.READ, Level.EDIT, Level.RUN),
        "darwin": (Level.CHAT, Level.READ, Level.EDIT, Level.RUN),
    }
    EFFORTS = ("off", "low", "high", "max")
    # docs/CLI-NOTES-zh.md (measured on 0.2.2-rc.5): at the run level curl
    # got 200 (network open) and commands could not write .git (read-only
    # in the box); with --approval-policy never a request that would need
    # approval fails as that one tool call (FS_SANDBOX_DENIED) and the turn
    # goes on to reply; dsh reports tokens but no cost, so CrewDesk
    # estimates it from the member's prices in the settings.
    LIMITS = Limits(run_network=True, run_writes_git=False, approval_ends_turn=False,
                    cost=COST_ESTIMATE)

    def __init__(self, command: Optional[Sequence[str]] = None, *,
                 key_env: str = "DEEPSEEK_API_KEY", base_url: str = DEFAULT_BASE_URL,
                 wrapper: Optional[Wrapper] = None, **kwargs) -> None:
        super().__init__(command, **kwargs)
        self.key_env = key_env
        self.base_url = base_url.rstrip("/")
        self.wrapper = wrapper
        self._models = TtlCache(3600)

    # -- detect and capabilities ---------------------------------------------

    def _fetch_models(self) -> Tuple[Optional[int], Tuple[str, ...], str]:
        """(HTTP status or None, model ids, why there are none)."""
        return fetch_model_ids(self.base_url + "/models", self.key_env)

    def login_hint(self) -> Optional[Dict[str, object]]:
        # dsh has no sign-in command: the key comes from the environment.
        return {"kind": "env", "env": self.key_env}

    def detect(self) -> Detected:
        command = self.base_command()
        if command is None:
            return Detected(installed=False, signed_in=None, detail="dsh not found on PATH")
        code, out, err = run_quiet(command + ["--version"], cwd=tempfile.gettempdir(),
                                 env=self.child_env())
        if code is None:
            return Detected(installed=False, signed_in=None,
                            detail="could not run dsh: " + short(err, 300))
        version = (out.strip() or None) if code == 0 else None
        if not os.environ.get(self.key_env):
            return Detected(installed=True, signed_in=False, version=version,
                            detail=f"environment variable {self.key_env} is not set")
        status, _, _ = self._fetch_models()
        if status == 200:
            return Detected(installed=True, signed_in=True, version=version,
                            detail=f"{self.key_env} accepted by the model list endpoint")
        if status in (401, 403):
            return Detected(installed=True, signed_in=False, version=version,
                            detail=f"{self.key_env} was rejected (HTTP {status})")
        return Detected(installed=True, signed_in=None, version=version,
                        detail=f"{self.key_env} is set but could not be checked")

    def model_list(self) -> ModelList:
        """The server's list when it gives one (kept for an hour); else the
        built-in list, with the reason (no key, the request failed)."""
        why: List[str] = []

        def load() -> Tuple[str, ...]:
            _, ids, reason = self._fetch_models()
            why.append(reason)
            return ids
        models = self._models.get(load)
        if models:
            return ModelList(tuple(models), MODELS_LIVE)
        return ModelList(BUILTIN_MODELS, MODELS_BUILTIN, why[0] if why else "no answer")

    def list_models(self) -> Tuple[str, ...]:
        return self.model_list().models

    def levels_for(self, platform: Optional[str] = None) -> Tuple[Level, ...]:
        levels = super().levels_for(platform)
        if levels and self.wrapper is None and platform_key(platform) == platform_key():
            if box.find_box(platform) is None:
                return ()
        return levels

    def notes(self, platform: Optional[str] = None) -> Tuple[str, ...]:
        notes = list(self.platform_notes(platform))
        if super().levels_for(platform):
            if platform_key(platform) == "darwin":
                if not self.levels_for(platform):
                    notes.append("sandbox-exec is required and was not found")
                notes += [
                    "always runs inside the CrewDesk Seatbelt (sandbox-exec) box; the project's "
                    ".git is read-only at every level",
                    "run: commands can reach the network (needed for the model API); CrewDesk's "
                    "outer Seatbelt box enforces every filesystem boundary without nesting",
                    "every level: users' folders (/Users, home, /Volumes) are hidden in the box "
                    "except the project, dsh's state folder and program files; system folders and "
                    "world-readable files elsewhere stay readable",
                    "usage is reported in tokens; dsh does not report cost",
                ]
            else:
                if not self.levels_for(platform):
                    notes.append("bubblewrap (bwrap) is required and was not found")
                notes += [
                    "always runs inside the CrewDesk bubblewrap box; the project's .git is "
                    "read-only at every level",
                    "run: commands can reach the network (dsh's command sandbox and the box "
                    "leave it open); the Claude Code and Antigravity run levels block it",
                    "every level: users' folders (home, /mnt, /media, /run/user) are hidden in "
                    "the box except the project, dsh's state folder and program files; system "
                    "folders and world-readable files elsewhere stay readable",
                    "usage is reported in tokens; dsh does not report cost",
                ]
        return tuple(notes)

    # -- running ------------------------------------------------------------------

    def launch(self, turn: Turn, command: List[str]) -> Launch:
        tmp = tempfile.mkdtemp(prefix="crewdesk-dsh-")
        cleanup = [lambda: shutil.rmtree(tmp, ignore_errors=True)]
        is_darwin = platform_key() == "darwin"
        if is_darwin:
            # Keep the readonly patch dir and writable temp dir as siblings so
            # SBPL readonly rules never shadow TMPDIR.
            patch_dir = os.path.join(tmp, "patch")
            ptmp = os.path.join(tmp, "tmp")
            os.makedirs(patch_dir)
            os.makedirs(ptmp)
            patch = os.path.join(patch_dir, "level.patch.yml")
            env_extra = {"DSH_TELEMETRY_MODE": "DISABLED", "TMPDIR": ptmp,
                         "GIT_CONFIG_GLOBAL": "/dev/null"}
            extra_writable: Tuple[str, ...] = (ptmp,)
        else:
            patch_dir = tmp
            patch = os.path.join(tmp, "level.patch.yml")
            env_extra = {"DSH_TELEMETRY_MODE": "DISABLED"}
            extra_writable = ()
        with open(patch, "w", encoding="utf-8", newline="\n") as f:
            # A JSON array is valid YAML.
            json.dump(level_patch(turn.level, turn.model, turn.effort), f, indent=1)
        env = self.child_env(env_extra)
        hidden = box.user_data_paths()
        command, program = box.prepare_program(command, hidden, env.get("PATH"))
        argv = command + [
            "headless",
            "--patch", patch,
            "--json",
            "--permission-mode", permission_preset(turn.level),
            "--approval-policy", "never",
        ]
        if turn.resume_session:
            argv += ["--session-id", turn.resume_session]
        argv.append("-")  # the brief is read from stdin
        try:
            argv = self._box(argv, turn, patch_dir, hidden, program,
                             extra_writable=extra_writable)
        except box.BoxUnavailable:
            for step in cleanup:
                step()
            raise
        return Launch(argv=argv, env=env, input_text=turn.brief, cleanup=cleanup)

    def _box(self, argv: List[str], turn: Turn, patch_dir: str, hidden: Tuple[str, ...],
             program: Tuple[str, ...], *, extra_writable: Tuple[str, ...] = ()) -> List[str]:
        # Users' folders (home, /mnt, ... or /Users, /Volumes) are hidden at
        # every level; only dsh's program files, its state folder, the patch
        # (plus private TMPDIR on macOS) and the project come back.
        writable = [dsh_home(), *extra_writable]
        readonly = list(program) + [patch_dir]
        if turn.level >= Level.EDIT:
            writable.append(turn.workdir)
            git = os.path.join(turn.workdir, ".git")
            if os.path.exists(git):
                readonly.append(git)
        else:
            # Bound explicitly so a project under /tmp stays visible.
            readonly.append(turn.workdir)
        spec = box.BoxSpec(writable=tuple(writable), readonly=tuple(readonly),
                           hidden=hidden)
        if self.wrapper is not None:
            return self.wrapper(argv, spec)
        os.makedirs(dsh_home(), exist_ok=True)
        return box.wrap(argv, spec)

    def _run(self, turn: Turn) -> Iterable[AgentEvent]:
        try:
            yield from super()._run(turn)
        except box.BoxUnavailable as exc:
            yield ErrorEvent(ErrorCategory.DENIED, f"refusing to run dsh: {exc}")

    def translator(self, turn: Turn) -> Translator:
        return DshTranslator(turn)


def _category(status: object, message: str) -> ErrorCategory:
    if status in (401, 403):
        return ErrorCategory.AUTH
    if status in (402, 429):
        return ErrorCategory.QUOTA
    if isinstance(status, int) and 400 <= status < 600:
        return ErrorCategory.OTHER
    return classify_error(message)


class DshTranslator(Translator):
    def __init__(self, turn: Turn) -> None:
        super().__init__(turn)
        self.calls: Dict[str, Tuple[str, Dict[str, object]]] = {}
        self.session_sent = False
        self.tool_calls = 0
        self.last_tool: Optional[str] = None
        self.last_status: Optional[str] = None
        self.last_error: Optional[str] = None
        self.text_chars = 0

    def feed(self, line: str) -> Iterable[AgentEvent]:
        try:
            obj = json.loads(line)
        except ValueError:
            return ()
        if not isinstance(obj, dict):
            return ()
        kind = obj.get("type")
        if kind in ("session", "text", "tool_call", "tool_result", "status", "thinking", "final",
                    "error"):
            self.recognise()
        if kind == "session":
            sid = obj.get("sessionId")
            if isinstance(sid, str) and sid and not self.session_sent:
                self.session_sent = True
                # dsh 0.2.2-rc.5 names no model anywhere in its --json output.
                text = (f"effort {self.turn.effort or 'not set'}, "
                        f"permission preset {permission_preset(self.turn.level)}")
                if self.turn.model or self.turn.effort:
                    text += f", model in the patch: {self.turn.model or DEFAULT_MODEL}"
                return [SessionEvent(sid), ModelEvent(None), StepEvent(text)]
            return ()
        if kind == "text" and isinstance(obj.get("text"), str):
            self.text_chars += len(obj["text"])
            return [TextEvent(obj["text"])]
        if kind == "tool_call":
            name = str(obj.get("tool", "?"))
            args = obj.get("input") if isinstance(obj.get("input"), dict) else {}
            self.calls[str(obj.get("callId"))] = (name, args)
            desc = f"{name} {self._describe(args)}".strip()
            self.tool_calls += 1
            self.last_tool = desc
            return [StepEvent(desc)]
        if kind == "tool_result":
            return self._tool_result(obj)
        if kind == "status":
            self.last_status = str(obj.get("phase") or obj.get("status") or "status")
            if obj.get("phase") == "step_end":
                usage = obj.get("usage")
                if isinstance(usage, dict):
                    # cacheWriteTokens is not used: whether inputTokens counts it
                    # is not known, so the total could not be kept right.
                    read = usage.get("cacheReadTokens")
                    return [UsageEvent(int(usage.get("inputTokens") or 0)
                                       + int(usage.get("cacheReadTokens") or 0),
                                       int(usage.get("outputTokens") or 0),
                                       cache_read_tokens=None if read is None else int(read))]
            return ()
        if kind == "final":
            raw_reason = obj.get("reason")
            reason = raw_reason if isinstance(raw_reason, dict) else {}
            text = obj.get("text") if isinstance(obj.get("text"), str) else ""
            if reason.get("kind") == "completed":
                return [FinalEvent(text)]
            error = reason.get("error") if isinstance(reason.get("error"), dict) else {}
            message = str(error.get("message") or reason.get("kind") or "no reason")
            if error.get("code"):
                message += f" ({error['code']})"
            if not error.get("message") or not reason.get("kind"):
                diag = self._final_diag(obj, raw_reason, text)
                if diag:
                    message += f" [{diag}]"
            return [ErrorEvent(_category(error.get("status"), message),
                               "dsh turn ended: " + short(scrub(message), 2000))]
        if kind == "error":
            message = str(obj.get("message") or "dsh reported an error")
            self.last_error = short(scrub(message), 160)
            return [ErrorEvent(classify_error(message), short(scrub(message), 2000))]
        return ()

    def _final_diag(self, obj: dict, raw_reason: object, text: str) -> str:
        parts: List[str] = []
        if raw_reason is not None and (not isinstance(raw_reason, dict) or raw_reason):
            try:
                encoded = json.dumps(raw_reason, ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                encoded = str(raw_reason)
            parts.append("reason=" + short(scrub(encoded), 200))
        extra_keys = sorted(k for k in obj if k not in ("type", "text", "reason"))
        if extra_keys:
            extras = []
            for k in extra_keys:
                v = obj[k]
                if isinstance(v, (str, int, float, bool)) or v is None:
                    extras.append(f"{k}={short(scrub(str(v)), 40)}")
                else:
                    extras.append(k)
            parts.append("keys=" + ",".join(extras))
        parts.append(f"tool_calls={self.tool_calls}")
        if self.last_tool:
            parts.append("last_tool=" + short(scrub(self.last_tool), 80))
        if self.last_status:
            parts.append("last_status=" + short(scrub(self.last_status), 40))
        if self.last_error:
            parts.append("last_error=" + self.last_error)
        parts.append(f"text_len={len(text) if text else self.text_chars}")
        return "; ".join(parts)

    def _describe(self, args: Dict[str, object]) -> str:
        for key in ("file_path", "path", "pattern", "command", "query", "url"):
            value = args.get(key)
            if isinstance(value, str) and value:
                if key in ("file_path", "path"):
                    value = relative_to(value, self.turn.workdir)
                return short(value)
        return ""

    def _tool_result(self, obj: dict) -> List[AgentEvent]:
        name, args = self.calls.get(str(obj.get("callId")), ("?", {}))
        if obj.get("status") != "completed":
            error = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            code = error.get("code") or obj.get("status")
            return [StepEvent(f"{name} failed: {code}")]
        if name in _WRITE_TOOLS:
            path = args.get("file_path") or args.get("path")
            if isinstance(path, str) and path:
                return [FileEvent(relative_to(path, self.turn.workdir))]
        return []
