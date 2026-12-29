"""The local web service over real HTTP on 127.0.0.1: changes and
undo, snapshot refs, cost, and the settings file.

Every answer is compared with the engine's own functions (steps_text,
step_diff, effect, undo, spend); nothing real is started."""

import json
import os
import threading
from unittest import mock

from crewdesk import server
from crewdesk.cli import init_settings, not_ended_reason
from crewdesk.engine.guards import limit_value, spend
from crewdesk.engine.log import read_log, replay
from crewdesk.engine.runlock import RunLock
from crewdesk.engine.undo import effect, step_diff, steps_text
from crewdesk.engine.workspace import GitWorkspace
from crewdesk.protocol import RunConfig, UsageEvent
from crewdesk.settings import SETTINGS_BACKUPS, Settings, load_settings, settings_backups
from fake_clis.scripted import ScriptedMember
from loop_support import ask, assign, finish
from test_server import SETTINGS, ServerTestCase

SECRET = "sekrit-key-0123456789-abcdef"


def writer(path, text):
    """A member's action: write ``text`` to ``path`` in the project."""
    def act(turn):
        with open(os.path.join(turn.workdir, path), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    return act


class CachedMember(ScriptedMember):
    """A scripted member whose tool also reports prompt-cache tokens."""

    def _run(self, turn):
        for event in super()._run(turn):
            if isinstance(event, UsageEvent):
                event = UsageEvent(event.input_tokens, event.output_tokens, event.cost_usd,
                                   cache_write_tokens=300, cache_read_tokens=700)
            yield event


class ChangesCostSettingsTestCase(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.members["ann-tool"] = CachedMember(files=(), cost_usd=0.02, actions=[
            writer("app.py", "print('one')\n"),
            writer("app.py", "print('two')\n"),
            writer("notes.md", "notes\n")])
        self.members["cat-tool"] = ScriptedMember(files=(), cost_usd=None)

    def finish_run(self, run_id):
        """Approve every pause until the run ends; return the final state."""
        state = self.c.wait_pause(run_id)
        while state["end"] is None:
            self.assertEqual(self.c.post(f"/api/runs/{run_id}/reply", {
                "pause_id": state["pending"]["id"], "choice": "approve"})[0], 200)
            state = self.c.wait_pause(run_id)
        return state

    def three_steps(self):
        """A finished run: ann changes app.py twice (cat reviews in between),
        then adds notes.md. Returns (run_id, [the three step ids])."""
        run_id = self.start(assign("ann", "edit", "write"), assign("cat", "read", "review"),
                            assign("ann", "edit", "write"), assign("ann", "edit", "write"),
                            finish("done"))
        self.finish_run(run_id)
        steps = [e["id"] for e in self.changes(run_id)["entries"] if e["kind"] == "step"]
        self.assertEqual(len(steps), 3)
        return run_id, steps

    def changes(self, run_id):
        status, data = self.c.get(f"/api/runs/{run_id}/changes")
        self.assertEqual(status, 200, data)
        return data

    def replayed(self, run_id):
        return replay(read_log(self.log_path(run_id)).records)

    def files(self):
        out = {}
        for name in sorted(os.listdir(self.workdir)):
            if name != ".git":
                with open(os.path.join(self.workdir, name), "rb") as f:
                    out[name] = f.read()
        return out

    def snapshot_of_everything(self, run_id):
        """Files, log and refs: what a refused change must leave as it was."""
        with open(self.log_path(run_id), "rb") as f:
            log = f.read()
        return self.files(), log, GitWorkspace(self.workdir).list_refs(run_id)

    def undo(self, run_id, step, **flags):
        return self.c.post(f"/api/runs/{run_id}/undo", dict({"step": step}, **flags))


# ---------------------------------------------------------------------------
# Who may use these routes


class AccessTest(ChangesCostSettingsTestCase):
    def test_the_new_routes_need_the_token_the_host_and_the_origin(self):
        run_id, steps = self.three_steps()
        gets = [f"/api/runs/{run_id}/changes", f"/api/runs/{run_id}/diff?step={steps[0]}",
                f"/api/runs/{run_id}/cost", "/api/settings/file", "/api/models"]
        posts = [(f"/api/runs/{run_id}/undo", {"step": steps[-1]}),
                 (f"/api/runs/{run_id}/snapshots/remove", {"count": 1}),
                 ("/api/settings/preview", {"settings": SETTINGS}),
                 ("/api/settings/save", {"settings": SETTINGS, "confirm": "x"}),
                 ("/api/settings/init", {})]
        before = self.snapshot_of_everything(run_id)
        with open(self.settings_file, "rb") as f:
            settings_before = f.read()
        port = self.served.port
        for path in gets:
            with self.subTest(path=path):
                for token in (False, "wrong-token-0123456789-abcdefghijklmn"):
                    status, _, body = self.c.raw("GET", path, token=token, origin=False)
                    self.assertEqual((status, json.loads(body)["code"]), (401, "token"))
                status, _, body = self.c.raw("GET", path, origin=False,
                                             host_header=f"evil.example:{port}")
                self.assertEqual((status, json.loads(body)["code"]), (403, "bad_host"))
                self.assert_refused(self.c.get(path, origin="http://evil.example"), 403,
                                    "bad_origin")
                self.assertEqual(self.c.get(path)[0], 200)
        for path, body in posts:
            with self.subTest(path=path):
                self.assert_refused(self.c.post(path, body, token=False), 401, "token")
                for origin in (False, "http://evil.example", f"http://127.0.0.1:{port + 1}"):
                    self.assert_refused(self.c.post(path, body, origin=origin), 403,
                                        "bad_origin")
                self.assert_refused(self.c.post(path, body, host_header=f"evil.example:{port}"),
                                    403, "bad_host")
                status, headers, _ = self.c.raw("GET", path)
                self.assertEqual((status, headers["allow"]), (405, "POST"))
        # Nothing was changed by any refused request.
        self.assertEqual(self.snapshot_of_everything(run_id), before)
        with open(self.settings_file, "rb") as f:
            self.assertEqual(f.read(), settings_before)

    def test_the_page_never_uses_the_browsers_own_dialogs(self):
        web = os.path.join(os.path.dirname(server.__file__), "web")
        for name in os.listdir(web):
            if name.endswith(".png"):
                continue
            with open(os.path.join(web, name), encoding="utf-8") as f:
                text = f.read()
            with self.subTest(name=name):
                self.assertNotRegex(text, r"(?<![\w.])(?:window\.)?(?:confirm|alert|prompt)\s*\(")


# ---------------------------------------------------------------------------
# Changes, diff and undo


class ChangesTest(ChangesCostSettingsTestCase):
    def test_steps_and_diffs_are_the_engines(self):
        run_id, steps = self.three_steps()
        data = self.changes(run_id)
        state = self.replayed(run_id)
        ws = GitWorkspace(self.workdir)
        self.assertEqual(data["text"], steps_text(state, ws))
        self.assertEqual([e["member"] for e in data["entries"]], ["ann", "ann", "ann"])
        self.assertEqual([[c["path"] for c in e["changes"]] for e in data["entries"]],
                         [["app.py"], ["app.py"], ["notes.md"]])
        for e in data["entries"]:
            for mode in ("alone", "and_later"):
                undoes, restores = effect(state, e["id"], mode)
                self.assertEqual(e[mode], {"undoes": undoes, "restores": restores})
        self.assertTrue(data["ended"])
        self.assertEqual(data["refs"], {"count": len(ws.list_refs(run_id)), "error": None})
        for step in steps:
            with self.subTest(step=step):
                status, diff = self.c.get(f"/api/runs/{run_id}/diff?step={step}")
                header, patch = step_diff(state, ws, step)
                self.assertEqual(status, 200)
                self.assertEqual((diff["header"], diff["patch"]), (header, patch.decode("utf-8")))
                self.assertFalse(diff["truncated"])
        self.assertIn("+print('two')", self.c.get(f"/api/runs/{run_id}/diff?step={steps[1]}")[1]
                      ["patch"])
        self.assert_refused(self.c.get(f"/api/runs/{run_id}/diff?step=../x"), 400, "bad_request")
        self.assert_refused(self.c.get(f"/api/runs/{run_id}/diff?step=a99"), 409, "no_diff")
        self.assert_refused(self.c.get(f"/api/runs/{run_id}/diff"), 400, "bad_request")

    def test_a_large_diff_is_cut_and_says_so(self):
        run_id, steps = self.three_steps()
        with mock.patch.object(server, "MAX_DIFF_BYTES", 40):
            status, diff = self.c.get(f"/api/runs/{run_id}/diff?step={steps[0]}")
        self.assertEqual(status, 200)
        self.assertTrue(diff["truncated"])
        self.assertLessEqual(len(diff["patch"].encode("utf-8")), 40)
        self.assertTrue(diff["patch"].endswith("\n"))
        self.assertGreater(diff["bytes"], 40)

    def test_undo_alone_refused_then_go_back_then_undo_of_an_undo(self):
        run_id, (s1, s2, s3) = self.three_steps()
        before = self.snapshot_of_everything(run_id)
        # s2 changed app.py after s1, so s1 alone cannot be undone.
        status, refused = self.undo(run_id, s1)
        self.assertEqual((status, refused["code"]), (409, "undo_refused"), refused)
        self.assertTrue(refused["can_go_back"])
        self.assertFalse(refused["can_overwrite"])
        self.assertEqual([c["path"] for c in refused["conflicts"]], ["app.py"])
        self.assertEqual(refused["go_back"]["undoes"],
                         effect(self.replayed(run_id), s1, "and_later")[0])
        self.assertEqual(refused["go_back"]["undoes"], [s1, s2, s3])
        self.assertEqual(self.snapshot_of_everything(run_id), before)  # nothing changed
        # s3 alone can be undone; then that undo can be undone.
        status, done = self.undo(run_id, s3)
        self.assertEqual(status, 200, done)
        self.assertEqual((done["undo_id"], done["undoes"], done["mode"]), ("u1", [s3], "alone"))
        self.assertNotIn("notes.md", self.files())
        self.assertEqual(self.replayed(run_id).operation(s3).undone_by, "u1")
        status, done = self.undo(run_id, "u1")
        self.assertEqual(status, 200, done)
        self.assertEqual((done["undo_id"], done["restores"]), ("u2", [s3]))
        self.assertEqual(self.files()["notes.md"], b"notes\n")
        # Going back to before s1 undoes everything since.
        status, done = self.undo(run_id, s1, and_later=True)
        self.assertEqual(status, 200, done)
        self.assertEqual(set(done["undoes"]), {s1, s2, s3, "u2"})
        self.assertEqual(self.files(), {})
        self.assertEqual(self.changes(run_id)["text"],
                         steps_text(self.replayed(run_id), GitWorkspace(self.workdir)))

    def test_overwriting_changes_made_outside_the_steps_needs_the_flag(self):
        run_id, (s1, s2, s3) = self.three_steps()
        with open(os.path.join(self.workdir, "app.py"), "a", encoding="utf-8") as f:
            f.write("# mine\n")
        before = self.snapshot_of_everything(run_id)
        status, refused = self.undo(run_id, s1, and_later=True)
        self.assertEqual((status, refused["code"]), (409, "undo_refused"), refused)
        self.assertTrue(refused["can_overwrite"])
        self.assertFalse(refused["can_go_back"])
        self.assertEqual([c["path"] for c in refused["conflicts"]], ["app.py"])
        self.assertEqual(self.snapshot_of_everything(run_id), before)
        # The flag only goes with going back, never with one step alone.
        self.assert_refused(self.undo(run_id, s1, overwrite_other_changes=True), 400,
                            "bad_request")
        self.assert_refused(self.undo(run_id, s1, and_later="yes"), 400, "bad_request")
        self.assertEqual(self.snapshot_of_everything(run_id), before)
        status, done = self.undo(run_id, s1, and_later=True, overwrite_other_changes=True)
        self.assertEqual(status, 200, done)
        self.assertEqual(done["overwrote"], ["app.py"])
        self.assertEqual(self.files(), {})

    def test_undo_is_refused_while_the_run_works(self):
        gate = threading.Event()
        inside = threading.Event()  # ann has written its first events and waits
        self.members["ann-tool"] = ScriptedMember(
            files=(), actions=[lambda turn: (inside.set(), gate.wait(20))])
        run_id = self.start(assign("ann", "edit", "write"), finish("done"))
        state = self.c.wait_pause(run_id)
        self.c.post(f"/api/runs/{run_id}/reply", {"pause_id": state["pending"]["id"],
                                                 "choice": "approve"})
        try:
            self.c.wait(run_id, lambda s: s["driver"].get("busy") and s["running"])
            self.assertTrue(inside.wait(20))
            size = len(read_log(self.log_path(run_id)).records)
            self.assert_refused(self.undo(run_id, "a2"), 409, "busy", "working right now")
            self.assert_refused(self.c.post(f"/api/runs/{run_id}/snapshots/remove",
                                            {"count": 1}), 409, "not_ended")
            self.assertEqual(len(read_log(self.log_path(run_id)).records), size)
        finally:
            gate.set()
        self.finish_run(run_id)

    def test_undo_and_removal_are_refused_while_another_process_holds_the_run(self):
        run_id, (s1, s2, s3) = self.three_steps()
        before = self.snapshot_of_everything(run_id)
        self.served.close()
        lock = RunLock(os.path.join(self.home, "runs"), run_id)
        self.assertTrue(lock.acquire())  # as `crewdesk undo` in a terminal would
        try:
            self.served = self.serve()
            self.assertEqual(self.changes(run_id)["driver"], {"by": "ended"})
            self.assert_refused(self.undo(run_id, s3), 409, "held")
            count = len(GitWorkspace(self.workdir).list_refs(run_id))
            self.assert_refused(self.c.post(f"/api/runs/{run_id}/snapshots/remove",
                                            {"count": count}), 409, "held")
        finally:
            lock.release()
        self.assertEqual(self.snapshot_of_everything(run_id), before)
        self.assertEqual(self.undo(run_id, s3)[0], 200)

    def test_an_undo_at_a_pause_of_a_run_driven_here_and_the_run_goes_on(self):
        run_id = self.start(assign("ann", "edit", "write"), ask(), assign("ann", "edit", "write"),
                            finish("done"))
        state = self.c.wait_pause(run_id)
        self.c.post(f"/api/runs/{run_id}/reply", {"pause_id": state["pending"]["id"],
                                                 "choice": "approve"})
        state = self.c.wait(run_id, lambda s: s["pending"] is not None
                            and s["pending"]["kind"] == "question" and not s["driver"]["busy"])
        self.assertEqual(state["driver"]["by"], "here")
        step = [e["id"] for e in self.changes(run_id)["entries"]][0]
        status, done = self.undo(run_id, step)
        self.assertEqual(status, 200, done)
        self.assertNotIn("app.py", self.files())
        # The run, still driven here, goes on from the log the undo added to.
        self.assertEqual(self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": state["pending"]["id"], "answers": {"q1": "中文"}})[0], 200)
        state = self.finish_run(run_id)
        self.assertEqual(state["status"], "finished")
        replayed = self.replayed(run_id)
        self.assertEqual(replayed.operation(step).undone_by, "u1")
        self.assertEqual(self.files()["app.py"], b"print('two')\n")


# ---------------------------------------------------------------------------
# Snapshot refs


class SnapshotRefsTest(ChangesCostSettingsTestCase):
    def test_count_and_removal(self):
        run_id, (s1, s2, s3) = self.three_steps()
        ws = GitWorkspace(self.workdir)
        refs = ws.list_refs(run_id)
        self.assertGreater(len(refs), 0)
        self.assertEqual(self.changes(run_id)["refs"]["count"], len(refs))
        before = self.snapshot_of_everything(run_id)
        for body in ({}, {"count": "3"}, {"count": True}, {"count": 1, "x": 1}):
            with self.subTest(body=body):
                self.assert_refused(self.c.post(f"/api/runs/{run_id}/snapshots/remove", body),
                                    400, "bad_request")
        status, changed = self.c.post(f"/api/runs/{run_id}/snapshots/remove",
                                      {"count": len(refs) + 1})
        self.assertEqual((status, changed["code"], changed["count"]), (409, "changed", len(refs)))
        self.assertEqual(self.snapshot_of_everything(run_id), before)
        status, removed = self.c.post(f"/api/runs/{run_id}/snapshots/remove", {"count": len(refs)})
        self.assertEqual((status, removed), (200, {"ok": True, "removed": len(refs)}))
        self.assertEqual(ws.list_refs(run_id), [])
        last = read_log(self.log_path(run_id)).records[-1]
        self.assertEqual((last.type, sorted(last.data["refs"])), ("snapshots_removed",
                                                                  sorted(r[0] for r in refs)))
        data = self.changes(run_id)
        self.assertEqual((data["refs"]["count"], data["snapshots_removed"]), (0, True))
        self.assertEqual(self.files(), before[0])  # the project's files are not touched
        self.assert_refused(self.c.get(f"/api/runs/{run_id}/diff?step={s1}"), 409, "no_diff")
        self.assert_refused(self.undo(run_id, s3), 409, "undo_refused")
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/snapshots/remove", {"count": 0}),
                            409, "no_refs")

    def test_removal_waits_until_the_run_has_ended(self):
        run_id = self.start(assign("ann", "edit", "write"), ask(), finish("done"))
        state = self.c.wait_pause(run_id)
        self.c.post(f"/api/runs/{run_id}/reply", {"pause_id": state["pending"]["id"],
                                                 "choice": "approve"})
        self.c.wait(run_id, lambda s: s["pending"] is not None
                    and s["pending"]["kind"] == "question" and not s["driver"]["busy"])
        refs = GitWorkspace(self.workdir).list_refs(run_id)
        self.assertGreater(len(refs), 0)
        # The same words as the command line's refusal.
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/snapshots/remove",
                                        {"count": len(refs)}), 409, "not_ended",
                            not_ended_reason(run_id))
        self.assertEqual(GitWorkspace(self.workdir).list_refs(run_id), refs)


