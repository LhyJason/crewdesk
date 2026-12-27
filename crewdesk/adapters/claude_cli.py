"""Adapter for Claude Code (``claude``), run headless with ``-p`` and stream-json.

Levels map to Claude Code's own switches (verified on 2.1.337, see
docs/CLI-NOTES-zh.md):

- every level: ``--restricted`` (ignores user/project/local settings files, so
  a project cannot add hooks or allow rules; confines the file tools to the
  working directory), ``--strict-mcp-config`` (no MCP servers),
  ``--disable-slash-commands``, ``--permission-prompts none`` (anything that
  would ask is denied) and hooks disabled through ``--settings``;
- chat: ``--tools ""`` (no tools at all), ``--permission-mode dontAsk``;
- read: tools Read, Grep, Glob; ``dontAsk``;
- edit: adds Edit, Write, NotebookEdit; ``acceptEdits``;
- run: adds Bash with Claude Code's sandbox forced on
  (``failIfUnavailable``, no unsandboxed retry); ``acceptEdits``.

The adapter checks the ``init`` message: if the tool list, permission mode or
sandbox state differ from what the level asked for, the run is stopped.
"""

from __future__ import annotations

import json
import tempfile
from typing import Dict, Iterable, List, Optional, Tuple

from crewdesk.adapters.base import COST_TOOL, MODELS_BUILTIN, Detected, Limits, ModelList
from crewdesk.adapters.cli import (
    Abort,
    CliAdapter,
    Launch,
    Translator,
    classify_error,
    relative_to,
    run_quiet,
    short,
)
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

_READ_TOOLS = ("Read", "Grep", "Glob")
_EDIT_TOOLS = _READ_TOOLS + ("Edit", "Write", "NotebookEdit")
_RUN_TOOLS = _EDIT_TOOLS + ("Bash",)
_FILE_TOOLS = frozenset({"Edit", "Write", "NotebookEdit"})

LEVEL_TOOLS: Dict[Level, Tuple[str, ...]] = {
    Level.CHAT: (),
    Level.READ: _READ_TOOLS,
    Level.EDIT: _EDIT_TOOLS,
    Level.RUN: _RUN_TOOLS,
}
LEVEL_MODES: Dict[Level, str] = {
    Level.CHAT: "dontAsk",
    Level.READ: "dontAsk",
    Level.EDIT: "acceptEdits",
    Level.RUN: "acceptEdits",
}

# Turn off telemetry, error reporting, surveys, auto-updates and auto memory.
PRIVACY_ENV = {
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
}

_AUTH_ERRORS = {"authentication_failed", "oauth_org_not_allowed", "account_on_hold"}
_QUOTA_ERRORS = {"rate_limit", "billing_error"}


def level_settings(level: Level) -> Dict[str, object]:
    settings: Dict[str, object] = {"disableAllHooks": True}
    if level is Level.RUN:
        settings["sandbox"] = {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": True,
        }
    return settings


