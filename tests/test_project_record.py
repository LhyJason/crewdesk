"""The project record (DESIGN section 18, step 1): which project a folder is,
what each earlier run did, what the dispatcher is shown, and the commands."""

import io
import json
import os
import shutil
import unittest
from unittest import mock

from crewdesk import cli
from crewdesk.engine.gitsafe import find_git
from crewdesk.engine.log import replay_file
from crewdesk.engine.loop import Engine
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.engine.project import (
    ID_FILE,
    ProjectIdentity,
    RunHead,
    build_record,
    find_git_dirs,
    identify,
    markdown,
    prompt_section,
    read_project_id,
    same_project,
)
from fake_clis.scripted import ScriptedDispatcher, ScriptedMember
from loop_support import ask, assign, finish, team
from support import TempDirTestCase
from test_gitsafe import git, make_repo, snapshot

GIT = find_git()
needs_git = unittest.skipIf(GIT is None, "git is not installed")


def two_questions():
    return {"action": "ask_user", "say": "先定两件事", "questions": [
        {"question": "用中文还是英文？", "options": ["中文", "英文"]},
        {"question": "程序叫什么名字？"}]}


class RecordTestCase(TempDirTestCase):
    """Runs several tasks into one runs folder with scripted members."""

    def run_task(self, run_id, workdir, request, *replies, record_runs=5):
        self.dispatcher = ScriptedDispatcher(list(replies))
        adapters = {"lead-tool": self.dispatcher, "ann-tool": ScriptedMember(files=("app.py",)),
                    "bob-tool": ScriptedMember(files=("test_app.py",)),
                    "cat-tool": ScriptedMember(files=())}
        self.adapters = adapters
        return Engine.start(self.runs_dir, request, team(), adapters, workdir, run_id=run_id,
                            fsync=False, record_runs=record_runs, workspace=NoSnapshots())

    # The four kinds of earlier runs -------------------------------------------

    def finished_run(self, run_id, workdir, request="写一个 app.py"):
        engine = self.run_task(run_id, workdir, request, two_questions(),
                               assign("ann", "edit", "write", "实现"),
                               assign("cat", "read", "review", "审查"),
                               finish("app.py 已写好，cat 审查过。"))
        self.assertEqual(engine.advance(), "waiting")
        engine.answer("q1", "中文")
        engine.answer("q2", "greet")
        engine.reply("continue")
        self.assertEqual(engine.advance(), "waiting")  # first write
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        return engine

    def unreviewed_run(self, run_id, workdir, request="改一下 app.py"):
        engine = self.run_task(run_id, workdir, request, assign("ann", "edit", "write", "改"),
                               finish("改好了，没人审。"))
        self.assertEqual(engine.advance(), "waiting")  # first write
        engine.reply("approve")
        self.assertEqual(engine.advance(), "waiting")  # finish check
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        return engine

    def stopped_run(self, run_id, workdir, request="再加个功能"):
        engine = self.run_task(run_id, workdir, request, ask("要不要加颜色？", ["要", "不要"]))
        self.assertEqual(engine.advance(), "waiting")
        engine.stop("先不做了")
        self.assertEqual(engine.state.status, "stopped")
        return engine

    def paused_run(self, run_id, workdir, request="做第三件事"):
        engine = self.run_task(run_id, workdir, request, two_questions())
        self.assertEqual(engine.advance(), "waiting")
        engine.answer("q2", "tool")
        return engine


