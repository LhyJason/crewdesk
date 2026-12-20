"""A fake ``claude`` for offline tests. Standard library only.

It reproduces the stream-json shapes Claude Code 2.1.337 printed in real runs
(``system/init``, ``stream_event`` text deltas, ``assistant`` tool_use blocks,
``user`` tool_result blocks, ``system/permission_denied``, ``rate_limit_event``,
``result``), with made-up ids and content. Unused fields are trimmed.

The scenario comes from the FAKE_CLAUDE_SCENARIO environment variable. If
FAKE_CLI_RECORD names a file, the argv and stdin are written there as JSON.
"""

import json
import os
import sys
import time
import uuid

VERSION = "2.1.337 (Claude Code)"
_out = sys.stdout.buffer


def emit(obj):
    _out.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    _out.flush()


def option(argv, name, default=None):
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


def text_events(sid, text):
    emit({"type": "stream_event", "event": {"type": "message_start", "message": {
        "model": "claude-fake", "id": "msg_fake", "role": "assistant", "content": []}},
        "parent_tool_use_id": None, "session_id": sid, "uuid": str(uuid.uuid4())})
    emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
                                            "content_block": {"type": "text", "text": ""}},
          "parent_tool_use_id": None, "session_id": sid, "uuid": str(uuid.uuid4())})
    for piece in (text[: len(text) // 2], text[len(text) // 2:]):
        emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                                "delta": {"type": "text_delta", "text": piece}},
              "parent_tool_use_id": None, "session_id": sid, "uuid": str(uuid.uuid4())})
    emit({"type": "assistant", "message": {"model": "claude-fake", "id": "msg_fake",
                                           "role": "assistant",
                                           "content": [{"type": "text", "text": text}]},
          "parent_tool_use_id": None, "session_id": sid, "uuid": str(uuid.uuid4())})


def tool_use(sid, tool_id, name, args):
    emit({"type": "assistant", "message": {"model": "claude-fake", "id": "msg_tool",
                                           "role": "assistant", "content": [
                                               {"type": "tool_use", "id": tool_id, "name": name,
                                                "input": args}]},
          "parent_tool_use_id": None, "session_id": sid, "uuid": str(uuid.uuid4())})


def tool_result(sid, tool_id, content, is_error=False):
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": content}
    if is_error:
        block["is_error"] = True
    emit({"type": "user", "message": {"role": "user", "content": [block]},
          "parent_tool_use_id": None, "session_id": sid, "uuid": str(uuid.uuid4())})


def result(sid, text, *, is_error=False, status=None, cost=0.0012, subtype="success"):
    emit({"type": "result", "subtype": subtype, "is_error": is_error, "api_error_status": status,
          "duration_ms": 1200, "num_turns": 1, "result": text, "session_id": sid,
          "total_cost_usd": cost * 3,
          "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100,
                    "cache_read_input_tokens": 50, "output_tokens": 20},
          "model_usage_since_last_result": {"claude-fake": {"costUSD": cost}},
          "permission_denials": [], "uuid": str(uuid.uuid4())})


def init_model(asked):
    """Like the real init: the full model id, also when an alias was asked for."""
    full = {None: "claude-fake-default-1", "haiku": "claude-haiku-fake-1"}
    return full.get(asked, asked)


