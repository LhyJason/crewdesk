"""What crewdesk run shows before a run starts. It starts
at once: the request and the models are listed, nothing is asked (only the
offer to run git init, see test_cli), and --yes is accepted but does
nothing."""

import io
import json
import os
import unittest
from unittest import mock

from crewdesk import cli
from crewdesk.engine.log import replay_file
from crewdesk.settings import load_settings
from loop_support import assign, finish
from test_cli import SETTINGS, CliTestCase, Typist


class StartTests(CliTestCase):
    def write_settings(self, **extra):
        settings = json.loads(json.dumps(SETTINGS))
        settings["members"][0].update(model="big", effort="high")
        settings["members"][1].update(model="ann-model")
        settings.update(extra)
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(settings, f)

    def runs(self):
        folder = os.path.join(self.home, "runs")
        return os.listdir(folder) if os.path.isdir(folder) else []

    def test_lists_models_and_starts_without_asking(self):
        self.write_settings(dispatcher_model="small")
        self.dispatcher.add(finish())
        typist = Typist()  # no input at all: nothing may be asked
        code, out = self.crewdesk("run", "--project", self.workdir, "task", typist=typist)
        self.assertEqual(code, cli.EXIT_OK, out)
        settings_file = os.path.join(self.home, "settings.json")
        self.assertIn(f"Models for this run (settings: {settings_file}):", out)
        self.assertIn('Dispatcher: lead ("dispatcher"), its own turns at level read', out)
        self.assertIn('model:  small  ("dispatcher_model")', out)
        self.assertIn('effort: high  ("dispatcher_effort" not set, so lead\'s "effort")', out)
        self.assertIn("lead  model: big; effort: high; ceiling: read", out)
        self.assertIn("ann   model: ann-model; effort: tool default; ceiling: edit", out)
        self.assertIn("cat   model: tool default; effort: tool default; ceiling: read", out)
        self.assertIn("To change these for later runs, edit the settings file", out)
        self.assertEqual(typist.prompts, [])
        self.assertNotIn("Start the run?", out)
        # The list comes before anything is recorded.
        self.assertLess(out.index("Models for this run"), out.index("request: task"))
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.dispatcher.turns[0].model, "small")

    def test_yes_is_accepted_and_changes_nothing(self):
        outs = []
        for flag in ((), ("-y",), ("--yes",)):
            self.dispatcher.add(finish())
            typist = Typist()
            code, out = self.crewdesk("run", *flag, "--project", self.workdir, "task",
                                      typist=typist)
            self.assertEqual(code, cli.EXIT_OK, out)
            self.assertEqual(typist.prompts, [])
            outs.append(out[:out.index("[  1]")])
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(outs[0], outs[2])
        self.assertIn("Models for this run", outs[0])
        self.assertEqual(len(self.runs()), 3)

    def test_help_says_yes_does_nothing(self):
        parser = cli.build_parser()
        sub = next(a for a in parser._actions if a.dest == "command")
        text = " ".join(sub.choices["run"].format_help().split())
        self.assertIn("no effect", text)
        self.assertIn("never answers the offer to run git init", text)

    def test_dispatcher_from_the_command_line_and_its_ceiling(self):
        self.write_settings(dispatcher=None)
        settings_file = os.path.join(self.home, "settings.json")
        config = load_settings(settings_file).run_config("ann")
        out = "\n".join(cli.start_screen("task", config, settings_file, True)) + "\n"
        self.assertIn("Dispatcher: ann (--dispatcher)", out)
        self.assertIn("model:  ann-model  (\"dispatcher_model\" not set, so ann's \"model\")",
                      out)
        # Its own ceiling (edit), not capped at read; edit or
        # run work it gives itself pauses for the user (rule self_assign).
        self.assertIn("ann   model: ann-model; effort: tool default; ceiling: edit (the "
                      "dispatcher: edit or run work it gives itself waits for your approval)", out)
        self.assertIn("lead  model: big; effort: high; ceiling: read\n", out)

    def test_resume_does_not_list_the_models_again(self):
        self.dispatcher.add(assign("ann", "edit", "write"))
        code, out = self.crewdesk("run", "--project", self.workdir, "task", typist=Typist())
        self.assertEqual(code, cli.EXIT_WAITING, out)
        run_id = self.only_run()
        # Even with different settings now, resume keeps the logged configuration.
        self.write_settings(dispatcher_model="changed")
        self.dispatcher.add(finish())
        typist = Typist("back", "")
        code, out = self.crewdesk("resume", run_id, typist=typist)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertNotIn("Models for this run", out)
        self.assertIsNone(self.dispatcher.turns[-1].model)
        state = replay_file(os.path.join(self.home, "runs", run_id + ".jsonl"))
        self.assertNotIn("dispatcher_model", state.config)