class ClaudeCliAdapter(CliAdapter):
    id = "claude-cli"
    executable = "claude"
    display_name = "Claude Code"
    VERIFIED_LEVELS = {"linux": (Level.CHAT, Level.READ, Level.EDIT, Level.RUN)}
    EFFORTS = ("low", "medium", "high", "xhigh", "max")
    # docs/CLI-NOTES-zh.md (measured on 2.1.337): at the run level curl got
    # 000 with sandbox_violations (network blocked) and a command wrote
    # .git/crewdesk-probe; with --permission-prompts none an action that
    # would ask is refused and the turn goes on (the edit level's write to
    # .git was refused, the turn still replied); the result reports
    # costUSD per turn (an estimate on a subscription).
    LIMITS = Limits(run_network=False, run_writes_git=True, approval_ends_turn=False,
                    cost=COST_TOOL)
    # Claude Code has no command that lists models; these are its documented
    # aliases. A full model name can still be written in the settings file
    # (the page's form offers only these and the value already there).
    MODEL_ALIASES = ("haiku", "sonnet", "opus", "fable")
    # From `claude auth --help` and the vendor's documentation; not tried.
    LOGIN_COMMAND = "claude auth login"

    def detect(self) -> Detected:
        command = self.base_command()
        if command is None:
            return Detected(installed=False, signed_in=None, detail="claude not found on PATH")
        cwd = tempfile.gettempdir()
        env = self.child_env(PRIVACY_ENV)
        code, out, err = run_quiet(command + ["--version"], cwd=cwd, env=env)
        if code is None:
            return Detected(installed=False, signed_in=None, detail=f"could not run claude: {err}")
        version = out.strip().split(" ")[0] if code == 0 and out.strip() else None
        code, out, err = run_quiet(command + ["auth", "status", "--json"], cwd=cwd, env=env)
        signed_in: Optional[bool] = None
        detail = ""
        try:
            value = json.loads(out).get("loggedIn")  # only this field is read
            if isinstance(value, bool):
                signed_in = value
        except (ValueError, AttributeError):
            detail = "could not read `claude auth status`"
        return Detected(installed=True, signed_in=signed_in, version=version, detail=detail)

    def list_models(self) -> Tuple[str, ...]:
        return self.MODEL_ALIASES

    def model_list(self) -> ModelList:
        return ModelList(self.MODEL_ALIASES, MODELS_BUILTIN,
                         "the tool was not asked: Claude Code has no command that lists its "
                         "models; these are the aliases it accepts (a full model name can be "
                         "written in the settings file)")

    def notes(self, platform: Optional[str] = None) -> Tuple[str, ...]:
        notes = list(self.platform_notes(platform))
        if self.levels_for(platform):
            notes += [
                "run: commands run in Claude Code's sandbox; network is blocked "
                "(no domains allowed) and the temp folder is writable",
                "read/edit: file tools cannot reach outside the project folder",
                "cost is Claude Code's own estimate; on a subscription it is not billed",
            ]
        return tuple(notes)

    def argv(self, turn: Turn, command: List[str]) -> List[str]:
        level = turn.level
        argv = command + [
            "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--restricted",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--permission-prompts", "none",
            "--permission-mode", LEVEL_MODES[level],
            "--tools", ",".join(LEVEL_TOOLS[level]),
            "--settings", json.dumps(level_settings(level), separators=(",", ":")),
        ]
        if turn.model:
            argv += ["--model", turn.model]
        if turn.effort:
            argv += ["--effort", turn.effort]
        if turn.resume_session:
            argv += ["--resume", turn.resume_session]
        return argv

    def launch(self, turn: Turn, command: List[str]) -> Launch:
        # The brief goes on stdin so it can never be taken for an option.
        return Launch(argv=self.argv(turn, command), env=self.child_env(PRIVACY_ENV),
                      input_text=turn.brief)

    def translator(self, turn: Turn) -> Translator:
        return ClaudeTranslator(turn)


