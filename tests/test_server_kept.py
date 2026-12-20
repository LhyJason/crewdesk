"""Kept replies over real HTTP on 127.0.0.1 (DESIGN section 18, step 2):
the list of a run's project, keeping a reply of a run (ended
or not) and no longer keeping one. The user's keeps and removals go to
``kept.json`` in the data folder; no run's log is written. Nothing real is
started."""

import json
import os
from unittest import mock

from crewdesk.engine import kept as kept_mod
from crewdesk.engine.runlock import RunLock
from loop_support import assign, finish
from test_server import ServerTestCase

KEEP = {"step": "a2", "name": "规格"}


class KeptServerTestCase(ServerTestCase):
    @property
    def kept_path(self):
        return os.path.join(self.home, "kept.json")

    def finished(self, *replies):
        run_id = self.start(*replies)
        self.c.wait(run_id, lambda s: s["end"] is not None)
        return run_id

    def keeping_run(self, name="spec"):
        """cat (a2) writes a reply and the dispatcher keeps it."""
        return self.finished(assign("cat"), dict(finish("ok"), keep=[{"step": "a2",
                                                                     "name": name}]))

    def ok(self, path, body):
        status, data = self.c.post(path, body)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"], data)
        return data

    def kept(self, run_id):
        status, data = self.c.get(f"/api/runs/{run_id}/kept")
        self.assertEqual(status, 200, data)
        return data

    def logs(self):
        out = {}
        runs = os.path.join(self.home, "runs")
        for name in sorted(os.listdir(runs)):
            with open(os.path.join(runs, name), "rb") as f:
                out[name] = f.read()
        return out

    def file_bytes(self):
        try:
            with open(self.kept_path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None


class KeptRoutesTest(KeptServerTestCase):
    def test_the_dispatchers_keep_is_listed_and_given_to_the_next_run(self):
        first = self.keeping_run()
        data = self.kept(first)
        self.assertTrue(data["ok"])
        self.assertEqual(data["limit"], 10)
        self.assertEqual(data["project"]["workdir"], os.path.realpath(self.workdir))
        [k] = data["kept"]
        self.assertEqual({key: k[key] for key in ("name", "run_id", "step", "member", "by",
                                                   "over_limit", "given")},
                         {"name": "spec", "run_id": first, "step": "a2", "member": "cat",
                          "by": "dispatcher", "over_limit": False, "given": True})
        self.assertEqual(k["preview"], "done (cat, plan)")
        # The timeline shows the keep.
        records = self.c.get(f"/api/runs/{first}")[1]["records"]
        views = [r["view"] for r in records if r["view"] and r["view"]["kind"] == "kept"]
        self.assertEqual(views, [{"who": "dispatcher", "kind": "kept", "name": "spec",
                                  "assignment": "a2", "member": "cat"}])
        decision = [r["view"] for r in records if r["view"] and r["view"]["kind"] == "decision"]
        self.assertEqual(decision[-1]["decision"]["keep"], [{"step": "a2", "name": "spec"}])
        # The preview says how many kept replies the next run will be given,
        # and the next run's project record lists it.
        status, preview = self.c.post("/api/preview", {"project": self.workdir, "request": "x"})
        self.assertEqual(preview["record"]["kept"], 1)
        second = self.finished(finish("done"))
        records = self.c.get(f"/api/runs/{second}")[1]["records"]
        [record] = [r["view"] for r in records if r["view"] and
                    r["view"]["kind"] == "project_record"]
        self.assertEqual([(k["name"], k["run_id"], k["by"], k["cut"]) for k in record["kept"]],
                         [("spec", first, "dispatcher", False)])
        self.assertEqual(record["kept_left_out"], 0)
        self.assertTrue(self.kept(second)["kept"][0]["given"])

    def test_keep_a_reply_of_an_ended_run_and_remove_it(self):
        run_id = self.finished(assign("cat"), finish("ok"))
        self.assertEqual(self.kept(run_id)["kept"], [])
        logs = self.logs()
        data = self.ok(f"/api/runs/{run_id}/keep", KEEP)
        self.assertEqual(data["kept"], {"name": "规格", "run_id": run_id, "step": "a2",
                                        "member": "cat"})
        self.assertFalse(data["unchanged"])
        self.assertEqual(self.logs(), logs)  # the run's log is not written
        written = json.loads(self.file_bytes().decode("utf-8"))
        self.assertEqual([e["name"] for e in written["kept"]], ["规格"])
        self.assertRegex(written["kept"][0]["project_id"], "^[0-9a-f]{32}$")
        [k] = self.kept(run_id)["kept"]
        self.assertEqual((k["by"], k["given"]), ("user", False))
        status, full = self.c.get(f"/api/runs/{run_id}/kept?run={run_id}&step=a2")
        self.assertEqual(status, 200, full)
        self.assertEqual(full["text"], "done (cat, plan)")
        # Keeping it again changes nothing; another step under the name needs replace.
        self.assertTrue(self.ok(f"/api/runs/{run_id}/keep", KEEP)["unchanged"])
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/keep", {"step": "a1", "name": "x"}),
                            409, "not_keepable", "dispatcher turn")
        other = self.finished(assign("cat"), finish("ok"))
        self.assert_refused(self.c.post(f"/api/runs/{other}/keep", KEEP), 409, "name_used")
        replaced = self.ok(f"/api/runs/{other}/keep", dict(KEEP, replace=True))
        self.assertEqual(replaced["replaced"]["run_id"], run_id)
        # Removing: the page names the one it showed.
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/kept/remove",
                                        {"name": "规格", "run": run_id, "step": "a2"}),
                            409, "changed")
        removed = self.ok(f"/api/runs/{run_id}/kept/remove",
                          {"name": "规格", "run": other, "step": "a2"})
        self.assertEqual(removed["removed"]["run_id"], other)
        self.assertEqual(self.kept(run_id)["kept"], [])
        self.assert_refused(self.c.post(f"/api/runs/{run_id}/kept/remove", {"name": "规格"}),
                            404, "no_kept")
        self.assert_refused(self.c.get(f"/api/runs/{run_id}/kept?run={other}&step=a2"),
                            404, "no_kept")
        self.assertEqual(self.logs()[f"{run_id}.jsonl"], logs[f"{run_id}.jsonl"])

    def test_a_removal_hides_the_dispatchers_keep(self):
        run_id = self.keeping_run()
        self.ok(f"/api/runs/{run_id}/kept/remove", {"name": "SPEC"})
        self.assertEqual(self.kept(run_id)["kept"], [])
        second = self.finished(finish("done"))
        records = self.c.get(f"/api/runs/{second}")[1]["records"]
        [record] = [r["view"] for r in records if r["view"] and
                    r["view"]["kind"] == "project_record"]
        self.assertNotIn("kept", record)

    def test_bad_requests(self):
        run_id = self.finished(assign("cat"), finish("ok"))
        for path, body, status, code in (
                (f"/api/runs/{run_id}/keep", {"step": "a2"}, 400, "bad_request"),
                (f"/api/runs/{run_id}/keep", {"step": "a2", "name": "x", "extra": 1}, 400,
                 "bad_request"),
                (f"/api/runs/{run_id}/keep", {"step": "a2", "name": "a\nb"}, 400, "bad_name"),
                (f"/api/runs/{run_id}/keep", {"step": "a2", "name": "x" * 61}, 400, "bad_name"),
                (f"/api/runs/{run_id}/keep", {"step": "a2", "name": "x", "replace": "yes"}, 400,
                 "bad_request"),
                (f"/api/runs/{run_id}/keep", {"step": "a9", "name": "x"}, 409, "not_keepable"),
                ("/api/runs/nope/keep", {"step": "a2", "name": "x"}, 404, "no_run"),
                (f"/api/runs/{run_id}/kept/remove", {}, 400, "bad_request"),
                (f"/api/runs/{run_id}/kept/remove", {"name": "x", "run": run_id}, 400,
                 "bad_request"),
                ("/api/runs/nope/kept/remove", {"name": "x"}, 404, "no_run")):
            with self.subTest(path=path, body=body):
                self.assert_refused(self.c.post(path, body), status, code)
        self.assert_refused(self.c.get("/api/runs/nope/kept"), 404, "no_run")
        self.assertIsNone(self.file_bytes())

    def test_the_routes_need_the_token_and_changes_need_this_origin(self):
        run_id = self.finished(assign("cat"), finish("ok"))
        for method, path in (("GET", f"/api/runs/{run_id}/kept"),
                             ("POST", f"/api/runs/{run_id}/keep"),
                             ("POST", f"/api/runs/{run_id}/kept/remove")):
            with self.subTest(path=path):
                status, _, body = self.c.raw(method, path, b"{}" if method == "POST" else None,
                                             token=False,
                                             headers={"Content-Type": "application/json"})
                self.assertEqual((status, json.loads(body)["code"]), (401, "token"))
        for path, body in ((f"/api/runs/{run_id}/keep", KEEP),
                           (f"/api/runs/{run_id}/kept/remove", {"name": "规格"})):
            with self.subTest(path=path):
                self.assert_refused(self.c.post(path, body, origin="http://evil.example"), 403,
                                    "bad_origin")
                self.assert_refused(self.c.post(path, body, origin=False), 403, "bad_origin")
        self.assert_refused(self.c.get(f"/api/runs/{run_id}/kept", origin="http://evil.example"),
                            403, "bad_origin")
        self.assertIsNone(self.file_bytes())

    def test_a_broken_file_is_reported_and_never_written_over(self):
        run_id = self.keeping_run()
        for raw in (b"{", b"[]", b'{"version": 7}'):
            with self.subTest(raw=raw):
                with open(self.kept_path, "wb") as f:
                    f.write(raw)
                data = self.kept(run_id)
                self.assertFalse(data["ok"])
                self.assertEqual(data["kept"], [])
                self.assertTrue(data["error"])
                self.assert_refused(self.c.post(f"/api/runs/{run_id}/keep",
                                                {"step": "a2", "name": "x"}),
                                    409, "kept_unreadable", self.kept_path)
                self.assert_refused(self.c.post(f"/api/runs/{run_id}/kept/remove",
                                                {"name": "spec"}), 409, "kept_unreadable")
                self.assertEqual(self.file_bytes(), raw)
        os.remove(self.kept_path)
        self.ok(f"/api/runs/{run_id}/keep", {"step": "a2", "name": "x"})

    def test_another_process_changing_the_file_is_waited_for(self):
        run_id = self.finished(assign("cat"), finish("ok"))
        lock = RunLock(os.path.join(self.home, "runs"), kept_mod.LOCK_NAME)
        self.assertTrue(lock.acquire())
        if lock.unsupported:
            lock.release()
            self.skipTest(f"no file locks here: {lock.unsupported}")
        try:
            with mock.patch.object(kept_mod, "LOCK_WAIT", 0.3):
                self.assert_refused(self.c.post(f"/api/runs/{run_id}/keep", KEEP), 409, "busy")
            self.assertIsNone(self.file_bytes())
        finally:
            lock.release()
        self.ok(f"/api/runs/{run_id}/keep", KEEP)

    def test_settings_changes_name_the_new_settings(self):
        with open(self.settings_file, encoding="utf-8") as f:
            settings = json.load(f)
        settings["project_record_kept"] = 3
        status, data = self.c.post("/api/settings/preview", {"settings": settings})
        self.assertEqual(status, 200, data)
        paths = [c["path"] for c in data["changes"]]
        self.assertIn("project_record_kept", paths)