# ---------------------------------------------------------------------------
# Cost


class CostTest(ChangesCostSettingsTestCase):
    def test_the_cost_is_what_the_budget_guard_counts(self):
        settings = json.loads(json.dumps(SETTINGS))
        settings["members"][1]["budget"] = {"usd": 1.0, "tokens": 50000}
        settings["guards"] = {"max_total_usd": 5.0}
        self.write_settings(settings)
        run_id, _ = self.three_steps()
        status, cost = self.c.get(f"/api/runs/{run_id}/cost")
        self.assertEqual(status, 200, cost)
        state = self.replayed(run_id)
        config = RunConfig.from_json(state.config)
        total = spend(state, config)
        self.assertAlmostEqual(cost["total"]["usd"], total.usd)
        self.assertEqual(cost["total"]["tokens"], total.tokens)
        self.assertEqual(cost["total"]["unknown"], total.unmeasured)
        self.assertEqual(total.unmeasured, 1)  # cat's turn: no cost reported, no price
        rows = {(r["member"], r["purpose"]): r for r in cost["rows"]}
        # Known: ann's tool reports its cost, and its cache tokens.
        ann = rows[("ann", "work")]
        self.assertEqual((ann["turns"], ann["unknown"], ann["tool_reported"]), (3, 0, 3))
        self.assertAlmostEqual(ann["usd"], 0.06)
        self.assertEqual((ann["cache_read_tokens"], ann["cache_write_tokens"]), (2100, 900))
        # Unknown: never 0.
        cat = rows[("cat", "work")]
        self.assertEqual((cat["usd"], cat["unknown"], cat["cache_read_tokens"]), (None, 1, None))
        self.assertTrue(ann["counted"])
        self.assertNotIn("tool_usd", ann)
        # Subscription: the dispatcher's own turns count $0;
        # what its tool reported is shown apart, not counted.
        lead = rows[("lead", "dispatch")]
        turns = [a for a in state.assignments.values() if a.purpose == "dispatch"]
        self.assertFalse(lead["counted"])
        self.assertEqual(lead["turns"], len(turns))
        self.assertEqual((lead["usd"], lead["unknown"], lead["tool_reported"]),
                         (0.0, 0, len(turns)))
        self.assertAlmostEqual(lead["tool_usd"], sum(a.cost_usd for a in turns))
        self.assertGreater(lead["tool_usd"], 0)
        self.assertEqual(rows[("lead", "work")]["turns"], 0)
        self.assertIsNone(rows[("lead", "work")]["tool_usd"])
        self.assertAlmostEqual(cost["total"]["subscription_usd"], lead["tool_usd"])
        self.assertAlmostEqual(cost["total"]["api_usd"], ann["usd"])
        self.assertAlmostEqual(cost["total"]["usd"], ann["usd"])  # lead's estimate not in it
        members = {m["member"]: m for m in cost["members"]}
        for mid, m in members.items():
            used = spend(state, config, mid)
            self.assertAlmostEqual(m["usd"], used.usd)
            self.assertEqual((m["tokens"], m["unknown"]), (used.tokens, used.unmeasured))
        self.assertEqual((members["lead"]["counted"], members["lead"]["usd"]), (False, 0.0))
        self.assertAlmostEqual(members["lead"]["tool_usd"], lead["tool_usd"])
        self.assertTrue(members["ann"]["counted"])
        self.assertNotIn("tool_usd", members["ann"])
        budget = members["ann"]["budget"]
        self.assertTrue(budget["usd"]["counted"])
        self.assertEqual(budget["usd"]["limit"], limit_value(state, config, "member_usd", "ann"))
        self.assertEqual(budget["tokens"]["used"], spend(state, config, "ann").tokens)
        self.assertFalse(budget["usd"]["raised"])
        limits = cost["limits"]
        self.assertEqual(limits["max_steps"]["used"], len(state.work()))
        self.assertEqual(limits["max_steps"]["limit"], limit_value(state, config, "max_steps"))
        self.assertEqual(limits["max_total_usd"]["limit"], 5.0)
        self.assertEqual(limits["max_total_usd"]["unknown"], 1)
        # The runs list carries the same total.
        status, runs = self.c.get("/api/runs")
        self.assertEqual(runs["runs"][0]["cost"], cost["total"])

    def test_a_price_turns_unknown_into_an_estimate(self):
        settings = json.loads(json.dumps(SETTINGS))
        settings["members"][2]["price"] = {"input_per_mtok": 3.0, "output_per_mtok": 15.0}
        self.write_settings(settings)
        run_id, _ = self.three_steps()
        cost = self.c.get(f"/api/runs/{run_id}/cost")[1]
        cat = {(r["member"], r["purpose"]): r for r in cost["rows"]}[("cat", "work")]
        self.assertEqual((cat["unknown"], cat["tool_reported"]), (0, 0))
        self.assertAlmostEqual(cat["usd"], (1000 * 3.0 + 100 * 15.0) / 1e6)
        self.assertEqual(cost["total"]["unknown"], 0)
        state = self.replayed(run_id)
        self.assertAlmostEqual(cost["total"]["usd"],
                               spend(state, RunConfig.from_json(state.config)).usd)

    def test_cached_input_has_its_own_price(self):
        # ann's tool reports 700 of its 1000 input tokens read from the cache
        # and 300 written to it; without a reported cost they are priced.
        self.members["ann-tool"].cost_usd = None
        settings = json.loads(json.dumps(SETTINGS))
        settings["members"][1]["price"] = {"input_per_mtok": 3.0, "output_per_mtok": 15.0,
                                           "cached_input_per_mtok": 0.3,
                                           "cache_write_per_mtok": 3.75}
        self.write_settings(settings)
        run_id, _ = self.three_steps()
        cost = self.c.get(f"/api/runs/{run_id}/cost")[1]
        ann = {(r["member"], r["purpose"]): r for r in cost["rows"]}[("ann", "work")]
        self.assertEqual((ann["unknown"], ann["tool_reported"], ann["counted"]), (0, 0, True))
        self.assertAlmostEqual(ann["usd"], 3 * (0 * 3.0 + 700 * 0.3 + 300 * 3.75
                                                + 100 * 15.0) / 1e6)

    def test_a_subscription_member_counts_nothing(self):
        # cat is billed by subscription now: its tool reports no cost and it
        # has no price, yet it is never unknown and counts $0.
        settings = json.loads(json.dumps(SETTINGS))
        settings["members"][2]["billing"] = "subscription"
        settings["members"][2]["budget"] = {"usd": 0.5}
        self.write_settings(settings)
        run_id, _ = self.three_steps()
        cost = self.c.get(f"/api/runs/{run_id}/cost")[1]
        cat = {(r["member"], r["purpose"]): r for r in cost["rows"]}[("cat", "work")]
        self.assertEqual((cat["usd"], cat["unknown"], cat["counted"], cat["tool_usd"]),
                         (0.0, 0, False, None))
        self.assertEqual(cost["total"]["unknown"], 0)
        members = {m["member"]: m for m in cost["members"]}
        self.assertEqual(members["cat"]["budget"]["usd"],
                         {"limit": 0.5, "used": 0.0, "unknown": 0, "raised": False,
                          "counted": False})
        self.assertIsNone(members["cat"]["tool_usd"])



