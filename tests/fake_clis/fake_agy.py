"""A fake ``agy`` for offline tests. Standard library only.

It reproduces the stream-json shapes Antigravity CLI 1.5.25 printed in real
runs (``init``, ``step_update`` with ``agent_response`` text deltas and
``tool`` steps in ACTIVE / DONE / ERROR states, ``result`` with ``status``,
``usage`` and ``denied_actions``), with made-up ids and content.

The scenario comes from FAKE_AGY_SCENARIO. If FAKE_CLI_RECORD names a file,
the argv is written there as JSON.
"""

import json
import os
import sys
import uuid

_out = sys.stdout.buffer
MODELS = [("gemini-fake-low", "Fake Model (Low)"), ("gemini-fake-high", "Fake Model (High)")]


def emit(obj):
    _out.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    _out.flush()


def option(argv, name, default=None):
    for i, arg in enumerate(argv):
        if arg == name and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(name + "="):
            return arg[len(name) + 1:]
    return default


def step(cid, index, state, kind, **extra):
    body = {"conversation_id": cid, "step_index": index, "state": state, "step_type": kind}
    body.update(extra)
    emit({"event": "step_update", "step_update": body})


def usage(inp=1000, out=50):
    return {"input_tokens": inp, "output_tokens": out, "thinking_tokens": 10,
            "cache_read_tokens": 200, "total_tokens": inp + out}


def finish(cid, response, **extra):
    body = {"conversation_id": cid, "status": "SUCCESS", "response": response,
            "duration_seconds": 1.5, "num_turns": 1, "usage": usage()}
    body.update(extra)
    emit({"event": "result", "result": body})


