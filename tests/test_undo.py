"""Snapshots in the dispatch loop, and looking at and undoing steps.

Runs here use real temp git repositories and scripted members that really
change files (``ScriptedMember(actions=...)``). No model is called.
"""

import os
import shutil
import unittest

from crewdesk.cli import RunNotEnded, remove_snapshots
from crewdesk.engine.log import EventLog, read_log, replay_file
from crewdesk.engine.loop import Engine
from crewdesk.engine.project import run_entry
from crewdesk.engine.undo import UndoError, step_diff, steps_text, undo
from crewdesk.engine.workspace import GitWorkspace, NoSnapshots, SnapshotError
from crewdesk.protocol import ErrorCategory, ErrorEvent, RecordType, Source
from fake_clis.scripted import ScriptedDispatcher, ScriptedMember
from loop_support import ask, assign, finish, team
from support import TempDirTestCase
from test_gitsafe import GIT, git, make_repo


def _full(turn, name):
    return os.path.join(turn.workdir, *name.split("/"))


def put(name, data):
    def act(turn):
        path = _full(turn, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
    return act


def rm(name):
    return lambda turn: os.remove(_full(turn, name))


def mv(old, new):
    def act(turn):
        os.makedirs(os.path.dirname(_full(turn, new)), exist_ok=True)
        os.replace(_full(turn, old), _full(turn, new))
    return act


def does(*actions):
    def act(turn):
        for a in actions:
            a(turn)
    return act


def nothing(turn):
    pass


class FlakyWorkspace(GitWorkspace):
    """Fails the captures whose numbers (from 1) are in ``fail``."""

    def __init__(self, workdir, fail=()):
        super().__init__(workdir)
        self.fail = set(fail)
        self.count = 0

    def capture(self):
        self.count += 1
        if self.count in self.fail:
            raise SnapshotError("simulated failure")
        return super().capture()


@unittest.skipIf(GIT is None, "git is not installed")
class SnapshotRunCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        make_repo(self.workdir)  # a.txt = "one\n", committed on main
        self.dispatcher = ScriptedDispatcher()
        self.members = {"ann": ScriptedMember(files=()), "bob": ScriptedMember(files=()),
                        "cat": ScriptedMember(files=())}

    def adapters(self):
        out = {"lead-tool": self.dispatcher}
        out.update({f"{mid}-tool": m for mid, m in self.members.items()})
        return out

    def start(self, *replies, workspace=None, **guards):
        guards.setdefault("write_approval", "off")
        self.dispatcher.add(*replies)
        self.engine = Engine.start(self.runs_dir, "task", team(**guards), self.adapters(),
                                   self.workdir, run_id="run-1", fsync=False,
                                   workspace=workspace)
        return self.engine

    def resume(self, workspace=None):
        self.engine = Engine.resume(self.engine.log.path, self.adapters(), fsync=False,
                                    workspace=workspace)
        return self.engine

    def undo(self, target, **kwargs):
        return undo(self.engine.log.path, target, fsync=False, **kwargs)

    def state(self):
        return replay_file(self.engine.log.path)

    def files(self):
        out = {}
        for root, dirs, names in os.walk(self.workdir):
            dirs[:] = [d for d in dirs if d != ".git"]
            for name in names:
                full = os.path.join(root, name)
                rel = os.path.relpath(full, self.workdir).replace(os.sep, "/")
                with open(full, "rb") as f:
                    out[rel] = f.read()
        return out

    def dirs(self):
        return sorted(os.path.relpath(root, self.workdir).replace(os.sep, "/")
                      for root, dirs, _ in os.walk(self.workdir)
                      if ".git" not in root.split(os.sep))

    def git_view(self):
        """The user's git state, read without changing it."""
        g = os.path.join(self.workdir, ".git")
        out = {}
        for name in ("HEAD", "index", "config"):
            path = os.path.join(g, name)
            with open(path, "rb") as f:
                out[name] = (f.read(), os.stat(path).st_mtime_ns)
        out["refs"] = [line for line in git(self.workdir, "for-each-ref").stdout.splitlines()
                       if "refs/crewdesk/" not in line]
        out["stash"] = git(self.workdir, "--no-optional-locks", "stash", "list").stdout
        out["logs"] = sorted(os.path.join(r, n) for r, _, ns in os.walk(os.path.join(g, "logs"))
                             for n in ns)
        return out

    def write(self, name, data):
        path = os.path.join(self.workdir, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def two_steps(self, ann, bob, *, then=None):
        """ann then bob change files; the run then waits at a question."""
        self.members["ann"].actions = [ann]
        self.members["bob"].actions = [bob]
        engine = self.start(assign("ann", "edit", "write", "first"),
                            assign("bob", "edit", "write", "second"), then or ask())
        engine.advance()
        return engine


class SnapshotsInTheLoop(SnapshotRunCase):
    def test_write_steps_get_snapshots_and_read_steps_do_not(self):
        self.members["ann"].actions = [put("app.py", b"print(1)\n")]
        before = self.git_view()
        engine = self.start(assign("ann", "edit", "write", "make it"),
                            assign("cat", "read", "review", "look"), finish())
        self.assertEqual(engine.advance(), "finished")  # cat (another vendor) reviewed it
        snaps = [r.data for r in engine.records if r.type == "snapshot"]
        self.assertEqual([(s["snapshot_id"], s["of"], s["kind"]) for s in snaps],
                         [("s1", "a2", "before"), ("s2", "a2", "after")])
        self.assertEqual(snaps[1]["changes"], [{"path": "app.py", "change": "added"}])
        self.assertEqual(snaps[1]["git_changes"], [])
        a2 = engine.state.assignments["a2"]
        self.assertEqual((a2.snapshot_before, a2.snapshot_after), ("s1", "s2"))
        self.assertEqual(a2.changed_files, ["app.py"])
        self.assertIsNone(engine.state.assignments["a4"].snapshot_before)
        self.assertIn("Files changed (seen by the engine): added app.py",
                      self.dispatcher.prompts[1])
        refs = GitWorkspace(self.workdir).list_refs("run-1")
        self.assertEqual([name for name, _ in refs],
                         ["refs/crewdesk/run-1/s1", "refs/crewdesk/run-1/s2"])
        self.assertEqual(self.git_view(), before)
        self.assertEqual(replay_file(engine.log.path), engine.state)

    def test_the_engine_sees_what_the_member_did_not_report(self):
        self.members["ann"] = ScriptedMember(files=("claimed.py",),
                                             actions=[put("real.py", b"x\n")])
        engine = self.start(assign("ann", "edit", "write"), assign("bob", "edit", "write"),
                            ask())
        engine.advance()
        a2 = engine.state.assignments["a2"]
        self.assertEqual(a2.files, ["claimed.py"])
        self.assertEqual(a2.changed_files, ["real.py"])
        self.assertIn("real.py", self.members["bob"].turns[0].brief)
        self.assertNotIn("claimed.py", self.members["bob"].turns[0].brief)

    def test_a_step_that_changed_nothing_is_not_a_change(self):
        # Before this rule, it counted until someone else checked it.
        self.members["ann"].actions = [nothing]
        engine = self.start(assign("ann", "edit", "write"), finish())
        self.assertEqual(engine.advance(), "finished")
        a1 = engine.state.work()[0]
        self.assertEqual(a1.changes, [])
        self.assertTrue(a1.changed_nothing)
        self.assertEqual(engine.state.guard_events, [])
        self.assertIn("Files changed (seen by the engine): none", self.dispatcher.prompts[1])
        self.assertIn("so it does not count as a change", self.dispatcher.prompts[1])
        self.assertEqual(run_entry(self.state())["unreviewed"], [])
        self.assertIn("no change (not counted as a change)", "\n".join(
            steps_text(self.state(), GitWorkspace(self.workdir))))

    def test_a_writer_who_changed_nothing_may_still_test_others(self):
        # Seen in two real runs: a member that only ran the tests at a file-changing
        # level could not test anyone's change afterwards.
        self.members["ann"].actions = [nothing, nothing]
        self.members["bob"].actions = [put("b.py", b"1\n")]
        engine = self.start(assign("ann", "run", "test", brief="run the tests"),
                            assign("bob", "edit", "implement"),
                            assign("ann", "run", "test", brief="run the tests again"), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual([g["rule"] for g in engine.state.guard_events], [])
        self.assertEqual([a.member for a in engine.state.work()], ["ann", "bob", "ann"])
        first, second, third = engine.state.work()
        self.assertTrue(first.changed_nothing)
        self.assertFalse(second.changed_nothing)
        self.assertTrue(third.changed_nothing and third.checks)

    def test_a_step_without_a_snapshot_after_it_still_counts(self):
        # No pair of snapshots to compare: the conservative rule stays.
        self.members["ann"].actions = [nothing]
        ws = FlakyWorkspace(self.workdir, fail=(2,))
        engine = self.start(assign("ann", "edit", "write"), assign("ann", "run", "test"),
                            finish(), workspace=ws)
        self.assertEqual(engine.advance(), "waiting")
        a1 = engine.state.work()[0]
        self.assertIsNone(a1.changes)
        self.assertFalse(a1.changed_nothing)
        rules = [(g["rule"], g["outcome"]) for g in engine.state.guard_events]
        self.assertEqual(rules, [("writer_reviewer", "reject"), ("finish_check", "pause")])

    def test_a_step_that_changed_only_git_still_counts(self):
        def commit(turn):
            git(turn.workdir, "commit", "--allow-empty", "-q", "-m", "empty")
        self.members["ann"].actions = [commit]
        engine = self.start(assign("ann", "run", "write"), finish())
        self.assertEqual(engine.advance(), "waiting")
        a1 = engine.state.work()[0]
        self.assertEqual(a1.changes, [])
        self.assertTrue(a1.git_changes)
        self.assertFalse(a1.changed_nothing)
        self.assertEqual(engine.state.pending.rule, "finish_check")

    def test_a_failed_step_gets_its_second_snapshot(self):
        self.members["ann"] = ScriptedMember(files=(), actions=[put("half.py", b"1\n")],
                                             fail=ErrorEvent(ErrorCategory.OTHER, "it broke"))
        engine = self.start(assign("ann", "edit", "write"), ask())
        engine.advance()
        a2 = engine.state.assignments["a2"]
        self.assertEqual(a2.status, "error")
        self.assertEqual(a2.changed_files, ["half.py"])

    def test_an_interrupted_step_gets_its_second_snapshot(self):
        self.members["bob"] = ScriptedMember(files=(), actions=[put("cut.py", b"2\n")],
                                             raise_exc=KeyboardInterrupt())
        engine = self.start(assign("bob", "edit", "write"))
        with self.assertRaises(KeyboardInterrupt):
            engine.advance()
        a2 = engine.state.assignments["a2"]
        self.assertIn("interrupted", a2.error["message"])
        self.assertEqual(a2.changed_files, ["cut.py"])
        self.assertEqual(replay_file(engine.log.path), engine.state)

    def test_no_snapshot_before_means_the_assignment_does_not_start(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        self.workdir = plain
        engine = self.start(assign("ann", "edit", "write"), ask())
        self.assertEqual(engine.advance(), "waiting")
        pause = engine.state.pending
        self.assertEqual(pause.kind, "snapshot")
        self.assertEqual(pause.options, ["retry", "back", "stop"])
        self.assertIn("not inside a git repository", pause.reason)
        self.assertEqual(engine.state.work(), [])
        self.assertEqual(self.members["ann"].turns, [])
        # The user fixes it and retries: the same assignment now runs.
        git(plain, "init", "-q")
        engine = self.resume()
        engine.reply("retry")
        self.members["ann"].actions = [put("x.py", b"x\n")]
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.assignments["a2"].changed_files, ["x.py"])
        self.assertEqual(replay_file(engine.log.path), engine.state)

    def test_going_back_from_a_snapshot_pause_asks_the_dispatcher_again(self):
        engine = self.start(assign("ann", "edit", "write"), ask(),
                            workspace=FlakyWorkspace(self.workdir, fail={1}))
        engine.advance()
        self.assertEqual(engine.state.pending.kind, "snapshot")
        engine.reply("back")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.kind, "question")
        self.assertEqual(self.members["ann"].turns, [])

    def test_a_failed_second_snapshot_is_recorded_and_the_changes_are_unknown(self):
        self.members["ann"].actions = [put("app.py", b"1\n")]
        engine = self.start(assign("ann", "edit", "write"), ask(),
                            workspace=FlakyWorkspace(self.workdir, fail={2}))
        engine.advance()
        a2 = engine.state.assignments["a2"]
        self.assertIsNone(a2.changes)
        self.assertEqual(a2.snapshot_error, "simulated failure")
        self.assertIn("could not take a snapshot after a2", self.dispatcher.prompts[1])
        with self.assertRaisesRegex(UndoError, "no snapshot from after a2"):
            self.undo("a2")
        # Going back over it cannot tell its changes from anyone else's.
        with self.assertRaisesRegex(UndoError, "not known to be its own"):
            self.undo("a2", and_later=True)
        result = self.undo("a2", and_later=True, overwrite_other=True)
        self.assertEqual(result.overwrote, ["app.py"])
        self.assertNotIn("app.py", self.files())

    def test_resume_takes_the_second_snapshot_the_crash_missed(self):
        saved = os.path.join(self.tmp, "log-at-crash")

        def crash_here(turn):
            put("app.py", b"1\n")(turn)
            shutil.copyfile(self.engine.log.path, saved)  # the log when the process "died"
        self.members["ann"].actions = [crash_here]
        engine = self.start(assign("ann", "edit", "write"))
        engine.advance()
        shutil.copyfile(saved, engine.log.path)
        engine = self.resume()
        a2 = engine.state.assignments["a2"]
        self.assertIn("interrupted", a2.error["message"])
        self.assertEqual(a2.changed_files, ["app.py"])
        after = engine.state.snapshots[a2.snapshot_after]
        self.assertIn("taken when the run was resumed", after["note"])
        self.assertEqual(replay_file(engine.log.path), engine.state)

    def test_old_logs_without_snapshots_still_replay(self):
        self.members["ann"] = ScriptedMember(files=("app.py",))
        engine = self.start(assign("ann", "edit", "write"), ask(), workspace=NoSnapshots())
        engine.advance()
        state = replay_file(engine.log.path)
        self.assertEqual(state.snapshots, {})
        self.assertEqual(state.operations, [])
        self.assertIsNone(state.assignments["a2"].changes)
        self.assertEqual(state.assignments["a2"].changed_files, ["app.py"])
        self.assertEqual(steps_text(state, None), [])
        with self.assertRaisesRegex(UndoError, "not a step of this run with snapshots"):
            self.undo("a2")


class UndoTests(SnapshotRunCase):
    def test_undo_one_step_alone_and_undo_the_undo(self):
        self.two_steps(does(put("app.py", b"app\n"), put("a.txt", b"ann\n")),
                       put("test.py", b"test\n"))
        view = self.git_view()
        result = self.undo("a2")
        self.assertEqual((result.undo_id, result.mode, result.undoes), ("u1", "alone", ["a2"]))
        self.assertEqual(self.files(), {"a.txt": b"one\n", "test.py": b"test\n"})
        state = self.state()
        self.assertEqual(state.assignments["a2"].undone_by, "u1")
        self.assertIsNone(state.assignments["a4"].undone_by)
        self.assertEqual(state.undos["u1"].changed_files, ["a.txt", "app.py"])
        records = read_log(self.engine.log.path).records
        self.assertEqual([r.source for r in records[-3:]], [Source.USER] * 3)
        self.assertEqual(self.git_view(), view)

        again = self.undo("u1")
        self.assertEqual(again.restores, ["a2"])
        self.assertEqual(self.files(), {"a.txt": b"ann\n", "app.py": b"app\n",
                                        "test.py": b"test\n"})
        state = self.state()
        self.assertIsNone(state.assignments["a2"].undone_by)
        self.assertEqual(state.undos["u1"].undone_by, "u2")
        self.assertEqual(self.git_view(), view)

    def test_undo_alone_is_refused_when_a_later_step_changed_the_same_file(self):
        self.two_steps(put("app.py", b"ann\n"), put("app.py", b"bob\n"))
        files, count = self.files(), len(read_log(self.engine.log.path).records)
        refs = GitWorkspace(self.workdir).list_refs()
        with self.assertRaises(UndoError) as caught:
            self.undo("a2")
        message = str(caught.exception)
        self.assertIn("Nothing was changed", message)
        self.assertIn("app.py: changed since by a4 (bob)", message)
        self.assertIn("crewdesk undo run-1 a2 --and-later", message)
        self.assertEqual(self.files(), files)
        self.assertEqual(len(read_log(self.engine.log.path).records), count)
        self.assertEqual(GitWorkspace(self.workdir).list_refs(), refs)

    def test_undo_alone_is_refused_when_the_user_changed_the_file(self):
        self.two_steps(put("app.py", b"ann\n"), put("other.py", b"bob\n"))
        self.write("app.py", b"mine\n")
        with self.assertRaisesRegex(UndoError, "app.py: changed since outside any step"):
            self.undo("a2")
        self.assertEqual(self.files()["app.py"], b"mine\n")

    def test_go_back_to_before_a_step(self):
        self.two_steps(does(put("app.py", b"ann\n"), put("a.txt", b"ann\n")),
                       does(put("app.py", b"bob\n"), put("lib/b.py", b"b\n")))
        self.write("notes.txt", b"the user's own file\n")
        view = self.git_view()
        result = self.undo("a2", and_later=True)
        self.assertEqual((result.mode, result.undoes), ("and_later", ["a2", "a4"]))
        self.assertEqual(self.files(), {"a.txt": b"one\n", "notes.txt": b"the user's own file\n"})
        self.assertNotIn("lib", self.dirs())
        state = self.state()
        self.assertEqual([state.assignments[a].undone_by for a in ("a2", "a4")], ["u1", "u1"])
        self.assertEqual(self.git_view(), view)
        # Undoing the go-back brings both steps back.
        self.undo("u1")
        self.assertEqual(self.files()["app.py"], b"bob\n")
        self.assertEqual(self.files()["lib/b.py"], b"b\n")
        state = self.state()
        self.assertEqual([state.assignments[a].undone_by for a in ("a2", "a4")], [None, None])

    def test_go_back_over_changes_made_outside_the_steps_needs_the_flag(self):
        self.members["ann"].actions = [put("app.py", b"ann\n")]
        self.members["bob"].actions = [put("app.py", b"bob\n")]
        engine = self.start(assign("ann", "edit", "write"), ask("between?"))
        engine.advance()
        self.write("app.py", b"the user's edit\n")  # between the two steps
        engine.answer("q1", "go on")
        engine.reply("continue")
        self.dispatcher.add(assign("bob", "edit", "write"), ask("after?"))
        engine.advance()
        files = self.files()
        with self.assertRaises(UndoError) as caught:
            self.undo("a2", and_later=True)
        self.assertIn("app.py: changed outside any step after a2, before a5", str(caught.exception))
        self.assertIn("--overwrite-other-changes", str(caught.exception))
        self.assertEqual(self.files(), files)
        result = self.undo("a2", and_later=True, overwrite_other=True)
        self.assertEqual(result.overwrote, ["app.py"])
        self.assertNotIn("app.py", self.files())
        self.undo(result.undo_id)
        self.assertEqual(self.files()["app.py"], b"bob\n")
        # The between-steps change belongs to no step.
        lines = "\n".join(steps_text(self.state(), GitWorkspace(self.workdir)))
        self.assertIn("(between a2 and a5, outside any step: modified app.py)", lines)

    def test_a_step_that_added_changed_deleted_and_renamed(self):
        long = b"a line that is long enough for git to see a rename\n" * 8
        self.write("b.txt", long)
        self.write("c.txt", b"c\n")
        git(self.workdir, "add", ".")
        git(self.workdir, "commit", "-q", "-m", "more")
        self.two_steps(does(put("a.txt", b"changed\n"), rm("c.txt"), mv("b.txt", "d/b2.txt"),
                            put("new.txt", b"new\n")), nothing)
        a2 = self.state().assignments["a2"]
        self.assertEqual(a2.changes, [
            {"path": "a.txt", "change": "modified"},
            {"path": "c.txt", "change": "deleted"},
            {"path": "d/b2.txt", "change": "renamed", "from": "b.txt"},
            {"path": "new.txt", "change": "added"},
        ])
        self.undo("a2")
        self.assertEqual(self.files(), {"a.txt": b"one\n", "b.txt": long, "c.txt": b"c\n"})
        self.assertEqual(self.dirs(), ["."])
        self.assertEqual(git(self.workdir, "status", "--porcelain").stdout, "")

    def test_undo_works_on_a_finished_run_and_shows_in_the_record(self):
        self.members["ann"].actions = [put("app.py", b"1\n")]
        engine = self.start(assign("ann", "edit", "write"), assign("cat", "read", "review"),
                            finish())
        self.assertEqual(engine.advance(), "finished")  # cat (another vendor) reviewed it
        self.undo("a2")
        state = self.state()
        self.assertEqual(state.status, "finished")
        entry = run_entry(state)
        self.assertEqual(entry["undone"], [{"assignment": "a2", "member": "ann", "by": "u1",
                                            "files": ["app.py"]}])
        self.assertEqual(entry["files"], [])

    def test_the_dispatcher_hears_of_the_undo_and_the_step_is_not_unreviewed(self):
        self.members["ann"].actions = [put("app.py", b"1\n")]
        engine = self.start(assign("ann", "edit", "write"), ask())
        engine.advance()
        self.undo("a2")
        engine = self.resume()
        engine.answer("q1", "ok")
        engine.reply("continue")
        self.dispatcher.add(finish())
        self.assertEqual(engine.advance(), "finished")  # no finish_check pause
        prompt = self.dispatcher.prompts[-1]
        self.assertIn("The user undid a2 (u1); files put back: app.py.", prompt)
        self.assertIn("The user later undid its changes (u1).", prompt)
        self.assertEqual(replay_file(engine.log.path), engine.state)

    def test_commits_and_index_changes_of_a_step_are_named_not_undone(self):
        def commit(turn):
            put("app.py", b"1\n")(turn)
            git(turn.workdir, "add", "app.py")
            git(turn.workdir, "commit", "-q", "-m", "by ann")
        self.members["ann"] = ScriptedMember(files=(), levels=None or self.members["ann"].levels,
                                             actions=[commit])
        engine = self.start(assign("ann", "run", "write"), ask())
        engine.advance()
        a2 = engine.state.assignments["a2"]
        self.assertTrue(any("HEAD moved" in n for n in a2.git_changes), a2.git_changes)
        head = git(self.workdir, "rev-parse", "HEAD").stdout
        view = self.git_view()
        result = self.undo("a2")
        self.assertTrue(any("does not touch commits" in n for n in result.notes), result.notes)
        self.assertNotIn("app.py", self.files())
        self.assertEqual(git(self.workdir, "rev-parse", "HEAD").stdout, head)
        self.assertEqual(self.git_view(), view)
        self.assertIn("D app.py", git(self.workdir, "status", "--porcelain").stdout)

    def test_an_ignored_file_in_the_way_blocks_the_undo(self):
        self.write(".gitignore", b"*.log\n")
        self.two_steps(does(rm("a.txt"), put("a.txt/inner.log", b"x\n")), nothing)
        with self.assertRaisesRegex(UndoError, "a folder is there now"):
            self.undo("a2")
        self.assertTrue(os.path.isdir(os.path.join(self.workdir, "a.txt")))

    def test_an_already_undone_step_and_an_unknown_step(self):
        self.two_steps(put("app.py", b"1\n"), nothing)
        self.undo("a2")
        with self.assertRaisesRegex(UndoError, "already undone"):
            self.undo("a2")
        with self.assertRaisesRegex(UndoError, "not a step of this run"):
            self.undo("a9")


class LookingAtSteps(SnapshotRunCase):
    def test_steps_and_diffs(self):
        self.two_steps(does(put("app.py", b"print('hi')\n"), put("blob.bin", bytes(range(256)))),
                       put("big.txt", b"x" * 2000))
        self.write("between.txt", b"user\n")
        self.undo("a2")
        state, ws = self.state(), GitWorkspace(self.workdir)
        text = "\n".join(steps_text(state, ws))
        self.assertIn("a2  ann, write, level edit, ok  [undone by u1]", text)
        self.assertIn("added app.py; added blob.bin", text)
        self.assertIn("u1  you undid a2 alone", text)
        self.assertIn("outside any step: added between.txt", text)
        header, patch = step_diff(state, ws, "a2")
        self.assertIn("Undone by u1.", header)
        self.assertIn(b"+print('hi')", patch)
        self.assertIn(b"Binary files", patch)
        header, patch = step_diff(state, ws, "a4", max_bytes=1000)
        self.assertTrue(any("big.txt: 2000 bytes, too large to show here" in h for h in header))
        self.assertEqual(patch, b"")
        with self.assertRaises(UndoError):
            step_diff(state, ws, "a9")


class RemovedRefsOfAnUnendedRun(SnapshotRunCase):
    """A fixed bug: ``snapshots RUN --remove`` on a run that
    had not ended removed the refs and recorded ``snapshots_removed``; the
    next file-changing step then wrote a snapshot record that replay refuses
    (ReplayError) and the log could not be replayed any more."""

    def waiting_after_one_step(self):
        """ann changes app.py; the run then waits at a question."""
        self.members["ann"].actions = [put("app.py", b"one\n")]
        engine = self.start(assign("ann", "edit", "write", "first"), ask())
        self.assertEqual(engine.advance(), "waiting")
        return engine

    def remove_as_before(self):
        """What the removal did before the fix, whatever the run's state."""
        ws = GitWorkspace(self.workdir)
        ws.remove_refs([name for name, _ in ws.list_refs("run-1")])
        EventLog.open(self.engine.log.path, fsync=False).append(
            RecordType.SNAPSHOTS_REMOVED, Source.USER, {"refs": ["refs/crewdesk/run-1/s1"]})

    def test_the_shared_removal_refuses_a_run_that_has_not_ended(self):
        engine = self.waiting_after_one_step()
        ws = GitWorkspace(self.workdir)
        refs = ws.list_refs("run-1")
        with open(engine.log.path, "rb") as f:
            log = f.read()
        with self.assertRaises(RunNotEnded) as caught:
            remove_snapshots(ws, refs, engine.log.path)
        message = str(caught.exception)
        self.assertIn("Run run-1 has not ended", message)
        self.assertIn("crewdesk stop run-1", message)
        self.assertEqual(ws.list_refs("run-1"), refs)
        with open(engine.log.path, "rb") as f:
            self.assertEqual(f.read(), log)
        # Once the run has ended, the same call removes them.
        engine = self.resume()
        engine.reply("stop")
        remove_snapshots(ws, refs, engine.log.path)
        self.assertEqual(ws.list_refs("run-1"), [])
        self.assertIsNotNone(self.state().snapshots_removed)

    def test_an_interrupted_run_is_refused_with_what_the_command_line_can_do(self):
        self.members["bob"] = ScriptedMember(files=(), actions=[put("cut.py", b"2\n")],
                                             raise_exc=KeyboardInterrupt())
        engine = self.start(assign("bob", "edit", "write"))
        with self.assertRaises(KeyboardInterrupt):
            engine.advance()
        ws = GitWorkspace(self.workdir)
        with self.assertRaises(RunNotEnded) as caught:
            remove_snapshots(ws, ws.list_refs("run-1"), engine.log.path)
        self.assertIn("crewdesk stop run-1", str(caught.exception))
        self.assertEqual(len(ws.list_refs("run-1")), 2)

    def test_a_removal_record_in_an_unended_run_no_longer_breaks_its_log(self):
        # Reproduces the bug: before the fix the next file-changing step raised
        # ReplayError after its snapshot record was already in the log.
        engine = self.waiting_after_one_step()
        self.remove_as_before()
        engine = self.resume()
        self.members["bob"].actions = [put("b.py", b"b\n")]
        self.dispatcher.add(assign("bob", "edit", "write", "second"))
        engine.answer("q1", "go on")
        engine.reply("continue")
        self.assertEqual(engine.advance(), "waiting")
        pause = engine.state.pending
        self.assertEqual(pause.kind, "snapshot")
        self.assertEqual(pause.options, ["back", "stop"])  # trying again cannot help
        self.assertIn("snapshot refs of this run were removed", pause.reason)
        self.assertEqual(self.members["bob"].turns, [])  # bob did not start
        self.assertNotIn("b.py", self.files())
        self.assertEqual(replay_file(engine.log.path), engine.state)
        # The user goes back; a read-only step still works; the run ends normally.
        self.dispatcher.add(assign("cat", "read", "review", "look"), finish())
        engine.reply("back")
        engine.advance()
        self.assertEqual(len(self.members["cat"].turns), 1)
        engine.stop()
        self.assertIsNotNone(replay_file(engine.log.path).end)
        self.assertEqual(replay_file(engine.log.path), engine.state)

    def test_a_step_cut_off_before_the_removal_gets_a_failed_second_snapshot(self):
        self.members["bob"] = ScriptedMember(files=(), actions=[put("cut.py", b"2\n")],
                                             raise_exc=KeyboardInterrupt())
        engine = self.start(assign("bob", "edit", "write"), ask())
        with self.assertRaises(KeyboardInterrupt):
            engine.advance()
        # The KeyboardInterrupt path already took the second snapshot; a crash
        # would not have: drop it from the log to stand for one.
        with open(engine.log.path, "rb") as f:
            lines = f.read().splitlines(keepends=True)
        self.assertIn(b'"kind":"after"', lines[-1])
        with open(engine.log.path, "wb") as f:
            f.writelines(lines[:-1])
        self.engine = engine
        self.remove_as_before()
        engine = self.resume()
        a2 = engine.state.assignments["a2"]
        self.assertIsNone(a2.snapshot_after)
        self.assertIn("snapshot refs of this run were removed", a2.snapshot_error)
        self.assertEqual(replay_file(engine.log.path), engine.state)

    def test_refs_removed_by_hand_do_not_stop_the_next_steps(self):
        engine = self.waiting_after_one_step()
        for name, _ in GitWorkspace(self.workdir).list_refs("run-1"):
            git(self.workdir, "update-ref", "-d", name)
        git(self.workdir, "reflog", "expire", "--expire=now", "--all")
        git(self.workdir, "gc", "-q", "--prune=now")
        # The user changes app.py, so no new snapshot holds a2's "after" tree again.
        self.write("app.py", b"user\n")
        engine = self.resume()
        self.members["bob"].actions = [put("b.py", b"b\n")]
        self.dispatcher.add(assign("bob", "edit", "write", "second"), ask())
        engine.answer("q1", "go on")
        engine.reply("continue")
        self.assertEqual(engine.advance(), "waiting")
        a5 = engine.state.assignments["a5"]
        self.assertEqual(a5.member, "bob")
        self.assertEqual(a5.changed_files, ["b.py"])  # fresh snapshots of its own
        self.assertEqual(replay_file(engine.log.path), engine.state)
        self.assertEqual(self.undo("a5").undoes, ["a5"])
        # The first step's snapshots are gone: its undo is refused, readably.
        with self.assertRaisesRegex(UndoError, "cannot read the snapshots"):
            self.undo("a2")
        self.assertEqual(replay_file(engine.log.path), self.state())


if __name__ == "__main__":
    unittest.main()