# ---------------------------------------------------------------------------
# The settings file


class SettingsFileTest(ChangesCostSettingsTestCase):
    def read_bytes(self):
        with open(self.settings_file, "rb") as f:
            return f.read()

    def with_api_adapter(self):
        settings = json.loads(json.dumps(SETTINGS))
        settings["adapters"]["api-tool"] = {"type": "openai-compatible",
                                            "base_url": "http://127.0.0.1:9/v1", "model": "m1",
                                            "key_env": "CREWDESK_TEST_API_KEY"}
        self.write_settings(settings)
        return settings

    def test_read_shows_key_names_never_key_values(self):
        settings = self.with_api_adapter()
        bodies = []
        with mock.patch.dict(os.environ, {"CREWDESK_TEST_API_KEY": SECRET}):
            status, view = self.c.get("/api/settings/file")
            bodies.append(json.dumps(view))
            self.assertEqual(status, 200)
            self.assertTrue(view["ok"], view)
            self.assertEqual(view["raw"], settings)
            self.assertEqual(view["keep_backups"], SETTINGS_BACKUPS)
            api = {a["name"]: a for a in view["adapters"]}["api-tool"]
            self.assertEqual((api["key_env"], api["key_set"]), ("CREWDESK_TEST_API_KEY", True))
            # A save that would put the key into the file is refused.
            leaky = json.loads(json.dumps(settings))
            leaky["members"][1]["strengths"] = f"uses {SECRET}"
            for path in ("/api/settings/preview", "/api/settings/save"):
                body = {"settings": leaky} if path.endswith("preview") else \
                    {"settings": leaky, "confirm": "0" * 64}
                status, refused = self.c.post(path, body)
                bodies.append(json.dumps(refused))
                self.assertEqual((status, refused["code"]), (400, "looks_like_key"))
            status, models = self.c.get("/api/models")
            bodies.append(json.dumps(models))
            self.assertTrue(models["ok"])
            self.assertIn("lead-tool", models["adapters"])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CREWDESK_TEST_API_KEY", None)
            api = {a["name"]: a for a in self.c.get("/api/settings/file")[1]["adapters"]}["api-tool"]
            self.assertFalse(api["key_set"])
        self.assertNotIn(SECRET, "\n".join(bodies))
        self.assertNotIn(SECRET, self.read_bytes().decode("utf-8"))

    def test_the_view_gives_each_adapter_types_defaults(self):
        # The page takes a new member's billing (and the vendor a member
        # without one is used with) from here, not from adapter names it knows.
        status, view = self.c.get("/api/settings/file")
        self.assertEqual(status, 200)
        defaults = view["adapter_defaults"]
        self.assertEqual(set(defaults), set(view["adapter_types"]))
        self.assertEqual(defaults["codex-cli"], {"billing": "subscription", "vendor": "openai"})
        self.assertEqual(defaults["claude-cli"], {"billing": "subscription", "vendor": "anthropic"})
        self.assertEqual(defaults["agy-cli"], {"billing": "subscription", "vendor": "google"})
        self.assertEqual(defaults["dsh-cli"], {"billing": "api", "vendor": "deepseek"})
        self.assertEqual(defaults["openai-compatible"], {"billing": "api", "vendor": None})
        # The members' list says which vendor runs use and where it is from.
        members = self.c.get("/api/settings")[1]["members"]
        own = {m["id"]: m["vendor"] for m in SETTINGS["members"] if m.get("vendor")}
        for m in members:
            if m["id"] in own:
                self.assertEqual((m["vendor"], m["vendor_source"]), (own[m["id"]], "settings"))
            else:
                self.assertIn(m["vendor_source"], ("adapter", "none"))
        self.assertTrue(own)
        os.remove(self.settings_file)
        status, view = self.c.get("/api/settings/file")
        self.assertFalse(view["exists"])
        self.assertEqual(view["adapter_defaults"]["codex-cli"]["billing"], "subscription")

    def test_billing_by_subscription_and_cache_prices_are_listed_changes(self):
        new = json.loads(json.dumps(SETTINGS))
        new["members"][1]["billing"] = "subscription"  # its dollars stop counting
        new["members"][2]["price"] = {"input_per_mtok": 0.3, "output_per_mtok": 1.2,
                                      "cached_input_per_mtok": 0.006}
        changes = {c["path"]: c for c in server.settings_changes(
            Settings.from_json(SETTINGS), Settings.from_json(new))}
        self.assertTrue(changes["members.ann.billing"]["loosens"])
        self.assertEqual(changes["members.cat.price.cached_input_per_mtok"]["new"], 0.006)
        self.assertNotIn("members.cat.price.cache_write_per_mtok", changes)
        back = {c["path"]: c for c in server.settings_changes(
            Settings.from_json(new), Settings.from_json(SETTINGS))}
        self.assertFalse(back["members.ann.billing"]["loosens"])

    def test_a_valid_save_is_atomic_keeps_a_backup_and_writes_exactly_the_object(self):
        old = self.read_bytes()
        new = json.loads(json.dumps(SETTINGS))
        new["members"][1]["model"] = "ann-xl"
        new["guards"] = {"max_steps": 30, "write_approval": "off"}
        status, plan = self.c.post("/api/settings/preview", {"settings": new})
        self.assertEqual(status, 200, plan)
        self.assertEqual(self.read_bytes(), old)  # a preview writes nothing
        changes = {c["path"]: c for c in plan["changes"]}
        self.assertEqual(set(changes), {"members.ann.model", "guards.max_steps",
                                        "guards.write_approval"})
        self.assertEqual((changes["members.ann.model"]["old"], changes["members.ann.model"]["new"]),
                         (None, "ann-xl"))
        self.assertEqual((changes["guards.max_steps"]["old"], changes["guards.max_steps"]["new"]),
                         (20, 30))
        self.assertTrue(changes["guards.max_steps"]["loosens"])
        self.assertTrue(changes["guards.write_approval"]["loosens"])
        self.assertFalse(changes["members.ann.model"]["loosens"])
        # A save must carry the confirmation of what was shown.
        status, refused = self.c.post("/api/settings/save", {"settings": new, "confirm": "0" * 64})
        self.assertEqual((status, refused["code"]), (409, "changed"))
        self.assertEqual(refused["preview"]["confirm"], plan["confirm"])
        self.assertEqual(self.read_bytes(), old)
        self.assertEqual(settings_backups(self.settings_file), [])
        status, saved = self.c.post("/api/settings/save", {"settings": new,
                                                            "confirm": plan["confirm"]})
        self.assertEqual(status, 200, saved)
        self.assertEqual(self.read_bytes(),
                         (json.dumps(new, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        backups = settings_backups(self.settings_file)
        self.assertEqual([os.path.basename(b) for b in backups], [saved["backup"]])
        with open(backups[0], "rb") as f:
            self.assertEqual(f.read(), old)
        self.assertEqual([n for n in os.listdir(self.home) if n.endswith(".tmp")], [])
        self.assertEqual(load_settings(self.settings_file).members[1].model, "ann-xl")
        # A confirmation is for one file content: after the save it is stale.
        status, refused = self.c.post("/api/settings/save", {"settings": new,
                                                              "confirm": plan["confirm"]})
        self.assertEqual(status, 400)  # nothing left to change
        self.assertEqual(refused["code"], "unchanged")
        # Only the newest backups are kept; a copy made by hand is not one of them.
        by_hand = self.settings_file + ".bak-20261206"
        with open(by_hand, "wb") as f:
            f.write(b"kept by the user")
        for n in range(SETTINGS_BACKUPS + 2):
            new["guards"]["max_steps"] = 31 + n
            plan = self.c.post("/api/settings/preview", {"settings": new})[1]
            self.assertEqual(self.c.post("/api/settings/save", {
                "settings": new, "confirm": plan["confirm"]})[0], 200)
        self.assertEqual(len(settings_backups(self.settings_file)), SETTINGS_BACKUPS)
        self.assertEqual(self.c.get("/api/settings/file")[1]["backups"],
                         [os.path.basename(b) for b in settings_backups(self.settings_file)])
        self.assertNotIn(by_hand, settings_backups(self.settings_file))
        with open(by_hand, "rb") as f:
            self.assertEqual(f.read(), b"kept by the user")

    def test_invalid_settings_write_nothing(self):
        old = self.read_bytes()
        bad = []
        unknown = json.loads(json.dumps(SETTINGS))
        unknown["colour"] = "blue"
        bad.append(unknown)
        member_field = json.loads(json.dumps(SETTINGS))
        member_field["members"][0]["nickname"] = "x"
        bad.append(member_field)
        value = json.loads(json.dumps(SETTINGS))
        value["members"][1]["ceiling"] = "root"
        bad.append(value)
        dispatcher = json.loads(json.dumps(SETTINGS))
        dispatcher["dispatcher"] = "nobody"
        bad.append(dispatcher)
        guard = json.loads(json.dumps(SETTINGS))
        guard["guards"] = {"max_steps": "many"}
        bad.append(guard)
        key = json.loads(json.dumps(SETTINGS))
        key["adapters"]["x"] = {"type": "openai-compatible", "base_url": "http://127.0.0.1:9",
                                "model": "m", "key_env": "sk-not-a-name"}
        bad.append(key)
        for obj in bad:
            with self.subTest(obj=json.dumps(obj)[:80]):
                status, refused = self.c.post("/api/settings/preview", {"settings": obj})
                self.assertEqual((status, refused["code"]), (400, "invalid_settings"), refused)
                self.assertTrue(refused["error"].startswith("Not saved: "))
                status, refused = self.c.post("/api/settings/save", {"settings": obj,
                                                                      "confirm": "0" * 64})
                self.assertEqual((status, refused["code"]), (400, "invalid_settings"))
        for body in ({"settings": [1]}, {"settings": "{}"}, {}, {"settings": SETTINGS, "x": 1}):
            with self.subTest(body=str(body)[:60]):
                self.assert_refused(self.c.post("/api/settings/preview", body), 400, "bad_request")
        self.assertEqual(self.read_bytes(), old)
        self.assertEqual(settings_backups(self.settings_file), [])

    def test_a_running_run_keeps_its_recorded_configuration(self):
        run_id = self.start(ask(), assign("ann", "edit", "write"), finish("done"))
        state = self.c.wait_pause(run_id)
        recorded = self.replayed(run_id).config
        new = json.loads(json.dumps(SETTINGS))
        new["members"][1]["model"] = "ann-xl"
        plan = self.c.post("/api/settings/preview", {"settings": new})[1]
        self.assertEqual(self.c.post("/api/settings/save", {
            "settings": new, "confirm": plan["confirm"]})[0], 200)
        self.assertEqual(self.c.post(f"/api/runs/{run_id}/answer", {
            "pause_id": state["pending"]["id"], "answers": {"q1": "中文"}})[0], 200)
        self.finish_run(run_id)
        self.assertEqual(self.replayed(run_id).config, recorded)
        self.assertIsNone(self.members["ann-tool"].turns[-1].model)  # not ann-xl

    def test_init_writes_what_crewdesk_init_writes_and_never_replaces_a_file(self):
        old = self.read_bytes()
        self.assert_refused(self.c.post("/api/settings/init", {}), 409, "exists")
        self.assertEqual(self.read_bytes(), old)
        os.remove(self.settings_file)
        view = self.c.get("/api/settings/file")[1]
        self.assertEqual((view["exists"], view["ok"]), (False, False))
        status, done = self.c.post("/api/settings/init", {})
        self.assertEqual(status, 200, done)
        expected = os.path.join(self.tmp, "expected", "settings.json")
        init_settings(expected)
        with open(expected, "rb") as f:
            self.assertEqual(self.read_bytes(), f.read())
        self.assertEqual(done["members"], [m.id for m in load_settings(expected).members])
        self.assertTrue(self.c.get("/api/settings/file")[1]["ok"])

    def test_an_unreadable_file_is_shown_as_text_and_can_be_replaced(self):
        with open(self.settings_file, "w", encoding="utf-8") as f:
            f.write("{broken")
        view = self.c.get("/api/settings/file")[1]
        self.assertEqual((view["ok"], view["text"]), (False, "{broken"))
        self.assertNotIn("raw", view)
        plan = self.c.post("/api/settings/preview", {"settings": SETTINGS})[1]
        self.assertIn("not valid", plan["old_problem"])
        status, saved = self.c.post("/api/settings/save", {"settings": SETTINGS,
                                                            "confirm": plan["confirm"]})
        self.assertEqual(status, 200, saved)
        with open(os.path.join(self.home, saved["backup"]), encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken")
        self.assertTrue(self.c.get("/api/settings/file")[1]["ok"])