def main(argv):
    if "--version" in argv:
        print("1.5.25")
        return 0
    if argv[:1] == ["models"]:
        if os.environ.get("FAKE_SIGNED_OUT") == "1":
            sys.stderr.write("error: authentication required; run agy to sign in\n")
            return 1
        print("Fetching available models...")
        for model_id, name in MODELS:
            print(f"{model_id}\t{name}")
        return 0
    record = os.environ.get("FAKE_CLI_RECORD")
    if record:
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"argv": argv, "cwd": os.getcwd()}, f)
    prompt = option(argv, "--print")
    if prompt is None:
        sys.stderr.write("no prompt\n")
        return 2
    scenario = os.environ.get("FAKE_AGY_SCENARIO", "ok")
    model = option(argv, "--model")
    if model is not None and model not in dict(MODELS):
        emit({"event": "result", "result": {
            "conversation_id": "", "status": "ERROR", "response": "",
            "error": f"invalid model selection (--model \"{model}\"): model {model} is not "
                     "recognized", "usage": usage(0, 0), "finished_reason": "error"}})
        sys.stderr.write("error: invalid model selection\n")
        return 1
    settings = json.loads(option(argv, "--settings", "{}"))
    mode = settings.get("toolPermission", "request-review")
    if scenario == "always-proceed":
        mode = "always-proceed"
    cid = option(argv, "--conversation") or str(uuid.uuid4())
    # agy 1.5.25 names a model in init only when --model was given.
    init = {"cwd": os.getcwd(), "tools": ["read_file", "write_file", "run_command"],
            "permission_mode": mode}
    if model is not None:
        init["model"] = model
    emit({"event": "init", "conversation_id": cid, "init": init})
    step(cid, 0, "DONE", "user_input")

    if scenario in ("ok", "always-proceed"):
        reply = "收到：" + prompt
        if option(argv, "--conversation"):
            reply += " (resumed)"
        step(cid, 1, "ACTIVE", "agent_response", text_delta=reply[:3])
        step(cid, 1, "DONE", "agent_response", text_delta=reply[3:], usage=usage())
        finish(cid, reply)
        return 0
    if scenario == "edit":
        path = os.path.join(os.getcwd(), "out.txt")
        step(cid, 1, "ACTIVE", "tool", tool_name="write_file",
             tool_info={"name": "write_file", "parameters": {"Path": path}})
        with open(path, "w", encoding="utf-8") as f:
            f.write("x")
        step(cid, 1, "DONE", "tool", tool_name="write_file",
             tool_info={"name": "write_file", "parameters": {"Path": path}})
        step(cid, 2, "ACTIVE", "tool", tool_name="run_command",
             tool_info={"name": "run_command", "parameters": {"CommandLine": "touch x"}})
        step(cid, 2, "ERROR", "tool", tool_name="run_command", tool_info={
            "name": "run_command", "parameters": {"CommandLine": "touch x"},
            "error": {"type": "TOOL_ERROR", "message": "Permission denied for unsandboxed(touch x). "
                                                       "Matches user-configured deny rule."}})
        ghost = os.path.join(os.getcwd(), "never-written.txt")
        step(cid, 3, "DONE", "tool", tool_name="write_file",
             tool_info={"name": "write_file", "parameters": {"Path": ghost}})
        step(cid, 4, "DONE", "agent_response", text_delta="done", usage=usage())
        finish(cid, "done")
        return 0
    if scenario == "soft-deny":
        step(cid, 1, "ACTIVE", "tool", tool_name="write_file",
             tool_info={"name": "write_file", "parameters": {"Path": "/elsewhere/x"}})
        sys.stderr.write("jetski: no output produced — a tool required the \"write_file\" "
                         "permission that headless mode cannot prompt for, so it was "
                         "auto-denied.\n")
        finish(cid, "", denied_actions=[{"action": "write_file", "display_name": "Edit"}])
        return 0
    if scenario == "git-denied":
        # Recorded from agy 1.5.25 at level read in a fresh repo (2026-12-06): a
        # command hits a deny rule (the turn goes on), then reading .git/HEAD
        # needs approval, is auto-denied and the turn ends with no reply.
        root = os.getcwd()
        command = f"ls -la {root} && which python3 node 2>&1 || true"
        step(cid, 1, "ACTIVE", "tool", tool_name="run_command",
             tool_info={"name": "run_command", "parameters": {"CommandLine": command}})
        step(cid, 1, "ERROR", "tool", tool_name="run_command", tool_info={
            "name": "run_command", "parameters": {"CommandLine": command},
            "error": {"type": "TOOL_ERROR", "message":
                      f"permission check failed for unsandboxed \"{command}\": Permission denied "
                      f"for unsandboxed({command}). Matches user-configured deny rule."}})
        missing = os.path.join(root, "README.md")
        step(cid, 2, "ACTIVE", "tool", tool_name="read_file",
             tool_info={"name": "read_file", "parameters": {"Path": missing}})
        step(cid, 2, "ERROR", "tool", tool_name="read_file", tool_info={
            "name": "read_file", "parameters": {"Path": missing},
            "error": {"type": "TOOL_ERROR", "message": "file does not exist"}})
        head = os.path.join(root, ".git", "HEAD")
        step(cid, 3, "ACTIVE", "tool", tool_name="read_file",
             tool_info={"name": "read_file", "parameters": {"Path": head}})
        step(cid, 3, "ERROR", "tool", tool_name="read_file", tool_info={
            "name": "read_file", "parameters": {"Path": head},
            "error": {"type": "TOOL_ERROR", "message":
                      f"permission check failed for read_file \"{head}\": user denied permission "
                      f"for read_file({head})\nDo not attempt to circumvent this denial by "
                      "rephrasing the command, using alternative tools/scripts (e.g. python, "
                      "sh, curl), or accessing the same target resource. Proceed without "
                      "performing this action."}})
        sys.stderr.write("jetski: no output produced — a tool required the \"read_file\" "
                         "permission that headless mode cannot prompt for, so it was "
                         "auto-denied.\n")
        finish(cid, "", denied_actions=[{"action": "read_file", "display_name": "ReadFile"}])
        return 0
    if scenario == "outside-denied":
        # Recorded from agy 1.5.25 (2026-12-06): a write outside the project hits
        # the deny rule; then a read outside the project needs approval and the
        # turn ends while that call is still ACTIVE (no ERROR step follows).
        outside = os.path.join(os.path.dirname(os.getcwd()), "crewdesk-escape-1234")
        step(cid, 1, "ACTIVE", "tool", tool_name="write_file",
             tool_info={"name": "write_file", "parameters": {"Path": outside}})
        step(cid, 1, "ERROR", "tool", tool_name="write_file", tool_info={
            "name": "write_file", "parameters": {"Path": outside},
            "error": {"type": "TOOL_ERROR", "message":
                      f"permission check failed for write_file \"{outside}\": Permission denied "
                      f"for write_file({outside}). Matches user-configured deny rule."}})
        elsewhere = os.path.join(os.path.dirname(os.getcwd()), "crewdesk-outside-5678.txt")
        step(cid, 2, "ACTIVE", "tool", tool_name="read_file",
             tool_info={"name": "read_file", "parameters": {"Path": elsewhere}})
        finish(cid, "", denied_actions=[{"action": "read_file", "display_name": "ReadFile"}])
        return 0
    if scenario == "subagent-denied":
        # Recorded shape: a subagent's call was auto-denied, the main turn replied.
        step(cid, 1, "ACTIVE", "subagent", tool_name="invoke_subagent")
        step(cid, 1, "DONE", "subagent", tool_name="invoke_subagent")
        reply = "I've launched a read-only explorer subagent and will plan once it reports back."
        step(cid, 2, "DONE", "agent_response", text_delta=reply, usage=usage())
        finish(cid, reply, denied_actions=[{"action": "read_file", "display_name": "ReadFile"}])
        return 0
    if scenario == "many-denied":
        for n in range(12):
            command = f"echo {n} " + "x" * 300
            step(cid, n + 1, "ERROR", "tool", tool_name="run_command", tool_info={
                "name": "run_command", "parameters": {"CommandLine": command},
                "error": {"type": "TOOL_ERROR",
                          "message": "Permission denied. Matches user-configured deny rule."}})
        finish(cid, "", denied_actions=[{"action": "command", "display_name": "Run"}])
        return 0
    if scenario == "offline":
        # Not seen on a real machine: a Go/gRPC style connection failure.
        emit({"event": "result", "result": {
            "conversation_id": cid, "status": "ERROR", "response": "",
            "error": "rpc error: code = Unavailable desc = connection error: dial tcp: lookup "
                     "example.googleapis.com: no such host", "usage": usage(0, 0)}})
        return 1
    if scenario == "quota":
        emit({"event": "result", "result": {
            "conversation_id": cid, "status": "ERROR", "response": "",
            "error": "5-hour usage limit reached", "usage": usage(0, 0)}})
        return 1
    raise SystemExit(f"unknown scenario {scenario}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