class EntryTests(RecordTestCase):
    def entries(self, **kwargs):
        record = build_record(self.runs_dir, identify(self.workdir, create=False), **kwargs)
        return {e["run_id"]: e for e in record["runs"]}, record

    def test_finished_run_with_several_questions_in_one_ask(self):
        self.finished_run("r1", self.workdir)
        entry = self.entries()[0]["r1"]
        self.assertEqual(entry["request"], "写一个 app.py")
        self.assertEqual(entry["answers"], [
            {"id": "q1", "question": "用中文还是英文？", "answer": "中文"},
            {"id": "q2", "question": "程序叫什么名字？", "answer": "greet"}])
        self.assertEqual(entry["unanswered"], [])
        self.assertEqual(entry["files"], ["app.py"])
        self.assertEqual(entry["end"], "finished")
        self.assertEqual(entry["report"], "app.py 已写好，cat 审查过。")
        self.assertEqual(entry["unreviewed"], [])

    def test_run_with_unreviewed_changes(self):
        self.unreviewed_run("r1", self.workdir)
        entry = self.entries()[0]["r1"]
        self.assertEqual(entry["end"], "finished")
        self.assertEqual(entry["unreviewed"],
                         [{"assignment": "a2", "member": "ann", "files": ["app.py"]}])
        text = prompt_section(self.entries()[1])
        self.assertIn("with changes not reviewed or tested by another member: a2 by ann "
                      "(app.py)", text)

    def test_run_ended_by_the_user(self):
        self.stopped_run("r1", self.workdir)
        entry = self.entries()[0]["r1"]
        self.assertEqual(entry["end"], "stopped")
        self.assertEqual(entry["stop_note"], "先不做了")
        self.assertNotIn("report", entry)
        self.assertEqual(entry["unanswered"], [{"id": "q1", "question": "要不要加颜色？"}])
        self.assertIn("How it ended: ended by the user", prompt_section(self.entries()[1]))

    def test_unfinished_run(self):
        self.paused_run("r1", self.workdir)
        entry = self.entries()[0]["r1"]
        self.assertEqual(entry["end"], "waiting")
        self.assertEqual(entry["answers"],
                         [{"id": "q2", "question": "程序叫什么名字？", "answer": "tool"}])
        self.assertEqual(entry["unanswered"], [{"id": "q1", "question": "用中文还是英文？"}])
        self.assertIn("waiting_for", entry)
        self.assertIn("unfinished: still paused", prompt_section(self.entries()[1]))

    def test_secrets_are_scrubbed(self):
        self.finished_run("r1", self.workdir, request="用 token abcd1234efgh5678 登录")
        with mock.patch.dict(os.environ, {"DEMO_API_KEY": "abcd1234efgh5678"}):
            entry, record = self.entries()
        self.assertNotIn("abcd1234efgh5678", json.dumps(record, ensure_ascii=False))
        self.assertIn("[redacted]", entry["r1"]["request"])


class IdentityTests(TempDirTestCase):
    def test_a_folder_that_is_not_a_git_repository(self):
        identity = identify(self.workdir, create=True)
        self.assertIsNone(identity.id)
        self.assertEqual(identity.match, "path")
        self.assertIn("not inside a git repository", identity.note)
        self.assertEqual(os.listdir(self.workdir), [])

    def test_an_empty_dot_git_folder_is_not_a_repository(self):
        os.makedirs(os.path.join(self.workdir, ".git"))
        self.assertIsNone(find_git_dirs(self.workdir))
        self.assertIsNone(identify(self.workdir, create=True).id)
        self.assertEqual(os.listdir(os.path.join(self.workdir, ".git")), [])

    def test_ceiling_directories_are_honoured(self):
        os.makedirs(os.path.join(self.tmp, ".git", "objects"))
        with open(os.path.join(self.tmp, ".git", "HEAD"), "w") as f:
            f.write("ref: refs/heads/main\n")
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": self.tmp}):
            self.assertIsNone(find_git_dirs(self.workdir))
        self.assertEqual(find_git_dirs(self.workdir).top, self.tmp)


