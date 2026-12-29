"""The local web service (`crewdesk serve`) over real HTTP on 127.0.0.1.

Every test runs a real server on an ephemeral port with scripted members;
nothing real is started."""

import io
import json
import os
import re
import socket
import threading
import time
import unittest
from unittest import mock

from crewdesk import cli, server
from crewdesk.engine.log import read_log, replay
from crewdesk.engine.runlock import RunLock
from crewdesk.protocol import Level
from crewdesk.server import MAX_BODY, ServeError, Service, make_server
from fake_clis.adapter import FakeCliAdapter
from fake_clis.scripted import ScriptedDispatcher, ScriptedMember
from loop_support import ask, assign, finish
from server_support import TEST_TOKEN, Client, Served
from support import TempDirTestCase
from test_gitsafe import GIT, git

SETTINGS = {
    "version": 1,
    "dispatcher": "lead",
    "members": [
        {"id": "lead", "adapter": "lead-tool", "ceiling": "read", "billing": "subscription",
         "vendor": "acme", "model": "lead-small"},
        {"id": "ann", "adapter": "ann-tool", "ceiling": "edit", "billing": "api",
         "vendor": "acme"},
        {"id": "cat", "adapter": "cat-tool", "ceiling": "read", "billing": "api",
         "vendor": "core"},
    ],
    # Replaced by scripted adapters through the factory; never started.
    "adapters": {name: {"type": "claude-cli", "command": ["unused"]}
                 for name in ("lead-tool", "ann-tool", "cat-tool")},
}

THREE_QUESTIONS = {
    "action": "ask_user", "say": "three things first",
    "questions": [
        {"question": "中文还是英文？", "options": ["中文", "English"], "why": "the user decides"},
        {"question": "要不要测试？", "options": ["要", "不要"]},
        {"question": "文件名叫什么？"},
    ],
}

GET_ROUTES = ["/api/session", "/api/settings", "/api/check", "/api/runs", "/api/runs/{run}",
              "/api/runs/{run}/events"]
POST_ROUTES = ["/api/preview", "/api/runs", "/api/runs/{run}/answer", "/api/runs/{run}/reply",
               "/api/runs/{run}/stop", "/api/runs/{run}/resume", "/api/runs/{run}/message"]


class ServerTestCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        if GIT is None:
            self.skipTest("git is not installed (a run needs a git repository)")
        git(self.workdir, "init", "-q")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.settings_file = os.path.join(self.home, "settings.json")
        self.write_settings(SETTINGS)
        self.dispatcher = ScriptedDispatcher()
        self.members = {"ann-tool": ScriptedMember(write=True, files=("app.py",)),
                        "cat-tool": ScriptedMember(files=())}
        self.served = self.serve()

    def write_settings(self, settings):
        with open(self.settings_file, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False)

    def factory(self, settings, members):
        out = {"lead-tool": self.dispatcher}
        out.update(self.members)
        return out

    def serve(self) -> Served:
        served = Served(self.home, self.settings_file, self.factory)
        self.addCleanup(served.close)
        return served

    @property
    def c(self) -> Client:
        return self.served.client

    def start(self, *replies, request="写一个统计字数的小工具", project=None):
        # Straight to the start: no preview or fingerprint needed.
        self.dispatcher.add(*replies)
        body = {"project": project or self.workdir, "request": request}
        status, started = self.c.post("/api/runs", body)
        self.assertEqual(status, 201, started)
        return started["run_id"]

    def log_path(self, run_id):
        return os.path.join(self.home, "runs", run_id + ".jsonl")

    def assert_refused(self, response, status, code, text=None):
        got, data = response
        self.assertEqual(got, status, data)
        self.assertEqual(data["code"], code, data)
        if text is not None:
            self.assertIn(text, data["error"])


# ---------------------------------------------------------------------------
# Who may talk to the server, and how


