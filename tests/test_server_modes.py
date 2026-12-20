"""Debates, races and splits over HTTP (DESIGN section 19, second batch): the
message route, the start screen, the reply route with "pick" and "parts", and
what the page is given. Real server, scripted members; nothing real is
started."""

import copy
import os
import threading

from crewdesk.engine.log import read_log
from crewdesk.engine.loop import Engine
from crewdesk.engine.messages import ModeRequest
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.protocol import Level
from crewdesk.server import Replayer
from fake_clis.scripted import ScriptedMember
from loop_support import LoopTestCase, assign, finish, team
from test_server import SETTINGS, ServerTestCase
from test_undo import put

MODE_SETTINGS = copy.deepcopy(SETTINGS)
MODE_SETTINGS["members"].insert(2, {"id": "bob", "adapter": "bob-tool", "ceiling": "edit",
                                    "billing": "api", "vendor": "bolt"})
MODE_SETTINGS["adapters"]["bob-tool"] = {"type": "claude-cli", "command": ["unused"]}


def verdict(say="两边都有理"):
    return {"action": "verdict", "say": say}


def router(judge=None, split=None):
    """Scripted dispatcher replies that follow the prompt, since the order of
    a message and the dispatcher's first turn depends on threads here: the
    judge and the split proposal get their own reply; open parts of a split
    are assigned in order; after the mode the run finishes; before it, cat
    looks at the project, each time with another brief: when the dispatcher
    gets two turns before a message is taken in, the same assignment twice
    would pause the run on anti_loop and the test would wait for nothing."""
    looks = []

    def reply(prompt):
        if "now you are the judge" in prompt:
            return judge
        if "you propose the split" in prompt:
            return split
        if "part 1, ann [not done]" in prompt:
            return assign("ann", part=1)
        if "part 2, bob [not done]" in prompt:
            return assign("bob", part=2)
        if "is over" in prompt:
            return finish("done")
        looks.append(prompt)
        return assign("cat", brief=f"先看看（第 {len(looks)} 次）")
    return [reply] * 12