@needs_git
class GitIdentityTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(os.path.join(self.tmp, "repo"))

    def test_first_run_writes_the_id_into_the_git_dir_only(self):
        # The user's own state: another branch, a staged and an unstaged
        # change and an untracked file.
        git(self.repo, "checkout", "-q", "-b", "feature")
        with open(os.path.join(self.repo, "a.txt"), "a", encoding="utf-8") as f:
            f.write("staged\n")
        git(self.repo, "add", "a.txt")
        with open(os.path.join(self.repo, "a.txt"), "a", encoding="utf-8") as f:
            f.write("unstaged\n")
        with open(os.path.join(self.repo, "new.txt"), "w", encoding="utf-8") as f:
            f.write("untracked\n")
        before = snapshot(self.repo)
        files_before = sorted(os.listdir(self.repo))

        identity = identify(self.repo, create=True)
        self.assertTrue(identity.created)
        self.assertRegex(identity.id, r"^[0-9a-f]{32}$")
        self.assertEqual(read_project_id(os.path.join(self.repo, ".git")), (identity.id, None))
        self.assertEqual(snapshot(self.repo), before)
        self.assertEqual(sorted(os.listdir(self.repo)), files_before)
        self.assertEqual(git(self.repo, "check-ignore", "-q", f".git/{ID_FILE}",
                             check=False).returncode, 1)
        # Later runs read the same id and write nothing.
        again = identify(self.repo, create=True)
        self.assertEqual((again.id, again.created), (identity.id, False))
        self.assertEqual(identify(os.path.join(self.repo), create=False).id, identity.id)

    def test_a_subfolder_is_the_same_project(self):
        first = identify(self.repo, create=True)
        sub = os.path.join(self.repo, "pkg", "sub")
        os.makedirs(sub)
        self.assertEqual(identify(sub, create=True).id, first.id)

    def test_showing_does_not_write(self):
        identity = identify(self.repo, create=False)
        self.assertIsNone(identity.id)
        self.assertIn("no project id yet", identity.note)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", ID_FILE)))

    def test_moved_folder_keeps_its_id(self):
        first = identify(self.repo, create=True)
        moved = os.path.join(self.tmp, "renamed")
        shutil.move(self.repo, moved)
        self.assertEqual(identify(moved, create=True).id, first.id)

    def test_a_clone_is_a_new_project(self):
        first = identify(self.repo, create=True)
        clone = os.path.join(self.tmp, "clone")
        git(self.tmp, "clone", "-q", self.repo, clone)
        second = identify(clone, create=True)
        self.assertTrue(second.created)
        self.assertNotEqual(second.id, first.id)

    def test_linked_worktrees_share_the_id(self):
        worktree = os.path.join(self.tmp, "wt")
        git(self.repo, "worktree", "add", "-q", "-b", "other", worktree)
        dirs = find_git_dirs(worktree)
        self.assertNotEqual(dirs.git_dir, dirs.common_dir)
        from_worktree = identify(worktree, create=True)
        self.assertTrue(from_worktree.created)
        self.assertTrue(os.path.exists(os.path.join(self.repo, ".git", ID_FILE)))
        self.assertEqual(identify(self.repo, create=True).id, from_worktree.id)

    def test_a_file_that_is_not_an_id_is_left_alone(self):
        path = os.path.join(self.repo, ".git", ID_FILE)
        with open(path, "w") as f:
            f.write("something else\n")
        identity = identify(self.repo, create=True)
        self.assertIsNone(identity.id)
        self.assertIn("left as it is", identity.note)
        with open(path) as f:
            self.assertEqual(f.read(), "something else\n")

    def test_without_git_no_id_is_written(self):
        with mock.patch.dict(os.environ, {"PATH": ""}):
            identity = identify(self.repo, create=True)
        self.assertIsNone(identity.id)
        self.assertIn("git could not confirm", identity.note)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", ID_FILE)))

    def test_hostile_config_does_not_run_when_the_id_is_written(self):
        marker = os.path.join(self.tmp, "MARKER")
        command = f"!echo ran > '{marker.replace(os.sep, '/')}'"
        git(self.repo, "config", "alias.rev-parse", command)
        script = os.path.join(self.tmp, "fsmonitor.sh")
        with open(script, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"#!/bin/sh\necho ran > '{marker.replace(os.sep, '/')}'\n")
        os.chmod(script, 0o755)
        git(self.repo, "config", "core.fsmonitor", '"' + script.replace(os.sep, "/") + '"')
        git(self.repo, "config", "core.hooksPath", self.tmp.replace(os.sep, "/"))
        self.assertTrue(identify(self.repo, create=True).created)
        self.assertFalse(os.path.exists(marker))


