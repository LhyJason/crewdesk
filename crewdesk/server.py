"""The local server behind the web page (``crewdesk serve``; DESIGN
section 12).

    crewdesk serve [--port 8787] [--no-browser]

It listens on 127.0.0.1 only, serves one page (the files in ``web/``) and a
small JSON API. Everything the page shows comes from replaying run logs.
Runs are driven in background threads of this process by the same
``Engine`` and under the same run lock as ``crewdesk run`` / ``resume``, so
the page and a terminal never advance one run at the same time; a run held
by another process is shown read-only. The server only relays what the user
chose: every guard and every pause works as on the command line.

Security (run logs hold the user's work, and a run starts tools that change
files):

- A token is made at every start and printed once, inside the address to
  open (``http://127.0.0.1:PORT/#token=...``). A URL fragment is never sent
  to a server, so it does not reach request logs or a Referer. The page
  moves it into ``sessionStorage``, takes it out of the address bar and
  sends it in the ``X-Crewdesk-Token`` header with every API call,
  the event stream included (read with ``fetch``, so no token ever goes in
  a URL). Static files need no token. The Windows launcher may hand the
  server a token of its own making in ``CREWDESK_SERVE_TOKEN``, which is
  removed from the environment before any member starts; such a token is
  never printed (the launcher's output goes to serve.log), only the address
  without it. A token made here is kept in memory only, never written.
- Every request must name this server in ``Host`` (127.0.0.1 or localhost
  with this port), against DNS rebinding. State changes are POST with a
  JSON body and need an ``Origin`` of this server; API reads refuse a
  foreign ``Origin``. No CORS header is ever sent.
- A strict Content-Security-Policy (no inline script, nothing remote),
  ``nosniff``, ``no-referrer``, and no caching of API answers.
- Every JSON answer passes through the log's secret filter once more.

API (every path under ``/api/`` needs the token):

    GET  /api/session                  data folder, settings file, platform, and
                                       whether the server runs in WSL (and the
                                       distribution's name)
    GET  /api/settings                 the team as the settings file has it
    GET  /api/check[?auto=1|fresh=1|cached=1]
                                       installed / signed in / levels, like
                                       ``crewdesk check``, with each member's
                                       login hint (shown by the page, never run).
                                       fresh (the default) checks again: it takes
                                       only the answer of a check that started
                                       after it came; auto (the start page)
                                       takes the answer kept since the server
                                       started, and when there is none and a run
                                       is working here answers {"ok": true,
                                       "skipped": "busy"}; cached never checks
                                       and never waits ({"skipped":
                                       "not_checked"} when nothing is kept). Any
                                       other value of these is 400 bad_mode. The
                                       answer says "cached" and "checked_at"
                                       (when the check started). A changed
                                       settings file drops the kept answer; one
                                       check runs at a time
    GET  /api/runs                     the list of runs
    GET  /api/runs/ID[?after=N]        one run: state and records after N
    GET  /api/runs/ID/events?after=N   the run as a stream (text/event-stream):
                                       records after N, then the state;
                                       resumable from any sequence number
    POST /api/preview                  what a start would do (optional: the page may
                                       show it; a start does not need it)
    POST /api/runs                     start a run at once (no preview
                                       or "confirm" fingerprint needed; one sent is
                                       ignored). A folder outside a git repository
                                       is refused with 409 "not_a_git_repo" unless
                                       "init_git": true asks for git init (its old
                                       name "git_init" is an unknown field now); a
                                       git init that fails is 400 "init_git_failed"
    POST /api/runs/ID/answer           answer open questions (some may wait)
    POST /api/runs/ID/reply            reply to the pause (choice, note, value)
    POST /api/runs/ID/stop             end the run
    POST /api/runs/ID/resume           take up an interrupted or waiting run
    POST /api/server/stop              stop the server (body {}): answers
                                       {"stopping": true, "interrupted": [run ids]},
                                       then shuts down as Ctrl-C does
    POST /api/runs/ID/message          the message box (DESIGN section 19): {"text",
                                       optional "member" and "level"}; a text that
                                       starts with "@name" is the user's direct
                                       assignment of that member, any other text
                                       is for the dispatcher. Never interrupts a
                                       step; refused for an ended run, a run
                                       another process holds and a run nobody
                                       drives (resume it first)

The start screen's first message works the same way: ``POST /api/preview``
and ``POST /api/runs`` take optional "member" and "level", and a request
starting with "@name" starts the run as a direct assignment (no dispatcher
turn until the user writes to the dispatcher).

Debates, races and splits (DESIGN section 19, second batch): the message
route, the preview and the start take "mode" ("debate", "race", "split"),
"members" (the ticked member ids), for a race "level" and "comparer" (left
out: the first member who does not race and is not the dispatcher, else the
dispatcher's member if it does not race; null: nobody compares), for a split
"split" ("dispatcher" or "user") and "parts" ([{"member", "text"}]). The
reply route takes "pick" (the copy kept at a race's choice) and "parts" (the
parts of a split as the user approves them: one row per proposed part, in
order; a row left empty removes that part, and the dispatcher and members are
told the user does not want that work done).

Changes, undo, cost, team and settings, snapshot refs:

    GET  /api/runs/ID/changes          the steps that may have changed files
                                       (``crewdesk steps``) and the snapshot refs
    GET  /api/runs/ID/diff?step=a4     one step's diff (``crewdesk diff``)
    GET  /api/runs/ID/cost             cost per member and the run's limits
    POST /api/runs/ID/undo             ``crewdesk undo`` (step, and_later,
                                       overwrite_other_changes)
    POST /api/runs/ID/snapshots/remove ``crewdesk snapshots ID --remove`` (ended runs)
    GET  /api/settings/file            the settings file, for the editor
    POST /api/settings/preview         what saving would change (old -> new)
    POST /api/settings/save            write it (checked; previous file kept)
    POST /api/settings/init            ``crewdesk init`` when there is no file
    GET  /api/models[?adapter=NAME]    models and efforts each adapter lists (asked
                                       once, kept for the server's lifetime), and
                                       where each model list came from
    POST /api/models/refresh           ask one adapter again ({"adapter": NAME})

Grouping the runs list (``crewdesk/groups.py``): the runs list
says which project each run belongs to and lists the projects; folders the
user made, which project is in which folder and the names given to runs are
kept in ``groups.json`` in the data folder (the server's one file of its
own; everything else it writes is a run log or the settings). Each change is
one operation, applied under a lock and written in one step:

    GET  /api/groups                   folders, placements and run names
                                       (also in GET /api/runs as "groups")
    POST /api/folders                  make a folder ({"name": ...})
    POST /api/folders/ID/rename        rename it ({"name": ...})
    POST /api/folders/ID/delete        delete it; its projects go back outside
                                       (no run and no project is touched)
    POST /api/projects/move            {"project": KEY, "folder": ID or null}
    POST /api/runs/ID/name             {"name": ...}; an empty name removes it

Kept replies (DESIGN section 18, step 2): a member's complete
reply kept under a name for later runs of the same project. The dispatcher
keeps one with "keep" in a decision (a ``kept`` record in the run's log);
the user keeps and removes them here. The user's keeps and removals are kept
in ``kept.json`` in the data folder (same rules as ``groups.json``); no run's
log is written, so a reply of an ended run can be kept too:

    GET  /api/runs/ID/kept             the kept replies of the run's project, newest
                                       first (``?run=R&step=S``: the complete text of one)
    POST /api/runs/ID/keep             {"step": "a3", "name": ..., "replace": false}
                                       (409 "name_used" when the name is taken)
    POST /api/runs/ID/kept/remove      {"name": ..., "run": R, "step": S}: stop keeping
                                       it, whoever kept it (409 "changed" when another
                                       reply is kept under the name now)

The runs list and a run's state also carry when the run started waiting on
its pause and when it ended (for the page's order, unread marks and desktop
notifications, which the page keeps per tab).

Undo and removing snapshot refs hold the run like the commands do: refused
while the run works here or another process holds it; a run this server
drives may be waiting for the user (its engine rereads the log afterwards).

Stopping a run that is working interrupts the current assignment the way
Ctrl-C does in a terminal (its child processes are stopped; the engine
records the assignment as interrupted and takes the snapshot after it) and
then ends the run. Shutting the server down (Ctrl-C, SIGTERM, or
``POST /api/server/stop`` from the page) interrupts working runs the same
way but does not end them: they can be resumed from the page after the next
start, or with ``crewdesk resume``.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Mapping, Optional, TextIO, Tuple
from urllib.parse import parse_qs

from crewdesk import __version__
from crewdesk import groups as groups_file
from crewdesk.adapters.base import MODELS_UNKNOWN, Adapter, Capabilities, Detected, Limits
from crewdesk.adapters.proc import StopScope
from crewdesk.cli import (
    DEFAULT_PORT,
    AdapterFactory,
    RunNotEnded,
    clean_request,
    init_settings,
    member_checks,
    model_choices,
    not_ended_reason,
    recorded_request,
    remove_snapshots,
    resume_adapters,
    run_git_init,
    snapshot_problem,
    unrecognised_git,
)
from crewdesk.engine import kept as kept_file
from crewdesk.engine.gitsafe import GitError
from crewdesk.engine.guards import (
    assignment_cost,
    counts_dollars,
    end_checks,
    limit_value,
    member_levels,
    spend,
    validate_review_request,
)
from crewdesk.engine.log import (
    LOG_SUFFIX,
    REDACTED,
    AssignmentState,
    EventLog,
    LogCorruptError,
    LogError,
    RunState,
    read_log,
    replay,
    scrub,
)
from crewdesk.engine.loop import Engine, EngineError
from crewdesk.engine.messages import MessageError, direct_target, mode_request, stance
from crewdesk.engine.modes import good_copies, recommendation
from crewdesk.engine.project import (
    build_record,
    find_git_dirs,
    identify,
    keep_reply,
    kept_full_text,
    kept_list,
    remove_kept,
    run_identity,
)
from crewdesk.engine.project import summary as record_summary
from crewdesk.engine.prompts import describe_record
from crewdesk.engine.runlock import RunLock
from crewdesk.engine.undo import MAX_DIFF_FILE_BYTES, UndoError, effect, step_diff, step_entries
from crewdesk.engine.undo import steps_text
from crewdesk.engine.undo import undo as undo_step
from crewdesk.engine.workspace import GitWorkspace, SnapshotError
from crewdesk.protocol import (
    FINISH_CHECK_MODES,
    WRITE_APPROVAL_MODES,
    Billing,
    Choice,
    JsonDict,
    Level,
    LogRecord,
    Member,
    PauseKind,
    ProtocolError,
    RecordType,
    Rule,
    RunConfig,
    Turn,
    check_id,
    kept_name_key,
)
from crewdesk.settings import (
    ADAPTER_TYPES,
    BUILTIN_CLI,
    SETTINGS_BACKUPS,
    Settings,
    SettingsError,
    adapter_defaults,
    build_adapter,
    check_settings_object,
    load_settings,
    read_settings,
    runs_dir,
    settings_backups,
    write_settings_object,
)

HOST = "127.0.0.1"
TOKEN_HEADER = "X-Crewdesk-Token"
TOKEN_ENV = "CREWDESK_SERVE_TOKEN"
_TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
MAX_BODY = 1024 * 1024  # bytes of a JSON request body
_DRAIN_LIMIT = 8 * MAX_BODY  # a larger refused body is not read at all
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
PACKAGE_INIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "__init__.py")
_VERSION_RE = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.M)
_STALE_TEXT = (
    "CrewDesk files were removed or replaced while this server was running "
    "(for example after an upgrade or reinstall). Stop this old server "
    "(Stop CrewDesk or Ctrl-C) and open CrewDesk again."
)
_STALE_HTML = (
    "<!DOCTYPE html>\n"
    '<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    "<title>CrewDesk</title>\n</head>\n<body>\n"
    "<h1>CrewDesk</h1>\n"
    "<p>CrewDesk 在这个服务运行时被升级或重装，旧的网页文件已经不在了。"
    "请先停掉这个旧服务（运行 Stop CrewDesk，或在它的终端里按 Ctrl-C），再重新打开 CrewDesk。</p>\n"
    "<p>CrewDesk was upgraded or reinstalled while this server was running, so its web "
    "files are no longer available. Stop this old server (run Stop CrewDesk, or press "
    "Ctrl-C in its terminal), then open CrewDesk again.</p>\n"
    "</body>\n</html>\n"
).encode("utf-8")


def _assets_ok(web_dir: Optional[str] = None) -> bool:
    return os.path.isfile(os.path.join(WEB_DIR if web_dir is None else web_dir, "index.html"))


def _disk_version(init_path: Optional[str] = None) -> Optional[str]:
    path = PACKAGE_INIT if init_path is None else init_path
    try:
        with open(path, encoding="utf-8") as f:
            match = _VERSION_RE.search(f.read())
    except OSError:
        return None
    return match.group(1) if match else None
_STATIC_NAME = re.compile(r"^[A-Za-z0-9_-]+\.(?:html|js|css|svg|png)$")
_CONTENT_TYPES = {
    "html": "text/html; charset=utf-8",
    "js": "text/javascript; charset=utf-8",
    "css": "text/css; charset=utf-8",
    "svg": "image/svg+xml",
    "png": "image/png",
}
SECURITY_HEADERS = (
    ("Content-Security-Policy",
     "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
     "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)
STREAM_WAIT = 1.0  # seconds between looks at a log when nothing was announced
KEEPALIVE = 15.0  # seconds between comment lines on a quiet event stream
END_SETTLE = 5.0  # seconds an event stream waits, at most, for an ended run to be let go of
PROBE_TTL = 2.0  # seconds a "who holds this run" answer is reused
JOIN_TIMEOUT = 60.0  # seconds to wait for a working run at shutdown
MAX_DIFF_BYTES = 4 * 1024 * 1024  # of one step's diff sent to the page; the rest is cut
CHECK_MODES = ("fresh", "auto", "cached")  # GET /api/check?MODE=1; see Service.check
_STEP_ID = re.compile(r"^[A-Za-z0-9]{1,32}$")


class ServeError(Exception):
    """The server cannot start (port in use, bad token from the launcher)."""


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str = "error",
                 extra: Optional[JsonDict] = None, allow: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.extra = extra or {}
        self.allow = allow  # the Allow header of a 405


class RunInterrupted(BaseException):
    """Raised inside a member's or the dispatcher's turn when the server
    stops the run's current work. Like KeyboardInterrupt it is not an
    ``Exception``: the executor records the assignment as interrupted and
    lets it through, and the engine takes the snapshot after the step."""


class StopRequested(RunInterrupted):
    """The user pressed stop while the run was working."""


class ServerShuttingDown(RunInterrupted):
    """The server is shutting down; the run stays resumable."""


# ---------------------------------------------------------------------------
# Adapters that can be interrupted


class _Interruptible(Adapter):
    """Wraps an adapter so that a run driven by the server can be
    interrupted: before each event is taken from the tool the stop flag is
    looked at; the tool's child processes are stopped through the run's
    ``StopScope``, so a silent tool does not keep the run waiting."""

    def __init__(self, inner: Adapter, handle: "RunHandle") -> None:
        self.inner = inner
        self.handle = handle
        self.id = inner.id
        self.kind = inner.kind

    def detect(self) -> Detected:
        return self.inner.detect()

    def capabilities(self, platform: Optional[str] = None) -> Capabilities:
        return self.inner.capabilities(platform)

    def supported_levels(self, platform: Optional[str] = None):
        return self.inner.supported_levels(platform)

    def run(self, turn: Turn):
        return self._guarded(self.inner.run(turn))

    def _run(self, turn: Turn):  # pragma: no cover - run() is overridden
        raise NotImplementedError

    def _guarded(self, events):
        events = iter(events)
        try:
            while True:
                self.handle.check()
                try:
                    event = next(events)
                except StopIteration:
                    break
                yield event
            self.handle.check()
        finally:
            close = getattr(events, "close", None)
            if close is not None:
                close()


# ---------------------------------------------------------------------------
# Reading logs as they grow


class LogFollower:
    """Reads the complete lines a run log gained since the last call. A last
    line without its newline is left for later, as ``read_log`` does."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.offset = 0
        self.last_seq = 0

    def poll(self) -> List[LogRecord]:
        try:
            size = os.path.getsize(self.path)
        except OSError as exc:
            raise LogError(f"cannot read {self.path}: {exc}") from None
        if size <= self.offset:
            return []
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            blob = f.read(size - self.offset)
        end = blob.rfind(b"\n") + 1
        out: List[LogRecord] = []
        for raw in blob[:end].split(b"\n")[:-1]:
            where = f"{self.path}: record {self.last_seq + 1}"
            try:
                record = LogRecord.from_json(json.loads(raw.decode("utf-8")))
            except (UnicodeDecodeError, ValueError) as exc:
                raise LogCorruptError(f"{where}: not a valid record ({exc})") from None
            if record.seq != self.last_seq + 1:
                raise LogCorruptError(f"{where}: expected seq {self.last_seq + 1}, "
                                      f"got {record.seq}")
            self.last_seq = record.seq
            out.append(record)
        self.offset += end
        return out