class ClaudeTranslator(Translator):
    def __init__(self, turn: Turn) -> None:
        super().__init__(turn)
        self.session_sent = False
        self.tool_names: Dict[str, Tuple[str, Dict[str, object]]] = {}
        self.error_kind: Optional[str] = None
        self.rate_limited = False
        self.streamed_text = False

    def feed(self, line: str) -> Iterable[AgentEvent]:
        try:
            obj = json.loads(line)
        except ValueError:
            return ()
        if not isinstance(obj, dict):
            return ()
        kind = obj.get("type")
        if kind in ("system", "stream_event", "assistant", "user", "rate_limit_event", "result"):
            self.recognise()
        if kind == "system":
            return self._system(obj)
        if kind == "stream_event":
            return self._stream_event(obj)
        if kind == "assistant":
            return self._assistant(obj)
        if kind == "user":
            return self._user(obj)
        if kind == "rate_limit_event":
            info = obj.get("rate_limit_info") or {}
            if isinstance(info, dict) and info.get("status") == "rejected":
                self.rate_limited = True
            return [StepEvent("rate limit: " + short(info.get("status", "?")))]
        if kind == "result":
            return self._result(obj)
        return ()

    def _system(self, obj: dict) -> List[AgentEvent]:
        subtype = obj.get("subtype")
        out: List[AgentEvent] = []
        if subtype == "init":
            self._check_init(obj)
            sid = obj.get("session_id")
            if isinstance(sid, str) and sid and not self.session_sent:
                self.session_sent = True
                out.append(SessionEvent(sid))
            # init names the full model id, also when an alias was asked for.
            model = obj.get("model")
            out.append(ModelEvent(model if isinstance(model, str) and model.strip() else None))
            out.append(StepEvent(f"permission mode {obj.get('permissionMode', '?')}"))
        elif subtype == "permission_denied":
            out.append(StepEvent(f"denied {obj.get('tool_name', '?')}: "
                                 f"{short(obj.get('decision_reason') or obj.get('message', ''))}"))
        elif subtype == "api_retry":
            self.error_kind = obj.get("error") or self.error_kind
            out.append(StepEvent(f"retrying after {obj.get('error', 'an error')} "
                                 f"(attempt {obj.get('attempt', '?')})"))
        return out

    def _check_init(self, obj: dict) -> None:
        level = self.turn.level
        tools = obj.get("tools")
        expected = set(LEVEL_TOOLS[level])
        if not isinstance(tools, list) or set(tools) - expected:
            extra = sorted(set(tools or []) - expected) if isinstance(tools, list) else tools
            raise Abort(ErrorCategory.DENIED,
                        f"claude offered tools outside level {level.value!r}: {extra}; stopped")
        mode = obj.get("permissionMode")
        if mode != LEVEL_MODES[level]:
            raise Abort(ErrorCategory.DENIED,
                        f"claude started in permission mode {mode!r}, expected "
                        f"{LEVEL_MODES[level]!r}; stopped")
        if level is Level.RUN and obj.get("sandbox_enabled") is not True:
            raise Abort(ErrorCategory.DENIED,
                        "claude did not enable its command sandbox; stopped")

    def _stream_event(self, obj: dict) -> List[AgentEvent]:
        if obj.get("parent_tool_use_id"):
            return []
        event = obj.get("event") or {}
        if event.get("type") == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                self.streamed_text = True
                return [TextEvent(delta["text"])]
        return []

    def _assistant(self, obj: dict) -> List[AgentEvent]:
        message = obj.get("message") or {}
        if obj.get("error"):
            self.error_kind = obj.get("error")
        out: List[AgentEvent] = []
        for block in message.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name = str(block.get("name", "?"))
            args = block.get("input") if isinstance(block.get("input"), dict) else {}
            self.tool_names[str(block.get("id"))] = (name, args)
            out.append(StepEvent(f"{name} {self._describe(name, args)}".strip()))
        return out

    def _describe(self, name: str, args: Dict[str, object]) -> str:
        for key in ("file_path", "notebook_path", "path", "pattern", "command"):
            value = args.get(key)
            if isinstance(value, str) and value:
                if key in ("file_path", "notebook_path", "path"):
                    value = relative_to(value, self.turn.workdir)
                return short(value)
        return ""

    def _user(self, obj: dict) -> List[AgentEvent]:
        message = obj.get("message") or {}
        content = message.get("content")
        out: List[AgentEvent] = []
        if not isinstance(content, list):
            return out
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            name, args = self.tool_names.get(str(block.get("tool_use_id")), ("?", {}))
            if block.get("is_error"):
                out.append(StepEvent(f"{name} failed: {short(self._text(block.get('content')))}"))
            elif name in _FILE_TOOLS:
                path = args.get("file_path") or args.get("notebook_path")
                if isinstance(path, str) and path:
                    out.append(FileEvent(relative_to(path, self.turn.workdir)))
        return out

    @staticmethod
    def _text(content: object) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
        return ""

    def _result(self, obj: dict) -> List[AgentEvent]:
        out: List[AgentEvent] = []
        usage = obj.get("usage") or {}
        if isinstance(usage, dict):
            tokens_in = sum(int(usage.get(k) or 0) for k in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            tokens_out = int(usage.get("output_tokens") or 0)
            # The cache parts only when claude reports them (absent: None).
            write, read = (None if usage.get(k) is None else int(usage[k]) for k in (
                "cache_creation_input_tokens", "cache_read_input_tokens"))
            out.append(UsageEvent(tokens_in, tokens_out, self._cost(obj),
                                  cache_write_tokens=write, cache_read_tokens=read))
        text = obj.get("result") if isinstance(obj.get("result"), str) else ""
        if obj.get("is_error") or obj.get("subtype") != "success":
            out.append(ErrorEvent(self._category(obj, text),
                                  short(text or obj.get("subtype") or "claude reported an error",
                                        2000)))
        else:
            out.append(FinalEvent(text))
        return out

    @staticmethod
    def _cost(obj: dict) -> Optional[float]:
        # model_usage_since_last_result covers this run only; total_cost_usd
        # covers the whole resumed conversation.
        since = obj.get("model_usage_since_last_result")
        if isinstance(since, dict) and since:
            total = 0.0
            for entry in since.values():
                if isinstance(entry, dict) and isinstance(entry.get("costUSD"), (int, float)):
                    total += float(entry["costUSD"])
            return round(total, 8)
        cost = obj.get("total_cost_usd")
        return float(cost) if isinstance(cost, (int, float)) else None

    def _category(self, obj: dict, text: str) -> ErrorCategory:
        status = obj.get("api_error_status")
        if self.error_kind in _AUTH_ERRORS or status in (401, 403):
            return ErrorCategory.AUTH
        if self.error_kind in _QUOTA_ERRORS or status in (402, 429) or self.rate_limited:
            return ErrorCategory.QUOTA
        return classify_error(text)