class MatchingTests(unittest.TestCase):
    """Which earlier runs belong to the project, on made-up log heads."""

    def head(self, run_id, workdir, project_id=None, started=None):
        return RunHead(run_id=run_id, path=run_id, started=started or run_id,
                       request="r", workdir=workdir, project_id=project_id)

    def test_matching(self):
        x, y = "a" * 32, "b" * 32
        heads = [
            self.head("1", "/old/place"),  # before ids: the project was here
            self.head("2", "/old/place", x),  # first run with the id
            self.head("3", "/new/place", x),  # after a move
            self.head("4", "/elsewhere"),  # another project, no id
            self.head("5", "/elsewhere", y),  # another project
            self.head("6", "/new/place"),  # outside git later, same folder
        ]
        here = ProjectIdentity("/new/place", x, "id")
        self.assertEqual([h.run_id for h in same_project(here, heads)], ["1", "2", "3", "6"])
        by_path = ProjectIdentity("/elsewhere", None, "path")
        self.assertEqual([h.run_id for h in same_project(by_path, heads)], ["4", "5"])
        clone = ProjectIdentity("/clone", "c" * 32, "id")
        self.assertEqual(same_project(clone, heads), [])

    def test_oldest_first(self):
        heads = [self.head("b", "/p", started="2026-12-06T02"),
                 self.head("a", "/p", started="2026-12-06T01")]
        here = ProjectIdentity("/p", None, "path")
        self.assertEqual([h.run_id for h in same_project(here, heads)], ["a", "b"])


def strip_project_record(path, repo=None):
    """Turn a log into one written before project records existed (and, with
    ``repo``, take away the id that run wrote, as ids did not exist yet)."""
    if repo is not None:
        os.remove(os.path.join(repo, ".git", ID_FILE))
    with open(path, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f]
    rows = [r for r in rows if r["type"] != "project_record"]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for seq, row in enumerate(rows, start=1):
            row["seq"] = seq
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