def _seconds(start: Optional[str], end: str) -> Optional[float]:
    if not start:
        return None
    try:
        return round((datetime.fromisoformat(end) - datetime.fromisoformat(start))
                     .total_seconds(), 3)
    except ValueError:
        return None


def _decision_json(dec: Optional[JsonDict]) -> Optional[JsonDict]:
    if not dec:
        return None
    keys = ("action", "say", "to", "role", "level", "brief", "model", "effort", "attach", "covers",
            "part", "plan", "keep")
    return {k: dec[k] for k in keys if dec.get(k) is not None}


def _question_json(q) -> JsonDict:
    return {"id": q.id, "question": q.question, "options": list(q.options), "why": q.why,
            "answer": q.answer}


def record_view(record: LogRecord, state: RunState,
                started_at: Mapping[str, str]) -> Optional[JsonDict]:
    """What the timeline shows for one record (None: nothing), from the
    run state right after it. ``who`` is user, dispatcher, member, guard or
    engine. Text from the engine, the members and the dispatcher is kept as
    it is (English or whatever they wrote); the page adds its own labels."""
    d = record.data
    t = record.type
    src = record.source.value
    if t == RecordType.RUN_STARTED:
        view = {"who": "user", "kind": "request", "text": d["request"]}
        if d.get("to"):
            view.update({"message": "m1", "to": d["to"], "level": d["level"]})
            if d.get("role"):
                view["role"] = d["role"]
        if d.get("mode") not in (None, "normal"):
            view.update({"message": "m1", **_mode_fields(d)})
        if d.get("review") is not None:
            view["review"] = d["review"]
        return view
    if t == RecordType.USER_MESSAGE:
        view = {"who": "user", "kind": "message", "message": d["message_id"],
                "to": d.get("to"), "level": d.get("level"), "mode": d["mode"],
                "text": d["text"]}
        if d.get("role"):
            view["role"] = d["role"]
        if d["mode"] != "normal":
            view.update(_mode_fields(d))
        return view
    if t == RecordType.MODE:
        return mode_record_view(d, state)
    if t == RecordType.RUN_CONFIG:
        cfg = d["config"]
        return {"who": "engine", "kind": "config", "dispatcher": cfg["dispatcher"],
                "members": [m["id"] for m in cfg["members"]], "workdir": d["workdir"],
                "dispatcher_model": cfg.get("dispatcher_model"),
                "dispatcher_effort": cfg.get("dispatcher_effort")}
    if t == RecordType.PROJECT_RECORD:
        view = {"who": "engine", "kind": "project_record",
                "runs": len(d["runs"]) + len(d["older"]), "text": record_summary(d)}
        if d.get("kept") is not None:
            view["kept"] = [{"name": k["name"], "run_id": k["run_id"], "step": k["step"],
                             "member": k["member"], "by": k["by"], "at": k["at"],
                             "chars": k["chars"], "cut": k["cut"]} for k in d["kept"]]
            view["kept_left_out"] = len(d.get("kept_left_out") or [])
        return view
    if t == RecordType.KEPT:
        return {"who": "dispatcher", "kind": "kept", "name": d["name"],
                "assignment": d["assignment_id"], "member": d["member"]}
    if t in (RecordType.ASSIGNMENT_STARTED, RecordType.ASSIGNMENT_FINISHED):
        a = state.assignments[d["assignment_id"]]
        dispatch = a.purpose == "dispatch"
        view: JsonDict = {
            "who": "dispatcher" if dispatch else "member",
            "kind": ("dispatch" if dispatch else "work")
                    + ("_start" if t == RecordType.ASSIGNMENT_STARTED else "_end"),
            "assignment": a.id, "member": a.member, "role": a.turn.get("role"),
            "level": a.turn["level"], "model": a.turn.get("model"),
            "effort": a.turn.get("effort"), "checks": a.checks,
        }
        if a.message is not None:
            view["message"] = a.message  # the user's own direct assignment
        if a.step is not None:
            view.update(step_view(state, a))
        if t == RecordType.ASSIGNMENT_STARTED:
            if not dispatch and a.decision:
                view["brief"] = a.decision.get("brief")
                view["attach"] = a.decision.get("attach")
                view["covers"] = a.decision.get("covers")
                # The approved split's part this assignment carries out (or None).
                view["part"] = a.decision.get("part")
            return view
        error = d.get("error") or {}
        view.update({
            "status": d["status"], "error": error.get("message"),
            # auth / quota / denied / network / other (None when it did not fail)
            "error_category": error.get("category"),
            "seconds": _seconds(started_at.get(a.id), record.ts),
            "reported_model": a.reported_model, "model_reported": a.model_reported,
            "cost_usd": a.cost_usd, "cost_counted": _dollars_count(state, a.member),
            "input_tokens": a.input_tokens,
            "output_tokens": a.output_tokens, "final": a.final, "files": list(a.files),
        })
        return view
    if t == RecordType.AGENT_EVENT:
        event = d["event"]
        a = state.assignments.get(d["assignment_id"])
        who = "dispatcher" if a is not None and a.purpose == "dispatch" else "member"
        if event["kind"] == "step":
            return {"who": who, "kind": "step", "assignment": d["assignment_id"],
                    "text": event["text"]}
        if event["kind"] == "file":
            return {"who": who, "kind": "file", "assignment": d["assignment_id"],
                    "path": event["path"]}
        if event["kind"] == "error":
            return {"who": who, "kind": "agent_error", "assignment": d["assignment_id"],
                    "category": event.get("category"), "text": event.get("message")}
        return None
    if t == RecordType.DECISION:
        dec = d["decision"]
        view = {"who": "dispatcher", "kind": "decision", "action": dec["action"],
                "decision": _decision_json(dec)}
        if dec["action"] == "ask_user":
            view["questions"] = [_question_json(q) for q in state.questions.values()
                                 if q.asked_seq == record.seq]
        return view
    if t == RecordType.GUARD:
        # The decision's member and level let the page explain the rule in
        # its own language; the engine's text stays as it is.
        dec = d.get("decision") or {}
        view = {"who": "guard", "kind": "guard", "rule": d["rule"], "outcome": d["outcome"],
                "text": d["reason"], "message": d.get("message_id"), "step": d.get("step"),
                "to": dec.get("to"), "level": dec.get("level"), "covers": dec.get("covers")}
        view.update(pause_context(state, None, d.get("message_id")))
        return view
    if t == RecordType.PAUSED:
        view = {"who": src, "kind": "paused", "pause": d["pause_id"], "pause_kind": d["kind"],
                "rule": d.get("rule"), "text": d["reason"], "message": d.get("message_id"),
                "limit": d.get("limit"), "options": list(d["options"])}
        view.update(pause_context(state, d["kind"], d.get("message_id")))
        return view
    if t == RecordType.ANSWER:
        q = state.questions.get(d["question_id"])
        return {"who": "user", "kind": "answer", "question_id": d["question_id"],
                "question": q.question if q else None, "text": d["text"]}
    if t == RecordType.USER_REPLY:
        return {"who": "user", "kind": "reply", "choice": d["choice"], "value": d.get("value"),
                "text": d.get("text"), "pick": d.get("pick"), "parts": d.get("parts"),
                "removed": d.get("removed")}
    if t == RecordType.RUN_RESUMED:
        return {"who": "user", "kind": "resumed"}
    if t == RecordType.RUN_FINISHED:
        view = {"who": src, "kind": "end", "status": d["status"], "text": d.get("say") or ""}
        if d.get("checks"):
            # The reviews and tests the engine recorded, shown under the report.
            view["checks"] = [dict(f) for f in d["checks"]]
        return view
    if t == RecordType.SNAPSHOT and d.get("kind") == "before" and not d.get("error"):
        return None
    line = describe_record(record, state)
    if not line:
        return None
    view = {"who": src, "kind": "note", "text": line["what"]}
    if t == RecordType.SNAPSHOT:
        view.update({"note_kind": "snapshot", "of": d["of"], "error": bool(d.get("error")),
                     "changes": len(d.get("changes") or [])})
    elif t == RecordType.UNDO:
        view.update({"note_kind": "undo", "undo_id": d["undo_id"], "target": d["target"],
                     "mode": d["mode"], "error": bool(d.get("error"))})
        if d.get("purpose"):
            view.update({"purpose": d["purpose"], "message": d.get("message_id")})
    elif t == RecordType.SNAPSHOTS_REMOVED:
        view.update({"note_kind": "snapshots_removed", "count": len(d.get("refs") or [])})
    return view


def started_with(state: RunState) -> str:
    """How the run was started: "request" (a message for the dispatcher),
    "direct" ("@name"), or the mode of its first message ("debate", "race",
    "split")."""
    first = state.message("m1")
    if first is None:
        return "request"
    return "direct" if first.direct else first.mode


def _last_message_interrupted(state: RunState) -> bool:
    """True when the most recent direct assignment or mode message was
    interrupted (and is therefore not re-run automatically on resume)."""
    for m in reversed(state.messages):
        if not (m.direct or m.mode != "normal"):
            continue
        if m.direct:
            return bool(m.assignment and m.assignment in state.assignments
                        and state.assignments[m.assignment].interrupted)
        mode = state.modes.get(m.id)
        return bool(mode is not None and mode.status != "done"
                    and any(aid in state.assignments and state.assignments[aid].interrupted
                            for aid in mode.steps))
    return False


def pause_context(state: RunState, kind: str, message_id: Optional[str]) -> JsonDict:
    """What the page needs to explain a pause in its own language besides
    its record: how the run was started (a run that waits for the next
    message), and the mode of the message it is about (for a race, its
    racers and level). kind is None for a guard record."""
    out: JsonDict = {}
    if kind == PauseKind.MESSAGE:
        out["started_with"] = started_with(state)
        if _last_message_interrupted(state):
            out["last_interrupted"] = True
    mode = state.modes.get(message_id or "")
    if mode is not None:
        out["mode"] = mode.mode
        if mode.mode == "race":
            # One approval covers the whole race: name all racers.
            out.update({"racers": list(mode.members), "mode_level": mode.level})
    return out


def _mode_fields(d: JsonDict) -> JsonDict:
    """The fields of a debate, race or split as its message record has them."""
    return {"mode": d["mode"], "members": list(d.get("members") or []),
            "level": d.get("level"), "comparer": d.get("comparer"), "split": d.get("split"),
            "parts": [dict(x) for x in d.get("parts") or []]}


def step_view(state: RunState, a) -> JsonDict:
    """What the timeline shows about a step of a debate, race or split."""
    out: JsonDict = {"step": a.step, "message": a.message}
    mode = state.modes.get(a.message or "")
    if mode is not None and a.step in ("debate1", "debate2"):
        out["round"] = 1 if a.step == "debate1" else 2
        if a.member in mode.members:
            out["stance"] = stance(mode.members.index(a.member))
    if mode is not None and a.step == "racer" and a.member in mode.members:
        out["racer"] = mode.members.index(a.member) + 1
        out["racers"] = len(mode.members)
    return out


def mode_record_view(d: JsonDict, state: RunState) -> JsonDict:
    """A ``mode`` record in the timeline."""
    mode = state.modes.get(d["message_id"])
    view: JsonDict = {"who": "engine", "kind": "mode", "event": d["event"],
                      "message": d["message_id"], "mode": mode.mode if mode else None}
    event = d["event"]
    if event == "verdict":
        view.update({"who": "dispatcher", "assignment": d["assignment_id"], "text": d["say"],
                     "questions": [_question_json(state.questions[q])
                                   for q in (mode.question_ids if mode else [])
                                   if q in state.questions]})
    elif event == "split_plan":
        view.update({"who": "dispatcher", "assignment": d["assignment_id"],
                     "parts": [dict(x) for x in d["parts"]], "text": d.get("say") or ""})
    elif event == "pick_refused":
        view.update({"pick": d["pick"], "text": d["reason"],
                     "conflicts": [dict(x) for x in d.get("conflicts") or []]})
    elif event == "restore_failed":
        view.update({"racer": d["racer"], "text": d["reason"]})
    elif event == "ended":
        view.update({"outcome": d["outcome"], "text": d.get("reason") or "",
                     "pick": d.get("pick")})
    return view


class Replayer:
    """Replays records one by one into a run state, keeping what the views
    need besides the state (when the run and each assignment started)."""

    def __init__(self) -> None:
        self.state = RunState()
        self.started_at: Dict[str, str] = {}
        self.first_ts: Optional[str] = None
        self.paused_at: Dict[str, str] = {}  # pause id -> when the run started waiting on it
        self.ended_at: Optional[str] = None

    def note(self, record: LogRecord) -> None:
        """Keep the times the views need besides the state."""
        if self.first_ts is None:
            self.first_ts = record.ts
        if record.type == RecordType.ASSIGNMENT_STARTED:
            self.started_at[record.data["assignment_id"]] = record.ts
        elif record.type == RecordType.PAUSED:
            self.paused_at[record.data["pause_id"]] = record.ts
        elif record.type == RecordType.RUN_FINISHED:
            self.ended_at = record.ts

    def apply(self, record: LogRecord) -> JsonDict:
        self.state.apply(record)
        self.note(record)
        return {"seq": record.seq, "ts": record.ts, "type": record.type,
                "source": record.source.value, "data": record.data,
                "view": record_view(record, self.state, self.started_at)}

    def pending_since(self) -> Optional[str]:
        p = self.state.pending
        return self.paused_at.get(p.id) if p is not None else None

    def state_json(self, driver: JsonDict, *,
                   levels: Optional[Mapping[str, Sequence[str]]] = None) -> JsonDict:
        return state_json(self.state, self.first_ts, driver, pending_since=self.pending_since(),
                          ended_at=self.ended_at if self.state.end is not None else None,
                          levels=levels)


