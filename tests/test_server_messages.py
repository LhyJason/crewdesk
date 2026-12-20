"""The message box over HTTP (DESIGN section 19): POST /api/runs/ID/message
and a first message "@name" on the start screen. Real server, scripted
members; nothing real is started."""

import json
import os
import threading
import time

from crewdesk.engine.log import read_log, replay
from crewdesk.engine.runlock import RunLock
from crewdesk.protocol import Level
from fake_clis.adapter import FakeCliAdapter
from fake_clis.scripted import ScriptedMember
from loop_support import assign, finish
from server_support import TEST_TOKEN
from test_server import THREE_QUESTIONS, ServerTestCase


class MessageServerTestCase(ServerTestCase):
    def message(self, run_id, body, **kw):
        return self.c.post(f"/api/runs/{run_id}/message", body, **kw)

    def records(self, run_id, record_type=None):
        return [r for r in read_log(self.log_path(run_id)).records
                if record_type is None or r.type == record_type]

    def gate_cat(self):
        """cat works until the returned event is set."""
        gate = threading.Event()
        self.members["cat-tool"] = ScriptedMember(files=(), actions=[lambda turn: gate.wait(20)])
        self.addCleanup(gate.set)
        return gate


class MessageRouteTest(MessageServerTestCase):
    def test_a_plain_message_during_a_pause_keeps_the_pause(self):
        run_id = self.start(THREE_QUESTIONS, finish("done"))
        pause = self.c.wait_pause(run_id)["pending"]
        status, data = self.message(run_id, {"text": "顺便：输出用英文"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data, {"ok": True, "message_id": "m1", "to": None, "level": None})
        state = self.c.wait_pause(run_id)
        self.assertEqual(state["pending"]["id"], pause["id"])
        self.assertEqual(state["messages"][0]["status"], "noted")
        self.assertEqual(state["queue"], [])
        status, run = self.c.get(f"/api/runs/{run_id}")
        view = [r["view"] for r in run["records"] if r["type"] == "user_message"][0]
        self.assertEqual((view["kind"], view["who"], view["to"], view["text"]),
                         ("message", "user", None, "顺便：输出用英文"))
        # The dispatcher sees it at its next turn.
        self.c.post(f"/api/runs/{run_id}/answer", {"pause_id": pause["id"],
                                                   "answers": {"q1": "中文", "q2": "要",
                                                               "q3": "wc.py"}})
        self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"))
        self.assertIn("- m1: 顺便：输出用英文", self.dispatcher.prompts[-1])

    def test_a_direct_message_during_a_pause_runs_at_once(self):
        run_id = self.start(THREE_QUESTIONS, finish("done"))
        pause = self.c.wait_pause(run_id)["pending"]
        status, data = self.message(run_id, {"text": "@cat 看看 README"})
        self.assertEqual(status, 200, data)
        self.assertEqual((data["to"], data["level"]), ("cat", "read"))
        state = self.c.wait(run_id, lambda s: not s["driver"].get("busy")
                            and s["messages"] and s["messages"][0]["status"] == "started"
                            and not s["running"])
        self.assertEqual(state["pending"]["id"], pause["id"])
        self.assertEqual(state["messages"][0]["assignment"], "a2")
        status, run = self.c.get(f"/api/runs/{run_id}")
        start = [r for r in run["records"] if r["type"] == "assignment_started"][-1]
        self.assertEqual(start["source"], "user")
        self.assertEqual((start["view"]["member"], start["view"]["message"]), ("cat", "m1"))

    def test_queued_behind_a_running_assignment_with_what_it_waits_for(self):
        gate = self.gate_cat()
        run_id = self.start(assign("cat"), finish("done"))
        self.c.wait(run_id, lambda s: any(r["member"] == "cat" for r in s["running"]))
        status, data = self.message(run_id, {"text": "@ann 看看 cat 的结果", "level": "read"})
        self.assertEqual(status, 200, data)
        state = self.c.state(run_id)
        self.assertEqual(state["queue"], [{"id": "m1", "to": "ann", "level": "read",
                                           "waits_for": {"kind": "assignment", "id": "a2",
                                                         "member": "cat", "purpose": "work"}}])
        gate.set()
        state = self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"))
        started = [(r.data["assignment_id"], r.data["member"], r.data.get("message"))
                   for r in self.records(run_id, "assignment_started")]
        self.assertEqual(started, [("a1", "lead", None), ("a2", "cat", None),
                                   ("a3", "ann", "m1"), ("a4", "lead", None)])
        self.assertEqual(state["queue"], [])

    def test_refusals_write_nothing(self):
        run_id = self.start(THREE_QUESTIONS, finish("done"))
        before = self.c.wait_pause(run_id)["last_seq"]
        for body, status, code in (
                ({"text": "@zed hi"}, 400, "unknown_member"),
                # "@lead" names the dispatcher's member; its ceiling is read.
                ({"text": "@lead hi", "level": "edit"}, 400, "level_ceiling"),
                ({"text": "@cat 改一下", "level": "edit"}, 400, "level_ceiling"),
                ({"text": "@ann and @cat"}, 400, "two_members"),
                ({"text": "please ask @cat"}, 400, "mention_inside"),
                ({"text": "hi", "level": "read"}, 400, "level_without_member"),
                ({"text": "hi", "mode": "chess"}, 400, "bad_mode"),
                ({"text": "hi", "mode": "race"}, 400, "too_few_members"),
                ({"text": "x" * 10001}, 400, "too_long"),
                ({"text": "   "}, 400, "bad_request"),
                ({"text": "hi", "extra": 1}, 400, "bad_request"),
                ({"text": "hi", "member": "zed"}, 400, "unknown_member")):
            with self.subTest(body=str(body)[:40]):
                self.assert_refused(self.message(run_id, body), status, code)
        self.assertEqual(len(self.records(run_id)), before)
        self.assert_refused(self.message("no-such-run", {"text": "hi"}), 404, "no_run")
        # Token and origin, as every POST.
        self.assertEqual(self.c.raw("POST", f"/api/runs/{run_id}/message",
                                    json.dumps({"text": "hi"}).encode(), token=False,
                                    headers={"Content-Type": "application/json"})[0], 401)
        self.assertEqual(self.c.raw("POST", f"/api/runs/{run_id}/message",
                                    json.dumps({"text": "hi"}).encode(),
                                    token="wrong-" + TEST_TOKEN[6:],
                                    headers={"Content-Type": "application/json"})[0], 401)
        self.assert_refused(self.message(run_id, {"text": "hi"}, origin="http://evil.example"),
                            403, "bad_origin")
        self.assertEqual(len(self.records(run_id)), before)
        # An ended run is not reopened.
        self.c.post(f"/api/runs/{run_id}/reply", {"pause_id": "p1", "choice": "stop"})
        self.c.wait(run_id, lambda s: s["end"] is not None)
        self.assert_refused(self.message(run_id, {"text": "one more thing"}), 409, "ended",
                            "not reopened")

    def test_held_elsewhere_and_driven_by_nobody(self):
        run_id = self.start(THREE_QUESTIONS, finish("done"))
        waiting = self.c.wait_pause(run_id)
        self.assertEqual(self.served.close(), [])
        lock = RunLock(os.path.join(self.home, "runs"), run_id)
        self.assertTrue(lock.acquire())
        try:
            self.served = self.serve()
            self.assert_refused(self.message(run_id, {"text": "hi"}), 409, "held",
                                "held by another CrewDesk process")
        finally:
            lock.release()
        self.served.service._probes.clear()
        self.assert_refused(self.message(run_id, {"text": "hi"}), 409, "not_here",
                            "Resume it first")
        self.assertEqual(len(self.records(run_id)), waiting["last_seq"])

    def test_a_queued_message_survives_a_restart_and_runs_on_resume(self):
        # A real (fake) process, so shutting down interrupts it as Ctrl-C would.
        self.members["cat-tool"] = FakeCliAdapter("hang", levels=(Level.CHAT, Level.READ))
        run_id = self.start(assign("cat"), finish("done"))
        self.c.wait(run_id, lambda s: any(r["member"] == "cat" for r in s["running"]))
        while self.members["cat-tool"].last_process is None:
            time.sleep(0.02)
        self.assertEqual(self.message(run_id, {"text": "@ann 接着看"})[0], 200)
        self.assertEqual(self.served.close(), [run_id])  # like Ctrl-C
        self.members["cat-tool"] = ScriptedMember(files=())
        self.served = self.serve()
        state = self.c.state(run_id)
        self.assertEqual(state["driver"], {"by": "nobody"})
        self.assertEqual([q["id"] for q in state["queue"]], ["m1"])
        self.assertEqual(self.c.post(f"/api/runs/{run_id}/resume", {})[0], 200)
        state = self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"))
        m = state["messages"][0]
        self.assertEqual((m["status"], m["to"]), ("started", "ann"))
        ann = [r for r in self.records(run_id, "assignment_started")
               if r.data.get("message") == "m1"]
        self.assertEqual(len(ann), 1)


class FirstMessageTest(MessageServerTestCase):
    def preview(self, request, **extra):
        body = dict({"project": self.workdir, "request": request}, **extra)
        return self.c.post("/api/preview", body)

    def start_direct(self, request, **extra):
        status, preview = self.preview(request, **extra)
        self.assertEqual(status, 200, preview)
        body = dict({"project": self.workdir, "request": request,
                     "confirm": preview["confirm"]}, **extra)
        status, started = self.c.post("/api/runs", body)
        self.assertEqual(status, 201, started)
        return preview, started["run_id"]

    def test_a_run_started_with_a_name_waits_for_the_next_message(self):
        preview, run_id = self.start_direct("@cat 看看这个项目")
        self.assertEqual(preview["direct"], {"member": "cat", "level": "read"})
        state = self.c.wait_pause(run_id)
        self.assertEqual((state["status"], state["pending"]["kind"], state["pending"]["options"]),
                         ("waiting", "message", ["stop"]))
        self.assertTrue(state["direct_only"])
        self.assertEqual(self.dispatcher.prompts, [])
        first = self.records(run_id)[0].data
        self.assertEqual((first["to"], first["level"]), ("cat", "read"))
        status, runs = self.c.get("/api/runs")
        row = [r for r in runs["runs"] if r["run_id"] == run_id][0]
        self.assertEqual((row["status"], row["pending_kind"]), ("waiting", "message"))
        status, run = self.c.get(f"/api/runs/{run_id}")
        self.assertEqual(run["records"][0]["view"]["to"], "cat")
        # A message for the dispatcher: it takes over.
        self.dispatcher.add(finish("接手了"))
        self.assertEqual(self.message(run_id, {"text": "接下来你安排"})[0], 200)
        state = self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"))
        self.assertEqual(state["end"]["say"], "接手了")
        self.assertIn("- m2: 接下来你安排", self.dispatcher.prompts[0])
        self.assertEqual(replay(self.records(run_id)).status, "finished")

    def test_first_message_refusals_and_the_level_in_the_confirmation(self):
        for request, extra, code in (("@lead hi", {"level": "edit"}, "level_ceiling"),
                                     ("@zed hi", {}, "unknown_member"),
                                     ("@cat x", {"level": "edit"}, "level_ceiling"),
                                     ("plain", {"level": "read"}, "level_without_member"),
                                     ("ask @ann", {}, "mention_inside")):
            with self.subTest(request=request):
                self.assert_refused(self.preview(request, **extra), 400, code)
        status, preview = self.preview("@ann 改一下", level="read")
        self.assertEqual(preview["direct"], {"member": "ann", "level": "read"})
        status, plain = self.preview("改一下")
        self.assertIsNone(plain["direct"])
        # The dispatcher's member may be named too: a direct
        # assignment of that member, not a message for the dispatcher.
        status, own = self.preview("@lead 先看看")
        self.assertEqual(status, 200, own)
        self.assertEqual(own["direct"], {"member": "lead", "level": "read"})
        # A refused first message starts nothing, preview or not.
        self.assert_refused(self.c.post("/api/runs", {
            "project": self.workdir, "request": "@zed hi"}), 400, "unknown_member")
        self.assertFalse(os.path.isdir(os.path.join(self.home, "runs")))