@needs_git
class ProjectAcrossRunsTests(RecordTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(os.path.join(self.tmp, "repo"))

    def record_of(self, engine):
        return engine.state.project_record

    def ids(self, record):
        return [e["run_id"] for e in record["older"]] + [e["run_id"] for e in record["runs"]]

    def test_old_log_without_id_matched_by_path_and_kept_after_a_move(self):
        old = self.finished_run("old", self.repo)
        strip_project_record(old.log.path, self.repo)
        # The first run with ids writes the id and finds the old log by path.
        first = self.finished_run("first", self.repo)
        self.assertEqual(self.ids(self.record_of(first)), ["old"])
        self.assertTrue(self.record_of(first)["project"]["created"])
        moved = os.path.join(self.tmp, "moved")
        shutil.move(self.repo, moved)
        later = self.finished_run("later", moved)
        record = self.record_of(later)
        self.assertEqual(record["project"]["match"], "id")
        self.assertEqual(self.ids(record), ["old", "first"])

    def test_a_clone_starts_a_new_record(self):
        self.finished_run("one", self.repo)
        clone = os.path.join(self.tmp, "clone")
        git(self.tmp, "clone", "-q", self.repo, clone)
        engine = self.finished_run("two", clone)
        self.assertEqual(self.ids(self.record_of(engine)), [])
        self.assertIn("No earlier runs of this project were found",
                      prompt_section(self.record_of(engine)))

    def test_a_linked_worktree_shares_the_record(self):
        self.finished_run("main", self.repo)
        worktree = os.path.join(self.tmp, "wt")
        git(self.repo, "worktree", "add", "-q", "-b", "other", worktree)
        engine = self.finished_run("side", worktree)
        self.assertEqual(self.ids(self.record_of(engine)), ["main"])

    def test_folder_outside_git_is_matched_by_path(self):
        plain = os.path.join(self.tmp, "plain")
        other = os.path.join(self.tmp, "other")
        os.makedirs(plain)
        os.makedirs(other)
        self.finished_run("p1", plain)
        self.finished_run("o1", other)
        self.finished_run("g1", self.repo)
        engine = self.finished_run("p2", plain)
        record = self.record_of(engine)
        self.assertEqual(record["project"]["match"], "path")
        self.assertIn("not inside a git repository", record["project"]["note"])
        self.assertEqual(self.ids(record), ["p1"])
        self.assertEqual(os.listdir(plain), [])

    def test_the_real_trial_log_shows_up_for_its_folder(self):
        """A log in the shape of an early real run (written before
        ids existed) belongs to its folder."""
        old = self.finished_run("20260101-000000-abc123", self.repo)
        strip_project_record(old.log.path, self.repo)
        with open(old.log.path, encoding="utf-8") as f:
            self.assertNotIn("project_record", f.read())
        record = build_record(self.runs_dir, identify(self.repo, create=False))
        self.assertEqual(record["project"]["match"], "path")
        self.assertEqual(self.ids(record), ["20260101-000000-abc123"])
        new = self.finished_run("next", self.repo)
        self.assertEqual(self.record_of(new)["project"]["match"], "id")
        self.assertEqual(self.ids(self.record_of(new)), ["20260101-000000-abc123"])


class PromptTests(RecordTestCase):
    def test_most_recent_in_full_older_as_one_line(self):
        self.finished_run("r1", self.workdir, request="第一件事\n第二行")
        self.unreviewed_run("r2", self.workdir)
        self.stopped_run("r3", self.workdir)
        engine = self.run_task("r4", self.workdir, "第四件", ask(), record_runs=2)
        engine.advance()
        record = engine.state.project_record
        self.assertEqual([e["run_id"] for e in record["older"]], ["r1"])
        self.assertEqual([e["run_id"] for e in record["runs"]], ["r2", "r3"])
        self.assertEqual(record["older"][0]["request"], "第一件事 第二行")
        prompt = self.dispatcher.prompts[0]
        self.assertIn("- Run r1 (started ", prompt)
        self.assertIn("finished): 第一件事 第二行", prompt)
        self.assertIn("### Run r2", prompt)
        self.assertIn("### Run r3", prompt)
        self.assertNotIn("### Run r1", prompt)
        # By run id, not by substring: a temp folder name may contain "r4".
        self.assertNotIn("r4", [e["run_id"] for e in record["runs"] + record["older"]])
        self.assertIn("It may be out of date", prompt)
        self.assertIn("The code in the project is what counts", prompt)
        # Before the parts that change from turn to turn.
        self.assertLess(prompt.index("## Project record"), prompt.index("## Team"))

    def test_zero_full_runs(self):
        self.finished_run("r1", self.workdir)
        engine = self.run_task("r2", self.workdir, "x", ask(), record_runs=0)
        self.assertEqual(engine.state.project_record["runs"], [])
        self.assertEqual(len(engine.state.project_record["older"]), 1)

    def section(self, prompt):
        start = prompt.index("## Project record")
        return prompt[start:prompt.index("## Team")]

    def test_same_record_after_resume_even_when_other_runs_changed(self):
        self.finished_run("r1", self.workdir)
        paused = self.paused_run("r2", self.workdir)
        engine = self.run_task("r3", self.workdir, "第三个任务", ask(), assign("cat", "read"),
                               finish("好"))
        dispatcher = self.dispatcher
        self.assertEqual(engine.advance(), "waiting")
        first = self.section(dispatcher.prompts[0])
        self.assertIn("unfinished: still paused", first)
        # Meanwhile the paused run finishes and another run is made.
        paused.answer("q1", "英文")
        paused.reply("stop", "算了")
        self.unreviewed_run("r4", self.workdir)
        engine = Engine.resume(engine.log.path, {**self.adapters, "lead-tool": dispatcher},
                               fsync=False, workspace=NoSnapshots())
        engine.answer("q1", "中文")
        engine.reply("continue")
        self.assertEqual(engine.advance(), "finished")
        self.assertGreaterEqual(len(dispatcher.prompts), 3)
        for prompt in dispatcher.prompts[1:]:
            self.assertEqual(self.section(prompt), first)
        self.assertEqual(replay_file(engine.log.path), engine.state)

    def test_old_log_resumed_has_no_record_section(self):
        engine = self.run_task("r1", self.workdir, "旧任务", ask(), finish("好"))
        self.assertEqual(engine.advance(), "waiting")
        path = engine.log.path
        strip_project_record(path)
        dispatcher = self.dispatcher
        engine = Engine.resume(path, {**self.adapters, "lead-tool": dispatcher}, fsync=False,
                               workspace=NoSnapshots())
        self.assertIsNone(engine.state.project_record)
        engine.answer("q1", "中文")
        engine.reply("continue")
        engine.advance()
        self.assertNotIn("## Project record", dispatcher.prompts[-1])

    def test_corrupt_and_half_written_logs_are_skipped_and_named(self):
        self.finished_run("good", self.workdir)
        broken = self.finished_run("broken", self.workdir)
        with open(broken.log.path, encoding="utf-8") as f:
            lines = f.readlines()
        lines[5] = "{not json\n"
        with open(broken.log.path, "w", encoding="utf-8", newline="\n") as f:
            f.writelines(lines)
        with open(os.path.join(self.runs_dir, "half.jsonl"), "wb") as f:
            f.write(b'{"seq": 1, "ts": "2026-')
        with open(os.path.join(self.runs_dir, "junk.jsonl"), "wb") as f:
            f.write(b"\xff\xfe garbage\n")
        os.makedirs(os.path.join(self.runs_dir, "folder.jsonl"))
        engine = self.run_task("new", self.workdir, "继续", ask())
        self.assertEqual(engine.advance(), "waiting")
        record = engine.state.project_record
        self.assertEqual([e["run_id"] for e in record["runs"]], ["good"])
        skipped = {s["file"]: s["reason"] for s in record["skipped"]}
        self.assertEqual(set(skipped), {"broken.jsonl", "half.jsonl", "junk.jsonl",
                                        "folder.jsonl"})
        self.assertIn("broken.jsonl:6: not a JSON line", skipped["broken.jsonl"])
        self.assertNotIn(self.runs_dir, skipped["broken.jsonl"])
        self.assertIn("half-written", skipped["half.jsonl"])
        shown = cli.describe_record(engine.records[2])["what"]
        self.assertIn("skipped unreadable log(s): ", shown)
        self.assertIn("broken.jsonl (broken.jsonl:6: not a JSON line", shown)


class CommandTests(RecordTestCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "home")
        self.runs_dir = os.path.join(self.home, "runs")

    def crewdesk(self, *argv):
        out = io.StringIO()
        code = cli.main(["--home", self.home, *argv], out=out, input_fn=lambda p: "")
        return code, out.getvalue()

    def test_show_and_export(self):
        self.finished_run("r1", self.workdir)
        self.stopped_run("r2", self.workdir)
        code, out = self.crewdesk("record", "--project", self.workdir)
        self.assertEqual(code, 0, out)
        self.assertIn(f"Project folder: {self.workdir}", out)
        self.assertIn("Identified by: folder path", out)
        self.assertIn("### Run r1", out)
        self.assertIn("Answer: 中文", out)

        code, out = self.crewdesk("record", "--project", self.workdir, "--markdown")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("# Project record\n"))
        self.assertIn("## Run `r1`", out)
        self.assertIn("**q1: 用中文还是英文？**\n\n> 中文", out)
        self.assertIn("> app.py 已写好，cat 审查过。", out)
        self.assertIn("ended by the user", out)

        target = os.path.join(self.tmp, "record.md")
        code, out = self.crewdesk("record", "--project", self.workdir, "-o", target)
        self.assertEqual(code, 0, out)
        self.assertIn("Wrote the record of 2 earlier run(s)", out)
        with open(target, encoding="utf-8", newline="") as f:
            text = f.read()
        self.assertIn("## Run `r2`", text)
        self.assertNotIn("\r\n", text)
        code, out = self.crewdesk("record", "--project", self.workdir, "-o", target)
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("--force", out)
        self.assertEqual(self.crewdesk("record", "--project", self.workdir, "-o", target,
                                       "--force")[0], 0)

    def test_current_folder_is_the_default(self):
        self.finished_run("r1", self.workdir)
        cwd = os.getcwd()
        os.chdir(self.workdir)
        self.addCleanup(os.chdir, cwd)
        code, out = self.crewdesk("record")
        self.assertEqual(code, 0)
        self.assertIn("### Run r1", out)

    def test_older_runs_and_all(self):
        for i in range(1, 4):
            self.stopped_run(f"r{i}", self.workdir)
        os.makedirs(self.home, exist_ok=True)
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"version": 1, "project_record_runs": 1}, f)
        code, out = self.crewdesk("record", "--project", self.workdir)
        self.assertIn("Older runs, one line each:\n- Run r1", out)
        self.assertNotIn("### Run r2", out)
        self.assertIn("### Run r3", out)
        code, out = self.crewdesk("record", "--project", self.workdir, "--all")
        self.assertIn("### Run r1", out)
        self.assertNotIn("Older runs", out)

    def test_no_runs(self):
        code, out = self.crewdesk("record", "--project", self.workdir)
        self.assertEqual(code, 0)
        self.assertIn("No earlier runs of this project were found", out)

    @needs_git
    def test_record_never_writes_the_id(self):
        repo = make_repo(os.path.join(self.tmp, "repo"))
        self.crewdesk("record", "--project", repo)
        self.crewdesk("record", "--project", repo, "--markdown")
        self.assertFalse(os.path.exists(os.path.join(repo, ".git", ID_FILE)))

    def test_markdown_helper_quotes_every_line(self):
        self.finished_run("r1", self.workdir, request="第一行\n\n# 不是标题")
        record = build_record(self.runs_dir, identify(self.workdir, create=False),
                              all_full=True)
        text = markdown(record, self.runs_dir, "2026-12-06T12:00:00+00:00")
        self.assertIn("> 第一行\n>\n> # 不是标题", text)