class AccessTest(ServerTestCase):
    def test_every_api_route_and_the_stream_need_the_token(self):
        run_id = self.start(THREE_QUESTIONS)
        self.c.wait_pause(run_id)
        paths = [(m, p.format(run=run_id)) for m, routes in (("GET", GET_ROUTES),
                                                             ("POST", POST_ROUTES))
                 for p in routes] + [("GET", "/api/nothing-here"), ("GET", "/api")]
        for method, path in paths:
            for token in (False, "wrong-" + TEST_TOKEN[6:], TEST_TOKEN + "x", ""):
                with self.subTest(method=method, path=path, token=token):
                    status, headers, body = self.c.raw(method, path, b"{}" if method == "POST"
                                                       else None, token=token,
                                                       headers={"Content-Type": "application/json"})
                    self.assertEqual(status, 401, body)
                    self.assertEqual(json.loads(body)["code"], "token")
        status, events = self.c.events(run_id, 0, seconds=2, token=False)
        self.assertEqual(status, 401)
        self.assertEqual(events, [])
        # With the token the same reads work.
        for path in GET_ROUTES[:-1]:
            self.assertEqual(self.c.get(path.format(run=run_id))[0], 200, path)
        self.assertEqual(self.c.events(run_id, 0, seconds=1)[0], 200)

    def test_static_files_need_no_token_and_have_strict_headers(self):
        for path, ctype in (("/", "text/html"), ("/index.html", "text/html"),
                            ("/app.js", "text/javascript"), ("/i18n.js", "text/javascript"),
                            ("/style.css", "text/css"), ("/favicon.svg", "image/svg+xml"),
                            ("/favicon.png", "image/png")):
            with self.subTest(path=path):
                status, headers, body = self.c.raw("GET", path, token=False, origin=False)
                self.assertEqual(status, 200)
                self.assertTrue(headers["content-type"].startswith(ctype), headers)
                csp = headers["content-security-policy"]
                self.assertIn("default-src 'none'", csp)
                self.assertIn("script-src 'self'", csp)
                self.assertNotIn("unsafe-inline", csp)
                self.assertEqual(headers["x-content-type-options"], "nosniff")
                self.assertEqual(headers["referrer-policy"], "no-referrer")
                self.assertNotIn("access-control-allow-origin", headers)
        status, headers, _ = self.c.raw("GET", "/api/session", origin=False)
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertNotIn("access-control-allow-origin", headers)

    def test_the_page_loads_nothing_from_elsewhere_and_has_no_inline_script(self):
        web = os.path.join(os.path.dirname(server.__file__), "web")
        for name in os.listdir(web):
            path = os.path.join(web, name)
            if name.endswith(".png"):
                with open(path, "rb") as f:
                    self.assertTrue(f.read(8) == b"\x89PNG\r\n\x1a\n", name)
                continue
            with open(path, encoding="utf-8") as f:
                text = f.read()
            with self.subTest(name=name):
                self.assertNotRegex(text, r"(?i)\b(?:src|href)\s*=\s*[\"']?(?:https?:)?//")
                self.assertNotRegex(text, r"(?i)@import|url\(\s*[\"']?(?:https?:)?//")
                self.assertNotRegex(text, r"\beval\s*\(|new Function\s*\(|innerHTML\s*=|"
                                          r"insertAdjacentHTML|document\.write")
                if name.endswith(".html"):
                    self.assertNotRegex(text, r"<script(?![^>]*\bsrc=)[^>]*>")
                    self.assertNotRegex(text, r"\son[a-z]+\s*=")

    def test_no_path_outside_the_web_folder_is_served(self):
        for path in ("/../server.py", "/%2e%2e/server.py", "/..%2fserver.py", "/..\\server.py",
                     "/server.py", "/__init__.py", "/web/app.js", "/app.js/", "//evil.example/x",
                     "/./app.js", "/APP.JS", "/app.js%00.css", "/.hidden.js", "/nothing.js",
                     "/C:/Windows/win.ini", "/etc/passwd", "/app.py"):
            with self.subTest(path=path):
                status, _, body = self.c.raw("GET", path, token=False, origin=False)
                self.assertEqual(status, 404, body)
        self.assertEqual(self.c.raw("GET", "/app.js?v=1", token=False, origin=False)[0], 200)

    def test_wrong_host_is_refused(self):
        port = self.served.port
        for host in ("evil.example", f"evil.example:{port}", f"127.0.0.1:{port + 1}",
                     "127.0.0.1", f"0.0.0.0:{port}", f"[::1]:{port}", ""):
            for path in ("/", "/api/session"):
                with self.subTest(host=host, path=path):
                    status, _, body = self.c.raw("GET", path, host_header=host or " ",
                                                 origin=False)
                    self.assertEqual(status, 403, body)
                    self.assertEqual(json.loads(body)["code"], "bad_host")
        for host in (f"localhost:{port}", f"LOCALHOST:{port}", f"127.0.0.1:{port}"):
            self.assertEqual(self.c.raw("GET", "/api/session", host_header=host,
                                        origin=False)[0], 200, host)

    def test_changes_need_this_origin(self):
        port = self.served.port
        body = {"project": self.workdir, "request": "x"}
        for origin in (False, "http://evil.example", f"http://evil.example:{port}", "null",
                       f"https://127.0.0.1:{port}", f"http://127.0.0.1:{port + 1}",
                       f"http://localhost:{port}"):  # the Host says 127.0.0.1
            with self.subTest(origin=origin):
                self.assert_refused(self.c.post("/api/preview", body, origin=origin), 403,
                                    "bad_origin")
        self.assert_refused(self.c.post("/api/preview", body,
                                        headers={"Sec-Fetch-Site": "cross-site"}),
                            403, "bad_origin")
        self.assert_refused(self.c.get("/api/runs", origin="http://evil.example"), 403,
                            "bad_origin")
        # The page as opened through localhost works as well.
        status, _, _ = self.c.raw("POST", "/api/preview", json.dumps(body).encode(),
                                  headers={"Content-Type": "application/json"},
                                  host_header=f"localhost:{port}",
                                  origin=f"http://localhost:{port}")
        self.assertEqual(status, 200)
        self.assertEqual(self.c.post("/api/preview", body,
                                     headers={"Sec-Fetch-Site": "same-origin"})[0], 200)
        self.assertFalse(os.path.isdir(os.path.join(self.home, "runs")))

    def test_only_post_changes_anything(self):
        for method, path, allow in (("GET", "/api/preview", "POST"),
                                    ("GET", "/api/runs/x/answer", "POST"),
                                    ("GET", "/api/runs/x/stop", "POST"),
                                    ("POST", "/api/session", "GET"),
                                    ("POST", "/api/runs/x/events", "GET"),
                                    ("PUT", "/api/runs", "GET, POST"),
                                    ("DELETE", "/api/runs/x", "GET"),
                                    ("PATCH", "/api/runs/x/reply", "POST"),
                                    ("OPTIONS", "/api/runs", "GET, POST")):
            with self.subTest(method=method, path=path):
                status, headers, body = self.c.raw(method, path, b"{}" if method != "GET"
                                                   else None,
                                                   headers={"Content-Type": "application/json"})
                self.assertEqual(status, 405, body)
                self.assertEqual(headers["allow"], allow)
        for method in ("POST", "PUT", "DELETE"):
            status, headers, _ = self.c.raw(method, "/app.js", b"{}", token=False)
            self.assertEqual((status, headers["allow"]), (405, "GET"))
        self.assertEqual(self.c.raw("HEAD", "/api/runs")[0], 405)

    def test_bodies_must_be_small_json_objects(self):
        def post(data, ctype="application/json", **kw):
            status, _, body = self.c.raw("POST", "/api/preview", data,
                                         headers={"Content-Type": ctype, **kw.pop("headers", {})},
                                         **kw)
            return status, json.loads(body)

        self.assert_refused(post(b'{"request": "x"}', "text/plain"), 415, "bad_type")
        self.assert_refused(post(b'{"request": "x"}', "application/x-www-form-urlencoded"),
                            415, "bad_type")
        self.assert_refused(post(None), 411, "no_length")
        self.assert_refused(post(b"{not json"), 400, "bad_json")
        self.assert_refused(post(b"\xff\xfe"), 400, "bad_json")
        self.assert_refused(post(b"[1, 2]"), 400, "bad_json")
        self.assert_refused(post(b'"text"'), 400, "bad_json")
        self.assert_refused(post(b"x" * (MAX_BODY + 1)), 413, "too_large")
        self.assert_refused(post(b"{}", headers={"Content-Length": "-1"}), 400, "bad_request")
        self.assert_refused(post(json.dumps({"project": self.workdir, "request": "x",
                                             "extra": 1}).encode()), 400, "bad_request",
                            "extra")
        self.assert_refused(post(json.dumps({"project": "relative/path",
                                             "request": "x"}).encode()), 400, "bad_project")
        self.assert_refused(post(json.dumps({"project": self.workdir,
                                             "request": " \n"}).encode()), 400, "no_request")
        # The connection is still usable after a refused large body.
        self.assertEqual(post(json.dumps({"project": self.workdir,
                                          "request": "x"}).encode())[0], 200)
        self.assertFalse(os.path.isdir(os.path.join(self.home, "runs")))

    def test_unknown_runs_and_bad_ids(self):
        for run_id in ("nope", "..", "a%2Fb", "x" * 300):
            with self.subTest(run_id=run_id):
                self.assert_refused(self.c.get(f"/api/runs/{run_id}"), 404, "no_run")
                self.assert_refused(self.c.post(f"/api/runs/{run_id}/stop", {}), 404, "no_run")
        self.assert_refused(self.c.get("/api/runs/nope/events"), 404, "no_run")

    def test_no_key_value_in_any_response(self):
        secret = "sekrit-0123456789-abcdef"
        with mock.patch.dict(os.environ, {"FAKE_API_KEY": secret}):
            settings = json.loads(json.dumps(SETTINGS))
            settings["members"][1]["strengths"] = f"knows {secret}"
            self.write_settings(settings)
            self.members["ann-tool"] = ScriptedMember(write=True, reply=f"used {secret}")
            bodies = []

            def keep(response):
                bodies.append(json.dumps(response[1], ensure_ascii=False))
                return response

            status, preview = keep(self.c.post("/api/preview", {
                "project": self.workdir, "request": f"use the key {secret} please"}))
            self.assertTrue(preview["request"]["redacted"])
            self.dispatcher.add(assign("ann", "edit", "write"), finish())
            run_id = keep(self.c.post("/api/runs", {
                "project": self.workdir, "request": f"use the key {secret} please",
                "confirm": preview["confirm"]}))[1]["run_id"]
            state = self.c.wait_pause(run_id)
            keep(self.c.post(f"/api/runs/{run_id}/reply", {"pause_id": state["pending"]["id"],
                                                          "choice": "approve"}))
            state = self.c.wait_pause(run_id)
            while state["end"] is None:
                keep(self.c.post(f"/api/runs/{run_id}/reply",
                                 {"pause_id": state["pending"]["id"], "choice": "approve"}))
                state = self.c.wait_pause(run_id)
            for path in GET_ROUTES[:-1]:
                bodies.append(self.c.raw("GET", path.format(run=run_id))[2].decode("utf-8"))
            bodies.append(json.dumps(self.c.events(run_id, 0, seconds=5)[1], ensure_ascii=False))
            for name in ("/", "/app.js", "/i18n.js"):
                bodies.append(self.c.raw("GET", name, token=False)[2].decode("utf-8"))
            text = "\n".join(bodies)
            self.assertIn("used [redacted]", text)  # the member's reply was there
            self.assertNotIn(secret, text)
            self.assertNotIn(TEST_TOKEN, text)
            with open(self.log_path(run_id), encoding="utf-8") as f:
                self.assertNotIn(secret, f.read())


