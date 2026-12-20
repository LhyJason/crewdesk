"""A fake ``dsh`` for offline tests. Standard library only.

It reproduces the ``dsh headless --json`` event shapes DeepSeek Harness
0.2.2-rc.5 printed in real runs (``session``, ``status`` with step usage,
``thinking``, ``text``, ``tool_call``, ``tool_result``, ``final``, ``error``),
with made-up ids and content. It reads the patch file it is given and only
offers the tools the patch leaves enabled, the way the real tool does.

The scenario comes from FAKE_DSH_SCENARIO; the ``read`` scenario reads each
path listed in FAKE_DSH_READ (separated by os.pathsep) and replies with what
it found. If FAKE_CLI_RECORD names a file,
the argv, stdin and parsed patch are written there as JSON.
"""

import json
import os
import sys
import uuid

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


def step_end(n, inp=500, out=40):
    emit({"type": "status", "phase": "step_end", "turn": 1, "step": n,
          "usage": {"inputTokens": inp, "outputTokens": out, "cacheReadTokens": 100,
                    "cacheWriteTokens": 0, "totalTokens": inp + out}})


def main(argv):
    if "--version" in argv or "-V" in argv:
        print("0.2.2-rc.5")
        return 0
    if argv[:1] != ["headless"]:
        emit({"type": "error", "message": f"unknown profile {argv[:1]}"})
        return 1
    patch_path = option(argv, "--patch")
    patch = []
    if patch_path:
        with open(patch_path, encoding="utf-8") as f:
            patch = json.load(f)
    disabled = {row["id"] for row in patch if row.get("disabled")}
    prompt = sys.stdin.buffer.read().decode("utf-8") if argv[-1:] == ["-"] else ""
    record = os.environ.get("FAKE_CLI_RECORD")
    if record:
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"argv": argv, "stdin": prompt, "patch": patch, "cwd": os.getcwd(),
                       "telemetry": os.environ.get("DSH_TELEMETRY_MODE")}, f)
    scenario = os.environ.get("FAKE_DSH_SCENARIO", "ok")
    if scenario == "startup-error":
        emit({"type": "error", "message": "unknown option '--bogus'"})
        return 1
    sid = option(argv, "--session-id") or f"session-{uuid.uuid4()}"
    emit({"type": "session", "sessionId": sid, "cwd": os.getcwd()})
    emit({"type": "status", "phase": "turn_start", "turn": 1})
    emit({"type": "status", "phase": "step_start", "turn": 1, "step": 1})
    emit({"type": "thinking", "text": "thinking about it"})

    if scenario == "ok":
        reply = "收到：" + prompt.strip()
        if option(argv, "--session-id"):
            reply += " (resumed)"
        emit({"type": "text", "text": reply})
        step_end(1)
        emit({"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}})
        emit({"type": "final", "sessionId": sid, "reason": {"kind": "completed"}, "text": reply})
        return 0
    if scenario == "edit":
        if "tool-fs" in disabled:
            emit({"type": "text", "text": "no file tools"})
        else:
            emit({"type": "tool_call", "callId": "call_00", "tool": "write",
                  "input": {"file_path": "out.txt", "content": "x"}})
            try:
                with open("out.txt", "w", encoding="utf-8") as f:
                    f.write("x")
                emit({"type": "tool_result", "callId": "call_00", "status": "completed",
                      "result": "Created file"})
            except OSError:
                emit({"type": "tool_result", "callId": "call_00", "status": "error",
                      "result": "Error: [sandbox: file access denied]",
                      "error": {"name": "FsError", "code": "FS_SANDBOX_DENIED"}})
        if "tool-bash" not in disabled:
            emit({"type": "tool_call", "callId": "call_01", "tool": "bash",
                  "input": {"command": "echo hi"}})
            emit({"type": "tool_result", "callId": "call_01", "status": "completed",
                  "result": "hi"})
        step_end(1)
        emit({"type": "text", "text": "done"})
        step_end(2)
        emit({"type": "final", "sessionId": sid, "reason": {"kind": "completed"}, "text": "done"})
        return 0
    if scenario == "read":
        found = []
        for path in filter(None, os.environ.get("FAKE_DSH_READ", "").split(os.pathsep)):
            try:
                with open(path, encoding="utf-8") as f:
                    found.append(f"{path}: {f.read().strip()}")
            except OSError as exc:
                found.append(f"{path}: unreadable ({exc.strerror})")
        reply = " | ".join(found)
        emit({"type": "text", "text": reply})
        step_end(1)
        emit({"type": "final", "sessionId": sid, "reason": {"kind": "completed"}, "text": reply})
        return 0
    if scenario == "auth-error":
        step_end(1, 0, 0)
        reason = {"kind": "error", "error": {"message": "Authentication Fails, Your api key is "
                                                        "invalid", "code": "UNAUTHORIZED",
                                             "status": 401}}
        emit({"type": "final", "sessionId": sid, "reason": reason, "text": ""})
        return 1
    if scenario == "offline":
        # The text dsh 0.2.2-rc.5 really gave when WSL had no network
        # (docs/CLI-NOTES-zh.md, 2026-12-06); no HTTP status.
        reason = {"kind": "error", "error": {"message": "DeepSeek Messages transport failed",
                                             "code": "TRANSPORT"}}
        emit({"type": "final", "sessionId": sid, "reason": reason, "text": ""})
        return 1
    if scenario == "balance":
        reason = {"kind": "error", "error": {"message": "Insufficient Balance",
                                             "code": "PAYMENT_REQUIRED", "status": 402}}
        emit({"type": "final", "sessionId": sid, "reason": reason, "text": ""})
        return 1
    raise SystemExit(f"unknown scenario {scenario}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