@needs_git
class RunCommandShowsTheRecord(TempDirTestCase):
    def test_run_prints_the_record_line(self):
        home = os.path.join(self.tmp, "home")
        repo = make_repo(os.path.join(self.tmp, "repo"))
        os.makedirs(home)
        settings = {"version": 1, "dispatcher": "lead", "project_record_runs": 2, "members": [
            {"id": "lead", "adapter": "lead-tool", "ceiling": "read", "billing": "api"},
            {"id": "cat", "adapter": "cat-tool", "ceiling": "read", "billing": "api"}],
            "adapters": {n: {"type": "claude-cli", "command": ["unused"]}
                         for n in ("lead-tool", "cat-tool")}}
        with open(os.path.join(home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(settings, f)
        outputs = []
        for task in ("第一个", "第二个"):
            dispatcher = ScriptedDispatcher([assign("cat", "read"), finish(f"{task}做完了")])
            out = io.StringIO()
            code = cli.main(["--home", home, "run", "--yes", "--project", repo, task], out=out,
                            adapter_factory=lambda s, m: {"lead-tool": dispatcher,
                                                          "cat-tool": ScriptedMember()})
            self.assertEqual(code, 0, out.getvalue())
            outputs.append(out.getvalue())
        self.assertIn("project record for the dispatcher: 0 earlier run(s)", outputs[0])
        self.assertIn("new project id written to", outputs[0])
        self.assertIn("project record for the dispatcher: 1 earlier run(s) of this project "
                      "(1 in full, 0 one line each); matched by project id", outputs[1])
        self.assertIn("第一个做完了", dispatcher.prompts[0])
        names = sorted(os.listdir(os.path.join(home, "runs")))
        state = replay_file(os.path.join(home, "runs", names[1]))
        self.assertEqual(state.project_record["full_runs"], 2)


if __name__ == "__main__":
    unittest.main()
