"""A fake AI coding CLI for tests. Standard library only; run it with sys.executable.

It prints a scripted stream of JSON lines on stdout, in its own "vendor"
format (not CrewDesk's), so the adapter really has to parse and map it:

    {"type": "session.started", "id": ...}
    {"type": "progress", "message": ...}
    {"type": "delta", "text": ...}
    {"type": "file.changed", "path": ...}
    {"type": "usage", "input": n, "output": n, "cost": x}
    {"type": "error", "code": "unauthenticated" | "rate_limited" | "permission_denied" | ..., "message": ...}
    {"type": "result", "text": ...}

Usage:
    fake_cli.py --version
    fake_cli.py status [--signed-out]
    fake_cli.py run --scenario NAME --level LEVEL --prompt TEXT
                    [--model M] [--effort E] [--resume SESSION_ID]
"""

import argparse
import json
import os
import sys
import time
import uuid

VERSION = "0.1.0"
OUTPUT_FILE = "fake_output.txt"
WRITE_LEVELS = ("edit", "run")
ERROR_CODES = {
    "error-auth": ("unauthenticated", "not signed in; run `fake login`"),
    "error-quota": ("rate_limited", "usage limit reached, try again later"),
    "error-denied": ("permission_denied", "tool call rejected by the permission mode"),
    "error-other": ("internal", "unexpected server error"),
}
SCENARIOS = ("ok", "edit-file", "garbage", "crash", "no-final", "stream", "stderr-noise",
             "hang") + tuple(ERROR_CODES)

_out = sys.stdout.buffer


def emit(obj):
    _out.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    _out.flush()


def emit_raw(data):
    _out.write(data)
    _out.flush()


def finish_ok(args, session_id):
    emit({"type": "delta", "text": "你好，"})
    emit({"type": "delta", "text": "这是假 CLI 的回复。"})
    emit({"type": "usage", "input": 120, "output": 45, "cost": 0.0012})
    text = f"完成：{args.prompt}"
    if args.resume:
        text += f"（续接会话 {session_id}）"
    emit({"type": "result", "text": text})


def run(args):
    session_id = args.resume or f"fake-{uuid.uuid4().hex[:12]}"
    scenario = args.scenario

    if scenario == "stderr-noise":
        # Far more than a pipe buffer holds: a reader that does not drain
        # stderr would deadlock here.
        line = ("noise " * 20 + "\n").encode("utf-8")
        for _ in range(3000):
            sys.stderr.buffer.write(line)
        sys.stderr.buffer.flush()

    emit({"type": "session.started", "id": session_id})
    emit({"type": "progress", "message":
          f"level={args.level} model={args.model or '-'} effort={args.effort or '-'}"})

    if scenario in ("ok", "stderr-noise"):
        finish_ok(args, session_id)
        return 0

    if scenario in ERROR_CODES:
        code, message = ERROR_CODES[scenario]
        emit({"type": "error", "code": code, "message": message})
        sys.stderr.write(f"error: {message}\n")
        return 1

    if scenario == "edit-file":
        if args.level not in WRITE_LEVELS:
            emit({"type": "error", "code": "permission_denied",
                  "message": f"level {args.level} does not allow editing files"})
            return 1
        output = args.output or OUTPUT_FILE
        emit({"type": "progress", "message": f"writing {output}"})
        with open(output, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"由假 CLI 写入：{args.prompt}\n")
        emit({"type": "file.changed", "path": output})
        finish_ok(args, session_id)
        return 0

    if scenario == "garbage":
        emit_raw(b"Warning: this line is not JSON\n")
        emit_raw(b"\n")
        emit_raw(b"{not json\n")
        emit_raw(b'["a", "list"]\n')
        emit_raw(b'{"type": "telemetry", "x": 1}\n')
        emit_raw(b'{"type": "delta"}\n')
        emit_raw(b"\xff\xfe invalid utf-8\r\n")
        finish_ok(args, session_id)
        return 0

    if scenario == "crash":
        emit({"type": "delta", "text": "开始写"})
        emit_raw('{"type": "delta", "text": "被截'.encode("utf-8"))
        sys.stderr.write("fatal: simulated crash\n")
        sys.stderr.flush()
        os._exit(3)

    if scenario == "no-final":
        emit({"type": "delta", "text": "说到一半"})
        return 0

    if scenario == "stream":
        # Runs until killed; the cap only keeps a leaked process from living forever.
        for i in range(1200):
            emit({"type": "delta", "text": f"tick {i}\n"})
            time.sleep(0.05)
        emit({"type": "result", "text": "stream ended"})
        return 0

    if scenario == "hang":
        # Silent until killed (a stop must kill it; waiting for output would
        # not end); the cap only keeps a leaked process from living forever.
        time.sleep(60)
        emit({"type": "result", "text": "woke up"})
        return 0

    raise AssertionError(scenario)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fake_cli")
    parser.add_argument("--version", action="store_true")
    sub = parser.add_subparsers(dest="command")
    status = sub.add_parser("status")
    status.add_argument("--signed-out", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--scenario", choices=SCENARIOS, required=True)
    r.add_argument("--level", required=True)
    r.add_argument("--prompt", required=True)
    r.add_argument("--model")
    r.add_argument("--effort")
    r.add_argument("--resume")
    r.add_argument("--output", help="the file edit-file writes (default fake_output.txt)")
    args = parser.parse_args(argv)

    if args.version:
        print(f"fake_cli {VERSION}")
        return 0
    if args.command == "status":
        emit({"signed_in": not args.signed_out})
        return 0
    if args.command == "run":
        return run(args)
    parser.error("expected --version, status or run")
    return 2


if __name__ == "__main__":
    sys.exit(main())
