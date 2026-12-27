"""A fake ``codex`` for offline tests. Standard library only.

It prints the ``codex exec --json`` event shapes given in Codex's public
documentation (thread.started, turn.started, item.* with agent_message,
reasoning, command_execution, file_change, mcp_tool_call; turn.completed with
usage, turn.failed, error), with made-up ids and content. A real trial
(2026-12-14, 0.177.4) parsed the session, steps, usage, replies and a
file change from real output through the adapter; the error events are still
made up.

Like the real 0.177.4 help says, ``exec`` accepts ``--sandbox`` but
``exec resume`` does not (the fake exits 2 with a clap-style error), and the
prompt ``-`` is read from stdin. ``login status`` exits 0 or 1 according to
FAKE_CODEX_LOGIN ("in", the default, or "out") and prints a made-up masked
key, so tests can check the adapter never shows that output.

Like the real 0.177.4 (checked offline with ``codex features list -c ...`` on
2026-12-14), a ``-c`` key it does not know makes it exit 1 before starting:
the fake knows only the keys that check accepted, in KNOWN_CONFIG_KEYS.

The scenario comes from FAKE_CODEX_SCENARIO. If FAKE_CLI_RECORD names a file,
the argv, stdin, cwd, the ``-c`` pairs and the sandbox mode the fake
understood are written there as JSON.

``debug models --bundled`` prints a made-up catalog shaped like the real
0.177.4 output (``{"models": [...]}`` with ``slug``, ``display_name``,
``visibility`` "list" / "hide" and ``supported_reasoning_levels``; checked
offline on 2026-12-14): see CATALOG, which also holds a repeated slug and
entries the adapter must skip. FAKE_CODEX_MODELS picks the outcome: "ok"
(the default), "exit" (exit 2), "bad-json", "wrong-shape" (JSON without a
"models" list), "all-hidden" (only "hide" entries) or "slow" (sleeps 5 s
first).

``debug models`` without ``--bundled`` stands for the account's catalog,
which the real codex refreshes over the network: the same shape, other
entries (LIVE_CATALOG, like the real account's answer: fewer models listed,
one the bundled catalog lacks, hidden). FAKE_CODEX_LIVE picks the outcome:
"ok" (the default), "same" (exactly the bundled catalog, which codex prints
when it cannot refresh), or "exit", "bad-json", "wrong-shape",
"all-hidden", "slow" as above.

Every failure also prints FAKE_KEY_LINE, so tests can check the adapter
never shows codex's output. If FAKE_CODEX_CALLS names a file, each ``debug
models`` call appends its argv there as one JSON line.

The "command-*" scenarios copy what the real 0.177.4 does at the run level
while a command runs: its sandbox makes the folders in SANDBOX_FOLDERS at the
root of the project (empty) when the command starts and removes them when
the command ends; stopped in the middle, it leaves them. Only with sandbox
workspace-write (read-only cannot write the project). "command-cleans" ends
normally and removes them, as the real one does; "command-leaves" ends the
turn normally but leaves them; "command-killed" exits 1 at once without
removing them and without a final result, as a codex killed mid-command;
"command-hangs" makes them, reports the command and sleeps 60 s, for
timeouts and stops. FAKE_CODEX_LEFTOVER changes what ``.codex`` is:
"empty" (the default), "nonempty" (it holds a config.toml, as if the
command had written there) or "symlink" (a link to the folder named by
FAKE_CODEX_LINK_TARGET).
"""

import json
import os
import sys
import time
import uuid

# What the real codex-cli 0.177.4 left in the project when it was stopped
# while a command ran (run level).
SANDBOX_FOLDERS = (".codex", ".agents", ".aws")

_out = sys.stdout.buffer
FAKE_KEY_LINE = "Logged in using an API key - sk-FAKE***SECRET"
# The -c keys `codex features list` of 0.177.4 accepted (2026-12-14).
KNOWN_CONFIG_KEYS = frozenset({
    "approval_policy", "sandbox_mode", "sandbox_workspace_write.network_access",
    "model_reasoning_effort", "analytics.enabled", "feedback.enabled", "otel.exporter",
    "otel.trace_exporter", "otel.metrics_exporter", "check_for_update_on_startup",
    "default_permissions", "permissions.crewdesk",
})