# ---------------------------------------------------------------------------
# A whole run through the API


class FlowTest(ServerTestCase):
    def test_preview_shows_the_request_as_recorded(self):
        status, preview = self.c.post("/api/preview", {
            "project": self.workdir, "request": "\x1b[200~第一行\n第二行\x1b[201~\n"})
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["request"]["recorded"], "第一行\n第二行")
        self.assertNotIn("\x1b", json.dumps(preview))
        self.assertTrue(preview["git"]["repo"])
        self.assertTrue(preview["can_start"])
        self.assertEqual(preview["dispatcher"], "lead")
        self.assertEqual(preview["models"]["dispatcher"]["model"], "lead-small")
        self.assertEqual([m["id"] for m in preview["models"]["members"]], ["lead", "ann", "cat"])
        self.assertEqual(preview["levels"]["cat"], ["chat", "read"])
        self.assertEqual(preview["record"]["earlier_runs"], 0)
        self.assertNotIn("error", preview["record"])
        # Another dispatcher from the page changes what would start.
        status, other = self.c.post("/api/preview", {"project": self.workdir, "request": "x",
                                                     "dispatcher": "cat"})
        self.assertEqual((status, other["dispatcher"], other["dispatcher_from"]),
                         (200, "cat", "page"))
        self.assert_refused(self.c.post("/api/preview", {"project": self.workdir, "request": "x",
                                                         "dispatcher": "nobody"}),
                            400, "settings")

    def test_a_whole_run_questions_approval_finish(self):
        self.dispatcher.add(THREE_QUESTIONS, assign("ann", "edit", "write", plan=["write", "end"]),
                            finish("done"))
        status, preview = self.c.post("/api/preview", {"project": self.workdir,
                                                       "request": "\x1b[200~写个工具\x1b[201~"})
        status, started = self.c.post("/api/runs", {"project": self.workdir,
                                                    "request": "\x1b[200~写个工具\x1b[201~",
                                                    "confirm": preview["confirm"]})
        self.assertEqual(status, 201, started)
        run_id = started["run_id"]

        state = self.c.wait_pause(run_id)
        pause = state["pending"]
        self.assertEqual(state["request"], "写个工具")
        self.assertEqual(pause["kind"], "question")
        self.assertEqual([q["id"] for q in pause["questions"]], ["q1", "q2", "q3"])
        self.assertEqual(pause["questions"][0]["options"], ["中文", "English"])
        self.assertEqual(state["driver"], {"by": "here", "busy": False, "stopping": False})

        # Part of the answers, without going on.
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": pause["id"], "answers": {"q9": "?"}}), 400, "bad_request", "q9")
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": pause["id"], "answers": {"q1": "  "}}), 400, "bad_request")
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/reply", {
            "pause_id": pause["id"], "choice": "approve"}), 400, "bad_reply")
        status, data = self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": pause["id"], "answers": {"q2": "要", "q1": "中文"}, "continue": False})
        self.assertEqual((status, data["answered"], data["continued"]),
                         (200, ["q2", "q1"], False))
        state = self.c.state(run_id)
        self.assertEqual(state["pending"]["id"], pause["id"])
        self.assertEqual(state["open_questions"], ["q3"])
        self.assertEqual([q["id"] for q in state["pending"]["questions"]], ["q3"])
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": pause["id"], "answers": {"q1": "English"}}), 409, "answered")

        # The rest, and go on: the first file-changing step waits for approval.
        status, data = self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": pause["id"], "answers": {"q3": "wc.py"}, "note": "keep it short",
            "continue": True})
        self.assertEqual(status, 200, data)
        state = self.c.wait_pause(run_id)
        self.assertEqual(state["pending"]["rule"], "write_approval")
        self.assertEqual(state["pending"]["held"]["to"], "ann")
        self.assertEqual(state["plan"], ["write", "end"])
        status, _ = self.c.post(f"/api/runs/{run_id}/reply", {
            "pause_id": state["pending"]["id"], "choice": "approve", "note": "ok"})
        self.assertEqual(status, 200)

        # ann changed app.py and nobody reviewed it: the finish check asks.
        state = self.c.wait_pause(run_id)
        self.assertEqual(state["pending"]["rule"], "finish_check")
        self.c.post(f"/api/runs/{run_id}/reply", {"pause_id": state["pending"]["id"],
                                                  "choice": "approve"})
        state = self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"))
        self.assertEqual(state["end"], {"status": "finished", "say": "done"})
        self.assertEqual(state["driver"], {"by": "ended"})
        self.assertEqual(len(state["steps"]), 1)
        with open(os.path.join(self.workdir, "app.py"), encoding="utf-8") as f:
            self.assertIn("change by ann", f.read())

        # The answers reached the dispatcher's next prompt in question order.
        prompt = self.dispatcher.prompts[1]
        self.assertLess(prompt.index("中文"), prompt.index("wc.py"))
        self.assertIn("keep it short", prompt)

        # What the API shows is the log, and the log replays to the same state.
        records = read_log(self.log_path(run_id)).records
        status, data = self.c.get(f"/api/runs/{run_id}")
        self.assertEqual([{k: r[k] for k in ("seq", "ts", "type", "source", "data")}
                          for r in data["records"]], [r.to_json() for r in records])
        ended_at = [r.ts for r in records if r.type == "run_finished"][0]
        expected = server.state_json(replay(records), records[0].ts, {"by": "ended"},
                                     ended_at=ended_at,
                                     levels={"lead": ["chat", "read"],
                                             "ann": ["chat", "read", "edit"],
                                             "cat": ["chat", "read"]})
        self.assertEqual(data["state"], json.loads(json.dumps(expected)))
        status, tail = self.c.get(f"/api/runs/{run_id}?after={len(records) - 2}")
        self.assertEqual([r["seq"] for r in tail["records"]], [len(records) - 1, len(records)])
        # The lock was let go of: the CLI could take the run now.
        lock = RunLock(os.path.join(self.home, "runs"), run_id)
        self.assertTrue(lock.acquire())
        lock.release()
        # The runs list.
        status, runs = self.c.get("/api/runs")
        self.assertEqual(runs["runs"][0]["run_id"], run_id)
        self.assertEqual(runs["runs"][0]["status"], "finished")
        self.assertEqual(runs["runs"][0]["request"], "写个工具")

    def test_the_event_stream(self):
        run_id = self.start(THREE_QUESTIONS, finish("done"))
        state = self.c.wait_pause(run_id)
        last = state["last_seq"]

        # A waiting run: everything so far, the state, and the stream stays open.
        status, events = self.c.events(run_id, 0, seconds=1.5)
        self.assertEqual(status, 200)
        seqs = [int(i) for e, i, _ in events if e == "record"]
        self.assertEqual(seqs, list(range(1, last + 1)))
        self.assertEqual([e for e, _, _ in events if e != "record"], ["state"])
        self.assertEqual(events[-1][2]["pending"]["id"], state["pending"]["id"])
        record = next(d for e, _, d in events if e == "record" and d["type"] == "run_started")
        self.assertEqual(record["view"], {"who": "user", "kind": "request",
                                          "text": "写一个统计字数的小工具"})

        # While it is open the run goes on: new records follow in order, then the end.
        def answer_soon():
            time.sleep(0.5)
            self.c.post(f"/api/runs/{run_id}/answer", {
                "pause_id": state["pending"]["id"],
                "answers": {"q1": "中文", "q2": "要", "q3": "a.py"}})

        worker = threading.Thread(target=answer_soon)
        worker.start()
        status, events = self.c.events(run_id, last, seconds=15)
        worker.join()
        seqs = [int(i) for e, i, _ in events if e == "record"]
        total = len(read_log(self.log_path(run_id)).records)
        self.assertEqual(seqs, list(range(last + 1, total + 1)))
        self.assertEqual(events[-1], ("end", None, {"status": "finished"}))
        self.assertEqual(events[-2][0], "state")
        self.assertEqual(events[-2][2]["status"], "finished")

        # Resuming from a sequence number, by query or as a browser reconnects.
        status, events = self.c.events(run_id, total - 2)
        self.assertEqual([int(i) for e, i, _ in events if e == "record"], [total - 1, total])
        status, events = self.c.events(run_id, None, last_event_id=str(total - 1))
        self.assertEqual([int(i) for e, i, _ in events if e == "record"], [total])
        status, events = self.c.events(run_id, total)
        self.assertEqual([e for e, _, _ in events], ["state", "end"])
        self.assertEqual(self.c.events(run_id, None, last_event_id="x")[0], 400)
        self.assertEqual(self.c.events(run_id, -1)[0], 400)

    def test_the_last_state_of_an_ended_run_does_not_say_it_works(self):
        # The run's thread writes the end, then lets go of the run. Slowed
        # down here, the stream sees the end while the run is still held;
        # its last state (the one the page keeps) waits for the letting go.
        run_id = self.start(THREE_QUESTIONS, finish("done"))
        state = self.c.wait_pause(run_id)
        release = Service._release

        def slow_release(service, handle):
            time.sleep(0.8)
            release(service, handle)

        def answer_soon():
            time.sleep(0.3)
            self.c.post(f"/api/runs/{run_id}/answer", {
                "pause_id": state["pending"]["id"],
                "answers": {"q1": "中文", "q2": "要", "q3": "a.py"}})

        with mock.patch.object(Service, "_release", slow_release):
            worker = threading.Thread(target=answer_soon)
            worker.start()
            status, events = self.c.events(run_id, state["last_seq"], seconds=15)
            worker.join()
        self.assertEqual(status, 200)
        states = [d for e, _, d in events if e == "state"]
        self.assertTrue(any(s["end"] and s["driver"]["by"] == "here" for s in states), states)
        self.assertEqual(events[-1], ("end", None, {"status": "finished"}))
        self.assertEqual(events[-2][0], "state")
        self.assertEqual(events[-2][2]["driver"], {"by": "ended"})

    def test_stop_at_a_pause(self):
        run_id = self.start(THREE_QUESTIONS)
        state = self.c.wait_pause(run_id)
        status, data = self.c.post(f"/api/runs/{run_id}/stop", {})
        self.assertEqual((status, data), (200, {"ok": True, "stopping": False}))
        state = self.c.state(run_id)
        self.assertEqual(state["end"]["status"], "stopped")
        self.assertIsNone(state["pending"])
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/stop", {}), 409, "ended")
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/resume", {}), 409, "ended",
                            "not reopened")
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": "p1", "answers": {"q1": "中文"}}), 409, "ended")

    def test_stop_kills_a_member_that_says_nothing(self):
        self.members["cat-tool"] = FakeCliAdapter("hang", levels=(Level.CHAT, Level.READ))
        run_id = self.start(assign("cat", "read", "review"))
        self.c.wait(run_id, lambda s: s["running"] and s["driver"].get("busy"))
        deadline = time.monotonic() + 20
        while self.members["cat-tool"].last_process is None and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.3)  # the tool is now running (and silent)
        began = time.monotonic()
        status, data = self.c.post(f"/api/runs/{run_id}/stop", {})
        self.assertEqual((status, data), (200, {"ok": True, "stopping": True}))
        self.assertTrue(self.c.state(run_id)["driver"].get("stopping"))
        state = self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"),
                            timeout=30)
        self.assertLess(time.monotonic() - began, 20)  # not the tool's 60 seconds
        self.assertEqual(state["end"]["status"], "stopped")
        self.assertTrue(self.members["cat-tool"].last_process.killed)
        ends = [r for r in read_log(self.log_path(run_id)).records
                if r.type == "assignment_finished" and r.data["assignment_id"] == "a2"]
        self.assertEqual(ends[0].data["status"], "error")
        self.assertEqual(ends[0].data["error"]["message"], "interrupted: StopRequested")

    def test_shutdown_leaves_a_working_run_resumable_and_a_restart_resumes_it(self):
        self.members["cat-tool"] = FakeCliAdapter("hang", levels=(Level.CHAT, Level.READ))
        run_id = self.start(assign("cat", "read", "review"))
        self.c.wait(run_id, lambda s: s["running"] and s["driver"].get("busy"))
        while self.members["cat-tool"].last_process is None:
            time.sleep(0.02)
        time.sleep(0.3)
        began = time.monotonic()
        self.assertEqual(self.served.close(), [run_id])  # like Ctrl-C
        self.assertLess(time.monotonic() - began, 20)
        records = read_log(self.log_path(run_id)).records
        state = replay(records)
        self.assertIsNone(state.end)
        self.assertEqual(records[-1].type, "assignment_finished")
        self.assertEqual(records[-1].data["error"]["message"], "interrupted: ServerShuttingDown")

        # A new server on the same data folder: nobody drives the run.
        self.members["cat-tool"] = ScriptedMember(files=())
        self.served = self.serve()
        state = self.c.state(run_id)
        # The interrupted step is closed in the log: the run would go on
        # ("running"), but nobody drives it (the page shows "interrupted").
        self.assertEqual(state["driver"], {"by": "nobody"})
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["running"], [])
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/reply", {
            "pause_id": "p1", "choice": "approve"}), 409, "not_here", "Resume it first")
        self.dispatcher.add(ask(), finish("finished after the restart"))
        status, data = self.c.post(f"/api/runs/{run_id}/resume", {})
        self.assertEqual(status, 200, data)
        state = self.c.wait_pause(run_id)
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/resume", {}), 409, "here")
        self.c.post(f"/api/runs/{run_id}/answer", {"pause_id": state["pending"]["id"],
                                                   "answers": {"q1": "中文"}})
        state = self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"))
        # The review cut off by the shutdown is in the engine's facts as failed.
        self.assertEqual(state["end"], {
            "status": "finished", "say": "finished after the restart",
            "checks": [{"step": "a2", "member": "cat", "name": "cat", "role": "review",
                        "status": "error", "covers": [],
                        "error": "interrupted: ServerShuttingDown"}]})
        self.assertEqual(replay(read_log(self.log_path(run_id)).records).status, "finished")

    def test_a_run_held_elsewhere_is_read_only(self):
        run_id = self.start(THREE_QUESTIONS, finish("done"))
        waiting = self.c.wait_pause(run_id)
        pause = waiting["pending"]
        self.assertEqual(self.served.close(), [])  # it waited; nothing was interrupted
        lock = RunLock(os.path.join(self.home, "runs"), run_id)
        self.assertTrue(lock.acquire())  # as `crewdesk resume` in a terminal would
        try:
            self.served = self.serve()
            state = self.c.state(run_id)
            self.assertEqual(state["driver"]["by"], "elsewhere")
            self.assertEqual(state["driver"]["pid"], str(os.getpid()))
            self.assertEqual(state["pending"]["id"], pause["id"])  # still readable
            answers = {"pause_id": pause["id"], "answers": {"q1": "中文"}}
            for path, body in (("answer", answers),
                               ("reply", {"pause_id": pause["id"], "choice": "stop"}),
                               ("stop", {}), ("resume", {})):
                with self.subTest(path=path):
                    self.assert_refused(self.c.post(f"/api/runs/{run_id}/{path}", body), 409,
                                        "held", "held by another CrewDesk process")
            status, runs = self.c.get("/api/runs")
            self.assertEqual(runs["runs"][0]["driver"]["by"], "elsewhere")
        finally:
            lock.release()
        # Nothing was written while it was held elsewhere.
        self.assertEqual(len(read_log(self.log_path(run_id)).records), waiting["last_seq"])
        # Let go of: it can be resumed here.
        self.served.service._probes.clear()  # (a probe is otherwise trusted for 2 s)
        self.assertEqual(self.c.state(run_id)["driver"], {"by": "nobody"})
        self.assertEqual(self.c.post(f"/api/runs/{run_id}/resume", {})[0], 200)
        state = self.c.wait_pause(run_id)
        self.assertEqual(state["pending"]["id"], pause["id"])
        self.assertEqual(self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": pause["id"], "answers": {"q1": "中文", "q2": "要", "q3": "a"}})[0], 200)
        state = self.c.wait(run_id, lambda s: s["end"] is not None)
        self.assertEqual(state["status"], "finished")

    def test_two_clients_reply_to_the_same_pause(self):
        run_id = self.start(assign("ann", "edit", "write"), finish("done"))
        state = self.c.wait_pause(run_id)
        pause_id = state["pending"]["id"]
        self.assertEqual(state["pending"]["rule"], "write_approval")
        other = Client(self.served.port)  # another tab
        barrier = threading.Barrier(2)
        results = []

        def reply(client, choice):
            barrier.wait()
            results.append(client.post(f"/api/runs/{run_id}/reply",
                                       {"pause_id": pause_id, "choice": choice}))

        threads = [threading.Thread(target=reply, args=(self.c, "approve")),
                   threading.Thread(target=reply, args=(other, "approve"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        refused = next(data for status, data in results if status == 409)
        self.assertIn(refused["code"], ("answered", "busy"))
        replies = [r for r in read_log(self.log_path(run_id)).records if r.type == "user_reply"]
        self.assertEqual(len(replies), 1)
        # Later, the same old pause id is clearly refused.
        self.c.wait_pause(run_id)
        self.assert_refused(other.post(f"/api/runs/{run_id}/reply", {
            "pause_id": pause_id, "choice": "approve"}), 409, "answered", "already answered")

    def test_git_init_only_when_the_user_confirmed_it(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        body = {"project": plain, "request": "x"}
        # The preview still says so (the page may show it); it is not needed.
        status, preview = self.c.post("/api/preview", body)
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["git"], {"repo": False, "can_init": True, "blocked_by": None,
                                          "problem": None})
        for extra in ({}, {"init_git": False}, {"confirm": preview["confirm"]}):
            with self.subTest(extra=extra):
                status, data = self.c.post("/api/runs", dict(body, **extra))
                self.assertEqual((status, data["code"]), (409, "not_a_git_repo"), data)
                self.assertIn("git init", data["error"])
                self.assertIn("Confirm", data["error"])
                self.assertEqual(data["project"], os.path.realpath(plain))
        for value in ("yes", 1, "true", None):
            self.assert_refused(self.c.post("/api/runs", dict(body, init_git=value)), 400,
                                "bad_request", "init_git")
        self.assertFalse(os.path.exists(os.path.join(plain, ".git")))
        self.assertFalse(os.path.isdir(os.path.join(self.home, "runs")))
        self.dispatcher.add(finish("done"))
        status, started = self.c.post("/api/runs", dict(body, init_git=True))
        self.assertEqual(status, 201, started)
        self.assertTrue(os.path.isdir(os.path.join(plain, ".git")))
        self.assertEqual(self.c.wait(started["run_id"], lambda s: s["end"] is not None)["status"],
                         "finished")

    def test_the_old_name_git_init_is_an_unknown_field(self):
        # "git_init" (the name before 2026-12-14) is no longer read: like any
        # other unknown field it is refused and nothing is done, even with
        # "init_git" beside it.
        plain = os.path.join(self.tmp, "plain-old")
        os.makedirs(plain)
        for body in ({"git_init": True}, {"git_init": False},
                     {"git_init": True, "init_git": True}):
            with self.subTest(body=body):
                self.assert_refused(self.c.post("/api/runs", dict(
                    {"project": plain, "request": "x"}, **body)), 400, "bad_request",
                    "unknown field(s): git_init")
        self.assertFalse(os.path.exists(os.path.join(plain, ".git")))
        self.assertFalse(os.path.isdir(os.path.join(self.home, "runs")))

    def test_a_git_init_that_fails_is_init_git_failed(self):
        # Named after the field "init_git" (before, the code had
        # its first two words the other way round). Nothing is started.
        plain = os.path.join(self.tmp, "plain-fails")
        os.makedirs(plain)
        with mock.patch.object(server, "run_git_init", return_value="git init failed: boom"):
            self.assert_refused(self.c.post("/api/runs", {"project": plain, "request": "x",
                                                          "init_git": True}),
                                400, "init_git_failed", "git init failed: boom")
        self.assertFalse(os.path.isdir(os.path.join(self.home, "runs")))

    def test_start_needs_no_preview_and_ignores_a_fingerprint(self):
        body = {"project": self.workdir, "request": "x"}
        status, preview = self.c.post("/api/preview", body)
        self.assertEqual(status, 200, preview)
        self.assertIn("confirm", preview)  # still given, for a page that sends it
        self.assert_refused(self.c.post("/api/runs", dict(body, confirm=5)), 400,
                            "bad_request", "confirm")
        self.assertFalse(os.path.isdir(os.path.join(self.home, "runs")))
        # A stale or made-up fingerprint, a changed request, changed settings:
        # all start, as the request now says.
        settings = json.loads(json.dumps(SETTINGS))
        settings["members"][1]["model"] = "ann-large"
        self.write_settings(settings)
        started = []
        for extra in ({}, {"confirm": "0" * 64}, {"confirm": None},
                      {"confirm": preview["confirm"], "request": "y"}):
            with self.subTest(extra=extra):
                self.dispatcher.add(finish("done"))
                status, data = self.c.post("/api/runs", dict(body, **extra))
                self.assertEqual(status, 201, data)
                state = self.c.wait(data["run_id"], lambda s: s["end"] is not None)
                self.assertEqual(state["status"], "finished")
                started.append(data["run_id"])
        log = read_log(self.log_path(started[-1])).records
        self.assertEqual(log[0].data["request"], "y")
        self.assertEqual(replay(log).config["members"][1]["model"], "ann-large")

    def test_settings_and_member_check(self):
        status, settings = self.c.get("/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in settings["members"]], ["lead", "ann", "cat"])
        self.assertEqual({m["id"]: m["levels"] for m in settings["members"]},
                         {"lead": ["chat", "read"], "ann": ["chat", "read", "edit"],
                          "cat": ["chat", "read"]})
        self.assertNotIn("adapters", settings)
        status, check = self.c.get("/api/check")
        self.assertEqual([(m["member"], m["usable"]) for m in check["members"]],
                         [("lead", True), ("ann", True), ("cat", True)])
        status, session = self.c.get("/api/session")
        self.assertEqual(session["home"], self.home)
        with open(self.settings_file, "w", encoding="utf-8") as f:
            f.write("{broken")
        status, settings = self.c.get("/api/settings")
        self.assertEqual((status, settings["ok"]), (200, False))

    def test_member_usable_levels_exclude_unsupported_levels(self):
        # A member whose tool only supports read and run (like codex-cli)
        # exposes only ["read", "run"] (bounded by its ceiling) in both
        # /api/settings and /api/runs/<id>.
        self.members["ann-tool"] = ScriptedMember(levels=(Level.READ, Level.RUN))
        status, settings = self.c.get("/api/settings")
        self.assertEqual(status, 200)
        by_id = {m["id"]: m for m in settings["members"]}
        self.assertEqual(by_id["ann"]["levels"], ["read"])
        # Raise ann's ceiling to run: still omits chat and edit.
        with open(self.settings_file, encoding="utf-8") as f:
            raw = json.load(f)
        for m in raw["members"]:
            if m["id"] == "ann":
                m["ceiling"] = "run"
        self.write_settings(raw)
        status, settings = self.c.get("/api/settings")
        self.assertEqual(status, 200)
        by_id = {m["id"]: m for m in settings["members"]}
        self.assertEqual(by_id["ann"]["levels"], ["read", "run"])
        self.dispatcher.add(finish("done"))
        status, started = self.c.post("/api/runs", {"project": self.workdir, "request": "hi"})
        self.assertEqual(status, 201, started)
        state = self.c.wait(started["run_id"], lambda s: s["end"] is not None)
        self.assertEqual(state["levels"]["ann"], ["read", "run"])
        status, data = self.c.get(f"/api/runs/{started['run_id']}")
        self.assertEqual(status, 200)
        self.assertEqual(data["state"]["levels"]["ann"], ["read", "run"])


# ---------------------------------------------------------------------------
# Starting the server


class ServeTest(TempDirTestCase):
    def test_a_port_in_use_is_a_clear_error(self):
        busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(busy.close)
        if os.name == "nt":
            busy.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        service = Service(self.tmp, os.path.join(self.tmp, "settings.json"))
        with self.assertRaises(ServeError) as caught:
            make_server(service, port, TEST_TOKEN)
        self.assertIn(f"port {port} on 127.0.0.1 is already in use", str(caught.exception))
        self.assertIn("--port", str(caught.exception))
        # The same through the command, which never picks another port.
        out = io.StringIO()
        code = cli.main(["--home", self.tmp, "serve", "--port", str(port), "--no-browser"],
                        out=out)
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn(f"crewdesk: port {port} on 127.0.0.1 is already in use", out.getvalue())
        # A second crewdesk server on the port of a first one, too.
        first = Served(self.tmp, os.path.join(self.tmp, "settings.json"))
        self.addCleanup(first.close)
        with self.assertRaises(ServeError):
            make_server(service, first.port, TEST_TOKEN)

    def test_serve_prints_the_address_and_stops_cleanly(self):
        out = io.StringIO()
        ready = threading.Event()
        holder = {}

        def on_ready(httpd):
            holder["httpd"] = httpd
            ready.set()

        token = "LauncherToken_0123456789abcdefghijklmnop"
        with mock.patch.dict(os.environ, {server.TOKEN_ENV: token}):
            thread = threading.Thread(target=lambda: holder.update(code=server.serve(
                self.tmp, os.path.join(self.tmp, "settings.json"), 0, browser=False, out=out,
                on_ready=on_ready)))
            thread.start()
            self.assertTrue(ready.wait(10))
            self.assertNotIn(server.TOKEN_ENV, os.environ)  # no member will see it
        httpd = holder["httpd"]
        client = Client(httpd.port, token)
        self.assertEqual(client.get("/api/session")[0], 200)
        httpd.shutdown()
        thread.join(10)
        self.assertEqual(holder["code"], 0)
        text = out.getvalue()
        # A key the launcher handed over is never printed (its output is
        # serve.log): only the address without it.
        self.assertNotIn(token, text)
        self.assertNotIn("#token=", text)
        self.assertIn(f"Listening on http://127.0.0.1:{httpd.port}/ ", text)
        self.assertIn("is not printed", text)
        self.assertTrue(text.rstrip().endswith("Stopped."))

    def test_a_token_made_here_is_printed_once_in_the_address(self):
        out = io.StringIO()
        box = {}
        started = threading.Event()

        def on_ready(httpd):
            box["httpd"] = httpd
            started.set()

        with mock.patch.dict(os.environ):
            os.environ.pop(server.TOKEN_ENV, None)
            thread = threading.Thread(target=server.serve, args=(
                self.tmp, os.path.join(self.tmp, "settings.json"), 0),
                kwargs={"browser": False, "out": out, "on_ready": on_ready})
            thread.start()
            self.assertTrue(started.wait(10))
        httpd = box["httpd"]
        httpd.shutdown()
        thread.join(10)
        text = out.getvalue()
        token = re.search(r"#token=([A-Za-z0-9_-]+)", text).group(1)
        self.assertIn(f"Open http://127.0.0.1:{httpd.port}/#token={token} in your browser", text)
        self.assertEqual(text.count(token), 1)
        self.assertEqual(httpd.token, token)

    def test_a_bad_launcher_token_is_refused(self):
        with mock.patch.dict(os.environ, {server.TOKEN_ENV: "short"}):
            with self.assertRaises(ServeError):
                server.serve(self.tmp, os.path.join(self.tmp, "settings.json"), 0,
                             browser=False, out=io.StringIO())

    def test_the_token_is_new_at_every_start(self):
        tokens = set()
        for _ in range(2):
            out = io.StringIO()
            started = threading.Event()
            box = {}

            def on_ready(httpd):
                box["httpd"] = httpd
                started.set()

            thread = threading.Thread(target=server.serve, args=(
                self.tmp, os.path.join(self.tmp, "settings.json"), 0),
                kwargs={"browser": False, "out": out, "on_ready": on_ready})
            thread.start()
            self.assertTrue(started.wait(10))
            box["httpd"].shutdown()
            thread.join(10)
            tokens.add(re.search(r"#token=([A-Za-z0-9_-]+)", out.getvalue()).group(1))
        self.assertEqual(len(tokens), 2)
        self.assertTrue(all(len(t) >= 32 for t in tokens))

    def test_opening_a_browser_never_fails_the_server(self):
        with mock.patch("webbrowser.open", side_effect=RuntimeError("no display")), \
                mock.patch.object(server.sys, "platform", "win32"):
            self.assertEqual(server.open_browser("http://127.0.0.1:1/"),
                             "RuntimeError: no display")
        with mock.patch.object(server.sys, "platform", "linux"), \
                mock.patch.object(server, "_in_wsl", return_value=True):
            self.assertIn("Windows browser", server.open_browser("http://127.0.0.1:1/"))


class ReviewAndRoleApiTest(ServerTestCase):
    def test_settings_preview_start_and_message_with_review_and_role(self):
        status, settings = self.c.get("/api/settings")
        self.assertEqual(status, 200)
        self.assertTrue(settings["has_review_role"])
        self.assertTrue(any(r["id"] == "review" for r in settings["check_roles"]))

        # Bad review & bad role are refused before anything starts.
        self.assert_refused(self.c.post("/api/preview", {
            "project": self.workdir, "request": "x", "review": "nobody"}), 400, "bad_review")
        self.assert_refused(self.c.post("/api/preview", {
            "project": self.workdir, "request": "@cat check", "role": "implement"}),
            400, "bad_role")
        self.assert_refused(self.c.post("/api/preview", {
            "project": self.workdir, "request": "plain request", "role": "review"}),
            400, "role_without_member")

        # Preview returns review and direct.role.
        status, preview = self.c.post("/api/preview", {
            "project": self.workdir, "request": "@cat check", "level": "read",
            "role": "review", "review": "cat"})
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["review"], "cat")
        self.assertEqual(preview["direct"], {"member": "cat", "level": "read", "role": "review"})

        # Normal run with review="cat", then direct message with role="review".
        settings_obj = json.loads(json.dumps(SETTINGS))
        settings_obj["guards"] = {"write_approval": "off"}
        self.write_settings(settings_obj)
        self.dispatcher.add(assign("ann", "edit", "write"), finish("done"),
                            finish("still no review"))
        status, started = self.c.post("/api/runs", {
            "project": self.workdir, "request": "fix bug", "review": "cat"})
        self.assertEqual(status, 201, started)
        run_id = started["run_id"]
        state = self.c.wait_pause(run_id)
        self.assertEqual(state["review"], "cat")
        self.assertEqual(state["pending"]["rule"], "report_check")
        self.assertTrue(any(r["id"] == "review" for r in state["check_roles"]))

        # Send direct @cat review with role="review" while paused (read-only allowed).
        status, msg_res = self.c.post(f"/api/runs/{run_id}/message", {
            "text": "@cat review the change", "level": "read", "role": "review"})
        self.assertEqual(status, 200, msg_res)
        self.assertEqual(msg_res["role"], "review")
        state = self.c.wait(run_id, lambda s: any(
            m["id"] == msg_res["message_id"] and m["status"] == "started" for m in s["messages"]))
        self.assertEqual(state["messages"][0]["role"], "review")

        # Stop manually and verify stopped run state_json exposes check facts.
        status, stopped = self.c.post(f"/api/runs/{run_id}/stop", {})
        self.assertEqual(status, 200, stopped)
        state = self.c.wait(run_id, lambda s: s["end"] is not None)
        self.assertEqual(state["status"], "stopped")
        self.assertEqual(state["end"]["checks"][0]["member"], "cat")
        self.assertEqual(state["end"]["checks"][0]["role"], "review")


if __name__ == "__main__":
    unittest.main()
