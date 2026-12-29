"""Adapter for Antigravity CLI (``agy``), run headless with ``--print`` and stream-json.

Levels map to agy's own permission system (verified on 1.5.25, see
docs/CLI-NOTES-zh.md). Every run passes session-only ``--settings`` with deny
rules; deny rules win over any allow rule the user saved:

- chat: default mode, deny read_file, write_file, command, read_url,
  execute_url and mcp for everything;
- read: default mode, deny everything above except read_file;
- read, edit and run also allow reading the project's ``.git``. With no rule,
  agy asks for approval before its file tool reads ``.git``; headless, that
  approval is auto-denied and the whole turn ends at once without a reply
  (seen on 1.5.25). A deny rule avoids that, but it also makes agy's terminal
  sandbox replace ``.git`` with an empty folder, so git commands fail with
  "not a git repository" (seen 2026-12-11). An allow rule avoids both: the
  file tool reads ``.git`` and git read commands work. Writing ``.git`` stays
  denied (see edit and run), so ``git add`` and ``git commit`` still fail;
- edit: ``--mode accept-edits`` (workspace edits only; anything outside the
  workspace would need approval and is auto-denied headless), deny commands,
  URLs and MCP, and deny writes to the project's ``.agents`` (workspace hooks
  run outside any sandbox), ``.gemini`` and ``.git``;
- run: as edit, plus ``--sandbox`` with ``toolPermission`` set to
  ``proceed-in-sandbox``: commands run in agy's terminal sandbox, anything that
  would leave it needs approval and is auto-denied.

The adapter refuses to start when the project already holds
``.agents/hooks.json``, since agy would run those hooks unsandboxed.

At every level that can read files the brief starts with a short note
(``OUTSIDE_READ_NOTE``): do not read outside the project, because such a
read needs approval and ends the headless turn at once.
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Dict, Iterable, List, Optional, Tuple

from crewdesk.adapters.base import (
    COST_NONE,
    MODELS_LIVE,
    MODELS_NONE,
    Detected,
    Limits,
    ModelList,
)
from crewdesk.adapters.cli import (
    Abort,
    CliAdapter,
    Launch,
    Translator,
    TtlCache,
    classify_error,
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

_URL_AND_MCP = ("read_url(*)", "execute_url(*)", "mcp(*)")
_PROTECTED_DIRS = (".agents", ".gemini", ".git")
_WRITE_TOOLS = frozenset({
    "write_file", "write_to_file", "edit_file", "replace_file_content",
    "multi_replace_file_content", "sed_file", "notebook_edit",
})
# How many refused calls an error message lists, and how long each target may be.
MAX_LISTED_REFUSALS = 8
REFUSAL_TARGET_CHARS = 120
LEVEL_PERMISSION_MODE = {
    Level.CHAT: "request-review",
    Level.READ: "request-review",
    Level.EDIT: "request-review",
    Level.RUN: "proceed-in-sandbox",
}


def _refusal_reason(message: str) -> Optional[str]:
    """Why agy refused a tool call, from its error message; None if it did not."""
    lowered = message.lower()
    if "deny rule" in lowered:
        return "deny rule of this level"
    if "user denied permission" in lowered:
        return "needs approval; auto-denied"
    if "permission check failed" in lowered or "permission denied" in lowered:
        return "refused"
    return None


# Put before every brief at the levels that can read files.
# Reading a file outside the project needs approval, and headless agy
# auto-denies it and ends the whole turn at once with no reply; a deny rule
# cannot be written for "outside the project" (rules match path prefixes),
# so the member is told instead (docs/CLI-NOTES-zh.md, 2026-12-06). At the
# chat level every read is denied by a rule, which does not end the turn.
OUTSIDE_READ_NOTE = (
    "Note from CrewDesk for this tool: work only with files inside the project folder "
    "(your working directory). Do not read, list or search any file or folder outside it "
    "(not your home folder, not system paths such as /etc, no absolute path that leaves the "
    "project): in this headless mode such a read needs approval, is refused, and ends your "
    "turn at once without a reply. If you need something from outside the project, say so in "
    "your reply instead."
)


def agy_brief(turn: Turn) -> str:
    """The brief as agy gets it: ``OUTSIDE_READ_NOTE`` first, at every level
    that can read files."""
    if turn.level is Level.CHAT:
        return turn.brief
    return OUTSIDE_READ_NOTE + "\n\n" + turn.brief


def _workdir_forms(workdir: str) -> Tuple[str, ...]:
    """``workdir`` and its resolved path when they differ (e.g. /tmp -> /private/tmp on macOS)."""
    real = os.path.realpath(workdir)
    return (workdir,) if real == workdir else (workdir, real)


def level_settings(level: Level, workdir: str) -> Dict[str, object]:
    roots = _workdir_forms(workdir)
    protected = [f"write_file({os.path.join(root, name)})"
                 for root in roots for name in _PROTECTED_DIRS]
    # Reading .git is allowed, not denied and not left out: with no rule agy
    # asks first and a headless ask ends the turn; a deny rule makes the
    # terminal sandbox swap .git for an empty folder, so git commands fail.
    # The write deny on .git (in protected) still holds.
    git_reads = [f"read_file({os.path.join(root, '.git')})" for root in roots]
    allow: List[str] = []
    if level is Level.CHAT:
        deny = ["read_file(*)", "write_file(*)", "command(*)", *_URL_AND_MCP]
    elif level is Level.READ:
        deny = ["write_file(*)", "command(*)", *_URL_AND_MCP]
        allow = list(git_reads)
    elif level is Level.EDIT:
        deny = ["command(*)", *_URL_AND_MCP, *protected]
        allow = list(git_reads)
    else:
        deny = [*_URL_AND_MCP, *protected]
        allow = list(git_reads)
    settings: Dict[str, object] = {
        "agentMode": "accept-edits" if level >= Level.EDIT else "",
        "toolPermission": LEVEL_PERMISSION_MODE[level],
        "allowNonWorkspaceAccess": False,
        "showFeedbackSurvey": False,
        "permissions": {"allow": allow, "ask": [], "deny": deny},
    }
    if level is Level.RUN:
        settings["enableTerminalSandbox"] = True
    return settings


class AgyCliAdapter(CliAdapter):
    id = "agy-cli"
    executable = "agy"
    display_name = "Antigravity CLI"
    VERIFIED_LEVELS = {
        "linux": (Level.CHAT, Level.READ, Level.EDIT, Level.RUN),
        "darwin": (Level.CHAT, Level.READ, Level.EDIT, Level.RUN),
    }
    EFFORTS = ("low", "medium", "high", "xhigh", "max")
    # docs/CLI-NOTES-zh.md (measured on 1.5.25): at the run level curl got
    # 000 (network blocked) and commands could not write .git ("Read-only
    # file system"; the write deny rule); headless, the first action that
    # needs approval is auto-denied and the whole turn ends at once with no
    # reply; result.usage has tokens but no cost.
    LIMITS = Limits(run_network=False, run_writes_git=False, approval_ends_turn=True,
                    cost=COST_NONE)
    # From `agy help login` ("--no-browser": print the sign-in URL and paste
    # the code; WSL usually has no browser of its own); not tried.
    LOGIN_COMMAND = "agy login --no-browser"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._models = TtlCache(3600)

    def _models_output(self) -> Tuple[Optional[int], str, str]:
        command = self.base_command()
        if command is None:
            return None, "", "agy not found on PATH"
        return run_quiet(command + ["models"], cwd=tempfile.gettempdir(),
                         env=self.child_env(), timeout=60)

    @staticmethod
    def _parse_models(out: str) -> Tuple[str, ...]:
        models = []
        for line in out.splitlines():
            if "\t" in line:
                name = line.split("\t", 1)[0].strip()
                if name and " " not in name:
                    models.append(name)
        return tuple(models)

    def detect(self) -> Detected:
        command = self.base_command()
        if command is None:
            return Detected(installed=False, signed_in=None, detail="agy not found on PATH")
        code, out, err = run_quiet(command + ["--version"], cwd=tempfile.gettempdir(),
                                 env=self.child_env())
        if code is None:
            return Detected(installed=False, signed_in=None,
                            detail="could not run agy: " + short(err, 300))
        version = (out.strip() or None) if code == 0 else None
        code, out, err = self._models_output()
        models = self._parse_models(out) if code == 0 else ()
        if models:
            return Detected(installed=True, signed_in=True, version=version,
                            detail="model list fetched")
        text = f"{out}\n{err}"
        if classify_error(text) is ErrorCategory.AUTH:
            return Detected(installed=True, signed_in=False, version=version,
                            detail=short(text.strip(), 300))
        return Detected(installed=True, signed_in=None, version=version,
                        detail="could not fetch the model list: " + short(text.strip(), 300))

    def list_models(self) -> Tuple[str, ...]:
        return self.model_list().models

    def model_list(self) -> ModelList:
        """What ``agy models`` lists (kept for an hour); no list when it fails."""
        why: List[str] = []

        def load() -> Tuple[str, ...]:
            code, out, err = self._models_output()
            models = self._parse_models(out) if code == 0 else ()
            if code is None:
                why.append("agy models could not be run: " + short(err, 200))
            elif code != 0:
                why.append(f"agy models failed (exit {code}): "
                           + short((err or out).strip() or "no message", 200))
            elif not models:
                why.append("agy models listed no models")
            return models
        models = self._models.get(load)
        if models:
            return ModelList(tuple(models), MODELS_LIVE)
        return ModelList((), MODELS_NONE, why[0] if why else "agy models gave no list")

    def notes(self, platform: Optional[str] = None) -> Tuple[str, ...]:
        notes = list(self.platform_notes(platform))
        if self.levels_for(platform):
            notes += [
                "run: commands run in agy's terminal sandbox; network is blocked and "
                "temp folders are writable",
                "run: git can read the project's .git (status, log, diff) but not write "
                "it, so git add and git commit fail",
                "an action that would need approval ends the turn early (headless agy "
                "auto-denies it)",
                "agy's usage telemetry is an account setting; CrewDesk cannot turn it off",
            ]
        return tuple(notes)

    def precheck(self, turn: Turn) -> Optional[ErrorEvent]:
        refusal = super().precheck(turn)
        if refusal is not None:
            return refusal
        hooks = os.path.join(turn.workdir, ".agents", "hooks.json")
        if os.path.exists(hooks):
            return ErrorEvent(ErrorCategory.DENIED,
                              "the project contains .agents/hooks.json; agy would run those "
                              "hooks outside its sandbox, so CrewDesk refuses to start it")
        return None

    def argv(self, turn: Turn, command: List[str]) -> List[str]:
        settings = level_settings(turn.level, turn.workdir)
        # --print=VALUE keeps a brief that starts with "-" from being read as a flag.
        argv = command + [
            "--print=" + agy_brief(turn),
            "--output-format", "stream-json",
            "--disable-slash-commands",
            "--settings", json.dumps(settings, separators=(",", ":")),
        ]
        if turn.level >= Level.EDIT:
            argv += ["--mode", "accept-edits"]
        if turn.level is Level.RUN:
            argv.append("--sandbox")
        if turn.model:
            argv += ["--model", turn.model]
        if turn.effort:
            argv += ["--effort", turn.effort]
        if turn.resume_session:
            argv += ["--conversation", turn.resume_session]
        return argv

    def launch(self, turn: Turn, command: List[str]) -> Launch:
        return Launch(argv=self.argv(turn, command), env=self.child_env())

    def translator(self, turn: Turn) -> Translator:
        return AgyTranslator(turn)


class AgyTranslator(Translator):
    def __init__(self, turn: Turn) -> None:
        super().__init__(turn)
        self.session_sent = False
        # Tool calls refused by a permission check: (tool, target, why).
        self.refused: List[Tuple[str, str, str]] = []
        # Tool calls started but not finished, by step index. A call that
        # needs approval may end the turn before agy reports it as failed.
        self.open_calls: Dict[object, Tuple[str, str]] = {}

    def feed(self, line: str) -> Iterable[AgentEvent]:
        try:
            obj = json.loads(line)
        except ValueError:
            return ()
        if not isinstance(obj, dict):
            return ()
        event = obj.get("event")
        if event == "init":
            self.recognise()
            return self._init(obj)
        if event == "step_update" and isinstance(obj.get("step_update"), dict):
            self.recognise()
            return self._step(obj["step_update"])
        if event == "result" and isinstance(obj.get("result"), dict):
            self.recognise()
            return self._result(obj["result"])
        return ()

    def _session(self, cid: object) -> List[AgentEvent]:
        if isinstance(cid, str) and cid and not self.session_sent:
            self.session_sent = True
            return [SessionEvent(cid)]
        return []

    def _init(self, obj: dict) -> List[AgentEvent]:
        init = obj.get("init") if isinstance(obj.get("init"), dict) else {}
        mode = init.get("permission_mode")
        expected = LEVEL_PERMISSION_MODE[self.turn.level]
        if mode != expected:
            raise Abort(ErrorCategory.DENIED,
                        f"agy started with permission mode {mode!r}, expected {expected!r}; "
                        "stopped")
        out = self._session(obj.get("conversation_id"))
        # agy 1.5.25 names a model in init only when --model was given (it
        # repeats that name); otherwise its output names no model at all.
        model = init.get("model")
        out.append(ModelEvent(model if isinstance(model, str) and model.strip() else None))
        out.append(StepEvent(f"permission mode {mode}"))
        return out

    def _step(self, step: dict) -> List[AgentEvent]:
        out = self._session(step.get("conversation_id"))
        kind = step.get("step_type")
        state = step.get("state")
        if kind == "agent_response":
            delta = step.get("text_delta")
            if isinstance(delta, str) and delta:
                out.append(TextEvent(delta))
            return out
        if kind != "tool":
            return out
        info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
        name = str(step.get("tool_name") or info.get("name") or "?")
        params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        index = step.get("step_index")
        if state == "ACTIVE":
            self.open_calls[index] = (name, self._target(params))
            out.append(StepEvent(f"{name} {self._describe(params)}".strip()))
            return out
        self.open_calls.pop(index, None)
        if state == "ERROR":
            error = info.get("error") if isinstance(info.get("error"), dict) else {}
            message = str(error.get("message", ""))
            out.append(StepEvent(f"{name} failed: {short(message)}"))
            why = _refusal_reason(message)
            if why is not None:
                self.refused.append((name, self._target(params), why))
        elif state == "DONE" and name in _WRITE_TOOLS:
            path = params.get("Path") or params.get("TargetFile") or params.get("AbsolutePath")
            # A DONE step may also be one that was cut short by a denial, so
            # only report files that exist.
            if isinstance(path, str) and path and os.path.exists(path):
                out.append(FileEvent(relative_to(path, self.turn.workdir)))
        return out

    def _target(self, params: Dict[str, object]) -> str:
        """The path or command of a refused call, scrubbed and capped."""
        for key in ("CommandLine", "Path", "TargetFile", "AbsolutePath", "Url", "Query"):
            value = params.get(key)
            if isinstance(value, str) and value:
                if key in ("Path", "TargetFile", "AbsolutePath"):
                    value = relative_to(value, self.turn.workdir)
                elif key == "CommandLine":
                    value = f"`{value}`"
                return short(scrub(value), REFUSAL_TARGET_CHARS)
        return "(no target given)"

    def _refusals(self, denied: List[object]) -> str:
        """The refused calls of this turn, one per entry, for the dispatcher."""
        refused = list(self.refused) + [
            (tool, target, "needs approval; auto-denied, and the turn ended there")
            for tool, target in self.open_calls.values()]
        items = [f"{tool} {target} ({why})" for tool, target, why in refused]
        if not items:
            names = ", ".join(str(d.get("action", "?")) for d in denied if isinstance(d, dict))
            return (f"{names or 'an action'} (the refused call itself was not in agy's output, "
                    "for example because a subagent made it)")
        if len(items) > MAX_LISTED_REFUSALS:
            more = len(items) - MAX_LISTED_REFUSALS
            items = items[:MAX_LISTED_REFUSALS] + [f"and {more} more"]
        return "; ".join(f"{n}. {item}" for n, item in enumerate(items, start=1))

    def _describe(self, params: Dict[str, object]) -> str:
        for key in ("CommandLine", "Path", "TargetFile", "AbsolutePath", "Url", "Query"):
            value = params.get(key)
            if isinstance(value, str) and value:
                if key in ("Path", "TargetFile", "AbsolutePath"):
                    value = relative_to(value, self.turn.workdir)
                return short(value)
        return ""

    def _result(self, result: dict) -> List[AgentEvent]:
        out = self._session(result.get("conversation_id"))
        usage = result.get("usage")
        if isinstance(usage, dict):
            tokens_in = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_tokens") or 0)
            # agy reports cache reads only; nothing about cache writes.
            read = usage.get("cache_read_tokens")
            out.append(UsageEvent(tokens_in, int(usage.get("output_tokens") or 0),
                                  cache_read_tokens=None if read is None else int(read)))
        status = result.get("status")
        response = result.get("response") if isinstance(result.get("response"), str) else ""
        denied = result.get("denied_actions") if isinstance(result.get("denied_actions"), list) else []
        if status == "SUCCESS":
            names = ", ".join(str(d.get("action", "?")) for d in denied if isinstance(d, dict))
            if not response and denied:
                out.append(ErrorEvent(
                    ErrorCategory.DENIED,
                    f"agy ended the turn without a reply: it auto-denied an action that needs "
                    f"approval ({names}), and in headless mode that ends the turn at once. "
                    f"Refused in this turn: {self._refusals(denied)}. Brief the member again "
                    "without these actions, or give the work to a member or level that allows "
                    "them."))
            else:
                if denied:
                    out.append(StepEvent(f"agy auto-denied an action that needs approval "
                                         f"({names}) and still replied"))
                out.append(FinalEvent(response))
            return out
        message = str(result.get("error") or f"agy finished with status {status}")
        out.append(ErrorEvent(classify_error(message), short(message, 2000)))
        return out