def _model(slug, visibility, efforts=("low", "medium", "high", "xhigh")):
    return {"slug": slug, "display_name": slug.upper(), "visibility": visibility,
            "supported_reasoning_levels": [{"effort": e, "description": "made up"}
                                           for e in efforts],
            "default_reasoning_level": "medium", "base_instructions": "made up"}


# Made-up models (not real names). The adapter keeps fake-b, fake-a, fake-c
# in this order: fake-hidden is "hide", the second fake-a repeats, and the
# last four have no usable slug or are not entries at all.
CATALOG = {"models": [
    _model("fake-b", "list", ("low", "medium", "high", "xhigh", "max")),
    _model("fake-hidden", "hide"),
    _model("fake-a", "list"),
    _model("fake-a", "list"),
    _model("fake-c", "list"),
    {"display_name": "no slug", "visibility": "list"},
    _model("has space", "list"),
    _model("-dash", "list"),
    "not an entry",
]}
# The account's catalog (made up): the adapter keeps fake-a and fake-live.
LIVE_CATALOG = {"models": [
    _model("fake-reserve", "hide"),
    _model("fake-a", "list"),
    _model("fake-b", "hide"),
    _model("fake-live", "list", ("low", "medium", "high", "xhigh", "max")),
]}


def debug_models(args):
    """``codex debug models [--bundled] [-c k=v]...``."""
    calls = os.environ.get("FAKE_CODEX_CALLS")
    if calls:
        with open(calls, "a", encoding="utf-8") as f:
            f.write(json.dumps(args) + "\n")
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-c", "--config", "--enable", "--disable") and i + 1 < len(args):
            if arg in ("-c", "--config"):
                name = args[i + 1].partition("=")[0]
                if name not in KNOWN_CONFIG_KEYS:
                    sys.stderr.write(f"Error: unknown configuration field `{name}` for "
                                     "-c/--config.\n")
                    return 1
            i += 2
            continue
        if arg != "--bundled":
            sys.stderr.write(f"error: unexpected argument '{arg}' found\n")
            return 2
        i += 1
    catalog = CATALOG
    if "--bundled" in args:
        outcome = os.environ.get("FAKE_CODEX_MODELS", "ok")
    else:
        outcome = os.environ.get("FAKE_CODEX_LIVE", "ok")
        if outcome == "same":
            outcome = "ok"
        elif outcome == "ok":
            catalog = LIVE_CATALOG
    if outcome == "slow":
        time.sleep(5)
    if outcome == "exit":
        print(FAKE_KEY_LINE)
        sys.stderr.write("Error: " + FAKE_KEY_LINE + "\n")
        return 2
    if outcome == "bad-json":
        print(FAKE_KEY_LINE)
        print('{"models": [')
        return 0
    if outcome == "wrong-shape":
        print(json.dumps({"account": FAKE_KEY_LINE, "data": CATALOG["models"]}))
        return 0
    if outcome == "all-hidden":
        print(json.dumps({"models": [_model("fake-hidden", "hide")],
                          "note": FAKE_KEY_LINE}))
        return 0
    print(json.dumps(catalog, indent=2))
    return 0


def emit(obj):
    _out.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    _out.flush()


def parse_exec(args):
    """(options, positionals) of ``exec`` or ``exec resume``; exits 2 like
    clap on an option the subcommand does not take."""
    resumed = args[:1] == ["resume"]
    if resumed:
        args = args[1:]
    flags = {"--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
             "--ephemeral"}
    valued = {"-c", "--config", "-m", "--model"}
    if not resumed:
        valued |= {"-s", "--sandbox", "-C", "--cd"}
    opts = {"configs": [], "flags": [], "resumed": resumed}
    positionals = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "-" or not arg.startswith("-"):
            positionals.append(arg)
        elif arg in flags:
            opts["flags"].append(arg)
        elif arg in valued and i + 1 < len(args):
            value = args[i + 1]
            i += 1
            if arg in ("-c", "--config"):
                opts["configs"].append(value)
            else:
                opts[arg.lstrip("-")] = value
        else:
            sys.stderr.write(f"error: unexpected argument '{arg}' found\n")
            sys.exit(2)
        i += 1
    return opts, positionals


