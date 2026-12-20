"""The local web service's model lists and run times, over real
HTTP on 127.0.0.1.

The page offers models and efforts only from what each adapter lists
(``GET /api/models``); the server asks an adapter once and keeps the answer
for its lifetime, and ``POST /api/models/refresh`` asks again. The runs list
and a run's state say when the run started waiting on its pause and when it
ended (the page orders its list, marks runs unread and notifies with them).
Nothing real is started."""

import json
import threading
import time

from crewdesk.adapters.base import Capabilities
from crewdesk.engine.log import read_log
from crewdesk.protocol import Level
from fake_clis.scripted import ScriptedMember
from loop_support import ask, assign, finish
from test_server import SETTINGS, ServerTestCase


class ListingMember(ScriptedMember):
    """A scripted member whose adapter lists models, counting how often it is
    asked. ``fail`` raises once per entry; ``gate`` holds the asking."""

    def __init__(self, models=("m-small", "m-large"), efforts=("low", "high"), source=None,
                 reason="", **kw):
        super().__init__(**kw)
        self.models = tuple(models)
        self.efforts = tuple(efforts)
        self.source = source  # None: like an older adapter, it does not say
        self.reason = reason
        self.asked = 0
        self.fail = []
        self.gate = None
        self.entered = threading.Event()

    def capabilities(self, platform=None):
        self.asked += 1
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(20)
        if self.fail:
            raise self.fail.pop(0)
        extra = {} if self.source is None else {"models_source": self.source,
                                                "models_reason": self.reason}
        return Capabilities(levels=self.levels, efforts=self.efforts, models=self.models,
                            notes=("scripted",), **extra)