def state_json(state: RunState, started: Optional[str], driver: JsonDict, *,
               pending_since: Optional[str] = None, ended_at: Optional[str] = None,
               levels: Optional[Mapping[str, Sequence[str]]] = None) -> JsonDict:
    """The state of a run as the page needs it, from a replayed log.
    ``pending_since`` (when the run started waiting on its pause) and
    ``ended_at`` (when it ended) are the times of those records."""
    pending = None
    if state.pending is not None:
        p = state.pending
        questions = []
        if p.kind == PauseKind.QUESTION or p.rule == Rule.UNANSWERED_QUESTION:
            questions = [_question_json(q) for q in state.open_questions()]
        pending = {"id": p.id, "kind": p.kind, "rule": p.rule, "reason": p.reason,
                   "source": p.source, "options": list(p.options), "limit": p.limit,
                   "questions": questions, "since": pending_since,
                   "held": (_decision_json(state.held.decision)
                            if state.held and p.message_id is None else None),
                   "message": p.message_id}
        pending.update(pause_context(state, p.kind, p.message_id))
        # Who the waiting assignment is for, so the page can explain a guard
        # pause in its own language: the held decision or the user's "@name".
        about = (state.held.decision if state.held and p.message_id is None else None)
        m = state.message(p.message_id)
        if about is not None and about.get("action") == "assign":
            pending.update({"to": about.get("to"), "level": about.get("level")})
        elif m is not None and m.direct:
            pending.update({"to": m.to, "level": m.level})
        mode = state.modes.get(p.message_id or "")
        if mode is not None and p.kind == PauseKind.RACE:
            good = good_copies(state, mode)
            pending["race"] = {
                "copies": [{"id": aid, "member": state.assignments[aid].member,
                            "ok": state.assignments[aid].ok, "good": aid in good,
                            "error": (state.assignments[aid].error or {}).get("message"),
                            "final": state.assignments[aid].final}
                           for aid in mode.step_ids("racer", state=state)],
                "recommended": recommendation(state, mode), "comparer": mode.comparer,
                "writes": mode.writes,
                "refusals": [dict(x) for x in mode.refusals]}
        if mode is not None and p.kind == PauseKind.SPLIT:
            pending["split"] = {"parts": [dict(x) for x in mode.proposed or []],
                                "say": mode.proposal_say}
    config = state.config or {}
    end = None
    if state.end is not None:
        end = dict(state.end)
        facts = end_checks(state)
        if facts:
            end["checks"] = facts
    check_roles = [{"id": r["id"], "aliases": list(r.get("aliases") or [])}
                   for r in config.get("roles") or [] if r.get("checks")]
    review = (state.review_by if state.review_by is not None
              else (True if state.review_required else None))
    return {
        "run_id": state.run_id, "status": state.status, "request": state.request,
        "workdir": state.workdir, "started": started, "ended_at": ended_at,
        "dispatch_run": state.config is not None,
        "dispatcher": config.get("dispatcher"),
        "members": [m["id"] for m in config.get("members", [])],
        # For the message box's level and role choices; the server checks again.
        "ceilings": {m["id"]: m["ceiling"] for m in config.get("members", [])},
        "levels": {k: list(v) for k, v in (levels or {}).items()},
        "check_roles": check_roles,
        "review": review,
        "plan": list(state.plan), "pending": pending,
        "open_questions": [q.id for q in state.open_questions()],
        # Replies the dispatcher kept in this run (the page's list of kept
        # replies is fetched again when this changes).
        "kept": len(state.kept),
        "end": end,
        "running": [{"assignment": a.id, "member": a.member, "purpose": a.purpose}
                    for a in state.assignments.values() if a.status == "running"],
        "steps": list(state.operations),
        "snapshot_count": len(state.snapshots),
        "snapshots_removed": state.snapshots_removed is not None,
        "last_seq": state.last_seq, "driver": driver,
        "messages": [{"id": m.id, "seq": m.seq, "text": m.text, "to": m.to, "level": m.level,
                      "role": m.role, "mode": m.mode, "status": m.status,
                      "assignment": m.assignment, "reason": m.reason,
                      "members": list(m.members), "comparer": m.comparer,
                      "split": m.split, "parts": [dict(x) for x in m.parts]}
                     for m in state.messages],
        "queue": message_queue(state),
        "direct_only": state.direct_only,
        "modes": [mode_json(state, mode) for mode in state.modes.values()],
        "active_mode": (state.active_mode().message if state.active_mode() is not None
                        else None),
    }


def mode_json(state: RunState, mode) -> JsonDict:
    """A debate, race or split as the page shows it."""
    return {
        "message": mode.message, "mode": mode.mode, "status": mode.status,
        "reason": mode.reason, "members": list(mode.members), "level": mode.level,
        "comparer": mode.comparer, "split": mode.split,
        "phase": mode.phase if mode.mode == "split" else None,
        "steps": [{"assignment": aid, "member": state.assignments[aid].member,
                   "step": state.assignments[aid].step,
                   "status": state.assignments[aid].status} for aid in mode.steps],
        "refused": [dict(x) for x in mode.refused],
        "verdict": dict(mode.verdict) if mode.verdict else None,
        "restores": dict(mode.restores), "pick": mode.pick, "putback": mode.putback,
        "refusals": [dict(x) for x in mode.refusals],
        "restore_failed": dict(mode.restore_failed),
        "proposed": [dict(x) for x in mode.proposed] if mode.proposed is not None else None,
        "parts": [dict(x) for x in mode.parts], "approved": mode.approved,
        "removed": [dict(x) for x in mode.removed],
    }


def message_queue(state: RunState) -> List[JsonDict]:
    """The user's direct assignments still waiting, oldest first, each with
    what it waits for: the assignment that runs now, the pause the run is
    on (one that changes files or needs the user waits for it), the message
    before it, or nothing (it starts at the next step)."""
    running = [a for a in state.assignments.values() if a.status == "running"]
    active = state.active_mode()
    out: List[JsonDict] = []
    before: Optional[str] = None
    for m in state.queued_messages():
        if before is not None:
            waits: JsonDict = {"kind": "message", "id": before}
        elif active is not None and (m.mode != "normal" or active.engine_driven):
            # A debate, race or split waits for the one going on; a direct
            # assignment waits for a debate or race.
            waits = {"kind": "mode", "id": active.message, "mode": active.mode}
        elif running:
            waits = {"kind": "assignment", "id": running[0].id, "member": running[0].member,
                     "purpose": running[0].purpose}
        elif state.pending is not None and state.end is None:
            waits = {"kind": "pause", "id": state.pending.id}
        else:
            waits = {"kind": "next"}
        entry = {"id": m.id, "to": m.to, "level": m.level, "waits_for": waits}
        if m.role:
            entry["role"] = m.role
        if m.mode != "normal":
            entry.update({"mode": m.mode, "members": list(m.members)})
        out.append(entry)
        before = m.id
    return out


# ---------------------------------------------------------------------------
# Cost of a run, from the guard's own functions


def _dollars_count(state: RunState, member_id: str) -> bool:
    """Whether the member's dollars count toward the run's dollar budgets:
    not when it is billed by subscription; the cost its tool
    reported is then only the tool's own estimate."""
    for m in (state.config or {}).get("members") or ():
        if isinstance(m, dict) and m.get("id") == member_id:
            return m.get("billing") != Billing.SUBSCRIPTION.value
    return True


def cost_summary(state: RunState) -> Optional[JsonDict]:
    """What a run has used, per member and for the dispatcher's own turns,
    and its limits with how much of each is used. Every amount comes from
    the budget guard's functions (``assignment_cost``, ``spend``,
    ``limit_value``), so it is what the guard counts. A cost the tool did
    not report and no token price covers is unknown (``None`` / counted in
    ``unknown``), never 0. A member billed by subscription counts $0 and is
    never unknown; what its tool reported is shown apart as
    ``tool_usd`` (None: no turn reported a cost), and ``subscription_usd``
    in the total adds those up; neither is counted. None for a run without a
    configuration."""
    if state.config is None:
        return None
    config = RunConfig.from_json(state.config)
    rows: List[JsonDict] = []
    members: List[JsonDict] = []
    api_usd = subscription_usd = 0.0

    def tool_usd(items: List[AssignmentState]) -> Optional[float]:
        reported = [a.cost_usd for a in items if a.cost_usd is not None]
        return sum(reported) if reported else None

    for m in config.members:
        counted = counts_dollars(m)
        for purpose in ("work", "dispatch"):
            items = [a for a in state.assignments.values()
                     if a.member == m.id and a.purpose == purpose]
            if purpose == "dispatch" and not items:
                continue
            known, unknown = 0.0, 0
            for a in items:
                cost = assignment_cost(a, m)
                if cost is None:
                    unknown += 1
                else:
                    known += cost
            reads = [a.cache_read_tokens for a in items if a.cache_read_tokens is not None]
            writes = [a.cache_write_tokens for a in items if a.cache_write_tokens is not None]
            row: JsonDict = {
                "member": m.id, "purpose": purpose, "turns": len(items),
                "input_tokens": sum(a.input_tokens for a in items),
                "output_tokens": sum(a.output_tokens for a in items),
                "cache_read_tokens": sum(reads) if reads else None,
                "cache_write_tokens": sum(writes) if writes else None,
                "usd": None if items and unknown == len(items) else known,
                "unknown": unknown,
                "tool_reported": sum(1 for a in items if a.cost_usd is not None),
                "billing": m.billing.value, "counted": counted,
            }
            if counted:
                api_usd += known
            else:
                row["tool_usd"] = tool_usd(items)
                subscription_usd += row["tool_usd"] or 0.0
            rows.append(row)
        used = spend(state, config, m.id)
        budget: JsonDict = {}
        usd_limit = limit_value(state, config, "member_usd", m.id)
        if usd_limit is not None:
            budget["usd"] = {"limit": usd_limit, "used": used.usd, "unknown": used.unmeasured,
                             "raised": usd_limit != m.budget_usd, "counted": counted}
        token_limit = limit_value(state, config, "member_tokens", m.id)
        if token_limit is not None:
            budget["tokens"] = {"limit": token_limit, "used": used.tokens,
                                "raised": token_limit != m.budget_tokens}
        entry: JsonDict = {"member": m.id, "billing": m.billing.value, "vendor": m.vendor,
                           "counted": counted, "price_set": m.price_in is not None,
                           "dispatcher": m.id == config.dispatcher,
                           "usd": used.usd, "tokens": used.tokens, "unknown": used.unmeasured,
                           "budget": budget}
        if not counted:
            entry["tool_usd"] = tool_usd([a for a in state.assignments.values()
                                          if a.member == m.id])
        members.append(entry)
    total = spend(state, config)
    g = config.guards
    limits: JsonDict = {}
    for name, used_value, configured in (
            ("max_steps", len(state.work()), g.max_steps),
            ("max_dispatcher_turns",
             sum(1 for a in state.assignments.values() if a.purpose == "dispatch"),
             g.max_dispatcher_turns),
            ("max_total_usd", total.usd, g.max_total_usd)):
        limit = limit_value(state, config, name)
        limits[name] = {"limit": limit, "used": used_value, "raised": limit != configured}
    limits["max_total_usd"]["unknown"] = total.unmeasured
    return {"rows": rows, "members": members,
            "total": {"usd": total.usd, "tokens": total.tokens, "unknown": total.unmeasured,
                      "api_usd": api_usd, "subscription_usd": subscription_usd},
            "limits": limits}


# ---------------------------------------------------------------------------
# What a settings change changes

_LEVEL_RANK = {lv.value: lv.rank for lv in Level}
_APPROVAL_RANK = {"off": 0, "first": 1, "every": 2}
_GUARD_LIMITS = ("max_steps", "max_total_usd", "max_dispatcher_turns", "max_rejections_in_a_row",
                 "identical_assignments", "max_attach_chars",
                 "dispatcher_timeout_seconds", "work_timeout_seconds",
                 "max_dispatcher_turn_steps", "max_work_turn_steps")


def _member_fields(m: Member) -> JsonDict:
    j = m.to_json()
    budget = j.get("budget") or {}
    price = j.get("price") or {}
    return {"name": j["name"], "adapter": j["adapter"], "ceiling": j["ceiling"],
            "billing": j["billing"], "vendor": j.get("vendor"), "model": j.get("model"),
            "effort": j.get("effort"), "budget.usd": budget.get("usd"),
            "budget.tokens": budget.get("tokens"), "price.input_per_mtok": price.get("input_per_mtok"),
            "price.output_per_mtok": price.get("output_per_mtok"),
            "price.cached_input_per_mtok": price.get("cached_input_per_mtok"),
            "price.cache_write_per_mtok": price.get("cache_write_per_mtok"),
            "strengths": j.get("strengths", "")}


def _role_fields(j: JsonDict) -> JsonDict:
    return {"prompt": j["prompt"], "checks": j["checks"], "aliases": j.get("aliases", [])}


def _adapter_fields(j: JsonDict) -> JsonDict:
    return {k: j.get(k) for k in ("type", "command", "base_url", "model", "key_env", "efforts")}


def _looser(path: str, old: Any, new: Any) -> bool:
    """Whether a change raises a ceiling or a limit, or weakens a guard. Such
    changes are the user's to make; the save confirmation marks them."""
    if path.endswith(".ceiling") or path == "dispatcher_level":
        return _LEVEL_RANK.get(new, 0) > _LEVEL_RANK.get(old, 0)
    if path.endswith(".budget.usd") or path.endswith(".budget.tokens") or \
            path in tuple("guards." + k for k in _GUARD_LIMITS):
        return old is not None and (new is None or new > old)
    if path.startswith("members.") and path.endswith(".billing"):
        # A member billed by subscription counts $0 toward dollar budgets.
        return old == Billing.API.value and new == Billing.SUBSCRIPTION.value
    if path == "guards.write_approval":
        return _APPROVAL_RANK.get(new, 0) < _APPROVAL_RANK.get(old, 0)
    if path == "guards.different_vendor_review":
        return bool(old) and not new
    if path == "guards.finish_check":
        return old == "ask" and new != "ask"
    if path.endswith(".command") or path.endswith(".base_url") or \
            (path.startswith("members.") and path.endswith(".adapter")):
        return True  # another program or address is used
    return False


def settings_changes(old: Settings, new: Settings) -> List[JsonDict]:
    """Every difference between two settings, field by field (members, roles
    and adapters matched by id or name): path, old value, new value and
    whether it loosens a limit or a guard."""
    out: List[JsonDict] = []

    def add(path: str, a: Any, b: Any, **extra: Any) -> None:
        if a != b:
            item = {"path": path, "old": a, "new": b, "loosens": _looser(path, a, b)}
            item.update(extra)
            out.append(item)

    oj, nj = old.to_json(), new.to_json()
    for key in ("dispatcher", "dispatcher_level", "dispatcher_model", "dispatcher_effort"):
        add(key, oj[key], nj[key])

    def keyed(kind: str, a: Dict[str, JsonDict], b: Dict[str, JsonDict], loose_add) -> None:
        for name in a:
            if name not in b:
                out.append({"path": f"{kind}.{name}", "old": a[name], "new": None,
                            "removed": True, "loosens": False})
        for name, fields in b.items():
            if name not in a:
                out.append({"path": f"{kind}.{name}", "old": None, "new": fields, "added": True,
                            "loosens": loose_add(fields)})
                continue
            for field_name, value in fields.items():
                add(f"{kind}.{name}.{field_name}", a[name].get(field_name), value)

    om = {m.id: _member_fields(m) for m in old.members}
    nm = {m.id: _member_fields(m) for m in new.members}
    keyed("members", om, nm, lambda f: _LEVEL_RANK.get(f["ceiling"], 0) > _LEVEL_RANK["read"])
    common_old = [i for i in om if i in nm]
    common_new = [i for i in nm if i in om]
    if common_old != common_new:
        out.append({"path": "members (order)", "old": list(om), "new": list(nm),
                    "loosens": False})
    for key in _GUARD_LIMITS + ("write_approval", "different_vendor_review", "finish_check"):
        add("guards." + key, oj["guards"][key], nj["guards"][key])
    for key in ("max_result_chars", "project_record_runs", "project_record_kept",
                "project_record_kept_chars", "playbook"):
        add(key, oj[key], nj[key])
    keyed("roles", {r["id"]: _role_fields(r) for r in oj["roles"]},
          {r["id"]: _role_fields(r) for r in nj["roles"]}, lambda f: False)
    keyed("adapters", {k: _adapter_fields(v) for k, v in oj["adapters"].items()},
          {k: _adapter_fields(v) for k, v in nj["adapters"].items()}, lambda f: True)
    return out


# ---------------------------------------------------------------------------
# Runs driven by this server