def config_value(opts, key):
    for pair in opts["configs"]:
        name, _, value = pair.partition("=")
        if name == key:
            try:
                return json.loads(value)
            except ValueError:
                return value
    return None


def usage(inp=1200, cached=1000, out=30):
    return {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out}


def make_sandbox_folders():
    """The folders the real sandbox makes in the project when a command starts."""
    kind = os.environ.get("FAKE_CODEX_LEFTOVER", "empty")
    for name in SANDBOX_FOLDERS:
        path = os.path.join(os.getcwd(), name)
        if name == ".codex" and kind == "symlink":
            os.symlink(os.environ["FAKE_CODEX_LINK_TARGET"], path)
            continue
        os.makedirs(path, exist_ok=True)
        if name == ".codex" and kind == "nonempty":
            with open(os.path.join(path, "config.toml"), "w", encoding="utf-8") as f:
                f.write('model = "made-up"\n')


def remove_sandbox_folders():
    for name in SANDBOX_FOLDERS:
        try:
            os.rmdir(os.path.join(os.getcwd(), name))
        except OSError:
            pass


def sandbox_command(scenario, sandbox):
    """The "command-*" scenarios; returns the exit code."""
    command = "bash -lc 'sleep 60'"
    if sandbox == "workspace-write":
        make_sandbox_folders()
    emit({"type": "item.started", "item": {"id": "item_1", "type": "command_execution",
                                           "command": command, "aggregated_output": "",
                                           "exit_code": None, "status": "in_progress"}})
    if scenario == "command-killed":
        os._exit(1)
    if scenario == "command-hangs":
        time.sleep(60)
        return 1
    if scenario == "command-cleans" and sandbox == "workspace-write":
        remove_sandbox_folders()
    emit({"type": "item.completed", "item": {"id": "item_1", "type": "command_execution",
                                             "command": command, "aggregated_output": "",
                                             "exit_code": 0, "status": "completed"}})
    emit({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message",
                                             "text": "slept"}})
    emit({"type": "turn.completed", "usage": usage()})
    return 0