ESC = "\x1b"


class RequestTests(CliTestCase):
    """The task request: pasted-text markers dropped, shown before the start."""

    def recorded(self):
        return replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl")).request

    def run_yes(self, *task):
        self.dispatcher.add(finish())
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, *task)
        self.assertEqual(code, cli.EXIT_OK, out)
        return out

    def test_paste_markers_are_removed(self):
        self.run_yes(f"{ESC}[200~写一个统计行数的小工具{ESC}[201~")
        self.assertEqual(self.recorded(), "写一个统计行数的小工具")

    def test_paste_markers_across_words(self):
        self.run_yes(f"{ESC}[200~fix", "the", f"bug{ESC}[201~")
        self.assertEqual(self.recorded(), "fix the bug")

    def test_bare_leftovers_are_kept(self):
        # Without the ESC a leftover cannot be told apart from real text.
        self.run_yes("fix the bug01~ [201~ [200~")
        self.assertEqual(self.recorded(), "fix the bug01~ [201~ [200~")

    def test_clean_request(self):
        self.assertEqual(cli.clean_request(f"  {ESC}[200~a{ESC}[201~{ESC}[200~b{ESC}[201~ \n"),
                         "ab")
        self.assertEqual(cli.clean_request(f"a{ESC}[201"), f"a{ESC}[201")  # not complete
        self.assertEqual(cli.clean_request(f"{ESC}[200~ {ESC}[201~"), "")

    def test_stdin_request_is_cleaned(self):
        stdin = io.StringIO(f"{ESC}[200~line one\nline two{ESC}[201~\n")
        with mock.patch("sys.stdin", stdin):
            self.run_yes("-")
        self.assertEqual(self.recorded(), "line one\nline two")

    def test_only_markers_is_no_request(self):
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir,
                                  f"{ESC}[200~{ESC}[201~")
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("Say what the task is", out)

    def test_request_comes_first_on_the_start_screen(self):
        self.dispatcher.add(finish())
        code, out = self.crewdesk("run", "--project", self.workdir,
                                  f"{ESC}[200~fix it01~{ESC}[201~")
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertTrue(out.startswith("Task request, as it will be recorded:\n"
                                       "    fix it01~\n\nModels for this run"), out)
        self.assertEqual(self.recorded(), "fix it01~")

    def test_multi_line_and_unprintable_characters(self):
        request = "first line\n\tsecond\x07 line\n第三行 ​ end"
        self.dispatcher.add(finish())
        code, out = self.crewdesk("run", "--project", self.workdir, request)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("Task request, as it will be recorded:\n"
                      "    first line\n"
                      "    \\x09second\\x07 line\n"
                      "    第三行 \\u200b end\n"
                      "  (Characters that do not print are shown as \\x.., \\u.. or \\U.. "
                      "escapes.)\n\nModels for this run", out)

    def test_printable_request_has_no_escape_note(self):
        self.dispatcher.add(finish())
        code, out = self.crewdesk("run", "--project", self.workdir, "做一个小工具")
        self.assertIn("Task request, as it will be recorded:\n    做一个小工具\n\n", out)
        self.assertNotIn("do not print", out)

    def test_long_request_is_shown_in_full(self):
        request = " ".join(f"word{i}" for i in range(2000))
        self.dispatcher.add(finish())
        code, out = self.crewdesk("run", "--project", self.workdir, request)
        self.assertIn("    " + request + "\n", out)

    def test_shown_after_the_secret_filter_like_the_log(self):
        secret = "sk-" + "a1b2c3d4" * 4
        self.dispatcher.add(finish())
        code, out = self.crewdesk("run", "--project", self.workdir, f"use key {secret} here")
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertNotIn(secret, out)
        self.assertIn("    use key [redacted] here\n", out)
        self.assertEqual(self.recorded(), "use key [redacted] here")

    def test_shown_with_yes_too(self):
        # --yes does nothing.
        out = self.run_yes("task")
        self.assertIn("Task request, as it will be recorded", out)
        self.assertIn("Models for this run", out)


if __name__ == "__main__":
    unittest.main()
