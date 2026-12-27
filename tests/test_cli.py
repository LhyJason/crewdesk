"""The command-line mode, with scripted members and typed-in answers."""

import io
import json
import os
import signal
import time
import unittest
from unittest import mock

from crewdesk import cli
from crewdesk.engine.log import replay_file
from crewdesk.protocol import Level
from crewdesk.settings import save_settings, template
from fake_clis.scripted import ScriptedDispatcher, ScriptedMember
from loop_support import ask, assign, finish
from support import TempDirTestCase
from test_gitsafe import GIT, git

SETTINGS = {
    "version": 1,
    "dispatcher": "lead",
    "members": [
        {"id": "lead", "adapter": "lead-tool", "ceiling": "read", "billing": "subscription",
         "vendor": "acme"},
        {"id": "ann", "adapter": "ann-tool", "ceiling": "edit", "billing": "api",
         "vendor": "acme"},
        {"id": "cat", "adapter": "cat-tool", "ceiling": "read", "billing": "api",
         "vendor": "core"},
    ],
    "adapters": {name: {"type": "claude-cli", "command": ["unused"]}
                 for name in ("lead-tool", "ann-tool", "cat-tool")},
}


class Typist:
    """Feeds prepared lines to the prompts; end of input after the last one."""

    def __init__(self, *lines):
        self.lines = list(lines)
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)


class CliTestCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "home")
        if GIT is None:
            self.skipTest("git is not installed (a run needs a git repository)")
        # A real repository: runs take workspace snapshots in it.
        git(self.workdir, "init", "-q")
        with open(os.path.join(self.tmp, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(SETTINGS, f)
        os.makedirs(self.home)
        os.replace(os.path.join(self.tmp, "settings.json"),
                   os.path.join(self.home, "settings.json"))
        self.dispatcher = ScriptedDispatcher()
        self.members = {"ann-tool": ScriptedMember(), "cat-tool": ScriptedMember()}

    def factory(self, settings, members):
        out = {"lead-tool": self.dispatcher}
        out.update(self.members)
        return out

    def crewdesk(self, *argv, typist=None):
        out = io.StringIO()
        code = cli.main(["--home", self.home, *argv], out=out, input_fn=typist or Typist(),
                        adapter_factory=self.factory)
        return code, out.getvalue()

    def only_run(self):
        names = [n for n in os.listdir(os.path.join(self.home, "runs")) if n.endswith(".jsonl")]
        self.assertEqual(len(names), 1)
        return names[0][:-len(".jsonl")]


class RunCommandTests(CliTestCase):
    def test_full_run_answering_in_the_terminal(self):
        self.dispatcher.add(ask("中文还是英文？", ["中文", "英文"]),
                            assign("ann", "edit", "write", "implement"),
                            assign("cat", "read", "review", "review it"), finish("完成"))
        # The run starts without a question; the first answer is q1's.
        typist = Typist("2", "", "approve", "keep it small")
        code, out = self.crewdesk("run", "--project", self.workdir, "做一个小工具", typist=typist)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("Question q1: 中文还是英文？", out)
        self.assertIn("rule write_approval", out)
        self.assertIn("run finished: 完成", out)
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertEqual(state.questions["q1"].answer, "英文")
        self.assertEqual(state.status, "finished")
        self.assertIn("keep it small", self.dispatcher.prompts[-2])

    def test_end_of_input_leaves_the_run_paused_and_resume_continues_it(self):
        self.dispatcher.add(assign("ann", "edit", "write", "implement"))
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task")
        self.assertEqual(code, cli.EXIT_WAITING)
        run_id = self.only_run()
        self.assertIn(f"crewdesk resume {run_id}", out)

        code, out = self.crewdesk("runs")
        self.assertIn(f"{run_id}  waiting", out)

        self.dispatcher.add(assign("cat", "read", "review"), finish())
        code, out = self.crewdesk("resume", run_id, typist=Typist("1", ""))
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("run resumed", out)
        self.assertEqual(len(self.members["ann-tool"].turns), 1)

        code, out = self.crewdesk("show", run_id)
        self.assertIn("Status: finished", out)
        self.assertIn("[write_approval] pause", out)
        code, out = self.crewdesk("resume", run_id)
        self.assertIn("has already finished", out)

    def test_raise_a_limit_from_the_terminal(self):
        settings = dict(SETTINGS, guards={"max_steps": 1})
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(settings, f)
        self.dispatcher.add(assign("cat", "read", "review", "1"),
                            assign("cat", "read", "review", "2"), finish())
        typist = Typist("raise", "0", "x", "5", "")
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=typist)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("It must be above 1", out)
        self.assertIn("Please type a number", out)

    def test_note_prompt_says_enter_continues(self):
        self.dispatcher.add(ask(), finish())
        typist = Typist("1", "")
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=typist)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertEqual(typist.prompts[-1], "  Note for the dispatcher (optional; press Enter "
                                             "to continue without one): ")
        self.assertEqual(cli.NOTE_PROMPT, typist.prompts[-1])
        # The empty note continued the run and recorded no note.
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertEqual(state.status, "finished")
        replies = [r for r in self.dispatcher.prompts[-1].split("\n") if "The user chose" in r]
        self.assertEqual(len(replies), 1)
        self.assertIn('The user chose "continue"', replies[0])
        self.assertNotIn("with the note", replies[0])

    def test_dispatcher_is_told_the_decision_is_not_a_tool_call(self):
        self.dispatcher.add(finish())
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task")
        self.assertEqual(code, cli.EXIT_OK, out)
        prompt = " ".join(self.dispatcher.prompts[0].split())
        self.assertIn("End your reply with exactly one JSON object and nothing after it (a "
                      "```json code block is fine). The decision is plain text at the end of "
                      "your reply, not a tool call: there are no tools named assign, ask_user "
                      "or finish. Use one of these three shapes.", prompt)

    def test_choice_prompt_has_no_default_and_refuses_an_empty_line(self):
        self.dispatcher.add(assign("ann", "edit", "write", "implement"),
                            assign("cat", "read", "review", "review it"), finish())
        typist = Typist("", "   ", "approve", "")
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=typist)
        self.assertEqual(code, cli.EXIT_OK, out)
        choice = "  Your choice (type a number or a word; there is no default): "
        self.assertEqual(cli.CHOICE_PROMPT, choice)
        # Two empty answers were refused and the same question asked again.
        self.assertEqual(typist.prompts, [choice, choice, choice, cli.NOTE_PROMPT])
        self.assertEqual(out.count("Please type one of: approve, back, stop (or its number)."),
                         2)
        self.assertEqual(len(self.members["ann-tool"].turns), 1)

    def test_the_dispatcher_giving_itself_file_changing_work_asks_in_the_terminal(self):
        # lead's ceiling is edit; its tool (the scripted dispatcher)
        # can edit, and its work turns take the next reply of the script.
        settings = json.loads(json.dumps(SETTINGS))
        settings["members"][0]["ceiling"] = "edit"
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(settings, f)
        self.dispatcher.levels = (Level.CHAT, Level.READ, Level.EDIT)
        self.dispatcher.add(assign("lead", "edit", "write", "one"), "wrote one",
                            assign("lead", "edit", "write", "two"), "wrote two",
                            assign("cat", "read", "review", "review it"), finish())
        typist = Typist("approve_run", "")
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=typist)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("The run needs you (rule self_assign): the dispatcher 'lead' assigns "
                      "file-changing work to itself at level 'edit'", out)
        self.assertIn("    1. approve: let the dispatcher do this one assignment itself", out)
        self.assertIn("    2. approve_run: let it, and let the dispatcher give itself "
                      "file-changing work for the rest of this run", out)
        self.assertIn("    3. back: do not do this; the dispatcher decides again", out)
        self.assertIn("    4. stop: end the run", out)
        # One pause for both of lead's writes, and none for the first write.
        self.assertEqual(out.count("The run needs you"), 1)
        self.assertEqual(typist.prompts, [cli.CHOICE_PROMPT, cli.NOTE_PROMPT])
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertTrue(state.self_assign_approved)
        self.assertEqual([a.member for a in state.work()], ["lead", "lead", "cat"])

    def test_stop_from_a_question(self):
        self.dispatcher.add(ask())
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=Typist("/stop"))
        self.assertEqual(code, cli.EXIT_STOPPED)

    def plain(self, name="plain"):
        folder = os.path.join(self.tmp, name)
        os.makedirs(folder)
        return folder

    def test_outside_git_init_is_only_run_on_an_explicit_yes(self):
        for answer in ("n", "", "no thanks"):
            folder = self.plain("plain-" + str(len(answer)))
            code, out = self.crewdesk("run", "--project", folder, "task",
                                      typist=Typist(answer))
            self.assertEqual(code, cli.EXIT_USAGE)
            self.assertIn("not inside a git repository", out)
            self.assertIn("git init was not run", out)
            self.assertFalse(os.path.exists(os.path.join(folder, ".git")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "runs")))

    def test_outside_git_end_of_input_is_no_even_with_yes(self):
        folder = self.plain()
        typist = Typist()
        code, out = self.crewdesk("run", "--yes", "--project", folder, "task", typist=typist)
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("Run `git init`", typist.prompts[0])
        self.assertIn("No answer (input ended)", out)
        self.assertFalse(os.path.exists(os.path.join(folder, ".git")))

    def test_outside_git_yes_runs_git_init_then_the_run(self):
        folder = self.plain()
        self.dispatcher.add(finish())
        code, out = self.crewdesk("run", "--yes", "--project", folder, "task",
                                  typist=Typist("y"))
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("Ran git init", out)
        self.assertTrue(os.path.isdir(os.path.join(folder, ".git")))

    def test_a_broken_git_is_left_alone(self):
        folder = self.plain()
        with open(os.path.join(folder, ".git"), "w", encoding="utf-8") as f:
            f.write("not a gitdir line\n")
        code, out = self.crewdesk("run", "--yes", "--project", folder, "task",
                                  typist=Typist("y"))
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("does not recognise as a git repository", out)
        with open(os.path.join(folder, ".git"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "not a gitdir line\n")

    def test_refuses_without_a_dispatcher(self):
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(dict(SETTINGS, dispatcher=None), f)
        code, out = self.crewdesk("run", "--project", self.workdir, "task")
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("no dispatcher is chosen", out)
        self.dispatcher.add(finish())
        code, out = self.crewdesk("run", "--project", self.workdir, "--dispatcher", "lead",
                                  "--yes", "t")
        self.assertEqual(code, cli.EXIT_OK, out)


class OtherCommandTests(CliTestCase):
    def test_init_does_not_overwrite(self):
        home = os.path.join(self.tmp, "fresh")
        out = io.StringIO()
        self.assertEqual(cli.main(["--home", home, "init"], out=out), cli.EXIT_OK)
        self.assertTrue(os.path.exists(os.path.join(home, "settings.json")))
        self.assertIn("ceiling \"read\"", out.getvalue())
        self.assertEqual(cli.main(["--home", home, "init"], out=io.StringIO()), cli.EXIT_USAGE)

    def test_init_adds_every_verified_tool_found(self):
        # Codex is verified (read and run on Linux) and is
        # added like the others; nothing is "found but not added".
        home = os.path.join(self.tmp, "fresh-all")
        out = io.StringIO()
        with mock.patch("crewdesk.settings.shutil.which", lambda exe: "/usr/bin/" + exe):
            self.assertEqual(cli.main(["--home", home, "init"], out=out), cli.EXIT_OK)
        with open(os.path.join(home, "settings.json"), encoding="utf-8") as f:
            members = json.load(f)["members"]
        self.assertEqual([m["id"] for m in members], ["claude", "agy", "dsh", "codex"])
        codex = members[-1]
        self.assertEqual((codex["adapter"], codex["vendor"], codex["ceiling"], codex["billing"]),
                         ("codex-cli", "openai", "read", "subscription"))
        self.assertIn("Members added for the tools found on PATH: claude, agy, dsh, codex",
                      out.getvalue())
        self.assertNotIn("not added", out.getvalue())
        # A tool left out of the template is still reported.
        home = os.path.join(self.tmp, "fresh-no-codex")
        out = io.StringIO()
        with mock.patch("crewdesk.settings.shutil.which", lambda exe: "/usr/bin/" + exe), \
                mock.patch("crewdesk.settings.TEMPLATE_ADAPTERS",
                           frozenset({"claude-cli", "agy-cli", "dsh-cli"})):
            self.assertEqual(cli.main(["--home", home, "init"], out=out), cli.EXIT_OK)
        self.assertIn("Found on PATH but not added: codex (not verified on a real model yet)",
                      out.getvalue())
        home = os.path.join(self.tmp, "fresh-claude")
        out = io.StringIO()
        with mock.patch("crewdesk.settings.shutil.which",
                        lambda exe: "/usr/bin/claude" if exe == "claude" else None):
            self.assertEqual(cli.main(["--home", home, "init"], out=out), cli.EXIT_OK)
        self.assertNotIn("not added", out.getvalue())

    def test_init_with_no_tool_found_says_what_to_do_next(self):
        hint = ("No AI command-line tool (claude, agy, dsh, codex) was found on PATH. Install "
                "and sign in to one, then run `crewdesk init --force`; or add an "
                "openai-compatible member to the settings file (see the README, Quick start).")
        home = os.path.join(self.tmp, "fresh-none")
        out = io.StringIO()
        with mock.patch("crewdesk.settings.shutil.which", lambda exe: None):
            self.assertEqual(cli.main(["--home", home, "init"], out=out), cli.EXIT_OK)
        self.assertIn("Members added for the tools found on PATH: none.", out.getvalue())
        self.assertIn(hint, out.getvalue())
        # With a member added, the hint is not shown.
        home = os.path.join(self.tmp, "fresh-one")
        out = io.StringIO()
        with mock.patch("crewdesk.settings.shutil.which",
                        lambda exe: "/usr/bin/claude" if exe == "claude" else None):
            self.assertEqual(cli.main(["--home", home, "init"], out=out), cli.EXIT_OK)
        self.assertIn("Members added for the tools found on PATH: claude.", out.getvalue())
        self.assertNotIn("No AI command-line tool", out.getvalue())

    def test_check_reports_each_member(self):
        code, out = self.crewdesk("check")
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("- ann (ann-tool): installed: yes; signed in: yes", out)
        self.assertIn("usable levels here: chat, read, edit", out)
        self.assertNotIn("crewdesk init", out)

    def test_check_with_no_members_points_to_init(self):
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(dict(SETTINGS, dispatcher=None, members=[]), f)
        code, out = self.crewdesk("check")
        self.assertEqual(code, cli.EXIT_USAGE, out)
        self.assertIn("No members configured.\nRun `crewdesk init` to add a member for each AI "
                      "command-line tool found on PATH, or add members to the settings file by "
                      "hand (see the README, Quick start).", out)

    def test_check_shows_no_install_or_version_for_an_api_member(self):
        # An openai-compatible member runs no local command, so "installed"
        # and "version" mean nothing for it.
        adapters = dict(SETTINGS["adapters"])
        adapters["cat-tool"] = {"type": "openai-compatible", "base_url": "https://api.example/v1",
                                "model": "m", "key_env": "CAT_KEY"}
        cat = dict(SETTINGS["members"][2], ceiling="chat")
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(dict(SETTINGS, adapters=adapters,
                           members=SETTINGS["members"][:2] + [cat]), f)
        code, out = self.crewdesk("check")
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("- cat (cat-tool): signed in: yes; usable levels here: chat", out)
        self.assertIn("- ann (ann-tool): installed: yes; signed in: yes", out)
        cat_line = next(line for line in out.splitlines() if line.startswith("- cat "))
        self.assertNotIn("installed", cat_line)
        self.assertNotIn("version", cat_line)

    def test_runs_when_empty_and_show_unknown(self):
        self.assertIn("No runs yet", self.crewdesk("runs")[1])
        self.assertEqual(self.crewdesk("show", "nope")[0], cli.EXIT_USAGE)

    def test_template_settings_load(self):
        save_settings(template(found=["claude-cli"]), os.path.join(self.home, "settings.json"))
        code, out = self.crewdesk("run", "--project", self.workdir, "task")
        self.assertIn("no dispatcher is chosen", out)


def put(name, data):
    def act(turn):
        with open(os.path.join(turn.workdir, name), "wb") as f:
            f.write(data)
    return act


class StepsCase(CliTestCase):
    """A run where ann changed app.py twice, then waits (no tests here)."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(dict(SETTINGS, guards={"write_approval": "off"}), f)
        git(self.workdir, "config", "user.name", "t")
        self.members["ann-tool"] = ScriptedMember(
            files=(), actions=[put("app.py", b"print('one')\n"), put("app.py", b"two\n")])

    def paused_run(self):
        """ann changes app.py twice (a2, a4); the run then waits at a question."""
        self.dispatcher.add(assign("ann", "edit", "write", "first"),
                            assign("ann", "edit", "write", "second"), ask())
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task")
        self.assertEqual(code, cli.EXIT_WAITING, out)
        return self.only_run()

    def app(self):
        path = os.path.join(self.workdir, "app.py")
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return f.read()


class StepsAndUndoCommandTests(StepsCase):
    def test_steps_diff_undo_and_go_back(self):
        run_id = self.paused_run()
        code, out = self.crewdesk("steps", run_id)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("a2  ann, write, level edit, ok", out)
        self.assertIn("added app.py", out)
        self.assertIn("a4  ann, write, level edit, ok", out)
        code, out = self.crewdesk("diff", run_id, "a2")
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("+print('one')", out)

        code, out = self.crewdesk("undo", run_id, "a2")
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("app.py: changed since by a4 (ann)", out)
        self.assertIn(f"crewdesk undo {run_id} a2 --and-later", out)
        self.assertEqual(self.app(), b"two\n")

        code, out = self.crewdesk("undo", run_id, "a2", "--overwrite-other-changes")
        self.assertEqual(code, cli.EXIT_USAGE)

        code, out = self.crewdesk("undo", run_id, "a4")
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("Undid a4 alone (u1)", out)
        self.assertIn(f"crewdesk undo {run_id} u1", out)
        self.assertEqual(self.app(), b"print('one')\n")

        code, out = self.crewdesk("undo", run_id, "a2", "--and-later")
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("Went back to before a2 (u2); undone: a2, u1.", out)
        self.assertIsNone(self.app())

        code, out = self.crewdesk("show", run_id)
        self.assertIn("The user went back to before a2 (u2)", out)
        self.assertIn(f"crewdesk steps {run_id}", out)

        # The run goes on after the undos, and its dispatcher hears of them.
        self.dispatcher.add(finish())
        code, out = self.crewdesk("resume", run_id, typist=Typist("ok", ""))
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("The user undid a4 (u1)", self.dispatcher.prompts[-1])
        self.assertEqual(git(self.workdir, "status", "--porcelain").stdout, "")

    def test_snapshot_refs_are_listed_and_removed_only_when_confirmed(self):
        run_id = self.paused_run()
        code, out = self.crewdesk("snapshots", run_id)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn(f"refs/crewdesk/{run_id}/s4", out)
        self.assertIn("git push --mirror", out)
        code, out = self.crewdesk("snapshots", "--project", self.workdir)
        self.assertIn(f"Run {run_id}: 4 snapshot ref(s)", out)

        # Not while the run has not ended: the engine would go on taking snapshots.
        log = os.path.join(self.home, "runs", run_id + ".jsonl")
        with open(log, "rb") as f:
            before = f.read()
        code, out = self.crewdesk("snapshots", run_id, "--remove", "--yes")
        self.assertEqual(code, cli.EXIT_ERROR, out)
        self.assertIn(f"Run {run_id} has not ended, so its snapshot refs were not removed", out)
        self.assertIn(f"crewdesk stop {run_id}", out)
        self.assertNotIn("Remove them?", out)
        with open(log, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(len(git(self.workdir, "for-each-ref", "refs/crewdesk/").stdout
                             .splitlines()), 4)
        code, out = self.crewdesk("resume", run_id, typist=Typist("/stop", ""))
        self.assertEqual(code, cli.EXIT_STOPPED, out)

        code, out = self.crewdesk("snapshots", run_id, "--remove", typist=Typist("n"))
        self.assertEqual(code, cli.EXIT_STOPPED)
        code, out = self.crewdesk("snapshots", run_id, "--remove")  # end of input: no
        self.assertEqual(code, cli.EXIT_STOPPED)
        self.assertEqual(len(git(self.workdir, "for-each-ref", "refs/crewdesk/").stdout
                             .splitlines()), 4)
        code, out = self.crewdesk("snapshots", run_id, "--remove", typist=Typist("y"))
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertEqual(git(self.workdir, "for-each-ref", "refs/crewdesk/").stdout, "")
        state = replay_file(os.path.join(self.home, "runs", run_id + ".jsonl"))
        self.assertIsNotNone(state.snapshots_removed)
        code, out = self.crewdesk("undo", run_id, "a4")
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("snapshots of this run were removed", out)

    def test_a_held_run_is_not_undone_or_resumed(self):
        from crewdesk.engine.runlock import RunLock

        run_id = self.paused_run()
        with RunLock(os.path.join(self.home, "runs"), run_id) as lock:
            self.assertTrue(lock.acquire())
            for argv in (("undo", run_id, "a4"), ("resume", run_id), ("stop", run_id),
                         ("snapshots", run_id, "--remove", "--yes")):
                code, out = self.crewdesk(*argv)
                self.assertEqual(code, cli.EXIT_USAGE, argv)
                self.assertIn("is held by another CrewDesk process", out)
        self.assertEqual(self.app(), b"two\n")
        code, out = self.crewdesk("undo", run_id, "a4")
        self.assertEqual(code, cli.EXIT_OK, out)


class StopCommandTests(StepsCase):
    """``crewdesk stop RUN`` ends a run without going on with it."""

    def log(self, run_id):
        return os.path.join(self.home, "runs", run_id + ".jsonl")

    def test_stop_ends_a_waiting_run_without_going_on(self):
        run_id = self.paused_run()
        turns = len(self.dispatcher.prompts)
        code, out = self.crewdesk("stop", run_id)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn(f"Run {run_id} is stopped", out)
        state = replay_file(self.log(run_id))
        self.assertEqual(state.status, "stopped")
        self.assertEqual(len(self.dispatcher.prompts), turns)  # nobody was called
        self.assertEqual(self.app(), b"two\n")  # the steps stay as they are
        code, out = self.crewdesk("stop", run_id)
        self.assertEqual(code, cli.EXIT_ERROR, out)
        self.assertIn("has already stopped", out)
        # Ended now, so its snapshot refs may go.
        code, out = self.crewdesk("snapshots", run_id, "--remove", "--yes")
        self.assertEqual(code, cli.EXIT_OK, out)

    def test_stop_ends_an_interrupted_run_and_closes_its_step(self):
        self.members["ann-tool"] = ScriptedMember(files=(), actions=[put("app.py", b"half\n")],
                                                  raise_exc=KeyboardInterrupt())
        self.dispatcher.add(assign("ann", "edit", "write", "first"))
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task")
        self.assertEqual(code, cli.EXIT_WAITING, out)
        run_id = self.only_run()
        self.assertEqual(replay_file(self.log(run_id)).status, "running")
        code, out = self.crewdesk("stop", run_id)
        self.assertEqual(code, cli.EXIT_OK, out)
        state = replay_file(self.log(run_id))
        self.assertEqual(state.status, "stopped")
        a2 = state.work()[0]
        self.assertEqual(a2.status, "error")
        self.assertIn("interrupted", a2.error["message"])
        self.assertEqual(a2.changed_files, ["app.py"])  # its snapshot after was taken
        self.assertEqual(len(self.members["ann-tool"].turns), 1)

    @unittest.skipIf(os.name == "nt" or not hasattr(signal, "SIGTERM"), "POSIX signals")
    def test_sigterm_while_a_member_works_is_handled_like_ctrl_c(self):
        class Terminated(ScriptedMember):
            def _run(self, turn):
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)  # the signal arrives during the wait
                yield from super()._run(turn)

        self.members["ann-tool"] = Terminated(files=())
        self.dispatcher.add(assign("ann", "edit", "write", "first"))
        before = signal.getsignal(signal.SIGTERM)
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task")
        self.assertEqual(code, cli.EXIT_WAITING, out)
        self.assertIn("Interrupted. The run is kept", out)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)
        state = replay_file(self.log(self.only_run()))
        self.assertEqual(state.status, "running")
        self.assertEqual(state.work()[0].error["message"], "interrupted: KeyboardInterrupt")

    @unittest.skipIf(not hasattr(signal, "SIGTERM"), "no SIGTERM")
    def test_an_ignored_sigterm_stays_ignored(self):
        before = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGTERM, before)
        with cli._terminate_as_interrupt():
            self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)
        # Any other handler is replaced while the run is driven, then put back.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        with cli._terminate_as_interrupt():
            self.assertNotIn(signal.getsignal(signal.SIGTERM), (signal.SIG_DFL, signal.SIG_IGN))
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_stop_refuses_an_unknown_run(self):
        code, out = self.crewdesk("stop", "no-such-run")
        self.assertEqual(code, cli.EXIT_USAGE, out)
        self.assertIn("No run 'no-such-run'", out)

    def test_help_lists_stop(self):
        help_text = cli.build_parser().format_help()
        self.assertIn("stop", help_text)
        self.assertIn("end a waiting or interrupted run", help_text)


class PauseEofTests(CliTestCase):
    def test_eof_at_note_prompt_keeps_choice_and_answers(self):
        # Choice pause: "approve" followed by EOF at NOTE_PROMPT proceeds with note=None.
        self.dispatcher.add(assign("ann", "edit", "write", "implement"),
                            assign("cat", "read", "review", "review it"), finish())
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=Typist("approve"))
        self.assertEqual(code, cli.EXIT_OK, out)
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertEqual(state.status, "finished")
        self.assertEqual(len(self.members["ann-tool"].turns), 1)

    def test_eof_at_question_note_prompt_continues(self):
        self.dispatcher.add(ask(), finish())
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=Typist("1"))
        self.assertEqual(code, cli.EXIT_OK, out)
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertEqual(state.status, "finished")

    def test_keyboard_interrupt_at_note_prompt_keeps_pause(self):
        prompts = []

        def interrupt_on_note(prompt):
            prompts.append(prompt)
            if len(prompts) > 3:
                raise AssertionError(f"unexpected prompt loop: {prompts}")
            if prompt == cli.NOTE_PROMPT:
                raise KeyboardInterrupt()
            return "approve"

        self.dispatcher.add(assign("ann", "edit", "write", "implement"))
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=interrupt_on_note)
        self.assertEqual(code, cli.EXIT_WAITING, out)
        self.assertEqual(prompts, [cli.CHOICE_PROMPT, cli.NOTE_PROMPT])
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertEqual(state.status, "waiting")
        self.assertEqual(len(self.members["ann-tool"].turns), 0)


class ReviewFlagTests(CliTestCase):
    def test_review_flag_does_not_eat_task_and_enforces_review(self):
        self.dispatcher.add(assign("ann", "edit", "write", "fix"),
                            finish("done"), finish("still no review"))
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(dict(SETTINGS, guards={"write_approval": "off"}), f)
        code, out = self.crewdesk("run", "--project", self.workdir, "--review", "fix bug",
                                  typist=Typist("approve"))
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn('Review required before finishing: by any independent member (role "review")',
                      out)
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertEqual(state.request, "fix bug")
        self.assertTrue(state.review_required)
        self.assertIsNone(state.review_by)
        self.assertTrue(state.report_check_approved)

    def test_reviewer_flag_sets_member_and_rejects_unknown(self):
        code, out = self.crewdesk("run", "--project", self.workdir, "--reviewer", "nobody",
                                  "fix bug")
        self.assertEqual(code, cli.EXIT_USAGE, out)
        self.assertIn("unknown member 'nobody'", out)
        self.dispatcher.add(assign("ann", "edit", "write", "fix"),
                            assign("cat", "read", "review", "review it"), finish("done"))
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(dict(SETTINGS, guards={"write_approval": "off"}), f)
        code, out = self.crewdesk("run", "--project", self.workdir, "--reviewer", "cat",
                                  "fix bug")
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn('Review required before finishing: by cat (role "review")', out)
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertEqual(state.request, "fix bug")
        self.assertTrue(state.review_required)
        self.assertEqual(state.review_by, "cat")


if __name__ == "__main__":
    unittest.main()