class ModelListsTest(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.members["ann-tool"] = ListingMember(models=("ann-1", "ann-2"), efforts=("low", "max"))
        self.members["cat-tool"] = ListingMember(models=(), efforts=())

    def models(self, query=""):
        status, data = self.c.get("/api/models" + query)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"], data)
        return data["adapters"]

    def test_each_adapter_is_asked_once_and_its_lists_are_kept(self):
        ann, cat = self.members["ann-tool"], self.members["cat-tool"]
        first = self.models()
        self.assertEqual(set(first), {"lead-tool", "ann-tool", "cat-tool"})
        self.assertEqual((first["ann-tool"]["models"], first["ann-tool"]["efforts"]),
                         (["ann-1", "ann-2"], ["low", "max"]))
        self.assertEqual(first["ann-tool"]["used_by"], ["ann"])
        self.assertEqual(first["ann-tool"]["levels"], [lv.value for lv in Level])
        self.assertFalse(first["ann-tool"]["cached"])
        self.assertIn("asked_at", first["ann-tool"])
        # An empty list is an answer too: kept, not asked again.
        self.assertEqual(first["cat-tool"]["models"], [])
        second = self.models()
        third = self.models("?adapter=cat-tool")
        self.assertEqual((ann.asked, cat.asked), (1, 1))
        self.assertTrue(second["ann-tool"]["cached"])
        self.assertTrue(third["cat-tool"]["cached"])
        self.assertEqual(set(third), {"cat-tool"})
        self.assertEqual({k: v for k, v in second["ann-tool"].items() if k != "cached"},
                         {k: v for k, v in first["ann-tool"].items() if k != "cached"})

    def test_refresh_asks_one_adapter_again(self):
        ann, cat = self.members["ann-tool"], self.members["cat-tool"]
        self.models()
        ann.models = ("ann-1", "ann-2", "ann-3")
        self.assertEqual(self.models()["ann-tool"]["models"], ["ann-1", "ann-2"])  # kept
        status, data = self.c.post("/api/models/refresh", {"adapter": "ann-tool"})
        self.assertEqual(status, 200, data)
        self.assertEqual(set(data["adapters"]), {"ann-tool"})
        self.assertEqual(data["adapters"]["ann-tool"]["models"], ["ann-1", "ann-2", "ann-3"])
        self.assertFalse(data["adapters"]["ann-tool"]["cached"])
        self.assertEqual((ann.asked, cat.asked), (2, 1))
        self.assertEqual(self.models()["ann-tool"]["models"], ["ann-1", "ann-2", "ann-3"])
        self.assertEqual(ann.asked, 2)

    def test_each_list_says_where_it_came_from(self):
        ann = self.members["ann-tool"]
        ann.source, ann.reason = "builtin", "the server was not asked: KEY_VAR is not set"
        first = self.models()
        self.assertEqual((first["ann-tool"]["models_source"], first["ann-tool"]["models_reason"]),
                         ("builtin", "the server was not asked: KEY_VAR is not set"))
        # An adapter that does not say (the scripted ones, older ones): unknown.
        self.assertEqual((first["cat-tool"]["models_source"], first["cat-tool"]["models_reason"]),
                         ("unknown", ""))
        self.assertTrue(self.models("?adapter=ann-tool")["ann-tool"]["cached"])
        ann.source, ann.reason = "live", ""
        status, data = self.c.post("/api/models/refresh", {"adapter": "ann-tool"})
        self.assertEqual(status, 200, data)
        self.assertEqual((data["adapters"]["ann-tool"]["models_source"],
                          data["adapters"]["ann-tool"]["models_reason"]), ("live", ""))
        self.assertEqual(self.models()["ann-tool"]["models_source"], "live")

    def test_bad_requests_for_the_lists(self):
        self.assert_refused(self.c.get("/api/models?adapter=nobody-tool"), 404, "no_adapter")
        for body in ({}, {"adapter": ""}, {"adapter": 3}, {"adapter": "ann-tool", "x": 1}):
            with self.subTest(body=body):
                self.assert_refused(self.c.post("/api/models/refresh", body), 400, "bad_request")
        self.assert_refused(self.c.post("/api/models/refresh", {"adapter": "nobody-tool"}), 404,
                            "no_adapter")
        # A refresh may run a tool: it is a POST from the page, with the token.
        self.assert_refused(self.c.post("/api/models/refresh", {"adapter": "ann-tool"},
                                        token=False), 401, "token")
        for origin in (False, "http://evil.example"):
            self.assert_refused(self.c.post("/api/models/refresh", {"adapter": "ann-tool"},
                                            origin=origin), 403, "bad_origin")
        status, headers, _ = self.c.raw("GET", "/api/models/refresh")
        self.assertEqual((status, headers["allow"]), (405, "POST"))
        self.assertEqual(self.members["ann-tool"].asked, 0)

    def test_a_failure_is_shown_and_not_kept(self):
        ann = self.members["ann-tool"]
        ann.fail = [RuntimeError("the tool said no")]
        first = self.models()
        self.assertEqual(first["ann-tool"]["error"], "RuntimeError: the tool said no")
        self.assertNotIn("models", first["ann-tool"])
        self.assertEqual(first["ann-tool"]["used_by"], ["ann"])
        self.assertEqual(first["cat-tool"]["models"], [])  # the others are not affected
        second = self.models()
        self.assertEqual(second["ann-tool"]["models"], ["ann-1", "ann-2"])
        self.assertEqual(ann.asked, 2)

    def test_a_changed_adapter_entry_is_asked_again(self):
        ann = self.members["ann-tool"]
        self.models()
        settings = json.loads(json.dumps(SETTINGS))
        settings["adapters"]["ann-tool"]["command"] = ["another-program"]
        self.write_settings(settings)
        self.assertFalse(self.models()["ann-tool"]["cached"])
        self.assertEqual(ann.asked, 2)
        self.assertEqual(self.members["cat-tool"].asked, 1)

    def test_two_requests_at_once_ask_the_adapter_once(self):
        ann = self.members["ann-tool"]
        ann.gate = threading.Event()
        results = []

        def look():
            results.append(self.c.get("/api/models?adapter=ann-tool"))

        threads = [threading.Thread(target=look) for _ in range(2)]
        threads[0].start()
        self.assertTrue(ann.entered.wait(10))
        threads[1].start()
        time.sleep(0.3)  # the second request is waiting for the first
        ann.gate.set()
        for t in threads:
            t.join(20)
        self.assertEqual(ann.asked, 1)
        self.assertEqual(sorted(r[1]["adapters"]["ann-tool"]["cached"] for r in results),
                         [False, True])

    def test_settings_that_cannot_be_read_are_reported(self):
        with open(self.settings_file, "w", encoding="utf-8") as f:
            f.write("{broken")
        status, data = self.c.get("/api/models")
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertIn("error", data)


class ModelMatchPreviewTest(ServerTestCase):
    """The settings form clears a model or effort that the new dispatcher's
    or the new adapter's list lacks. The server does not judge
    whether a model belongs to an adapter (the JSON editor stays free text);
    the preview lists the cleared fields as changes like any other."""

    def test_cleared_models_are_listed_as_changes(self):
        saved = json.loads(json.dumps(SETTINGS))
        saved["dispatcher_model"] = "lead-small"
        saved["dispatcher_effort"] = "high"
        saved["members"][1].update(model="ann-1", effort="max")
        self.write_settings(saved)
        edited = json.loads(json.dumps(saved))
        edited["dispatcher"] = "ann"  # the form cleared what ann's list lacks
        del edited["dispatcher_model"]
        del edited["dispatcher_effort"]
        edited["members"][1]["adapter"] = "cat-tool"
        del edited["members"][1]["model"]
        del edited["members"][1]["effort"]
        status, plan = self.c.post("/api/settings/preview", {"settings": edited})
        self.assertEqual(status, 200, plan)
        got = {c["path"]: (c["old"], c["new"]) for c in plan["changes"]}
        self.assertEqual(got, {
            "dispatcher": ("lead", "ann"),
            "dispatcher_model": ("lead-small", None),
            "dispatcher_effort": ("high", None),
            "members.ann.adapter": ("ann-tool", "cat-tool"),
            "members.ann.model": ("ann-1", None),
            "members.ann.effort": ("max", None),
        })
        # Free text is still accepted: nothing checks a model against a list.
        edited["dispatcher_model"] = "not-in-any-list"
        status, plan = self.c.post("/api/settings/preview", {"settings": edited})
        self.assertEqual(status, 200, plan)
        self.assertIn(("lead-small", "not-in-any-list"),
                      [(c["old"], c["new"]) for c in plan["changes"]
                       if c["path"] == "dispatcher_model"])


class RunTimesTest(ServerTestCase):
    def test_the_list_and_the_state_say_since_when_a_run_waits_and_when_it_ended(self):
        run_id = self.start(ask(), assign("cat", "read", "review"), finish("done"))
        state = self.c.wait_pause(run_id)
        records = read_log(self.log_path(run_id)).records
        paused = [r for r in records if r.type == "paused"][-1]
        self.assertEqual((state["pending"]["id"], state["pending"]["since"]),
                         (paused.data["pause_id"], paused.ts))
        self.assertIsNone(state["ended_at"])
        row = self.c.get("/api/runs")[1]["runs"][0]
        self.assertEqual((row["run_id"], row["pending_id"], row["pending_since"], row["ended_at"]),
                         (run_id, paused.data["pause_id"], paused.ts, None))
        self.assertEqual(self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": state["pending"]["id"], "answers": {"q1": "中文"}})[0], 200)
        state = self.c.wait(run_id, lambda s: s["end"] is not None)
        records = read_log(self.log_path(run_id)).records
        ended = [r for r in records if r.type == "run_finished"][0]
        self.assertEqual((state["pending"], state["ended_at"]), (None, ended.ts))
        row = self.c.get("/api/runs")[1]["runs"][0]
        self.assertEqual((row["pending_id"], row["pending_since"], row["ended_at"]),
                         (None, None, ended.ts))
        # The event stream's state carries the same.
        status, events = self.c.events(run_id, 0)
        states = [d for e, _, d in events if e == "state"]
        self.assertEqual(states[-1]["ended_at"], ended.ts)