class ModeServerTestCase(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.write_settings(MODE_SETTINGS)
        self.members["ann-tool"] = ScriptedMember(files=(), actions=[put("a.txt", b"ann\n")])
        self.members["bob-tool"] = ScriptedMember(files=(), actions=[put("a.txt", b"bob\n")])
        self.members["cat-tool"] = ScriptedMember(files=(), reply="都行\nPICK: a2\n")

    def message(self, run_id, body):
        return self.c.post(f"/api/runs/{run_id}/message", body)

    def records(self, run_id, record_type=None):
        return [r for r in read_log(self.log_path(run_id)).records
                if record_type is None or r.type == record_type]

    def views(self, run_id):
        status, run = self.c.get(f"/api/runs/{run_id}")
        return [r["view"] for r in run["records"] if r["view"]]

    def idle(self, run_id):
        return self.c.wait(run_id, lambda s: (s["pending"] is not None or s["end"] is not None)
                           and not s["driver"].get("busy") and not s["running"])

    def read(self, name):
        path = os.path.join(self.workdir, name)
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return f.read()


class RaceRouteTest(ModeServerTestCase):
    def test_a_race_from_the_start_screen_with_a_choice_and_the_changes_tab(self):
        body = {"project": self.workdir, "request": "把 a.txt 写好", "mode": "race",
                "members": ["ann", "bob"], "level": "edit"}
        status, preview = self.c.post("/api/preview", body)
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["mode"], {"mode": "race", "members": ["ann", "bob"],
                                           "level": "edit", "comparer": "cat"})
        self.assertIsNone(preview["direct"])
        status, started = self.c.post("/api/runs", dict(body, confirm=preview["confirm"]))
        self.assertEqual(status, 201, started)
        run_id = started["run_id"]
        state = self.idle(run_id)
        # One approval for the whole race.
        self.assertEqual((state["pending"]["kind"], state["pending"]["rule"],
                          state["pending"]["message"]), ("guard", "write_approval", "m1"))
        self.c.post(f"/api/runs/{run_id}/reply", {"pause_id": state["pending"]["id"],
                                                  "choice": "approve"})
        state = self.c.wait(run_id, lambda s: s["pending"] is not None
                            and s["pending"]["kind"] == "race" and not s["driver"].get("busy"))
        race = state["pending"]["race"]
        self.assertEqual([(c["id"], c["member"], c["good"]) for c in race["copies"]],
                         [("a1", "ann", True), ("a2", "bob", True)])
        self.assertEqual((race["recommended"], race["comparer"], race["writes"]),
                         ("a2", "cat", True))
        self.assertIsNone(self.read("a.txt"))  # back at the start
        self.assertEqual(state["active_mode"], "m1")
        mode = state["modes"][0]
        self.assertEqual((mode["mode"], mode["status"], mode["restores"]),
                         ("race", "running", {"a1": "u1", "a2": "u2"}))
        # A bad pick is refused; a good one is put back.
        pid = state["pending"]["id"]
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/reply", {
            "pause_id": pid, "choice": "pick", "pick": "a3"}), 400, "bad_reply")
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/reply", {
            "pause_id": pid, "choice": "pick"}), 400, "bad_reply")
        status, data = self.c.post(f"/api/runs/{run_id}/reply", {
            "pause_id": pid, "choice": "pick", "pick": "a2"})
        self.assertEqual(status, 200, data)
        state = self.c.wait(run_id, lambda s: s["pending"] is not None
                            and s["pending"]["kind"] == "message"
                            and not s["driver"].get("busy"))
        self.assertEqual(self.read("a.txt"), b"bob\n")
        self.assertEqual((state["modes"][0]["status"], state["modes"][0]["pick"],
                          state["modes"][0]["putback"]), ("done", "a2", "u3"))
        # The timeline: racers, the restores, the pick and the end.
        views = self.views(run_id)
        starts = [v for v in views if v["kind"] == "work_start"]
        self.assertEqual([(v["member"], v["step"], v["racer"]) for v in starts[:2]],
                         [("ann", "racer", 1), ("bob", "racer", 1 + 1)])
        undos = [v for v in views if v.get("purpose")]
        self.assertEqual([v["purpose"] for v in undos],
                         ["race_restore", "race_restore", "race_pick"])
        ended = [v for v in views if v["kind"] == "mode" and v["event"] == "ended"][0]
        self.assertEqual((ended["outcome"], ended["pick"]), ("done", "a2"))
        reply = [v for v in views if v["kind"] == "reply" and v["choice"] == "pick"][0]
        self.assertEqual(reply["pick"], "a2")
        # The Changes tab names the race's undos.
        status, changes = self.c.get(f"/api/runs/{run_id}/changes")
        self.assertEqual(status, 200, changes)
        by_id = {e["id"]: e for e in changes["entries"]}
        self.assertEqual((by_id["u3"]["purpose"], by_id["u3"]["message"]), ("race_pick", "m1"))
        self.assertEqual(by_id["u1"]["purpose"], "race_restore")
        # The put-back can be undone from the page like any undo.
        status, done = self.c.post(f"/api/runs/{run_id}/undo", {"step": "u3"})
        self.assertEqual(status, 200, done)
        self.assertIsNone(self.read("a.txt"))

    def test_refusals_write_nothing(self):
        run_id = self.start({"action": "ask_user", "question": "等一下？"})
        before = self.idle(run_id)["last_seq"]
        for body, code in (
                ({"text": "赛", "mode": "race", "members": ["ann"]}, "too_few_members"),
                ({"text": "赛", "mode": "race", "members": ["ann", "bob"], "comparer": "ann"},
                 "comparer_racer"),
                ({"text": "赛", "mode": "race", "members": ["ann", "cat"], "level": "edit"},
                 "level_ceiling"),
                ({"text": "赛", "mode": "race", "members": "ann,bob"}, "bad_request"),
                ({"text": "赛", "mode": "race", "members": ["ann", "bob"], "comparer": 3},
                 "bad_request"),
                ({"text": "赛", "mode": "race", "members": ["ann", "bob"], "member": "ann"},
                 "mode_with_name"),
                ({"text": "hi", "members": ["ann", "bob"]}, "bad_request"),
                ({"text": "拆", "mode": "split", "split": "user", "parts": "x"}, "bad_parts"),
                ({"text": "拆", "mode": "split", "split": "user",
                  "parts": [{"member": "ann", "text": "x"}]}, "too_few_members"),
                ({"text": "拆", "mode": "split", "split": "maybe"}, "bad_split"),
                ({"text": "辩", "mode": "debate", "members": ["ann", "lead"]}, "dispatcher"),
                ({"text": "辩", "mode": "debate", "members": ["ann", "bob"], "level": "read"},
                 "bad_request"),
                ({"text": "辩", "mode": "chess"}, "bad_mode")):
            with self.subTest(body=str(body)[:60]):
                self.assert_refused(self.message(run_id, body), 400, code)
        self.assertEqual(len(self.records(run_id)), before)
        status, preview = self.c.post("/api/preview", {
            "project": self.workdir, "request": "赛", "mode": "race", "members": ["ann"]})
        self.assert_refused((status, preview), 400, "too_few_members")


