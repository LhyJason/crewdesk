"""Stopping the local server from the page: POST /api/server/stop.

It is checked like every other change (token, Host, Origin, a JSON object),
answers which working runs it interrupted, and then shuts the server down
as Ctrl-C does: those runs are interrupted, not ended, and can be resumed.
"""

import io
import json
import os
import socket
import threading
import time
import unittest
from unittest import mock

from crewdesk import cli, server
from crewdesk.engine.log import read_log, replay
from crewdesk.protocol import Level
from fake_clis.adapter import FakeCliAdapter
from fake_clis.scripted import ScriptedMember
from loop_support import assign, finish
from server_support import TEST_TOKEN, Client
from test_server import THREE_QUESTIONS, ServerTestCase

STOP = "/api/server/stop"


class StopServerChecksTest(ServerTestCase):
    def test_refused_like_every_other_change(self):
        c = self.c
        cases = [
            ("no token", dict(token=False), 401, "token"),
            ("wrong token", dict(token="wrong-" + TEST_TOKEN[6:]), 401, "token"),
            ("foreign Host", dict(host_header="evil.example:80"), 403, "bad_host"),
            ("no Origin", dict(origin=False), 403, "bad_origin"),
            ("foreign Origin", dict(origin="http://evil.example"), 403, "bad_origin"),
            ("cross-site fetch", dict(headers={"Content-Type": "application/json",
                                               "Sec-Fetch-Site": "cross-site"}), 403,
             "bad_origin"),
        ]
        for name, kw, status, code in cases:
            with self.subTest(name):
                headers = kw.pop("headers", {"Content-Type": "application/json"})
                got, _, body = c.raw("POST", STOP, b"{}", headers=headers, **kw)
                self.assertEqual(got, status, body)
                self.assertEqual(json.loads(body)["code"], code)
        bodies = [
            ("not JSON", b"stop", {"Content-Type": "application/json"}, 400, "bad_json"),
            ("a list", b"[]", {"Content-Type": "application/json"}, 400, "bad_json"),
            ("an unknown field", b'{"now": true}', {"Content-Type": "application/json"}, 400,
             "bad_request"),
            ("form data", b"{}", {"Content-Type": "application/x-www-form-urlencoded"}, 415,
             "bad_type"),
        ]
        for name, raw, headers, status, code in bodies:
            with self.subTest(name):
                got, _, body = c.raw("POST", STOP, raw, headers=headers)
                self.assertEqual(got, status, body)
                self.assertEqual(json.loads(body)["code"], code)
        got, headers, body = c.raw("GET", STOP)
        self.assertEqual(got, 405, body)
        self.assertEqual(headers.get("allow"), "POST")
        # None of these stopped anything.
        self.assertFalse(self.served.service.closing.is_set())
        self.assertEqual(c.get("/api/session")[0], 200)

    def test_stops_with_nothing_working_and_a_waiting_run_stays_waiting(self):
        run_id = self.start(THREE_QUESTIONS, finish("done"))
        self.c.wait_pause(run_id)
        status, data = self.c.post(STOP, {})
        self.assertEqual((status, data), (200, {"stopping": True, "interrupted": []}))
        self.served.thread.join(10)
        self.assertFalse(self.served.thread.is_alive())  # serve_forever returned
        self.served.close()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.served.port), timeout=2).close()
        state = replay(read_log(self.log_path(run_id)).records)
        self.assertIsNone(state.end)
        self.assertIsNotNone(state.pending)  # still waiting for the user


class StopServerTest(ServerTestCase):
    """The real ``serve`` loop, stopped from the page while a member works."""

    def serve_for_real(self):
        out = io.StringIO()
        ready = threading.Event()
        box = {}

        def on_ready(httpd):
            box["httpd"] = httpd
            ready.set()

        def run():
            box["code"] = server.serve(self.home, self.settings_file, 0, browser=False,
                                       out=out, adapter_factory=self.factory,
                                       on_ready=on_ready)

        with mock.patch.dict(os.environ, {server.TOKEN_ENV: TEST_TOKEN}):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(10))
        return thread, box, out

    def test_interrupts_a_working_run_exits_and_the_run_can_be_resumed(self):
        self.served.close()  # the test case's own server; this test runs serve()
        self.members["cat-tool"] = FakeCliAdapter("hang", levels=(Level.CHAT, Level.READ))
        thread, box, out = self.serve_for_real()
        port = box["httpd"].port
        c = Client(port)
        self.dispatcher.add(assign("cat", "read", "review"))
        status, started = c.post("/api/runs", {"project": self.workdir, "request": "看看"})
        self.assertEqual(status, 201, started)
        run_id = started["run_id"]
        c.wait(run_id, lambda s: s["running"] and s["driver"].get("busy"))
        deadline = time.monotonic() + 20
        while self.members["cat-tool"].last_process is None and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.3)  # the tool is now running (and silent)
        began = time.monotonic()
        status, data = c.post(STOP, {})
        self.assertEqual((status, data), (200, {"stopping": True, "interrupted": [run_id]}))
        thread.join(30)
        self.assertFalse(thread.is_alive(), "serve() did not return")
        self.assertLess(time.monotonic() - began, 25)  # not the tool's 60 seconds
        self.assertEqual(box["code"], 0)
        text = out.getvalue()
        self.assertIn(f"Run {run_id} was interrupted in the middle of its work", text)
        self.assertIn(f"crewdesk resume {run_id}", text)
        self.assertTrue(text.rstrip().endswith("Stopped."))
        self.assertTrue(self.members["cat-tool"].last_process.killed)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()

        # Interrupted as by Ctrl-C, not ended.
        records = read_log(self.log_path(run_id)).records
        self.assertIsNone(replay(records).end)
        self.assertEqual(records[-1].type, "assignment_finished")
        self.assertEqual(records[-1].data["error"]["message"], "interrupted: ServerShuttingDown")

        # `crewdesk resume` takes it up and finishes it.
        self.members["cat-tool"] = ScriptedMember(files=())
        self.dispatcher.add(finish("finished after resume"))
        cli_out = io.StringIO()
        code = cli.main(["--home", self.home, "--settings", self.settings_file, "resume",
                         run_id], out=cli_out, input_fn=lambda prompt: "",
                        adapter_factory=self.factory)
        self.assertEqual(code, cli.EXIT_OK, cli_out.getvalue())
        state = replay(read_log(self.log_path(run_id)).records)
        self.assertEqual(state.end, {
            "status": "finished", "say": "finished after resume",
            "checks": [{"step": "a2", "member": "cat", "name": "cat", "role": "review",
                        "status": "error", "covers": [],
                        "error": "interrupted: ServerShuttingDown"}]})
        # The command line shows the engine's facts under the report.
        self.assertIn("Reviews and tests recorded by the engine:", cli_out.getvalue())
        self.assertIn("- a2 review · cat (cat) · failed (interrupted: ServerShuttingDown)",
                      cli_out.getvalue())

    def test_a_second_stop_while_closing_is_refused(self):
        service = self.served.service
        self.assertEqual(service.stop_server({}), {"stopping": True, "interrupted": []})
        with self.assertRaises(server.ApiError) as caught:
            service.stop_server({})
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "closing"))


if __name__ == "__main__":
    unittest.main()