class RunHandle:
    """A run this server holds (its lock) and drives in a thread."""

    def __init__(self, run_id: str, lock: Optional[RunLock] = None) -> None:
        self.run_id = run_id
        self.lock = lock
        self.engine: Optional[Engine] = None
        self.mutex = threading.Lock()  # one change at a time
        self.worker: Optional[threading.Thread] = None
        self.scope: Optional[StopScope] = None
        self.busy = False
        self.want: Optional[str] = None  # "stop" | "shutdown"
        self.stop_flag = threading.Event()

    def check(self) -> None:
        """Called from the run's thread between a tool's events."""
        if self.stop_flag.is_set():
            raise ServerShuttingDown() if self.want == "shutdown" else StopRequested()


class Prepared:
    """What a start would do; computed for the preview and again at start."""

    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


class Service:
    """The API without HTTP: tests and the handler call it."""

    def __init__(self, home: str, settings_file: str,
                 adapter_factory: Optional[AdapterFactory] = None) -> None:
        self.home = home
        self.settings_file = settings_file
        self.runs_dir = runs_dir(home)
        self.factory = adapter_factory
        self.closing = threading.Event()
        self.changed = threading.Condition()
        self.version = 0
        self._lock = threading.Lock()
        # Two RunLocks on one run conflict even inside one process, so this
        # process takes or probes run locks one at a time.
        self._locking = threading.Lock()
        self._settings_lock = threading.Lock()  # one settings save at a time
        self.handles: Dict[str, RunHandle] = {}
        self.errors: Dict[str, str] = {}  # run id -> why driving it here failed
        self.interrupted: List[str] = []  # runs interrupted by shutting down, in order
        self._probes: Dict[str, Tuple[float, JsonDict]] = {}
        self._summaries: Dict[str, Tuple[Tuple[int, int], JsonDict]] = {}
        # Adapter name -> (its settings entry, what it listed); see models().
        self._models: Dict[str, Tuple[str, JsonDict]] = {}
        self._model_locks: Dict[str, threading.Lock] = {}
        # Member checks (check()): one at a time; the last answer, kept as
        # (fingerprint of the settings bytes it was made from, the check's
        # number, the answer); how many checks have started.
        self._check_lock = threading.Lock()
        self._check_kept: Optional[Tuple[str, int, JsonDict]] = None
        self._checks_started = 0
        # Folders, projects in them and run names.
        self.groups = groups_file.GroupsStore(home, self.runs_dir)

    # -- notifications ------------------------------------------------------------

    def notify(self, _record: Optional[LogRecord] = None) -> None:
        with self.changed:
            self.version += 1
            self.changed.notify_all()

    def wait_for_change(self, seen: int, timeout: float = STREAM_WAIT) -> int:
        with self.changed:
            if self.version == seen and not self.closing.is_set():
                self.changed.wait(timeout)
            return self.version

    # -- reading ----------------------------------------------------------------------

    def session(self) -> JsonDict:
        # "wsl": the server runs in WSL, so the user's terminal is the
        # distribution's (the page's sign-in hints say how to open it).
        wsl = _in_wsl()
        assets_ok = _assets_ok()
        disk_version = _disk_version()
        stale = (not assets_ok) or (disk_version is not None and disk_version != __version__)
        return {"version": __version__, "home": self.home, "settings_file": self.settings_file,
                "runs_dir": self.runs_dir, "platform": sys.platform, "pid": os.getpid(),
                "wsl": wsl, "distro": (os.environ.get("WSL_DISTRO_NAME") or None) if wsl else None,
                "assets_ok": assets_ok, "disk_version": disk_version, "stale": stale}

    def _usable_levels(self, settings: Settings,
                       members: Sequence[Member]) -> Dict[str, List[str]]:
        """Levels each member's adapter enforces on this machine, bounded by
        the member's ceiling. Adapters that cannot be built or fail to report
        levels are omitted (the page falls back to the ceiling, and the server
        checks again on start or message)."""
        if self.factory is not None:
            try:
                adapters = self.factory(settings, members)
            except Exception:
                return {}
        else:
            adapters = {}
            for m in members:
                if m.adapter in adapters:
                    continue
                spec = settings.adapter_spec(m.adapter)
                if spec is None:
                    continue
                try:
                    adapters[m.adapter] = build_adapter(spec)
                except SettingsError:
                    continue
        out: Dict[str, List[str]] = {}
        for m in members:
            adapter = adapters.get(m.adapter)
            if adapter is None:
                continue
            try:
                supported = adapter.supported_levels()
            except Exception:
                continue
            out[m.id] = [lv.value for lv in supported if lv.within(m.ceiling)]
        return out

    def _run_levels(self, config_json: Optional[JsonDict]) -> Dict[str, List[str]]:
        if not config_json:
            return {}
        try:
            config = RunConfig.from_json(config_json)
        except ProtocolError:
            return {}
        try:
            settings = load_settings(self.settings_file)
        except SettingsError:
            settings = Settings(members=config.members)
        return self._usable_levels(settings, config.members)

    def settings(self) -> JsonDict:
        try:
            settings = load_settings(self.settings_file)
        except SettingsError as exc:
            return {"ok": False, "error": str(exc), "settings_file": self.settings_file}
        usable = self._usable_levels(settings, settings.members)
        # "vendor" is the vendor runs use (the adapter's default when the
        # member names none); "vendor_source" says which.
        members = [{"id": m.id, "name": m.name, "adapter": m.adapter, "ceiling": m.ceiling.value,
                    **({"levels": usable[m.id]} if m.id in usable else {}),
                    "model": m.model, "effort": m.effort, "billing": m.billing.value,
                    "vendor": vendor, "vendor_source": source, "strengths": m.strengths}
                   for m, (vendor, source) in ((m, settings.vendor_of(m)) for m in settings.members)]
        check_roles = [{"id": r.id, "aliases": list(r.aliases)}
                       for r in settings.roles if r.checks]
        has_review_role = any(r.id.strip().lower() == "review" and r.checks
                              for r in settings.roles)
        return {"ok": True, "settings_file": self.settings_file,
                "dispatcher": settings.dispatcher, "members": members,
                "guards": settings.guards.to_json(),
                "check_roles": check_roles, "has_review_role": has_review_role}

    def check(self, mode: str = "fresh") -> JsonDict:
        """Each member's tool: installed, signed in, levels, login hint
        (``member_checks``). ``mode``:

        - "fresh" checks again (the "check members" and "check again"
          buttons): it takes only the answer of a check that started after
          the request came (a check already running when it came may have
          started before the user signed in, so the request waits for it to
          end and then checks again itself);
        - "auto" (the start page) takes the kept answer, waiting for a check
          that is running; with none kept it checks, unless a run is working
          in this server: then it answers {"ok": true, "skipped": "busy"}
          and checks nothing;
        - "cached" (the team page) never checks and never waits for a check
          that is running: the kept answer, or {"ok": true, "skipped":
          "not_checked"}.

        ``cached`` in the answer is False only for a check that started
        after the request came; ``checked_at`` is when the check started.
        The answer is kept for the server's lifetime with a fingerprint of
        the settings file's bytes it was parsed from; a changed file drops
        it. One check runs at a time. A ``detect`` that raises leaves the
        kept answer as it was."""
        if mode not in CHECK_MODES:
            raise ValueError(f"unknown check mode {mode!r}")
        if mode == "cached":
            kept = self._check_kept
            if kept is not None and kept[0] == self._settings_key():
                return dict(kept[2], cached=True)
            return {"ok": True, "skipped": "not_checked"}
        came_after = self._checks_started  # checks numbered above this started after it came
        with self._check_lock:
            # The bytes the fingerprint is made from are the bytes parsed.
            try:
                data, settings = read_settings(self.settings_file)
            except SettingsError as exc:
                return {"ok": False, "error": str(exc)}
            key = hashlib.sha256(data).hexdigest()
            kept = self._check_kept
            if kept is not None and kept[0] == key:
                if kept[1] > came_after:
                    return dict(kept[2], cached=False)
                if mode == "auto":
                    return dict(kept[2], cached=True)
            if mode == "auto" and self._working():
                return {"ok": True, "skipped": "busy"}
            self._checks_started += 1
            number = self._checks_started
            checked_at = datetime.now().astimezone().isoformat(timespec="seconds")
            started = time.monotonic()
            members = member_checks(settings, self.factory)
            answer = {"ok": True, "dispatcher": settings.dispatcher, "members": members,
                      "checked_at": checked_at,
                      "seconds": round(time.monotonic() - started, 3)}
            self._check_kept = (key, number, answer)
            return dict(answer, cached=False)

    def _settings_key(self) -> str:
        """A fingerprint of the settings file as it is now (its bytes)."""
        try:
            with open(self.settings_file, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest()
        except OSError as exc:
            return f"unreadable: {type(exc).__name__}"

    def _working(self) -> bool:
        """Whether a run's thread is working in this server now."""
        with self._lock:
            return any(h.busy for h in self.handles.values())

    def _log_path(self, run_id: str) -> str:
        try:
            check_id(run_id, "run id")
        except ProtocolError:
            raise ApiError(404, f"no run {run_id!r}", "no_run") from None
        path = os.path.join(self.runs_dir, run_id + LOG_SUFFIX)
        if not os.path.isfile(path):
            raise ApiError(404, f"no run {run_id!r} in {self.runs_dir}", "no_run")
        return path

    def driver(self, run_id: str, ended: bool) -> JsonDict:
        """Who drives the run: "here" (this server), "elsewhere" (another
        process holds it), "nobody" (it can be resumed) or "ended"."""
        with self._lock:
            h = self.handles.get(run_id)
        if h is not None:
            return {"by": "here", "busy": h.busy, "stopping": h.want == "stop"}
        if ended:
            return {"by": "ended"}
        now = time.monotonic()
        cached = self._probes.get(run_id)
        if cached is not None and now - cached[0] < PROBE_TTL:
            found = dict(cached[1])
        else:
            lock = self._take(run_id)
            if lock is not None:
                found = {"by": "nobody"}
                if lock.unsupported:
                    found["unsupported"] = lock.unsupported
                lock.release()
            else:
                found = {"by": "elsewhere", "pid": RunLock(self.runs_dir, run_id).holder()}
            self._probes[run_id] = (now, found)
            found = dict(found)
        if found["by"] == "nobody" and run_id in self.errors:
            found["error"] = self.errors[run_id]
        return found

    def _take(self, run_id: str) -> Optional[RunLock]:
        """Hold the run (None: another process holds it)."""
        with self._locking:
            with self._lock:
                if run_id in self.handles:
                    return None
            lock = RunLock(self.runs_dir, run_id)
            return lock if lock.acquire() else None

    def runs(self) -> JsonDict:
        """The runs (newest first), each with the key of its project; the
        projects; and the folders and run names of ``groups.json``."""
        out = self._run_rows()
        return {"runs": out, "projects": groups_file.projects_json(out),
                "groups": self.groups.view()}

    def _run_rows(self) -> List[JsonDict]:
        out = []
        names = []
        if os.path.isdir(self.runs_dir):
            names = sorted((n for n in os.listdir(self.runs_dir) if n.endswith(LOG_SUFFIX)),
                           reverse=True)
        for name in names:
            run_id = name[:-len(LOG_SUFFIX)]
            path = os.path.join(self.runs_dir, name)
            try:
                st = os.stat(path)
                key = (st.st_size, st.st_mtime_ns)
                cached = self._summaries.get(path)
                if cached is not None and cached[0] == key:
                    summary = dict(cached[1])
                else:
                    replayer = Replayer()
                    for record in read_log(path).records:
                        replayer.state.apply(record)
                        replayer.note(record)
                    s = replayer.state
                    cost = cost_summary(s)
                    summary = {"run_id": run_id, "status": s.status,
                               "request": (s.request or "").strip().split("\n")[0][:200],
                               "workdir": s.workdir, "started": replayer.first_ts,
                               "dispatch_run": s.config is not None,
                               "ended": s.end is not None,
                               "pending_id": s.pending.id if s.pending is not None else None,
                               "pending_kind": (s.pending.kind if s.pending is not None
                                                else None),
                               "pending_since": replayer.pending_since(),
                               "ended_at": replayer.ended_at if s.end is not None else None,
                               "cost": cost["total"] if cost else None,
                               "project_id": ((s.project_record or {}).get("project") or {})
                               .get("id")}
                    self._summaries[path] = (key, summary)
                    summary = dict(summary)
            except (OSError, LogError, ProtocolError) as exc:
                out.append({"run_id": run_id, "status": "unreadable", "error": str(exc)})
                continue
            summary["driver"] = self.driver(run_id, summary["ended"])
            out.append(summary)
        groups_file.project_keys(out)
        return out

    def run(self, run_id: str, after: int = 0) -> JsonDict:
        path = self._log_path(run_id)
        replayer = Replayer()
        records = []
        try:
            for record in read_log(path).records:
                item = replayer.apply(record)
                if record.seq > after:
                    records.append(item)
        except (LogError, ProtocolError) as exc:
            raise ApiError(500, f"the log of run {run_id} cannot be read: {exc}",
                           "bad_log") from None
        driver = self.driver(run_id, replayer.state.end is not None)
        levels = self._run_levels(replayer.state.config)
        return {"state": replayer.state_json(driver, levels=levels), "records": records}

    def _dispatch_state(self, run_id: str) -> Tuple[str, RunState]:
        """The log path and replayed state of a dispatch run, or a refusal."""
        path = self._log_path(run_id)
        try:
            state = _replay(path)
        except (LogError, ProtocolError) as exc:
            raise ApiError(500, f"the log of run {run_id} cannot be read: {exc}",
                           "bad_log") from None
        if state.config is None or state.workdir is None:
            raise ApiError(400, f"Run {run_id} is not a dispatch run; it has no steps to look "
                           "at.", "not_dispatch")
        return path, state

    # -- changes, undo, snapshot refs and cost -----------------------------------------

    def changes(self, run_id: str) -> JsonDict:
        """The steps that may have changed files (``crewdesk steps``), each
        with what an undo of it alone and a going back to before it would
        undo, and how many snapshot refs the run keeps in the project."""
        path, state = self._dispatch_state(run_id)
        ws: Optional[GitWorkspace] = GitWorkspace(state.workdir)
        repo_problem = None
        try:
            ws.repo()
        except SnapshotError as exc:
            repo_problem = str(exc)
            ws = None
        entries = step_entries(state, ws)
        for e in entries:
            if e["kind"] in ("step", "undo"):
                for mode in ("alone", "and_later"):
                    undoes, restores = effect(state, e["id"], mode)
                    e[mode] = {"undoes": undoes, "restores": restores}
        refs: JsonDict = {"count": None, "error": repo_problem}
        if ws is not None:
            try:
                refs["count"] = len(ws.list_refs(run_id))
            except (SnapshotError, GitError) as exc:
                refs["error"] = str(exc)
        ended = state.end is not None
        return {"run_id": run_id, "workdir": state.workdir, "entries": entries,
                "text": steps_text(state, ws), "ended": ended,
                "snapshots_removed": state.snapshots_removed is not None,
                "repo_problem": repo_problem, "refs": refs,
                "driver": self.driver(run_id, ended), "diff_limit": MAX_DIFF_BYTES,
                "file_limit": MAX_DIFF_FILE_BYTES}

    def diff(self, run_id: str, step: str) -> JsonDict:
        """One step's diff, as ``crewdesk diff`` gives it (header lines and
        git's unified diff); at most MAX_DIFF_BYTES of the diff are sent."""
        if not _STEP_ID.match(step):
            raise ApiError(400, "\"step\" must name a step like a3 or an undo like u1",
                           "bad_request")
        _, state = self._dispatch_state(run_id)
        try:
            header, patch = step_diff(state, GitWorkspace(state.workdir), step)
        except (UndoError, SnapshotError) as exc:
            raise ApiError(409, str(exc), "no_diff") from None
        size = len(patch)
        truncated = size > MAX_DIFF_BYTES
        if truncated:
            patch = patch[:patch.rfind(b"\n", 0, MAX_DIFF_BYTES) + 1]
        return {"step": step, "header": header, "patch": patch.decode("utf-8", errors="replace"),
                "bytes": size, "truncated": truncated, "limit": MAX_DIFF_BYTES,
                "file_limit": MAX_DIFF_FILE_BYTES}

    def cost(self, run_id: str) -> JsonDict:
        _, state = self._dispatch_state(run_id)
        summary = cost_summary(state)
        assert summary is not None
        summary["run_id"] = run_id
        return summary

    def _while_held(self, run_id: str, path: str, what: str, work: Callable[[], JsonDict]
                    ) -> JsonDict:
        """Do ``work`` holding the run, as ``crewdesk undo`` and ``snapshots
        --remove`` do: a run this server drives must be waiting for the user
        (its engine is then reread from the log, which ``work`` may have
        added to); any other run is taken for the moment, unless another
        process holds it."""
        self._open()
        with self._lock:
            h = self.handles.get(run_id)
        if h is not None:
            with h.mutex:
                if h.busy:
                    raise ApiError(409, f"Run {run_id} is working right now; {what} once it "
                                   "waits for you or has ended.", "busy")
                try:
                    return work()
                finally:
                    old = h.engine
                    if old is not None:
                        h.engine = Engine(EventLog.open(path), old.config, old.adapters,
                                          on_record=self.notify)
                    self.notify()
        lock = self._take(run_id)
        if lock is None:
            raise _held_elsewhere(run_id, RunLock(self.runs_dir, run_id).holder())
        try:
            return work()
        finally:
            lock.release()
            self._probes.pop(run_id, None)
            self.notify()

    def undo(self, run_id: str, body: JsonDict) -> JsonDict:
        """``crewdesk undo RUN STEP [--and-later [--overwrite-other-changes]]``:
        the engine's own undo, which records it in the log."""
        _fields(body, ("step", "and_later", "overwrite_other_changes"))
        step = _str(body, "step")
        and_later = _bool(body, "and_later")
        overwrite = _bool(body, "overwrite_other_changes")
        if overwrite and not and_later:
            raise ApiError(400, "\"overwrite_other_changes\" only goes with \"and_later\"; one "
                           "step alone is never undone over other changes.", "bad_request")
        path, _ = self._dispatch_state(run_id)

        def work() -> JsonDict:
            try:
                result = undo_step(path, step, and_later=and_later, overwrite_other=overwrite)
            except UndoError as exc:
                message = str(exc)
                extra: JsonDict = {
                    "reason": message.split("\n")[0], "message": message,
                    "conflicts": [{"path": c.path, "why": c.why} for c in exc.conflicts],
                    "can_go_back": exc.can_go_back, "can_overwrite": exc.can_overwrite,
                    "recorded": exc.recorded}
                if exc.can_go_back:
                    undoes, restores = effect(_replay(path), step, "and_later")
                    extra["go_back"] = {"undoes": undoes, "restores": restores}
                raise ApiError(409, message, "undo_failed" if exc.recorded else "undo_refused",
                               extra) from None
            return {"ok": True, "undo_id": result.undo_id, "target": result.target,
                    "mode": result.mode, "undoes": result.undoes, "restores": result.restores,
                    "changes": result.changes, "overwrote": result.overwrote,
                    "safety_snapshot": result.safety_snapshot, "notes": result.notes}

        return self._while_held(run_id, path, "undo a step", work)

    def remove_snapshot_refs(self, run_id: str, body: JsonDict) -> JsonDict:
        """``crewdesk snapshots RUN --remove``, for a run that has ended.
        ``count`` must be the number of refs the confirmation showed."""
        _fields(body, ("count",))
        count = body.get("count")
        if isinstance(count, bool) or not isinstance(count, int):
            raise ApiError(400, "\"count\" must be the number of snapshot refs to remove",
                           "bad_request")
        path, state = self._dispatch_state(run_id)
        if state.end is None:
            raise ApiError(409, not_ended_reason(run_id) + " End the run on its page first.",
                           "not_ended")
        ws = GitWorkspace(state.workdir)

        def work() -> JsonDict:
            try:
                refs = ws.list_refs(run_id)
                if not refs:
                    raise ApiError(409, f"Run {run_id} has no snapshot refs in "
                                   f"{state.workdir}.", "no_refs")
                if len(refs) != count:
                    raise ApiError(409, f"Run {run_id} now has {len(refs)} snapshot ref(s), not "
                                   f"{count}; look again before removing them.", "changed",
                                   {"count": len(refs)})
                remove_snapshots(ws, refs, path)
            except RunNotEnded as exc:  # checked above; the shared function checks again
                raise ApiError(409, str(exc), "not_ended") from None
            except (SnapshotError, GitError) as exc:
                raise ApiError(409, str(exc), "git") from None
            return {"ok": True, "removed": len(refs)}

        return self._while_held(run_id, path, "remove its snapshot refs", work)

    # -- folders, projects in them and run names -------------------------------------

    def groups_view(self) -> JsonDict:
        return self.groups.view()

    def _group_change(self, operation: Callable[[groups_file.Groups], Any]
                      ) -> Tuple[Any, JsonDict]:
        self._open()
        try:
            result, view = self.groups.change(operation)
        except groups_file.Refused as exc:
            raise ApiError(exc.status, str(exc), exc.code) from None
        except OSError as exc:
            raise ApiError(500, f"Not changed: cannot write {self.groups.path}: "
                           f"{exc.strerror or exc}", "write_failed") from None
        self.notify()
        return result, view

    def create_folder(self, body: JsonDict) -> JsonDict:
        """Make a folder (``name``); it starts empty, after the others."""
        _fields(body, ("name",))
        if "name" not in body:
            raise ApiError(400, "\"name\" is missing", "bad_request")
        folder, view = self._group_change(lambda g: groups_file.create_folder(g, body["name"]))
        return {"ok": True, "folder": folder, "groups": view}

    def rename_folder(self, folder_id: str, body: JsonDict) -> JsonDict:
        _fields(body, ("name",))
        if "name" not in body:
            raise ApiError(400, "\"name\" is missing", "bad_request")
        folder, view = self._group_change(
            lambda g: groups_file.rename_folder(g, folder_id, body["name"]))
        return {"ok": True, "folder": folder, "groups": view}

    def delete_folder(self, folder_id: str, body: JsonDict) -> JsonDict:
        """Delete a folder. Its projects go back outside; no run, no project
        and no log is touched."""
        _fields(body, ())
        moved, view = self._group_change(lambda g: groups_file.delete_folder(g, folder_id))
        return {"ok": True, "moved_out": moved, "groups": view}

    def move_project(self, body: JsonDict) -> JsonDict:
        """Put a project (``project``, its key from the runs list) in a folder
        (``folder``), or outside (``folder`` null)."""
        _fields(body, ("project", "folder"))
        if "project" not in body or "folder" not in body:
            raise ApiError(400, "\"project\" and \"folder\" (a folder id, or null for "
                           "outside) are needed", "bad_request")
        try:
            key = groups_file.check_project_key(body["project"])
        except groups_file.Refused as exc:
            raise ApiError(exc.status, str(exc), exc.code) from None
        folder = body["folder"]
        if folder is not None and not isinstance(folder, str):
            raise ApiError(400, "\"folder\" must be a folder id or null", "bad_request")
        if key not in {r.get("project") for r in self._run_rows()}:
            raise ApiError(404, "There is no project with that key among the runs.",
                           "no_project")
        _, view = self._group_change(lambda g: groups_file.move_project(g, key, folder))
        return {"ok": True, "groups": view}

    def name_run(self, run_id: str, body: JsonDict) -> JsonDict:
        """Give a run a name (``name``); an empty name removes it, and the
        list shows the request again. The run's log is not touched."""
        _fields(body, ("name",))
        if "name" not in body:
            raise ApiError(400, "\"name\" is missing", "bad_request")
        self._log_path(run_id)
        name, view = self._group_change(lambda g: groups_file.name_run(g, run_id, body["name"]))
        return {"ok": True, "name": name or None, "groups": view}

    # -- kept replies (DESIGN section 18, step 2) --------------------------------------

    def _kept_limit(self) -> int:
        try:
            return load_settings(self.settings_file).project_record_kept
        except SettingsError:
            return kept_file.DEFAULT_KEPT

    def kept(self, run_id: str, query: Mapping[str, List[str]]) -> JsonDict:
        """The kept replies of the project run ``run_id`` belongs to, newest
        first; with ``run`` and ``step`` in the query, the complete text of
        that one. ``given``: this run's dispatcher was given it (or it was
        kept in this run)."""
        self._log_path(run_id)
        try:
            head, identity = run_identity(self.runs_dir, run_id)
            run = (query.get("run") or [""])[0]
            step = (query.get("step") or [""])[0]
            if run or step:
                return {"ok": True, **kept_full_text(self.runs_dir, identity, run, step)}
            out = kept_list(self.runs_dir, identity, self._kept_limit())
        except kept_file.Refused as exc:
            raise ApiError(exc.status, str(exc), exc.code, exc.extra) from None
        given = set()
        try:
            state = _replay(self._log_path(run_id))
            for k in (state.project_record or {}).get("kept") or []:
                given.add((k["run_id"], k["step"], kept_name_key(k["name"])))
            for k in state.kept:
                given.add((run_id, k["assignment_id"], kept_name_key(k["name"])))
        except (LogError, ProtocolError, OSError):
            pass
        for item in out["kept"]:
            item["given"] = (item["run_id"], item["step"], kept_name_key(item["name"])) in given
        out["project"] = {"id": identity.id, "workdir": identity.workdir, "note": identity.note}
        return out

    def _kept_change(self, change: Callable[[], JsonDict]) -> JsonDict:
        self._open()
        try:
            result = change()
        except kept_file.Refused as exc:
            raise ApiError(exc.status, str(exc), exc.code, exc.extra) from None
        except OSError as exc:
            raise ApiError(500, "Not changed: cannot write "
                           f"{kept_file.kept_file(self.runs_dir)}: {exc.strerror or exc}",
                           "write_failed") from None
        self.notify()
        return dict(result, ok=True)

    def keep(self, run_id: str, body: JsonDict) -> JsonDict:
        """The user keeps the reply of ``step`` of this run under ``name``
        (ended runs too: nothing is written into the run's log). With
        ``replace`` true another reply kept under the name is replaced;
        without it that is refused with code ``name_used``."""
        _fields(body, ("step", "name", "replace"))
        step = _str(body, "step")
        if "name" not in body:
            raise ApiError(400, "\"name\" is missing", "bad_request")
        replace = body.get("replace", False)
        if not isinstance(replace, bool):
            raise ApiError(400, "\"replace\" must be true or false", "bad_request")
        self._log_path(run_id)
        return self._kept_change(lambda: keep_reply(self.runs_dir, run_id, step, body["name"],
                                                    replace=replace))

    def remove_kept(self, run_id: str, body: JsonDict) -> JsonDict:
        """The user stops keeping the reply kept as ``name`` in this run's
        project, whoever kept it; ``run`` and ``step`` name the one the page
        showed (refused with code ``changed`` when it is another now)."""
        _fields(body, ("name", "run", "step"))
        name = _str(body, "name")
        expect = None
        if "run" in body or "step" in body:
            expect = (_str(body, "run"), _str(body, "step"))
        self._log_path(run_id)

        def change() -> JsonDict:
            _head, identity = run_identity(self.runs_dir, run_id)
            return remove_kept(self.runs_dir, identity, name, expect)

        return self._kept_change(change)

    # -- the settings file ------------------------------------------------------------

    def settings_file_view(self) -> JsonDict:
        """The settings file as it is (for the editor), what it means with
        every default filled in, and for each adapter the NAME of its key's
        environment variable and whether that is set (never its value).
        ``adapter_defaults`` gives, per adapter type, the billing a new
        member gets and the vendor a member that names none is used with
        (``settings.adapter_defaults``), so the page need not know them."""
        path = self.settings_file
        out: JsonDict = {
            "settings_file": path, "exists": os.path.exists(path),
            "backups": [os.path.basename(b) for b in settings_backups(path)],
            "keep_backups": SETTINGS_BACKUPS, "adapter_types": list(ADAPTER_TYPES),
            "adapter_defaults": {name: adapter_defaults(name) for name in ADAPTER_TYPES},
            "builtin_adapters": list(BUILTIN_CLI), "levels": [lv.value for lv in Level],
            "billing": [b.value for b in Billing], "write_approval": list(WRITE_APPROVAL_MODES),
            "finish_check": list(FINISH_CHECK_MODES), "ok": False,
        }
        if not out["exists"]:
            out["error"] = f"no settings file at {path}"
            return out
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError) as exc:
            out["error"] = f"cannot read {path}: {exc}"
            return out
        out["text"] = text
        try:
            raw = json.loads(text)
        except ValueError as exc:
            out["error"] = f"{path} is not valid JSON: {exc}"
            return out
        out["raw"] = raw
        try:
            settings = check_settings_object(raw)
        except SettingsError as exc:
            out["error"] = f"{path}: {exc}"
            return out
        out.update(ok=True, effective=settings.to_json(), adapters=_adapter_info(settings))
        return out

    def _settings_plan(self, body: JsonDict) -> JsonDict:
        obj = body.get("settings")
        if not isinstance(obj, dict):
            raise ApiError(400, "\"settings\" must be the settings as a JSON object", "bad_request")
        try:
            new = check_settings_object(obj)
        except SettingsError as exc:
            raise ApiError(400, f"Not saved: {exc}", "invalid_settings") from None
        if scrub(obj) != obj:
            raise ApiError(400, "Not saved: a value looks like a key, token or password. Keys "
                           "never go in the settings file; an API adapter names the environment "
                           "variable that holds its key (\"key_env\").", "looks_like_key")
        try:
            with open(self.settings_file, "rb") as f:
                current = f.read()
        except FileNotFoundError:
            current = None
        except OSError as exc:
            raise ApiError(409, f"cannot read {self.settings_file}: {exc}", "settings") from None
        old, old_problem, old_raw = Settings(), None, None
        if current is None:
            old_problem = f"there is no settings file at {self.settings_file} yet"
        else:
            try:
                old_raw = json.loads(current.decode("utf-8"))
                old = check_settings_object(old_raw)
            except (UnicodeDecodeError, ValueError, SettingsError) as exc:
                old_problem = f"the current file is not valid ({exc}); it is replaced as a whole"
                old = Settings()
        changes = settings_changes(old, new)
        if not changes and old_raw == obj:
            raise ApiError(400, "Nothing changed; nothing to save.", "unchanged")
        canonical = json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
        confirm = hashlib.sha256((current or b"") + b"\0" + canonical).hexdigest()
        return {"ok": True, "settings_file": self.settings_file, "changes": changes,
                "same_in_effect": not changes, "old_problem": old_problem, "confirm": confirm,
                "keep_backups": SETTINGS_BACKUPS}

    def settings_preview(self, body: JsonDict) -> JsonDict:
        """What saving ``settings`` would change, field by field (old -> new),
        with a ``confirm`` fingerprint for the save."""
        _fields(body, ("settings",))
        return self._settings_plan(body)

    def settings_save(self, body: JsonDict) -> JsonDict:
        """Write the settings confirmed in the page (checked as a settings
        file is; the previous file is kept as a backup). Runs that already
        started keep the configuration recorded in their logs."""
        _fields(body, ("settings", "confirm"))
        confirm = _str(body, "confirm")
        self._open()
        with self._settings_lock:
            plan = self._settings_plan({"settings": body.get("settings")})
            if not hmac.compare_digest(confirm, plan["confirm"]):
                raise ApiError(409, "The settings file or the change is not the one you "
                               "confirmed (perhaps it was saved in another tab or edited); look "
                               "at the changes again.", "changed", {"preview": plan})
            try:
                backup = write_settings_object(self.settings_file, body["settings"])
            except SettingsError as exc:  # pragma: no cover - checked in the plan
                raise ApiError(400, f"Not saved: {exc}", "invalid_settings") from None
            except OSError as exc:
                raise ApiError(500, f"Not saved: {exc}", "write_failed") from None
        return {"ok": True, "settings_file": self.settings_file,
                "backup": os.path.basename(backup) if backup else None,
                "changes": len(plan["changes"])}

    def settings_init(self, body: JsonDict) -> JsonDict:
        """``crewdesk init`` (never over an existing file)."""
        _fields(body, ())
        self._open()
        with self._settings_lock:
            if os.path.exists(self.settings_file):
                raise ApiError(409, f"{self.settings_file} already exists; it is not replaced.",
                               "exists")
            settings = init_settings(self.settings_file)
        return {"ok": True, "settings_file": self.settings_file,
                "members": [m.id for m in settings.members]}

    def models(self, adapter: Optional[str] = None, refresh: bool = False) -> JsonDict:
        """For each adapter the members use (or only ``adapter``, which may be
        any adapter the settings know): the models it lists, its efforts and
        the levels it can enforce here. The page offers models and efforts
        only from these lists.

        An adapter is asked once and its answer kept for the server's
        lifetime (per adapter and its settings: a changed adapter entry is
        asked again); ``refresh`` asks again. An empty list is an answer and
        is kept; a failure (the adapter raised) is not kept, so the next look
        asks again. Asking may run the tool (``agy models``) or call an API's
        model list with its key, so two requests never ask one adapter at the
        same time: the second waits for the first and takes its answer."""
        try:
            settings = load_settings(self.settings_file)
        except SettingsError as exc:
            return {"ok": False, "error": str(exc)}
        used_by: Dict[str, List[str]] = {}
        for m in settings.members:
            used_by.setdefault(m.adapter, []).append(m.id)
        if adapter is not None:
            if settings.adapter_spec(adapter) is None:
                raise ApiError(404, f"no adapter {adapter!r} in {self.settings_file} (one that "
                               "is only in the page's unsaved edits cannot be asked yet)",
                               "no_adapter")
            names = [adapter]
        else:
            names = list(used_by)
        out: Dict[str, JsonDict] = {}
        for name in names:
            out[name] = self._model_list(settings, name, refresh)
            out[name]["used_by"] = used_by.get(name, [])
        return {"ok": True, "adapters": out}

    def _model_list(self, settings: Settings, name: str, refresh: bool) -> JsonDict:
        spec = settings.adapter_spec(name)
        if spec is None:
            return {"error": f"no adapter {name!r}"}
        key = json.dumps(spec.to_json(), sort_keys=True)
        with self._lock:
            lock = self._model_locks.setdefault(name, threading.Lock())
        with lock:
            cached = self._models.get(name)
            if cached is not None and cached[0] == key and not refresh:
                return dict(cached[1], cached=True)
            started = time.monotonic()
            try:
                if self.factory is not None:
                    users = [m for m in settings.members if m.adapter == name]
                    built = self.factory(settings, users or list(settings.members)).get(name)
                else:
                    built = build_adapter(spec)
                if built is None:
                    return {"error": f"no adapter {name!r}"}
                caps = built.capabilities()
            except Exception as exc:  # shown in the page; not kept, so asked again next time
                return {"error": f"{type(exc).__name__}: {exc}",
                        "asked_at": datetime.now().astimezone().isoformat(timespec="seconds")}
            entry = {"models": list(caps.models), "efforts": list(caps.efforts),
                     "models_source": getattr(caps, "models_source", MODELS_UNKNOWN),
                     "models_reason": getattr(caps, "models_reason", ""),
                     "levels": [lv.value for lv in caps.levels], "notes": list(caps.notes),
                     # What the member cannot do at those levels (null: not verified).
                     "limits": getattr(caps, "limits", Limits()).to_json(),
                     "asked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                     "seconds": round(time.monotonic() - started, 3)}
            self._models[name] = (key, entry)
            return dict(entry, cached=False)

    def models_refresh(self, body: JsonDict) -> JsonDict:
        """Ask one adapter (``adapter``) for its lists again."""
        _fields(body, ("adapter",))
        self._open()
        return self.models(_str(body, "adapter"), refresh=True)

    # -- starting -----------------------------------------------------------------------

    def _prepare(self, body: JsonDict) -> Prepared:
        request = clean_request(_str(body, "request", allow_empty=True))
        if not request:
            raise ApiError(400, "Say what the task is: the request is empty.", "no_request")
        raw_project = os.path.expanduser(_str(body, "project").strip())
        if not os.path.isabs(raw_project):
            raise ApiError(400, f"Give the project folder as a full path, not {raw_project!r}.",
                           "bad_project")
        project = os.path.realpath(raw_project)
        if not os.path.isdir(project):
            raise ApiError(400, f"No such folder: {project}", "bad_project")
        dispatcher = _opt_str(body, "dispatcher")
        try:
            settings = load_settings(self.settings_file)
            config = settings.run_config(dispatcher)
            adapters = self._build(settings, config)
        except SettingsError as exc:
            raise ApiError(400, str(exc), "settings") from None
        in_repo = find_git_dirs(project) is not None
        blocked_by = None if in_repo else unrecognised_git(project)
        problem = snapshot_problem(project) if in_repo else None
        recorded, lines, escaped = recorded_request(request)
        levels = member_levels(config, adapters)
        usable = {}
        for m in config.members:
            usable[m.id] = [lv.value for lv in levels.get(m.id, ()) if lv.within(m.ceiling)]
        # The first message: "@name ..." starts the run as a direct
        # assignment of that member (DESIGN section 19); or it is a debate,
        # race or split.
        raw_review = body.get("review")
        if raw_review is not None and not isinstance(raw_review, (bool, str)):
            raise ApiError(400, "\"review\" must be true, false or a member id", "bad_review")
        try:
            review = validate_review_request(config, raw_review)
        except ProtocolError as exc:
            raise ApiError(400, str(exc), "bad_review") from None
        mode_name, mode_args = _mode_args(body)
        direct = mode = None
        try:
            if mode_name == "normal":
                if mode_args:
                    raise MessageError("Members, a comparer and parts go with a debate, race "
                                       "or split, not with a normal message.", "bad_request")
                direct = direct_target(request, config, levels, member=_opt_str(body, "member"),
                                       level=_opt_str(body, "level"), role=_opt_str(body, "role"))
            else:
                if _opt_str(body, "member") is not None:
                    raise MessageError(f"A {mode_name} takes its members from the ticks, not "
                                       "from @name; nothing was started.", "mode_with_name")
                if _opt_str(body, "role") is not None:
                    raise MessageError("A role only goes with a direct assignment (@name).",
                                       "role_without_member")
                # A run is started only in a repository (git init is part of
                # the start); its snapshot problem, if any, refuses the race.
                mode = mode_request(request, mode_name, config, levels,
                                    level=_opt_str(body, "level"),
                                    snapshot_problem=lambda: problem, **mode_args)
        except MessageError as exc:
            raise ApiError(400, str(exc), exc.code) from None
        record = None
        try:
            identity = identify(project, create=False)
            found = build_record(self.runs_dir, identity, settings.project_record_runs,
                                 kept_limit=settings.project_record_kept,
                                 kept_chars=settings.project_record_kept_chars)
            record = {"earlier_runs": len(found["runs"]) + len(found["older"]),
                      "by_id": bool(identity.id), "note": identity.note,
                      "kept": len(found.get("kept") or [])}
        except Exception as exc:  # the record is extra information; never fatal here
            record = {"error": f"{type(exc).__name__}: {exc}"}
        fingerprint_of = {
            "request": request, "project": project, "config": config.to_json(),
            "repo": in_repo, "settings": self.settings_file,
        }
        if direct is not None:  # unchanged for a request to the dispatcher
            fingerprint_of["direct"] = ([direct.member, direct.level.value, direct.role]
                                        if direct.role else [direct.member, direct.level.value])
        if mode is not None:
            fingerprint_of["mode"] = mode.to_json()
        if review is not None:
            fingerprint_of["review"] = review
        fingerprint = hashlib.sha256(json.dumps(
            fingerprint_of, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        return Prepared(request=request, project=project, settings=settings, config=config,
                        dispatcher_from_page=dispatcher is not None, in_repo=in_repo,
                        blocked_by=blocked_by, problem=problem, recorded=recorded, lines=lines,
                        escaped=escaped, usable=usable, record=record, fingerprint=fingerprint,
                        direct=direct, mode=mode, review=review)

    def _build(self, settings: Settings, config: RunConfig) -> Mapping[str, Adapter]:
        if self.factory is not None:
            return self.factory(settings, config.members)
        return settings.build_adapters(config.members)

    def preview(self, body: JsonDict) -> JsonDict:
        _fields(body, ("project", "request", "dispatcher", "member", "level", "role",
                       "review") + MODE_FIELDS)
        p = self._prepare(body)
        return self._preview_json(p)

    def _preview_json(self, p: Prepared) -> JsonDict:
        can_start = p.problem is None and (p.in_repo or p.blocked_by is None)
        direct_json = None
        if p.direct is not None:
            direct_json = {"member": p.direct.member, "level": p.direct.level.value}
            if p.direct.role:
                direct_json["role"] = p.direct.role
        return {
            "project": p.project,
            "request": {"recorded": p.recorded, "lines": p.lines, "escaped": p.escaped,
                        "redacted": REDACTED in p.recorded and REDACTED not in p.request},
            "settings_file": self.settings_file,
            "dispatcher": p.config.dispatcher,
            "dispatcher_from": "page" if p.dispatcher_from_page else "settings",
            "dispatchers": [m.id for m in p.config.members],
            "models": model_choices(p.config),
            "levels": p.usable,
            "git": {"repo": p.in_repo, "can_init": not p.in_repo and p.blocked_by is None,
                    "blocked_by": p.blocked_by, "problem": p.problem},
            "record": p.record,
            "direct": direct_json,
            "mode": None if p.mode is None else p.mode.to_json(),
            "review": p.review,
            "can_start": can_start,
            "confirm": p.fingerprint,
        }

    def start(self, body: JsonDict) -> JsonDict:
        """Start a run at once (the preview and its "confirm"
        fingerprint are no longer needed; a "confirm" sent anyway is
        ignored). ``git init`` runs only when the body asks for it with
        ``"init_git": true``. The old name "git_init" is no longer read: it
        is an unknown field like any other."""
        _fields(body, ("project", "request", "dispatcher", "member", "level", "role",
                       "review", "init_git", "confirm") + MODE_FIELDS)
        self._open()
        if "confirm" in body and not isinstance(body["confirm"], (str, type(None))):
            raise ApiError(400, "\"confirm\" must be a string (it is not needed any more)",
                           "bad_request")
        init_git = body.get("init_git", False)
        if not isinstance(init_git, bool):
            raise ApiError(400, "\"init_git\" must be true or false", "bad_request")
        p = self._prepare(body)
        if not p.in_repo:
            if p.blocked_by is not None:
                raise ApiError(409, f"{p.blocked_by} has a .git that CrewDesk does not "
                               "recognise as a git repository. Fix or remove it yourself; the "
                               "run was not started.", "unrecognised_git")
            if not init_git:
                raise ApiError(409, f"{p.project} is not inside a git repository. A run needs "
                               "one (CrewDesk records the folder there before every step that "
                               "may change files, so each step can be looked at and undone). "
                               "Confirm that git init may be run in this folder, then start "
                               "again; the run was not started.", "not_a_git_repo",
                               {"project": p.project})
            problem = run_git_init(p.project)
            if problem is not None:
                raise ApiError(400, f"{problem}. The run was not started.", "init_git_failed")
        problem = snapshot_problem(p.project)
        if problem is not None:
            raise ApiError(400, f"The project's git repository cannot be used for snapshots: "
                           f"{problem}. The run was not started.", "snapshots")
        handle = RunHandle("")
        adapters = {name: _Interruptible(a, handle)
                    for name, a in self._build(p.settings, p.config).items()}
        try:
            engine = Engine.start(self.runs_dir, p.request, p.config, adapters, p.project,
                                  record_runs=p.settings.project_record_runs,
                                  kept_limit=p.settings.project_record_kept,
                                  kept_chars=p.settings.project_record_kept_chars,
                                  on_record=self.notify, direct=p.direct, mode=p.mode,
                                  review=p.review)
        except EngineError as exc:  # checked again by the engine before anything is written
            raise ApiError(400, str(exc), "bad_message") from None
        run_id = engine.state.run_id
        assert run_id is not None
        lock = self._take(run_id)
        if lock is None:  # pragma: no cover - a brand-new run id
            raise _held_elsewhere(run_id, RunLock(self.runs_dir, run_id).holder())
        handle.run_id = run_id
        handle.lock = lock
        handle.engine = engine
        self._drive(handle)
        return {"run_id": run_id}

    # -- driving --------------------------------------------------------------------------

    def _open(self) -> None:
        if self.closing.is_set():
            raise ApiError(503, "the server is shutting down", "closing")

    def _drive(self, h: RunHandle) -> None:
        """Register a run this server now holds and let it go on."""
        with h.mutex:
            with self._lock:
                self.handles[h.run_id] = h
            self.errors.pop(h.run_id, None)
            self._probes.pop(h.run_id, None)
            self._advance(h)

    def _advance(self, h: RunHandle) -> None:
        """Let the run go on in its own thread until it waits, ends or is
        interrupted. Called with nothing else working on the run."""
        h.busy = True
        h.scope = StopScope()
        h.worker = threading.Thread(target=self._work, args=(h, h.scope),
                                    name=f"crewdesk-run-{h.run_id}", daemon=True)
        h.worker.start()
        self.notify()

    def _work(self, h: RunHandle, scope: StopScope) -> None:
        engine = h.engine
        assert engine is not None
        failure = None
        try:
            with scope:
                engine.advance()
        except RunInterrupted:
            pass
        except Exception as exc:  # recorded as the reason; the run stays resumable
            failure = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        with h.mutex:
            h.busy = False
            if failure is None and h.want == "stop" and engine.state.end is None:
                try:
                    engine.stop()
                except (EngineError, LogError) as exc:
                    failure = f"the run could not be stopped: {exc}"
            if failure is not None:
                self.errors[h.run_id] = failure
            if failure is not None or engine.state.end is not None or h.want == "shutdown":
                self._release(h)
            elif h.want is None and not self.closing.is_set() and engine.can_advance():
                # A message came in while the loop was about to wait (it is
                # recorded under the engine's lock, and ``message`` only
                # starts the run when it is not busy): go on with it.
                self._advance(h)
                return
        self.notify()

    def _release(self, h: RunHandle) -> None:
        with self._lock:
            if self.handles.get(h.run_id) is h:
                del self.handles[h.run_id]
        if h.lock is not None:
            h.lock.release()
        self._probes.pop(h.run_id, None)

    def _here(self, run_id: str) -> RunHandle:
        """The handle of a run this server drives, or a clear refusal."""
        self._open()
        path = self._log_path(run_id)
        with self._lock:
            h = self.handles.get(run_id)
        if h is not None:
            return h
        try:
            state = _replay(path)
        except (LogError, ProtocolError) as exc:
            raise ApiError(500, f"the log of run {run_id} cannot be read: {exc}",
                           "bad_log") from None
        if state.end is not None:
            raise ApiError(409, f"Run {run_id} has already {state.end['status']}; a finished "
                           "run is not reopened (start a new run in the same project).",
                           "ended")
        found = self.driver(run_id, False)
        if found["by"] == "elsewhere":
            raise _held_elsewhere(run_id, found.get("pid"))
        raise ApiError(409, f"Run {run_id} is not being driven by this page (it was started "
                       "from the command line, or the server was restarted). Resume it first.",
                       "not_here")

    def _idle(self, h: RunHandle, pause_id: str):
        """The engine of a run that waits for the user on ``pause_id``."""
        engine = h.engine
        assert engine is not None
        if h.busy:
            raise ApiError(409, "The run is working right now; wait until it asks you.",
                           "busy")
        pending = engine.state.pending
        if engine.state.end is not None:
            raise ApiError(409, f"Run {h.run_id} has already {engine.state.end['status']}.",
                           "ended")
        if pending is None or pending.id != pause_id:
            now = f" (it now waits on {pending.id})" if pending is not None else ""
            raise ApiError(409, f"Pause {pause_id} was already answered, perhaps in another "
                           f"tab or window{now}. Look at the run again.", "answered")
        return engine

    def answer(self, run_id: str, body: JsonDict) -> JsonDict:
        _fields(body, ("pause_id", "answers", "note", "continue"))
        pause_id = _str(body, "pause_id")
        answers = body.get("answers", {})
        if not isinstance(answers, dict):
            raise ApiError(400, "\"answers\" must be an object of question id -> answer",
                           "bad_request")
        note = _opt_str(body, "note")
        go_on = body.get("continue", True)
        if not isinstance(go_on, bool):
            raise ApiError(400, "\"continue\" must be true or false", "bad_request")
        h = self._here(run_id)
        with h.mutex:
            engine = self._idle(h, pause_id)
            pause = engine.state.pending
            assert pause is not None
            if pause.kind != PauseKind.QUESTION and pause.rule != Rule.UNANSWERED_QUESTION:
                raise ApiError(400, f"Pause {pause_id} asks no questions; reply to it instead.",
                               "not_questions")
            texts = []
            for qid, text in answers.items():
                q = engine.state.questions.get(qid)
                if q is None:
                    raise ApiError(400, f"there is no question {qid!r}", "bad_request")
                if not q.open:
                    raise ApiError(409, f"Question {qid} is already answered, perhaps in "
                                   "another tab or window.", "answered")
                if not isinstance(text, str) or not text.strip():
                    raise ApiError(400, f"the answer to {qid} is empty; leave a question out "
                                   "to answer it later", "bad_request")
                texts.append((qid, text.strip()))
            order = list(engine.state.questions)
            for qid, text in sorted(texts, key=lambda item: order.index(item[0])):
                engine.answer(qid, text)
            if go_on:
                engine.reply(Choice.CONTINUE, (note or "").strip() or None)
                self._after_reply(h)
            else:
                self.notify()
        return {"ok": True, "answered": [qid for qid, _ in texts], "continued": go_on}

    def reply(self, run_id: str, body: JsonDict) -> JsonDict:
        _fields(body, ("pause_id", "choice", "note", "value", "pick", "parts"))
        pause_id = _str(body, "pause_id")
        choice = _str(body, "choice")
        note = _opt_str(body, "note")
        value = body.get("value")
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise ApiError(400, "\"value\" must be a number", "bad_request")
        pick = _opt_str(body, "pick")
        parts = _parts(body) if body.get("parts") is not None else None
        h = self._here(run_id)
        with h.mutex:
            engine = self._idle(h, pause_id)
            try:
                engine.reply(choice, (note or "").strip() or None,
                             None if value is None else float(value), pick=pick, parts=parts)
            except EngineError as exc:
                raise ApiError(400, str(exc), "bad_reply") from None
            self._after_reply(h)
        return {"ok": True}

    def message(self, run_id: str, body: JsonDict) -> JsonDict:
        """The message box (DESIGN section 19). Checked completely before
        anything is written; never interrupts a running step."""
        _fields(body, ("text", "member", "level", "role") + MODE_FIELDS)
        text = _str(body, "text")
        member = _opt_str(body, "member")
        level = _opt_str(body, "level")
        role = _opt_str(body, "role")
        mode, mode_args = _mode_args(body)
        h = self._here(run_id)
        with h.mutex:
            engine = h.engine
            assert engine is not None
            if engine.state.end is not None:
                raise ApiError(409, f"Run {run_id} has already {engine.state.end['status']}; a "
                               "finished run is not reopened (start a new task in the same "
                               "project).", "ended")
            if h.want is not None:
                raise ApiError(409, f"Run {run_id} is being stopped; the message was not sent.",
                               "stopping")
            try:
                msg = engine.send_message(text, member, level, mode, role=role, **mode_args)
            except MessageError as exc:
                raise ApiError(400, str(exc), exc.code) from None
            except EngineError as exc:
                raise ApiError(409, str(exc), "ended") from None
            if not h.busy and engine.can_advance():
                self._advance(h)
            else:
                self.notify()
        out = {"ok": True, "message_id": msg.id, "to": msg.to, "level": msg.level}
        if msg.role:
            out["role"] = msg.role
        if msg.mode != "normal":
            out.update({"mode": msg.mode, "members": list(msg.members),
                        "comparer": msg.comparer, "split": msg.split})
        return out

    def _after_reply(self, h: RunHandle) -> None:
        """Under ``h.mutex``: go on, or let go of a run that has ended."""
        assert h.engine is not None
        if h.engine.state.end is not None:
            self._release(h)
            self.notify()
        else:
            self._advance(h)

    def stop(self, run_id: str, body: JsonDict) -> JsonDict:
        _fields(body, ())
        self._open()
        path = self._log_path(run_id)
        with self._lock:
            h = self.handles.get(run_id)
        if h is not None:
            with h.mutex:
                engine = h.engine
                assert engine is not None
                if h.busy:
                    h.want = "stop"
                    h.stop_flag.set()
                    scope = h.scope
                    if scope is not None:
                        threading.Thread(target=scope.stop, daemon=True).start()
                    self.notify()
                    return {"ok": True, "stopping": True}
                try:
                    engine.stop()
                except EngineError as exc:
                    raise ApiError(409, str(exc), "cannot_stop") from None
                self._release(h)
            self.notify()
            return {"ok": True, "stopping": False}
        state = _replay(path)
        if state.end is not None:
            raise ApiError(409, f"Run {run_id} has already {state.end['status']}.", "ended")
        if state.config is None:
            raise ApiError(400, f"Run {run_id} is not a dispatch run.", "not_dispatch")
        lock = self._take(run_id)
        if lock is None:
            raise _held_elsewhere(run_id, RunLock(self.runs_dir, run_id).holder())
        try:
            # As `crewdesk resume` then /stop: interrupted steps are closed first.
            engine = Engine.resume(path, {}, on_record=self.notify)
            engine.stop()
        except EngineError as exc:
            raise ApiError(409, str(exc), "cannot_stop") from None
        finally:
            lock.release()
            self._probes.pop(run_id, None)
        self.notify()
        return {"ok": True, "stopping": False}

    def resume(self, run_id: str, body: JsonDict) -> JsonDict:
        _fields(body, ())
        self._open()
        path = self._log_path(run_id)
        with self._lock:
            if run_id in self.handles:
                raise ApiError(409, f"Run {run_id} is already being driven by this page.",
                               "here")
        state = _replay(path)
        if state.end is not None:
            raise ApiError(409, f"Run {run_id} has already {state.end['status']}; a finished "
                           "run is not reopened (start a new run in the same project).",
                           "ended")
        if state.config is None:
            raise ApiError(400, f"Run {run_id} is not a dispatch run.", "not_dispatch")
        lock = self._take(run_id)
        if lock is None:
            raise _held_elsewhere(run_id, RunLock(self.runs_dir, run_id).holder())
        handle = RunHandle(run_id, lock)
        try:
            config = RunConfig.from_json(state.config)
            built = resume_adapters(self.settings_file, config, self.factory)
            adapters = {name: _Interruptible(a, handle) for name, a in built.items()}
            handle.engine = Engine.resume(path, adapters, on_record=self.notify)
        except (SettingsError, EngineError, LogError, ProtocolError) as exc:
            lock.release()
            raise ApiError(400, f"Run {run_id} cannot be resumed: {exc}", "cannot_resume") \
                from None
        except BaseException:
            lock.release()
            raise
        self._drive(handle)
        return {"ok": True}

    # -- shutting down --------------------------------------------------------------------

    def stop_server(self, body: JsonDict) -> JsonDict:
        """``POST /api/server/stop``: stop taking changes and
        interrupt the working runs as Ctrl-C would (they are not ended and
        can be resumed). The HTTP handler shuts the server down after
        sending this answer; ``serve`` then lets go of every run."""
        _fields(body, ())
        self._open()
        return {"stopping": True, "interrupted": self.interrupt_all()}

    def interrupt_all(self) -> List[str]:
        """Refuse further changes and interrupt every run that is working
        (it stays resumable). Returns the ids interrupted by this call. Safe
        to call again: a run already interrupted is not counted twice."""
        self.closing.set()
        self.notify()
        with self._lock:
            handles = list(self.handles.values())
        interrupted = []
        for h in handles:
            with h.mutex:
                if h.busy and h.want != "shutdown":
                    h.want = "shutdown"
                    h.stop_flag.set()
                    if h.scope is not None:
                        h.scope.stop()
                    interrupted.append(h.run_id)
        with self._lock:
            self.interrupted += [r for r in interrupted if r not in self.interrupted]
        return interrupted

    def shutdown(self, timeout: float = JOIN_TIMEOUT) -> List[str]:
        """Interrupt working runs (they stay resumable) and let go of every
        run. Returns the ids of the runs that were interrupted, also those
        ``stop_server`` interrupted before."""
        self.interrupt_all()
        with self._lock:
            handles = list(self.handles.values())
            interrupted = list(self.interrupted)
        deadline = time.monotonic() + timeout
        for h in handles:
            worker = h.worker
            if worker is not None and worker.is_alive():
                worker.join(max(0.0, deadline - time.monotonic()))
            if worker is None or not worker.is_alive():
                with h.mutex:
                    self._release(h)
        self.notify()
        return interrupted


def _replay(path: str) -> RunState:
    return replay(read_log(path).records)


def _adapter_info(settings: Settings) -> List[JsonDict]:
    """Each adapter the settings define or the members use: its type and
    settings, and for adapters that read a key from the environment the
    NAME of that variable and whether it is set. A key's value is never
    read into the answer (only whether the variable is empty)."""
    names = [spec.name for spec in settings.adapters]
    names += [m.adapter for m in settings.members if m.adapter not in names]
    out = []
    for name in dict.fromkeys(names):
        spec = settings.adapter_spec(name)
        if spec is None:
            continue
        key_env = spec.key_env
        if key_env is None:
            try:  # the adapter's own default (dsh-cli has one)
                key_env = getattr(build_adapter(spec), "key_env", None)
            except Exception:
                key_env = None
        out.append({"name": name, "type": spec.type,
                    "defined": any(s.name == name for s in settings.adapters),
                    "command": list(spec.command), "base_url": spec.base_url,
                    "model": spec.model, "efforts": list(spec.efforts), "key_env": key_env,
                    "key_set": bool(os.environ.get(key_env)) if key_env else None,
                    "used_by": [m.id for m in settings.members if m.adapter == name]})
    return out


def _held_elsewhere(run_id: str, pid: Optional[str]) -> ApiError:
    who = f" (pid {pid})" if pid else ""
    return ApiError(409, f"Run {run_id} is held by another CrewDesk process{who}, which is "
                    "running or resuming it, or undoing a step. The page shows it read-only; "
                    "wait for that process to let go of it (in a terminal, Ctrl-C at a pause "
                    "leaves the run paused).", "held")


# The fields of a debate, race or split in the message box and at the start.
MODE_FIELDS = ("mode", "members", "comparer", "split", "parts")


def _parts(body: JsonDict) -> List[JsonDict]:
    parts = body.get("parts")
    if not isinstance(parts, list) or not all(
            isinstance(x, dict) and set(x) <= {"member", "text"} for x in parts):
        raise ApiError(400, "\"parts\" must be a list of {\"member\", \"text\"}", "bad_parts")
    return parts


def _mode_args(body: JsonDict) -> Tuple[str, JsonDict]:
    """("normal" | "debate" | "race" | "split", the keyword arguments of
    ``send_message`` / ``mode_request`` given in the body). A "comparer" of
    null means nobody compares; left out, the default comparer."""
    mode = _opt_str(body, "mode") or "normal"
    out: JsonDict = {}
    if body.get("members") is not None:
        members = body["members"]
        if not isinstance(members, list) or not all(isinstance(x, str) for x in members):
            raise ApiError(400, "\"members\" must be a list of member ids", "bad_request")
        out["members"] = members
    if "comparer" in body:
        comparer = body["comparer"]
        if comparer is not None and not isinstance(comparer, str):
            raise ApiError(400, "\"comparer\" must be a member id or null", "bad_request")
        out["comparer"] = comparer
    if body.get("split") is not None:
        out["split"] = _opt_str(body, "split")
    if body.get("parts") is not None:
        out["parts"] = _parts(body)
    return mode, out


def _fields(body: JsonDict, allowed) -> None:
    unknown = sorted(set(body) - set(allowed))
    if unknown:
        raise ApiError(400, "unknown field(s): " + ", ".join(unknown), "bad_request")


def _str(body: JsonDict, key: str, allow_empty: bool = False) -> str:
    value = body.get(key)
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ApiError(400, f"\"{key}\" must be a non-empty string", "bad_request")
    return value


def _bool(body: JsonDict, key: str) -> bool:
    value = body.get(key, False)
    if not isinstance(value, bool):
        raise ApiError(400, f"\"{key}\" must be true or false", "bad_request")
    return value


def _opt_str(body: JsonDict, key: str) -> Optional[str]:
    value = body.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ApiError(400, f"\"{key}\" must be a string", "bad_request")
    return value


# ---------------------------------------------------------------------------
# HTTP


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(scrub(obj), ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


_GET_ROUTES = {
    ("session",): "session",
    ("settings",): "settings",
    ("settings", "file"): "settings_file_view",
    ("check",): "check",
    ("models",): "models",
    ("runs",): "runs",
    ("runs", "*"): "run",
    ("runs", "*", "events"): "events",
    ("runs", "*", "changes"): "changes",
    ("runs", "*", "diff"): "diff",
    ("runs", "*", "cost"): "cost",
    ("runs", "*", "kept"): "kept",
    ("groups",): "groups_view",
}
_POST_ROUTES = {
    ("preview",): "preview",
    ("runs",): "start",
    ("settings", "preview"): "settings_preview",
    ("settings", "save"): "settings_save",
    ("settings", "init"): "settings_init",
    ("models", "refresh"): "models_refresh",
    ("server", "stop"): "stop_server",
    ("runs", "*", "answer"): "answer",
    ("runs", "*", "reply"): "reply",
    ("runs", "*", "stop"): "stop",
    ("runs", "*", "resume"): "resume",
    ("runs", "*", "message"): "message",
    ("runs", "*", "undo"): "undo",
    ("runs", "*", "snapshots", "remove"): "remove_snapshot_refs",
    ("folders",): "create_folder",
    ("folders", "*", "rename"): "rename_folder",
    ("folders", "*", "delete"): "delete_folder",
    ("projects", "move"): "move_project",
    ("runs", "*", "name"): "name_run",
    ("runs", "*", "keep"): "keep",
    ("runs", "*", "kept", "remove"): "remove_kept",
}


def _route(parts: Tuple[str, ...], routes: Mapping[Tuple[str, ...], str]
           ) -> Optional[Tuple[str, Optional[str]]]:
    for pattern, name in routes.items():
        if len(pattern) != len(parts):
            continue
        run_id = None
        for want, got in zip(pattern, parts):
            if want == "*":
                run_id = got
            elif want != got:
                break
        else:
            return name, run_id
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "crewdesk"
    sys_version = ""
    timeout = 60

    server: "CrewdeskServer"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass  # no request log (and the token is never in a URL anyway)

    # -- responses -------------------------------------------------------------------------

    def _headers(self, status: int, ctype: str, length: Optional[int], cache: str,
                 extra: Tuple[Tuple[str, str], ...] = ()) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache)
        for name, value in SECURITY_HEADERS + extra:
            self.send_header(name, value)
        self.end_headers()

    def _send_json(self, status: int, obj: Any,
                   extra: Tuple[Tuple[str, str], ...] = ()) -> None:
        body = _json_bytes(obj)
        self._headers(status, "application/json; charset=utf-8", len(body), "no-store", extra)
        self.wfile.write(body)

    def _error(self, exc: ApiError) -> None:
        obj = {"error": exc.message, "code": exc.code}
        obj.update(exc.extra)
        self._send_json(exc.status, obj, (("Allow", exc.allow),) if exc.allow else ())

    # -- checks ----------------------------------------------------------------------------

    def _host(self) -> str:
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self.server.allowed_hosts:
            raise ApiError(403, "This server only answers requests addressed to "
                           f"{HOST}:{self.server.port} or localhost:{self.server.port}.",
                           "bad_host")
        return host

    def _token(self) -> None:
        given = self.headers.get(TOKEN_HEADER) or ""
        if not hmac.compare_digest(given.encode("utf-8", "replace"),
                                   self.server.token.encode("utf-8")):
            raise ApiError(401, "Missing or wrong key. Open the address that `crewdesk serve` "
                           "printed when it started (the key changes at every start).",
                           "token")

    def _origin(self, host: str, state_change: bool) -> None:
        origin = self.headers.get("Origin")
        if state_change and origin is None:
            raise ApiError(403, "A change must come from the CrewDesk page (no Origin).",
                           "bad_origin")
        if origin is not None and origin.strip().lower() != "http://" + host:
            raise ApiError(403, "Requests from other sites are refused.", "bad_origin")
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ("same-origin", "none"):
            raise ApiError(403, "Requests from other sites are refused.", "bad_origin")

    def _body(self) -> JsonDict:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(415, "Send the request as JSON (Content-Type: application/json).",
                           "bad_type")
        if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length") is None:
            raise ApiError(411, "Send a Content-Length.", "no_length")
        try:
            length = int(self.headers["Content-Length"])
        except ValueError:
            raise ApiError(400, "Bad Content-Length.", "bad_request") from None
        if length < 0:
            raise ApiError(400, "Bad Content-Length.", "bad_request")
        if length > MAX_BODY:
            raise ApiError(413, f"The request is larger than {MAX_BODY} bytes.", "too_large")
        self._body_read = True
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ApiError(400, "The request body ended early.", "bad_request")
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "The request body is not valid JSON.", "bad_json") from None
        if not isinstance(obj, dict):
            raise ApiError(400, "The request body must be a JSON object.", "bad_json")
        return obj

    def _drain(self) -> None:
        """Read a body that is refused unread. Closing the connection with
        unread data resets it (on Windows at once), and the client would see a
        broken connection instead of the answer. Bodies over _DRAIN_LIMIT
        are not read; the connection closes anyway."""
        if self._body_read:
            return
        self._body_read = True
        try:
            remaining = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        if remaining > _DRAIN_LIMIT or self.headers.get("Transfer-Encoding"):
            return
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)

    # -- methods ---------------------------------------------------------------------------

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _not_allowed(self) -> None:
        self._handle(self.command)

    do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _not_allowed

    def _handle(self, method: str) -> None:
        self._body_read = False
        try:
            try:
                host = self._host()
                # The request target is a path (never a full URL or "//host/...").
                path, _, query = self.path.split("#", 1)[0].partition("?")
                if path == "/api" or path.startswith("/api/"):
                    self._api(method, host, path, query)
                else:
                    self._static(method, path)
            except ApiError as exc:
                self._drain()
                self._error(exc)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                raise  # the client went away (a closed page or stream): nothing to answer
            except Exception as exc:
                traceback.print_exc()
                self._drain()
                self._error(ApiError(500, f"internal error: {type(exc).__name__}: {exc}",
                                     "internal"))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _static(self, method: str, path: str) -> None:
        if method != "GET":
            raise ApiError(405, "Only GET is allowed here.", "method", allow="GET")
        name = "index.html" if path == "/" else path[1:]
        if not _STATIC_NAME.match(name):
            raise ApiError(404, "Not found.", "not_found")
        try:
            names = os.listdir(WEB_DIR)
        except OSError:
            self._send_stale(name)
            return
        if name not in names:
            if not _assets_ok():
                self._send_stale(name)
                return
            raise ApiError(404, "Not found.", "not_found")
        full = os.path.join(WEB_DIR, name)
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            self._send_stale(name)
            return
        self._headers(200, _CONTENT_TYPES[name.rsplit(".", 1)[1]], len(body), "no-cache")
        self.wfile.write(body)

    def _send_stale(self, name: str) -> None:
        if name == "index.html" or name.endswith(".html"):
            self._headers(503, "text/html; charset=utf-8", len(_STALE_HTML), "no-store")
            self.wfile.write(_STALE_HTML)
        else:
            body = _STALE_TEXT.encode("utf-8")
            self._headers(503, "text/plain; charset=utf-8", len(body), "no-store")
            self.wfile.write(body)

    def _api(self, method: str, host: str, path: str, query: str) -> None:
        parts = tuple(path.split("/")[2:])
        get_route = _route(parts, _GET_ROUTES)
        post_route = _route(parts, _POST_ROUTES)
        self._token()
        if get_route is None and post_route is None:
            raise ApiError(404, f"no API {path}", "not_found")
        route = {"GET": get_route, "POST": post_route}.get(method)
        if route is None:
            allow = ", ".join(m for m, r in (("GET", get_route), ("POST", post_route)) if r)
            raise ApiError(405, f"{method} is not allowed here (allowed: {allow}).", "method",
                           allow=allow)
        self._origin(host, method == "POST")
        if method == "GET" and get_route is not None:
            name, run_id = get_route
            self._query = query
            self._get(name, run_id, parse_qs(query))
            return
        if method == "POST" and post_route is not None:
            name, run_id = post_route
            body = self._body()
            service = self.server.service
            if name == "start":
                self._send_json(201, service.start(body))
            elif name == "stop_server":
                self._send_json(200, service.stop_server(body))
                self.wfile.flush()
                # The answer is sent; now end serve_forever (``serve`` then
                # lets go of every run). shutdown() blocks until the loop has
                # returned, so it gets a thread of its own.
                threading.Thread(target=self.server.shutdown, name="crewdesk-stop",
                                 daemon=True).start()
            elif run_id is None:
                self._send_json(200, getattr(service, name)(body))
            else:
                self._send_json(200, getattr(service, name)(run_id, body))

    def _get(self, name: str, run_id: Optional[str], query: Mapping[str, List[str]]) -> None:
        service = self.server.service
        after = _after(query, self.headers.get("Last-Event-ID"))
        if name == "session":
            self._send_json(200, service.session())
        elif name == "settings":
            self._send_json(200, service.settings())
        elif name == "check":
            self._send_json(200, service.check(check_mode(self._query)))
        elif name == "runs":
            self._send_json(200, service.runs())
        elif name == "settings_file_view":
            self._send_json(200, service.settings_file_view())
        elif name == "groups_view":
            self._send_json(200, service.groups_view())
        elif name == "models":
            adapters = query.get("adapter")
            self._send_json(200, service.models(adapters[0] if adapters else None))
        elif name == "run":
            assert run_id is not None
            self._send_json(200, service.run(run_id, after))
        elif name == "diff":
            assert run_id is not None
            steps = query.get("step") or [""]
            self._send_json(200, service.diff(run_id, steps[0]))
        elif name in ("changes", "cost"):
            assert run_id is not None
            self._send_json(200, getattr(service, name)(run_id))
        elif name == "kept":
            assert run_id is not None
            self._send_json(200, service.kept(run_id, query))
        else:
            assert run_id is not None
            self._events(run_id, after)

    def _events(self, run_id: str, after: int) -> None:
        """The run as server-sent events: ``record`` (id = seq) for each
        record after ``after``, ``state`` whenever the state or who drives
        the run changes, ``end`` once the run has ended and this server has
        let go of it (then the stream closes), ``problem`` if the log cannot
        be read."""
        service = self.server.service
        path = service._log_path(run_id)
        self._headers(200, "text/event-stream; charset=utf-8", None, "no-store",
                      (("X-Accel-Buffering", "no"),))
        follower = LogFollower(path)
        replayer = Replayer()
        last_state = None
        last_write = time.monotonic()
        seen = service.version
        settle_until: Optional[float] = None
        run_levels: Optional[Dict[str, List[str]]] = None
        levels_for_config: Optional[JsonDict] = None
        while not service.closing.is_set():
            out = []
            try:
                for record in follower.poll():
                    item = replayer.apply(record)
                    if record.seq > after:
                        out.append(_sse("record", item, record.seq))
            except (LogError, ProtocolError) as exc:
                self.wfile.write(_sse("problem", {"error": str(exc)}))
                return
            ended = replayer.state.end is not None
            driver = service.driver(run_id, ended)
            # The run's thread writes the end, then lets go of the run: until
            # then it still says "here" (and may say "busy"). The last state
            # waits for that (END_SETTLE at most), or the page would keep
            # showing a run that works after it has ended.
            if ended and settle_until is None:
                settle_until = time.monotonic() + END_SETTLE
            settled = (not ended or driver.get("by") != "here"
                       or time.monotonic() >= (settle_until or 0))
            if replayer.state.config is not None and levels_for_config is not replayer.state.config:
                run_levels = service._run_levels(replayer.state.config)
                levels_for_config = replayer.state.config
            state = replayer.state_json(driver, levels=run_levels)
            if state != last_state:
                out.append(_sse("state", state))
                last_state = state
            ended = ended and settled
            if ended:
                out.append(_sse("end", {"status": replayer.state.end["status"]}))
            now = time.monotonic()
            if not out and now - last_write >= KEEPALIVE:
                out.append(b": keepalive\n\n")
            if out:
                self.wfile.write(b"".join(out))
                last_write = now
            if ended:
                return
            seen = service.wait_for_change(seen)


def _after(query: Mapping[str, List[str]], last_event_id: Optional[str]) -> int:
    raw = (query.get("after") or [last_event_id or "0"])[0]
    try:
        value = int(raw)
    except ValueError:
        raise ApiError(400, "\"after\" must be a whole number", "bad_request") from None
    if value < 0:
        raise ApiError(400, "\"after\" must not be negative", "bad_request")
    return value


def check_mode(query: str) -> str:
    """The mode ``GET /api/check`` asks for: at most one of ``auto=1``,
    ``fresh=1``, ``cached=1``; none means "fresh". Any other value of these
    (``auto=0``, ``auto=yes``, ``auto=``, given twice) is 400 ``bad_mode``
    rather than a check nobody asked for. Other parameters are ignored, as
    elsewhere."""
    asked = parse_qs(query, keep_blank_values=True)
    modes = [m for m in CHECK_MODES if m in asked]
    if len(modes) > 1 or any(asked[m] != ["1"] for m in modes):
        raise ApiError(400, "ask for at most one of " + ", ".join(m + "=1" for m in CHECK_MODES),
                       "bad_mode")
    return modes[0] if modes else "fresh"


def _sse(event: str, obj: Any, event_id: Optional[int] = None) -> bytes:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return (head + f"event: {event}\ndata: ").encode("utf-8") + _json_bytes(obj) + b"\n\n"


class CrewdeskServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR would let a second server take a port in use;
    # SO_EXCLUSIVEADDRUSE (below) makes that an error instead.
    allow_reuse_address = os.name != "nt"

    def __init__(self, service: Service, port: int, token: str) -> None:
        self.service = service
        self.token = token
        super().__init__((HOST, port), Handler)
        self.port = self.server_address[1]
        self.allowed_hosts = {f"{HOST}:{self.port}", f"localhost:{self.port}"}

    def server_bind(self) -> None:
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Not HTTPServer.server_bind: it looks the host name up, which can be slow.
        socketserver.TCPServer.server_bind(self)
        self.server_name = HOST
        self.server_port = self.server_address[1]


def make_server(service: Service, port: int, token: str) -> CrewdeskServer:
    """Listen on 127.0.0.1:``port`` (0: any free port, for tests)."""
    try:
        return CrewdeskServer(service, port, token)
    except OSError as exc:
        code = getattr(exc, "winerror", None) or exc.errno
        if code in (errno.EADDRINUSE, 10048):
            raise ServeError(f"port {port} on {HOST} is already in use (perhaps crewdesk serve is "
                             "already running, or another program uses it). Stop that program, "
                             "or choose another port with --port.") from None
        raise ServeError(f"cannot listen on {HOST}:{port}: {exc.strerror or exc}. Choose another "
                         "port with --port.") from None


def _launcher_token() -> Optional[str]:
    """A token the Windows launcher made for this start, taken out of the
    environment so that no member ever sees it."""
    value = os.environ.pop(TOKEN_ENV, None)
    if value is None:
        return None
    if not _TOKEN_SHAPE.match(value):
        raise ServeError(f"{TOKEN_ENV} must be 32 to 128 letters, digits, '-' or '_'")
    return value


def _in_wsl() -> bool:
    try:
        with open("/proc/sys/kernel/osrelease", encoding="ascii", errors="replace") as f:
            return "microsoft" in f.read().lower()
    except OSError:
        return False


def open_browser(url: str) -> Optional[str]:
    """Try to open ``url`` in a browser without blocking and without
    failing. Returns why it was not tried, or None."""
    try:
        if sys.platform.startswith("linux"):
            if _in_wsl():
                return ("in WSL the page opens in your Windows browser: open the address there "
                        "(the Windows launcher does it for you)")
            if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                return "no graphical session"
            opener = shutil.which("xdg-open")
            if opener is None:
                return "xdg-open is not installed"
            subprocess.Popen([opener, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return None
        import webbrowser
        if not webbrowser.open(url):
            return "no browser was found"
        return None
    except Exception as exc:  # opening a browser must never stop the server
        return f"{type(exc).__name__}: {exc}"


def serve(home: str, settings_file: str, port: int = DEFAULT_PORT, *, browser: bool = True,
          out: Optional[TextIO] = None, adapter_factory: Optional[AdapterFactory] = None,
          on_ready: Optional[Callable[[CrewdeskServer], None]] = None) -> int:
    """``crewdesk serve``: serve until Ctrl-C or SIGTERM, then let go of every
    run (a working one is interrupted and stays resumable). ``on_ready`` is
    for demos and tests: it gets the listening server."""
    out = out or sys.stdout

    def say(text: str) -> None:
        out.write(text + "\n")
        out.flush()

    handed = _launcher_token()
    token = handed or secrets.token_urlsafe(32)
    service = Service(home, settings_file, adapter_factory)
    httpd = make_server(service, port, token)
    url = f"http://{HOST}:{httpd.port}/#token={token}"
    say(f"crewdesk serve: data folder {home}; settings {settings_file}")
    if handed:
        # The launcher's output goes to serve.log: a key it handed over is
        # never printed (the launcher opens the page with it).
        say(f"Listening on http://{HOST}:{httpd.port}/ (only this computer can connect). The "
            f"key came from the launcher ({TOKEN_ENV}) and is not printed; the launcher opens "
            "the page with it.")
    else:
        say(f"Open {url} in your browser (only this computer can connect; Ctrl-C stops the "
            "server).")
    if browser:
        why = open_browser(url)
        if why is not None:
            say(f"(No browser was opened: {why}.)")
    if on_ready is not None:
        on_ready(httpd)

    def terminate(signum, frame):
        raise KeyboardInterrupt

    previous = None
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        previous = signal.signal(signal.SIGTERM, terminate)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        say("Stopping...")
        interrupted = service.shutdown()
        httpd.server_close()
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
    for run_id in interrupted:
        say(f"Run {run_id} was interrupted in the middle of its work; resume it from the page "
            f"after the next start, or with: crewdesk resume {run_id}")
    say("Stopped.")
    return 0


__all__ = ["ApiError", "CrewdeskServer", "DEFAULT_PORT", "Handler", "LogFollower", "Replayer",
           "RunInterrupted", "ServeError", "ServerShuttingDown", "Service", "StopRequested",
           "TOKEN_ENV", "TOKEN_HEADER", "make_server", "open_browser", "record_view", "serve",
           "state_json"]