class ComparerRouteTest(ModeServerTestCase):
    def test_the_dispatchers_member_compares_when_nobody_else_can(self):
        # The dispatcher's member may compare; it is the
        # default when every other member races. It may also
        # race, and then it cannot compare.
        body = {"project": self.workdir, "request": "找原因", "mode": "race",
                "members": ["ann", "bob", "cat"], "level": "read"}
        status, preview = self.c.post("/api/preview", body)
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["mode"]["comparer"], "lead")
        status, preview = self.c.post("/api/preview", dict(body, members=["ann", "bob"],
                                                           comparer="lead"))
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["mode"]["comparer"], "lead")
        status, preview = self.c.post("/api/preview", dict(body, members=["ann", "lead"]))
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["mode"], {"mode": "race", "members": ["ann", "lead"],
                                           "level": "read", "comparer": "bob"})
        status, preview = self.c.post("/api/preview", dict(body, members=["ann", "lead"],
                                                           comparer="lead"))
        self.assert_refused((status, preview), 400, "comparer_racer")
        # Everyone races: nobody can compare, and the preview says so (None).
        status, preview = self.c.post("/api/preview", dict(body, members=["lead", "ann", "bob",
                                                                          "cat"]))
        self.assertEqual(status, 200, preview)
        self.assertIsNone(preview["mode"].get("comparer"))


class DebateRouteTest(ModeServerTestCase):
    def test_a_debate_queued_behind_a_running_assignment(self):
        gate = threading.Event()
        self.members["cat-tool"] = ScriptedMember(files=(), actions=[lambda turn: gate.wait(20)])
        self.addCleanup(gate.set)
        run_id = self.start(assign("cat"), verdict(), finish("done"))
        self.c.wait(run_id, lambda s: any(r["member"] == "cat" for r in s["running"]))
        status, data = self.message(run_id, {"text": "要不要缓存？", "mode": "debate",
                                             "members": ["ann", "bob"]})
        self.assertEqual(status, 200, data)
        self.assertEqual((data["mode"], data["members"]), ("debate", ["ann", "bob"]))
        state = self.c.state(run_id)
        self.assertEqual(state["queue"], [{
            "id": "m1", "to": None, "level": None, "mode": "debate", "members": ["ann", "bob"],
            "waits_for": {"kind": "assignment", "id": "a2", "member": "cat",
                          "purpose": "work"}}])
        gate.set()
        state = self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"))
        self.assertEqual(state["modes"][0]["status"], "done")
        self.assertEqual(state["modes"][0]["verdict"]["say"], "两边都有理")
        views = self.views(run_id)
        rounds = [(v["member"], v["round"], v["stance"]) for v in views
                  if v["kind"] == "work_start" and v.get("step")]
        self.assertEqual(rounds, [("ann", 1, "for"), ("bob", 1, "against"),
                                  ("ann", 2, "for"), ("bob", 2, "against")])
        verdict_view = [v for v in views if v["kind"] == "mode" and v["event"] == "verdict"][0]
        self.assertEqual((verdict_view["who"], verdict_view["text"]), ("dispatcher", "两边都有理"))
        judge = [v for v in views if v["kind"] == "dispatch_start" and v.get("step")][0]
        self.assertEqual(judge["step"], "judge")
        message = [v for v in views if v["kind"] == "message"][0]
        self.assertEqual((message["mode"], message["members"]), ("debate", ["ann", "bob"]))

    def test_a_direct_message_waits_for_the_debate(self):
        gate = threading.Event()
        self.members["ann-tool"] = ScriptedMember(files=(), actions=[lambda turn: gate.wait(20)])
        self.addCleanup(gate.set)
        run_id = self.start(*router(judge=verdict()), request="辩一下")
        # Started as a plain run; a debate is sent at once.
        status, data = self.message(run_id, {"text": "辩一下缓存", "mode": "debate",
                                             "members": ["ann", "bob"]})
        self.assertEqual(status, 200, data)
        self.c.wait(run_id, lambda s: any(r["member"] == "ann" for r in s["running"]))
        self.assertEqual(self.message(run_id, {"text": "@cat 看看"})[0], 200)
        state = self.c.state(run_id)
        self.assertEqual(state["queue"][0]["waits_for"], {"kind": "mode", "id": "m1",
                                                          "mode": "debate"})
        gate.set()
        self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"))
        started = [(r.data["member"], r.data.get("step"), r.data.get("message"))
                   for r in self.records(run_id, "assignment_started")]
        cat = started.index(("cat", None, "m2"))
        judge = started.index(("lead", "judge", "m1"))
        self.assertGreater(cat, judge)


