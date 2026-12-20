"""The runs list grouped by project, folders and run names,
over real HTTP on 127.0.0.1, and the pure parts of ``crewdesk/groups.py``.

Every run belongs to a project (its key comes from the run's log); folders,
which project is in which folder and the names given to runs are kept in
``groups.json`` in the data folder, changed one operation at a time under a
lock and written in one step. Nothing real is started."""

import json
import os
import threading
import unittest
from unittest import mock

from crewdesk import groups as groups_file
from crewdesk.engine.project import ID_FILE, path_key
from crewdesk.engine.runlock import RunLock
from loop_support import finish
from test_gitsafe import git
from test_server import ServerTestCase

ROUTES = [  # (path, a valid body)
    ("/api/folders", {"name": "Work"}),
    ("/api/folders/{folder}/rename", {"name": "Play"}),
    ("/api/folders/{folder}/delete", {}),
    ("/api/projects/move", {"project": "{project}", "folder": None}),
    ("/api/runs/{run}/name", {"name": "a name"}),
]


class GroupsTestCase(ServerTestCase):
    def setUp(self):
        super().setUp()
        # A second project whose folder has the same name as the first one.
        self.other = os.path.join(self.tmp, "elsewhere", "project")
        os.makedirs(self.other)
        git(self.other, "init", "-q")

    @property
    def groups_path(self):
        return os.path.join(self.home, "groups.json")

    def finished_run(self, project=None, request="写一个统计字数的小工具"):
        run_id = self.start(finish("done"), project=project, request=request)
        self.c.wait(run_id, lambda s: s["end"] is not None)
        return run_id

    def project_key(self, folder):
        with open(os.path.join(folder, ".git", ID_FILE), encoding="ascii") as f:
            return "id:" + f.read().strip()

    def runs(self):
        status, data = self.c.get("/api/runs")
        self.assertEqual(status, 200, data)
        return data

    def groups(self):
        status, data = self.c.get("/api/groups")
        self.assertEqual(status, 200, data)
        return data

    def ok(self, path, body):
        status, data = self.c.post(path, body)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"], data)
        return data

    def file_bytes(self):
        try:
            with open(self.groups_path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def file_json(self):
        raw = self.file_bytes()
        return None if raw is None else json.loads(raw.decode("utf-8"))

    def logs(self):
        out = {}
        for name in sorted(os.listdir(os.path.join(self.home, "runs"))):
            with open(os.path.join(self.home, "runs", name), "rb") as f:
                out[name] = f.read()
        return out


class ProjectsTest(GroupsTestCase):
    def test_each_run_carries_its_project_and_the_projects_are_listed(self):
        first = self.finished_run()
        second = self.finished_run()
        third = self.finished_run(project=self.other)
        data = self.runs()
        rows = {r["run_id"]: r for r in data["runs"]}
        here, there = self.project_key(self.workdir), self.project_key(self.other)
        self.assertNotEqual(here, there)
        self.assertEqual((rows[first]["project"], rows[second]["project"], rows[third]["project"]),
                         (here, here, there))
        self.assertEqual(rows[first]["project_id"], here[3:])
        projects = {p["key"]: p for p in data["projects"]}
        self.assertEqual(set(projects), {here, there})
        self.assertEqual((projects[here]["workdir"], projects[here]["runs"]),
                         (os.path.realpath(self.workdir), 2))
        self.assertEqual(projects[there]["workdirs"], [os.path.realpath(self.other)])
        # No file yet: the groups are empty, and reading never writes one.
        self.assertEqual(data["groups"]["ok"], True)
        self.assertEqual((data["groups"]["folders"], data["groups"]["projects"],
                          data["groups"]["run_names"]), ([], {}, {}))
        self.assertEqual(self.groups()["file"], self.groups_path)
        self.assertIsNone(self.file_bytes())


class FolderTest(GroupsTestCase):
    def test_make_rename_and_delete_a_folder(self):
        run_id = self.finished_run()
        self.finished_run(project=self.other)
        key = self.project_key(self.workdir)
        made = self.ok("/api/folders", {"name": "  工作 "})
        folder = made["folder"]
        self.assertEqual(folder["name"], "工作")
        self.assertRegex(folder["id"], r"^f[0-9a-f]{16}$")
        self.assertEqual(made["groups"]["folders"], [folder])
        self.assertEqual(self.file_json(), {"version": 1, "folders": [folder], "projects": {},
                                            "run_names": {}})
        second = self.ok("/api/folders", {"name": "Later"})["folder"]
        renamed = self.ok(f"/api/folders/{folder['id']}/rename", {"name": "Work"})
        self.assertEqual(renamed["folder"], {"id": folder["id"], "name": "Work"})
        # Folders keep the order they were made in.
        self.assertEqual([f["name"] for f in self.groups()["folders"]], ["Work", "Later"])
        self.ok("/api/projects/move", {"project": key, "folder": folder["id"]})
        self.assertEqual(self.runs()["groups"]["projects"], {key: folder["id"]})
        logs = self.logs()
        deleted = self.ok(f"/api/folders/{folder['id']}/delete", {})
        self.assertEqual(deleted["moved_out"], [key])
        self.assertEqual(deleted["groups"]["folders"], [second])
        self.assertEqual(deleted["groups"]["projects"], {})
        # Deleting a folder touches no run and no project.
        self.assertEqual(self.logs(), logs)
        self.assertIn(run_id, {r["run_id"] for r in self.runs()["runs"]})
        self.assertEqual(self.file_json()["folders"], [second])
        self.assertEqual([n for n in os.listdir(self.home) if n.endswith(".tmp")], [])

    def test_folder_names_are_checked(self):
        self.ok("/api/folders", {"name": "Work"})
        before = self.file_bytes()
        for body, code in (({"name": ""}, "bad_name"), ({"name": "   "}, "bad_name"),
                           ({"name": "a\nb"}, "bad_name"), ({"name": "tab\there"}, "bad_name"),
                           ({"name": "x" * 61}, "bad_name"), ({"name": 3}, "bad_request"),
                           ({"name": None}, "bad_request"), ({}, "bad_request"),
                           ({"name": "ok", "extra": 1}, "bad_request")):
            with self.subTest(body=body):
                self.assert_refused(self.c.post("/api/folders", body), 400, code)
        self.assert_refused(self.c.post("/api/folders", {"name": " work "}), 409,
                            "duplicate_name")
        self.assertEqual(self.file_bytes(), before)
        # 60 characters (not bytes) are allowed.
        self.ok("/api/folders", {"name": "字" * 60})

    def test_renaming_and_deleting_check_the_folder(self):
        a = self.ok("/api/folders", {"name": "A"})["folder"]
        self.ok("/api/folders", {"name": "B"})
        before = self.file_bytes()
        self.assert_refused(self.c.post(f"/api/folders/{a['id']}/rename", {"name": "b"}), 409,
                            "duplicate_name")
        self.assert_refused(self.c.post(f"/api/folders/{a['id']}/rename", {"name": ""}), 400,
                            "bad_name")
        for fid in ("f0000000000000000", "nothing", "..", "F" + a["id"][1:]):
            with self.subTest(folder=fid):
                self.assert_refused(self.c.post(f"/api/folders/{fid}/rename", {"name": "C"}),
                                    404, "no_folder")
                self.assert_refused(self.c.post(f"/api/folders/{fid}/delete", {}), 404,
                                    "no_folder")
        self.assert_refused(self.c.post(f"/api/folders/{a['id']}/delete", {"x": 1}), 400,
                            "bad_request")
        self.assertEqual(self.file_bytes(), before)
        # A folder may take its own name in another case.
        self.assertEqual(self.ok(f"/api/folders/{a['id']}/rename", {"name": "a"})["folder"]["name"],
                         "a")

    def test_there_is_a_limit_on_folders(self):
        with mock.patch.object(groups_file, "MAX_FOLDERS", 3):
            for i in range(3):
                self.ok("/api/folders", {"name": f"F{i}"})
            self.assert_refused(self.c.post("/api/folders", {"name": "F3"}), 409, "too_many")


class MoveTest(GroupsTestCase):
    def test_move_a_project_into_a_folder_and_back_out(self):
        self.finished_run()
        self.finished_run(project=self.other)
        here, there = self.project_key(self.workdir), self.project_key(self.other)
        folder = self.ok("/api/folders", {"name": "Work"})["folder"]
        moved = self.ok("/api/projects/move", {"project": there, "folder": folder["id"]})
        self.assertEqual(moved["groups"]["projects"], {there: folder["id"]})
        self.assertEqual(self.file_json()["projects"], {there: folder["id"]})
        out = self.ok("/api/projects/move", {"project": there, "folder": None})
        self.assertEqual(out["groups"]["projects"], {})
        # Moving out what is already out changes nothing (and writes nothing).
        before = self.file_bytes()
        self.ok("/api/projects/move", {"project": here, "folder": None})
        self.assertEqual(self.file_bytes(), before)

    def test_bad_moves_are_refused(self):
        self.finished_run()
        here = self.project_key(self.workdir)
        folder = self.ok("/api/folders", {"name": "Work"})["folder"]
        before = self.file_bytes()
        cases = (
            ({"project": here, "folder": "f0000000000000000"}, 404, "no_folder"),
            ({"project": "id:" + "0" * 32, "folder": folder["id"]}, 404, "no_project"),
            ({"project": "path:" + path_key(self.other), "folder": folder["id"]}, 404,
             "no_project"),
            ({"project": "somewhere", "folder": folder["id"]}, 400, "bad_request"),
            ({"project": "id:xyz", "folder": folder["id"]}, 400, "bad_request"),
            ({"project": 5, "folder": folder["id"]}, 400, "bad_request"),
            ({"project": here, "folder": 7}, 400, "bad_request"),
            ({"project": here}, 400, "bad_request"),
            ({"folder": folder["id"]}, 400, "bad_request"),
            ({"project": here, "folder": None, "x": 1}, 400, "bad_request"),
        )
        for body, status, code in cases:
            with self.subTest(body=body):
                self.assert_refused(self.c.post("/api/projects/move", body), status, code)
        self.assertEqual(self.file_bytes(), before)


class RunNameTest(GroupsTestCase):
    def test_name_a_run_and_clear_the_name(self):
        run_id = self.finished_run()
        logs = self.logs()
        named = self.ok(f"/api/runs/{run_id}/name", {"name": "  统计字数  "})
        self.assertEqual(named["name"], "统计字数")
        self.assertEqual(named["groups"]["run_names"], {run_id: "统计字数"})
        self.assertEqual(self.file_json()["run_names"], {run_id: "统计字数"})
        self.assertEqual(self.runs()["groups"]["run_names"], {run_id: "统计字数"})
        # The request stays as it was: the name is not in the log.
        self.assertEqual(self.logs(), logs)
        self.assertEqual(self.c.state(run_id)["request"], "写一个统计字数的小工具")
        for empty in ("", "   "):
            with self.subTest(name=empty):
                self.ok(f"/api/runs/{run_id}/name", {"name": "again"})
                cleared = self.ok(f"/api/runs/{run_id}/name", {"name": empty})
                self.assertIsNone(cleared["name"])
                self.assertEqual(self.file_json()["run_names"], {})

    def test_bad_names_and_unknown_runs_are_refused(self):
        run_id = self.finished_run()
        self.ok(f"/api/runs/{run_id}/name", {"name": "kept"})
        before = self.file_bytes()
        for body, code in (({"name": "x" * 121}, "bad_name"), ({"name": "two\nlines"}, "bad_name"),
                           ({"name": None}, "bad_request"), ({"name": 1}, "bad_request"),
                           ({}, "bad_request"), ({"name": "x", "y": 2}, "bad_request")):
            with self.subTest(body=body):
                self.assert_refused(self.c.post(f"/api/runs/{run_id}/name", body), 400, code)
        for other in ("20991231-000000-none", "..", "a%2Fb"):
            with self.subTest(run=other):
                self.assert_refused(self.c.post(f"/api/runs/{other}/name", {"name": "x"}), 404,
                                    "no_run")
        self.assertEqual(self.file_bytes(), before)
        self.ok(f"/api/runs/{run_id}/name", {"name": "字" * 120})


class AccessTest(GroupsTestCase):
    def test_changes_need_the_token_and_the_page_origin(self):
        run_id = self.finished_run()
        folder = self.ok("/api/folders", {"name": "Keep"})["folder"]
        key = self.project_key(self.workdir)
        before = self.file_bytes()

        def fill(value):
            if isinstance(value, str):
                return value.format(folder=folder["id"], run=run_id, project=key)
            if isinstance(value, dict):
                return {k: fill(v) for k, v in value.items()}
            return value

        for path, body in ROUTES:
            path, body = fill(path), fill(body)
            with self.subTest(path=path):
                for token in (False, "wrong-token-0123456789-abcdefghijklmnopqrst"):
                    self.assert_refused(self.c.post(path, body, token=token), 401, "token")
                for origin in (False, "http://evil.example", "null"):
                    self.assert_refused(self.c.post(path, body, origin=origin), 403,
                                        "bad_origin")
                self.assert_refused(self.c.post(path, body, headers={"Sec-Fetch-Site":
                                                                     "cross-site"}),
                                    403, "bad_origin")
                status, headers, _ = self.c.raw("GET", path)
                self.assertEqual((status, headers.get("allow")), (405, "POST"))
                status, _, _ = self.c.raw("POST", path, json.dumps(body).encode("utf-8"),
                                          headers={"Content-Type": "text/plain"})
                self.assertEqual(status, 415)
        self.assertEqual(self.file_bytes(), before)
        self.assert_refused(self.c.get("/api/groups", token=False), 401, "token")
        self.assert_refused(self.c.get("/api/groups", origin="http://evil.example"), 403,
                            "bad_origin")
        status, headers, _ = self.c.raw("POST", "/api/groups", b"{}",
                                        headers={"Content-Type": "application/json"})
        self.assertEqual((status, headers.get("allow")), (405, "GET"))


class PersistenceTest(GroupsTestCase):
    def test_folders_and_names_are_kept_across_a_restart(self):
        run_id = self.finished_run()
        key = self.project_key(self.workdir)
        folder = self.ok("/api/folders", {"name": "Work"})["folder"]
        self.ok("/api/projects/move", {"project": key, "folder": folder["id"]})
        self.ok(f"/api/runs/{run_id}/name", {"name": "留着"})
        before = self.groups()
        self.served.close()
        self.served = self.serve()
        after = self.groups()
        self.assertEqual(after, before)
        self.assertEqual((after["folders"], after["projects"], after["run_names"]),
                         ([folder], {key: folder["id"]}, {run_id: "留着"}))
        row = [r for r in self.runs()["runs"] if r["run_id"] == run_id][0]
        self.assertEqual(row["project"], key)


class BrokenFileTest(GroupsTestCase):
    def broken_contents(self):
        folder = {"id": "f0123456789abcdef", "name": "A"}
        good = {"version": 1, "folders": [folder], "projects": {}, "run_names": {}}
        return [
            b"{broken",
            b"\xff\xfe not utf-8",
            b"[]",
            json.dumps(dict(good, version=2)).encode(),
            json.dumps(dict(good, extra=True)).encode(),
            json.dumps(dict(good, projects={"id:" + "a" * 32: "f9999999999999999"})).encode(),
            json.dumps(dict(good, folders=[folder, dict(folder, name="B")])).encode(),
            json.dumps(dict(good, folders=[folder, {"id": "f1111111111111111", "name": "a"}]))
            .encode(),
            json.dumps(dict(good, run_names={"r1": " spaced "})).encode(),
            json.dumps(dict(good, run_names={"../x": "n"})).encode(),
        ]

    def test_a_broken_file_is_never_written_over(self):
        run_id = self.finished_run()
        key = self.project_key(self.workdir)
        for raw in self.broken_contents():
            with self.subTest(raw=raw[:80]):
                with open(self.groups_path, "wb") as f:
                    f.write(raw)
                view = self.groups()
                self.assertFalse(view["ok"])
                self.assertTrue(view["error"])
                self.assertEqual((view["folders"], view["projects"], view["run_names"]),
                                 ([], {}, {}))
                data = self.runs()  # the list still works, grouped by project only
                self.assertFalse(data["groups"]["ok"])
                self.assertEqual(data["runs"][0]["project"], key)
                for path, body in (("/api/folders", {"name": "New"}),
                                   ("/api/folders/f0123456789abcdef/rename", {"name": "B"}),
                                   ("/api/folders/f0123456789abcdef/delete", {}),
                                   ("/api/projects/move", {"project": key, "folder": None}),
                                   (f"/api/runs/{run_id}/name", {"name": "n"})):
                    self.assert_refused(self.c.post(path, body), 409, "groups_unreadable",
                                        self.groups_path)
                self.assertEqual(self.file_bytes(), raw)
        os.remove(self.groups_path)
        self.assertTrue(self.groups()["ok"])
        self.ok("/api/folders", {"name": "Fresh"})

    def test_a_file_that_cannot_be_read_is_reported(self):
        os.makedirs(self.groups_path)  # a folder where the file should be
        view = self.groups()
        self.assertFalse(view["ok"])
        self.assertIn("cannot read", view["error"])
        self.assert_refused(self.c.post("/api/folders", {"name": "New"}), 409,
                            "groups_unreadable")
        self.assertTrue(os.path.isdir(self.groups_path))


class EntriesTest(GroupsTestCase):
    def test_entries_for_runs_and_projects_that_are_gone_are_kept(self):
        self.finished_run()
        folder = {"id": "f0123456789abcdef", "name": "Old"}
        gone_project = "id:" + "0" * 32
        with open(self.groups_path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "folders": [folder], "projects": {gone_project: folder["id"]},
                       "run_names": {"20200101-000000-gone": "an old run"}}, f)
        view = self.groups()
        self.assertTrue(view["ok"], view)
        self.ok("/api/folders", {"name": "New"})
        written = self.file_json()
        self.assertEqual(written["projects"], {gone_project: folder["id"]})
        self.assertEqual(written["run_names"], {"20200101-000000-gone": "an old run"})
        # Deleting the folder moves the gone project out, like any other.
        self.ok(f"/api/folders/{folder['id']}/delete", {})
        self.assertEqual(self.file_json()["projects"], {})