def main(argv):
    if "--version" in argv or "-V" in argv:
        print("codex-cli 0.177.4")
        return 0
    if argv[:2] == ["login", "status"]:
        if os.environ.get("FAKE_CODEX_LOGIN", "in") == "out":
            print("Not logged in")
            return 1
        print(FAKE_KEY_LINE)
        return 0
    if argv[:2] == ["debug", "models"]:
        return debug_models(argv[2:])
    if argv[:1] != ["exec"]:
        sys.stderr.write(f"error: unrecognized subcommand {argv[:1]}\n")
        return 2
    opts, positionals = parse_exec(argv[1:])
    for pair in opts["configs"]:
        name = pair.partition("=")[0]
        if name not in KNOWN_CONFIG_KEYS:
            # The real tool's wording (0.177.4).
            sys.stderr.write(f"Error: unknown configuration field `{name}` for -c/--config. "
                             "Use a dedicated flag or set the key in config.toml.\n")
            return 1
    default_perm = config_value(opts, "default_permissions")
    if default_perm is not None:
        if opts.get("sandbox") or config_value(opts, "sandbox_mode"):
            sys.stderr.write("Error: default_permissions cannot be combined with "
                             "--sandbox or sandbox_mode\n")
            return 2
        profile_cfg = config_value(opts, f"permissions.{default_perm}") or ""
        sandbox = "workspace-write" if 'extends=":workspace"' in str(profile_cfg) else "read-only"
    else:
        sandbox = opts.get("sandbox") or config_value(opts, "sandbox_mode") or "read-only"
    prompt = ""
    if positionals[-1:] == ["-"]:
        prompt = sys.stdin.buffer.read().decode("utf-8")
    record = os.environ.get("FAKE_CLI_RECORD")
    if record:
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"argv": argv, "stdin": prompt, "cwd": os.getcwd(), "sandbox": sandbox,
                       "positionals": positionals, "configs": opts["configs"]}, f)
    if "--json" not in opts["flags"]:
        print("plain text output is not what the adapter asks for")
        return 0
    scenario = os.environ.get("FAKE_CODEX_SCENARIO", "ok")
    if scenario == "startup-error":
        sys.stderr.write("Error: failed to load configuration: bad value\n")
        return 1
    if scenario == "offline-stderr":
        # Not seen on a real machine: no JSON at all, only reqwest's error on
        # stderr, as a codex that cannot reach its servers might end.
        sys.stderr.write("Error: error sending request for url "
                         "(https://chatgpt.com/backend-api/codex/responses)\n")
        return 1
    resumed = opts["resumed"]
    tid = positionals[0] if resumed and len(positionals) > 1 else f"0199-fake-{uuid.uuid4()}"
    emit({"type": "thread.started", "thread_id": tid})
    emit({"type": "turn.started"})
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "reasoning",
                                             "text": "**Thinking it over**"}})

    if scenario in ("ok", "retry-then-ok"):
        if scenario == "retry-then-ok":
            emit({"type": "error", "message": "Reconnecting... 1/5"})
        reply = "收到：" + prompt.strip() + (" (resumed)" if resumed else "")
        emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message",
                                                 "text": reply}})
        emit({"type": "turn.completed", "usage": usage()})
        return 0
    if scenario in ("command-cleans", "command-leaves", "command-killed", "command-hangs"):
        return sandbox_command(scenario, sandbox)
    if scenario in ("edit", "broken-sandbox"):
        # broken-sandbox: the file change succeeds whatever the sandbox says.
        allowed = sandbox != "read-only" or scenario == "broken-sandbox"
        emit({"type": "item.started", "item": {"id": "item_1", "type": "command_execution",
                                               "command": "bash -lc 'echo hi'",
                                               "aggregated_output": "", "exit_code": None,
                                               "status": "in_progress"}})
        emit({"type": "item.completed", "item": {"id": "item_1", "type": "command_execution",
                                                 "command": "bash -lc 'echo hi'",
                                                 "aggregated_output": "hi\n", "exit_code": 0,
                                                 "status": "completed"}})
        path = os.path.join(os.getcwd(), "out.txt")
        if allowed:
            with open(path, "w", encoding="utf-8") as f:
                f.write("x")
        emit({"type": "item.completed", "item": {
            "id": "item_2", "type": "file_change",
            "changes": [{"path": path, "kind": "add"}],
            "status": "completed" if allowed else "failed"}})
        emit({"type": "item.completed", "item": {"id": "item_3", "type": "agent_message",
                                                 "text": "done"}})
        emit({"type": "turn.completed", "usage": usage(500, 0, 40)})
        return 0
    if scenario == "mcp":
        emit({"type": "item.started", "item": {"id": "item_1", "type": "mcp_tool_call",
                                               "server": "files", "tool": "read",
                                               "status": "in_progress"}})
        emit({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message",
                                                 "text": "done"}})
        emit({"type": "turn.completed", "usage": usage()})
        return 0
    if scenario == "auth-error":
        emit({"type": "error", "message": "unexpected status 401 Unauthorized"})
        emit({"type": "turn.failed", "error": {"message": "unexpected status 401 Unauthorized: "
                                                          "Missing bearer authentication"}})
        return 1
    if scenario == "quota":
        emit({"type": "error", "message": "You've hit your usage limit. Try again later."})
        return 1
    if scenario == "offline":
        # Not seen on a real machine: Codex's reconnect notices and the
        # turn's failure with reqwest's wording (Codex's documentation names
        # these events; the texts are made up from reqwest's messages).
        for n in (1, 2):
            emit({"type": "error", "message": f"Reconnecting... {n}/5 (stream disconnected "
                                              "before completion: error sending request "
                                              "for url (https://chatgpt.com/backend-api/"
                                              "codex/responses))"})
        emit({"type": "turn.failed", "error": {
            "message": "stream disconnected before completion: error sending request for url "
                       "(https://chatgpt.com/backend-api/codex/responses)"}})
        return 1
    if scenario == "offline-dns":
        # Only the generic error event, ending without turn.failed.
        emit({"type": "error", "message": "error trying to connect: dns error: failed to "
                                          "lookup address information: Temporary failure in "
                                          "name resolution"})
        return 1
    if scenario == "no-final":
        emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message",
                                                 "text": "half"}})
        return 0
    raise SystemExit(f"unknown scenario {scenario}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