class SplitRouteTest(ModeServerTestCase):
    def test_the_split_card_with_changed_parts(self):
        run_id = self.start(*router(
            split={"action": "split", "say": "两部分", "parts": [{"to": "ann", "part": "写"},
                                                               {"to": "bob", "part": "测"}]}),
            request="做导入")
        # The request went to the dispatcher; a split is sent now and starts
        # at the next step boundary.
        status, data = self.message(run_id, {"text": "拆开做导入", "mode": "split"})
        self.assertEqual(status, 200, data)
        state = self.c.wait(run_id, lambda s: s["pending"] is not None
                            and s["pending"]["kind"] == "split" and not s["driver"].get("busy"))
        self.assertEqual(state["pending"]["split"], {
            "parts": [{"member": "ann", "text": "写"}, {"member": "bob", "text": "测"}],
            "say": "两部分"})
        pid = state["pending"]["id"]
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/reply", {
            "pause_id": pid, "choice": "approve", "parts": [{"member": "ann", "text": "x"}]}),
            400, "bad_reply")
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/reply", {
            "pause_id": pid, "choice": "approve", "parts": [{"who": "ann"}]}), 400, "bad_parts")
        status, data = self.c.post(f"/api/runs/{run_id}/reply", {
            "pause_id": pid, "choice": "approve",
            "parts": [{"member": "ann", "text": "写解析"}, {"member": "bob", "text": "写测试"}]})
        self.assertEqual(status, 200, data)
        state = self.c.wait(run_id, lambda s: s["end"] is not None and not s["driver"].get("busy"))
        mode = state["modes"][0]
        self.assertEqual([p["text"] for p in mode["parts"]], ["写解析", "写测试"])
        self.assertEqual(mode["status"], "done")
        views = self.views(run_id)
        plan = [v for v in views if v["kind"] == "mode" and v["event"] == "split_plan"][0]
        self.assertEqual(plan["parts"][0], {"member": "ann", "text": "写"})
        reply = [v for v in views if v["kind"] == "reply" and v["choice"] == "approve"][0]
        self.assertEqual(reply["parts"][1]["text"], "写测试")


class ExplainFieldsTest(LoopTestCase):
    """What the page needs to explain a pause or a guard in its own language:
    structured fields next to the engine's English text."""

    def views(self):
        replayer = Replayer()
        views = [replayer.apply(r)["view"] for r in self.engine.records]
        return [v for v in views if v], replayer.state_json({"by": "here"})

    def test_guard_and_paused_views_carry_the_decision_and_the_limit(self):
        self.start(assign("ann", "edit", "write"), write_approval="first", max_steps=5)
        self.assertEqual(self.engine.advance(), "waiting")
        views, state = self.views()
        guard = [v for v in views if v["kind"] == "guard"][-1]
        self.assertEqual((guard["rule"], guard["to"], guard["level"]),
                         ("write_approval", "ann", "edit"))
        paused = [v for v in views if v["kind"] == "paused"][-1]
        self.assertEqual((paused["pause_kind"], paused["rule"], paused["options"]),
                         ("guard", "write_approval", ["approve", "back", "stop"]))
        self.assertIsNone(paused["limit"])
        self.assertIn("approval", paused["text"])  # the engine's text is kept
        pending = state["pending"]
        self.assertEqual((pending["to"], pending["level"]), ("ann", "edit"))

    def test_a_budget_pause_view_has_its_limit(self):
        self.start(assign("cat"), assign("cat", brief="again"), max_steps=1)
        self.assertEqual(self.engine.advance(), "waiting")
        views, state = self.views()
        paused = [v for v in views if v["kind"] == "paused"][-1]
        self.assertEqual((paused["limit"]["name"], paused["limit"]["spent"],
                          paused["limit"]["limit"]), ("max_steps", 1, 1))
        self.assertEqual(state["pending"]["limit"]["name"], "max_steps")

    def test_a_run_started_with_a_race_says_so_when_it_waits(self):
        self.members["cat"].reply = "PICK: a1"
        self.engine = Engine.start(self.runs_dir, "找原因", team(), self.adapters(), self.workdir,
                                   run_id="run-1", fsync=False, workspace=NoSnapshots(),
                                   mode=ModeRequest("race", ("ann", "bob"), level=Level.READ,
                                                    comparer="cat"))
        self.assertEqual(self.engine.advance(), "waiting")
        views, state = self.views()
        race = [v for v in views if v["kind"] == "paused"][-1]
        self.assertEqual((race["pause_kind"], race["mode"]), ("race", "race"))
        # A race's pauses name all racers and its level (one approval covers it).
        self.assertEqual((race["racers"], race["mode_level"]), (["ann", "bob"], "read"))
        self.assertEqual(state["pending"]["racers"], ["ann", "bob"])
        self.engine.reply("pick", pick="a1")
        self.assertEqual(self.engine.advance(), "waiting")
        views, state = self.views()
        waiting = [v for v in views if v["kind"] == "paused"][-1]
        self.assertEqual((waiting["pause_kind"], waiting["started_with"]), ("message", "race"))
        self.assertIn("started with a race", waiting["text"])
        self.assertEqual(state["pending"]["started_with"], "race")