class ConcurrencyTest(GroupsTestCase):
    def test_two_threads_never_lose_each_others_changes(self):
        first = self.finished_run()
        second = self.finished_run(project=self.other)
        key = self.project_key(self.other)
        errors = []

        def work(tag, run_id):
            try:
                for i in range(12):
                    status, data = self.c.post("/api/folders", {"name": f"{tag}-{i}"})
                    if status != 200:
                        errors.append(data)
                    status, data = self.c.post(f"/api/runs/{run_id}/name",
                                               {"name": f"{tag} {i}"})
                    if status != 200:
                        errors.append(data)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(repr(exc))

        threads = [threading.Thread(target=work, args=("A", first)),
                   threading.Thread(target=work, args=("B", second))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        written = self.file_json()
        self.assertEqual(sorted(f["name"] for f in written["folders"]),
                         sorted([f"A-{i}" for i in range(12)] + [f"B-{i}" for i in range(12)]))
        self.assertEqual(written["run_names"], {first: "A 11", second: "B 11"})
        self.assertEqual(self.groups()["folders"], written["folders"])
        self.assertEqual([n for n in os.listdir(self.home) if n.endswith(".tmp")], [])
        # The service itself, from many threads at once.
        folder = written["folders"][0]["id"]
        service = self.served.service
        out = []

        def change(i):
            if i % 2:
                out.append(service.create_folder({"name": f"S-{i}"}))
            else:
                out.append(service.move_project({"project": key, "folder": folder}))

        threads = [threading.Thread(target=change, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(len(out), 8)
        written = self.file_json()
        names = {f["name"] for f in written["folders"]}
        self.assertEqual({f"S-{i}" for i in range(1, 8, 2)} - names, set())
        self.assertEqual(written["projects"], {key: folder})

    def test_another_process_changing_the_file_is_waited_for(self):
        lock = RunLock(os.path.join(self.home, "runs"), groups_file.LOCK_NAME)
        self.assertTrue(lock.acquire())
        if lock.unsupported:
            lock.release()
            self.skipTest(f"no file locks here: {lock.unsupported}")
        try:
            with mock.patch.object(groups_file, "LOCK_WAIT", 0.3):
                self.assert_refused(self.c.post("/api/folders", {"name": "Wait"}), 409, "busy")
            self.assertIsNone(self.file_bytes())
        finally:
            lock.release()
        self.ok("/api/folders", {"name": "Wait"})


class ProjectKeysTest(unittest.TestCase):
    """Which project a runs-list row belongs to (no server)."""

    def test_keys(self):
        a, b = "a" * 32, "b" * 32
        root = os.path.abspath(os.sep)
        p = os.path.join(root, "work", "p")
        q = os.path.join(root, "work", "q")
        r = os.path.join(root, "work", "r")
        rows = [
            {"run_id": "1", "workdir": p, "project_id": a, "started": "2026-12-08T01:00:00"},
            {"run_id": "2", "workdir": p, "project_id": None, "started": "2026-12-01T01:00:00"},
            {"run_id": "3", "workdir": q, "project_id": None, "started": "2026-12-02T01:00:00"},
            {"run_id": "4", "workdir": r, "project_id": a, "started": "2026-12-03T01:00:00"},
            {"run_id": "5", "workdir": r, "project_id": b, "started": "2026-12-04T01:00:00"},
            {"run_id": "6", "workdir": r, "project_id": None, "started": "2026-12-05T01:00:00"},
            {"run_id": "7", "status": "unreadable", "error": "bad"},
        ]
        groups_file.project_keys(rows)
        self.assertEqual([x["project"] for x in rows], [
            "id:" + a,  # its own id
            "id:" + a,  # no id: the one id seen in its folder
            "path:" + path_key(q),  # no id anywhere in its folder
            "id:" + a, "id:" + b,
            "path:" + path_key(r),  # two ids seen in its folder: by path
            None,  # no folder
        ])
        projects = {x["key"]: x for x in groups_file.projects_json(rows)}
        self.assertEqual(set(projects), {"id:" + a, "id:" + b, "path:" + path_key(q),
                                         "path:" + path_key(r)})
        # The newest run's folder first (run 1 in p, then run 4 in r).
        self.assertEqual(projects["id:" + a]["workdirs"], [p, r])
        self.assertEqual((projects["id:" + a]["workdir"], projects["id:" + a]["runs"]), (p, 3))

    def test_names_and_keys(self):
        self.assertEqual(groups_file.clean_name("  x  ", "folder name", 5, False), "x")
        for bad in ("", "  ", "a b", "a\x7fb", "123456"):
            with self.subTest(name=bad):
                with self.assertRaises(groups_file.Refused):
                    groups_file.clean_name(bad, "folder name", 5, False)
        self.assertEqual(groups_file.clean_name(" ", "run name", 5, True), "")
        self.assertEqual(groups_file.check_project_key("id:" + "c" * 32), "id:" + "c" * 32)
        for bad in ("id:" + "C" * 32, "path:", "path:a\nb", "x:y", None, "path:" + "a" * 5000):
            with self.subTest(key=bad):
                with self.assertRaises(groups_file.Refused):
                    groups_file.check_project_key(bad)


if __name__ == "__main__":
    unittest.main()