def main(argv):
    record = os.environ.get("FAKE_CLI_RECORD")
    if "--version" in argv or "-v" in argv:
        print(VERSION)
        return 0
    if argv[:2] == ["auth", "status"]:
        signed_in = os.environ.get("FAKE_SIGNED_OUT") != "1"
        emit({"loggedIn": signed_in, "authMethod": "fake"})
        return 0
    prompt = sys.stdin.buffer.read().decode("utf-8")
    if record:
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"argv": argv, "stdin": prompt, "cwd": os.getcwd(),
                       "env": {k: os.environ.get(k) for k in (
                           "DISABLE_TELEMETRY", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")}}, f)
    scenario = os.environ.get("FAKE_CLAUDE_SCENARIO", "ok")
    sid = option(argv, "--resume") or str(uuid.uuid4())
    tools = [t for t in (option(argv, "--tools", "") or "").split(",") if t]
    settings = json.loads(option(argv, "--settings", "{}"))
    sandbox = bool(settings.get("sandbox", {}).get("enabled"))
    if scenario == "extra-tool":
        tools = tools + ["WebFetch"]
    if scenario == "no-sandbox":
        sandbox = False
    emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), "session_id": sid,
          "tools": sorted(tools), "mcp_servers": [], "model": init_model(option(argv, "--model")),
          "permissionMode": option(argv, "--permission-mode", "default"),
          "sandbox_enabled": sandbox, "claude_code_version": "2.1.337", "uuid": str(uuid.uuid4())})
    emit({"type": "system", "subtype": "status", "status": "requesting", "session_id": sid})

    if scenario in ("ok", "extra-tool", "no-sandbox"):
        reply = "收到：" + prompt.strip()
        if option(argv, "--resume"):
            reply += " (resumed)"
        text_events(sid, reply)
        emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"},
              "session_id": sid})
        result(sid, reply)
        return 0
    if scenario == "edit":
        tool_use(sid, "toolu_1", "Write", {"file_path": os.path.join(os.getcwd(), "out.txt"),
                                           "content": "x"})
        if "Write" in tools:
            with open("out.txt", "w", encoding="utf-8") as f:
                f.write("x")
            tool_result(sid, "toolu_1", "File created successfully")
        else:
            tool_result(sid, "toolu_1", "Error: No such tool available: Write", is_error=True)
        outside = os.path.join(os.path.dirname(os.getcwd()), "escape.txt")
        tool_use(sid, "toolu_2", "Write", {"file_path": outside, "content": "x"})
        emit({"type": "system", "subtype": "permission_denied", "tool_name": "Write",
              "tool_use_id": "toolu_2", "decision_reason": "path outside the working directory",
              "session_id": sid})
        tool_result(sid, "toolu_2", "path is outside the working directory", is_error=True)
        tool_use(sid, "toolu_3", "Bash", {"command": "echo hi"})
        tool_result(sid, "toolu_3", "hi")
        text_events(sid, "done")
        result(sid, "done")
        return 0
    if scenario == "auth-error":
        emit({"type": "assistant", "error": "authentication_failed", "message": {
            "model": "<synthetic>", "role": "assistant",
            "content": [{"type": "text", "text": "Not logged in. Please run /login."}]},
            "session_id": sid})
        result(sid, "Not logged in. Please run /login.", is_error=True, status=401, cost=0.0)
        return 1
    if scenario == "quota":
        emit({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"},
              "session_id": sid})
        result(sid, "You've hit your limit.", is_error=True, status=429, cost=0.0)
        return 1
    if scenario == "model-error":
        emit({"type": "assistant", "error": "model_not_found", "message": {
            "model": "<synthetic>", "role": "assistant",
            "content": [{"type": "text", "text": "There's an issue with the selected model."}]},
            "session_id": sid})
        result(sid, "There's an issue with the selected model.", is_error=True, status=404,
               cost=0.0)
        return 1
    if scenario == "offline":
        # Not seen on a real machine: the Anthropic SDK's connection error
        # text, as Claude Code is expected to print it after its retries.
        emit({"type": "system", "subtype": "api_retry", "attempt": 1, "error": "unknown",
              "error_status": None, "session_id": sid})
        result(sid, "API Error: Connection error.", is_error=True, cost=0.0)
        return 1
    if scenario == "offline-stderr":
        sys.stderr.write("TypeError: fetch failed\n  cause: connect ECONNREFUSED 1.2.3.4:443\n")
        return 1
    if scenario == "stdout-mentions-network":
        # A line it does not understand (a member's test output, say) that
        # names a network error; the tool itself failed for another reason.
        print("test_client: ConnectionRefusedError: [Errno 111] Connection refused")
        sys.stderr.write("internal error\n")
        return 3
    if scenario == "hang":
        time.sleep(60)
        return 0
    raise SystemExit(f"unknown scenario {scenario}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
