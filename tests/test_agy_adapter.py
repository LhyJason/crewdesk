"""The Antigravity CLI adapter against tests/fake_clis/fake_agy.py (offline)."""

import json
import os
import unittest
from unittest import mock

from crewdesk.adapters.agy_cli import (
    OUTSIDE_READ_NOTE,
    AgyCliAdapter,
    AgyTranslator,
    agy_brief,
    level_settings,
)
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    FileEvent,
    FinalEvent,
    Level,
    SessionEvent,
    StepEvent,
    TextEvent,
    UsageEvent,
)
from loop_support import LoopTestCase, assign, finish
from support import TempDirTestCase, all_levels_here, fake_command, make_turn, read_json

TestAgy = all_levels_here(AgyCliAdapter)


class AgySettingsTests(TempDirTestCase):
    def deny(self, level):
        return level_settings(level, self.workdir)["permissions"]["deny"]

    def test_chat_denies_every_action(self):
        self.assertEqual(set(self.deny(Level.CHAT)),
                         {"read_file(*)", "write_file(*)", "command(*)", "read_url(*)",
                          "execute_url(*)", "mcp(*)"})

    def test_read_allows_only_reading(self):
        deny = self.deny(Level.READ)
        self.assertIn("write_file(*)", deny)
        self.assertIn("command(*)", deny)
        self.assertNotIn("read_file(*)", deny)

    def allow(self, level):
        return level_settings(level, self.workdir)["permissions"]["allow"]

    def test_git_reads_are_allowed_not_denied_or_left_to_approval(self):
        # With no rule agy asks before reading .git and a headless ask ends the
        # turn; a deny rule empties .git in the command sandbox. An allow rule
        # avoids both.
        rule = f"read_file({os.path.join(self.workdir, '.git')})"
        for level in (Level.READ, Level.EDIT, Level.RUN):
            self.assertEqual(self.allow(level), [rule])
            self.assertNotIn(rule, self.deny(level))
            self.assertFalse([r for r in self.deny(level)
                              if r.startswith("read_file(")], level)
        self.assertEqual(set(self.deny(Level.READ)),
                         {"write_file(*)", "command(*)", "read_url(*)",
                          "execute_url(*)", "mcp(*)"})

    def test_git_writes_stay_denied(self):
        rule = f"write_file({os.path.join(self.workdir, '.git')})"
        for level in (Level.EDIT, Level.RUN):
            self.assertIn(rule, self.deny(level))
        self.assertIn("write_file(*)", self.deny(Level.READ))

    def test_chat_allows_nothing(self):
        self.assertEqual(self.allow(Level.CHAT), [])
        self.assertIn("read_file(*)", self.deny(Level.CHAT))

    def test_edit_denies_commands_and_protected_folders(self):
        deny = self.deny(Level.EDIT)
        self.assertIn("command(*)", deny)
        self.assertNotIn("write_file(*)", deny)
        for name in (".agents", ".gemini", ".git"):
            self.assertIn(f"write_file({os.path.join(self.workdir, name)})", deny)
        settings = level_settings(Level.EDIT, self.workdir)
        self.assertEqual(settings["agentMode"], "accept-edits")
        self.assertEqual(settings["toolPermission"], "request-review")

    def test_run_uses_the_sandbox(self):
        settings = level_settings(Level.RUN, self.workdir)
        self.assertNotIn("command(*)", settings["permissions"]["deny"])
        self.assertTrue(settings["enableTerminalSandbox"])
        self.assertEqual(settings["toolPermission"], "proceed-in-sandbox")
        argv = AgyCliAdapter().argv(make_turn(self.workdir, level=Level.RUN), ["agy"])
        self.assertIn("--sandbox", argv)
        self.assertEqual(argv[argv.index("--mode") + 1], "accept-edits")
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_brief_cannot_become_a_flag(self):
        argv = AgyCliAdapter().argv(make_turn(self.workdir, brief="--yolo", level=Level.CHAT),
                                    ["agy"])
        self.assertIn("--print=--yolo", argv)
        self.assertNotIn("--yolo", argv)
        argv = AgyCliAdapter().argv(make_turn(self.workdir, brief="--yolo"), ["agy"])
        self.assertIn("--print=" + OUTSIDE_READ_NOTE + "\n\n--yolo", argv)
        self.assertNotIn("--yolo", argv)

    def test_briefs_that_can_read_say_not_to_read_outside_the_project(self):
        # A read outside the project needs approval, and headless
        # agy then ends the turn at once; no deny rule can say "outside".
        self.assertIn("outside", OUTSIDE_READ_NOTE)
        self.assertIn("ends your turn", OUTSIDE_READ_NOTE)
        for level in (Level.READ, Level.EDIT, Level.RUN):
            brief = agy_brief(make_turn(self.workdir, brief="做事", level=level))
            self.assertEqual(brief, OUTSIDE_READ_NOTE + "\n\n做事")
        # Chat denies every read with a rule (that does not end the turn).
        self.assertEqual(agy_brief(make_turn(self.workdir, brief="做事", level=Level.CHAT)),
                         "做事")


class AgyRunTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.record = os.path.join(self.tmp, "record.json")
        self.adapter = TestAgy(fake_command("fake_agy"), exit_timeout=10)

    def run_turn(self, scenario="ok", **kwargs):
        env = {"FAKE_AGY_SCENARIO": scenario, "FAKE_CLI_RECORD": self.record}
        with mock.patch.dict(os.environ, env):
            return list(self.adapter.run(make_turn(self.workdir, **kwargs)))

    def test_ok_stream(self):
        events = self.run_turn(brief="你好 agy", model="gemini-fake-low", effort="low")
        self.assertIsInstance(events[0], SessionEvent)
        # The fake echoes what it got: crewdesk's note, then the brief.
        echoed = "收到：" + OUTSIDE_READ_NOTE + "\n\n你好 agy"
        self.assertEqual("".join(e.text for e in events if isinstance(e, TextEvent)), echoed)
        # 1000 uncached + 200 read from the cache; agy reports no cache writes.
        self.assertIn(UsageEvent(1200, 50, cache_read_tokens=200), events)
        self.assertEqual(events[-1], FinalEvent(echoed))
        argv = read_json(self.record)["argv"]
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertIn("command(*)", settings["permissions"]["deny"])

    def test_resume(self):
        events = self.run_turn(resume_session="conv-1")
        self.assertEqual(events[0], SessionEvent("conv-1"))
        self.assertTrue(events[-1].text.endswith("(resumed)"))

    def test_edit_reports_only_files_that_exist(self):
        events = self.run_turn("edit", level=Level.EDIT)
        self.assertEqual([e for e in events if isinstance(e, FileEvent)], [FileEvent("out.txt")])
        steps = [e.text for e in events if isinstance(e, StepEvent)]
        self.assertTrue(any(s.startswith("run_command failed") for s in steps))

    def test_auto_denied_turn_is_an_error(self):
        events = self.run_turn("soft-deny", level=Level.EDIT)
        self.assertEqual(events[-1].category, ErrorCategory.DENIED)
        self.assertIn("write_file", events[-1].message)

    def test_auto_denied_turn_names_each_refused_call(self):
        events = self.run_turn("git-denied", level=Level.READ)
        error = events[-1]
        self.assertIsInstance(error, ErrorEvent)
        self.assertEqual(error.category, ErrorCategory.DENIED)
        message = error.message
        self.assertIn("without a reply", message)
        self.assertIn("1. run_command `ls -la", message)
        self.assertIn("(deny rule of this level)", message)
        self.assertIn("2. read_file .git/HEAD (needs approval; auto-denied)", message)
        # A missing file is an ordinary failure, not a refusal.
        self.assertNotIn("README.md", message)
        # Paths are shown relative to the project, not as absolute paths.
        self.assertNotIn(self.workdir, message.replace("ls -la " + self.workdir, ""))
        self.assertFalse(any(isinstance(e, FinalEvent) for e in events))

    def test_call_cut_off_by_the_auto_denial_is_named(self):
        events = self.run_turn("outside-denied", level=Level.READ)
        message = events[-1].message
        self.assertIn("1. write_file ", message)
        self.assertIn("crewdesk-escape-1234 (deny rule of this level)", message)
        self.assertIn("2. read_file ", message)
        self.assertIn("crewdesk-outside-5678.txt (needs approval; auto-denied, and the turn "
                      "ended there)", message)
        self.assertNotIn("not in agy's output", message)

    def test_refusals_are_capped_and_scrubbed(self):
        events = self.run_turn("many-denied", level=Level.READ)
        message = events[-1].message
        self.assertIn("8. run_command", message)
        self.assertNotIn("9. run_command", message)
        self.assertIn("and 4 more", message)
        self.assertLess(len(message), 2000)
        with mock.patch.dict(os.environ, {"FAKE_SECRET_TOKEN": "s3cr3t-value-123"}):
            from crewdesk.adapters.agy_cli import AgyTranslator
            translator = AgyTranslator(make_turn(self.workdir))
            target = translator._target({"CommandLine": "curl -H s3cr3t-value-123 x"})
        self.assertNotIn("s3cr3t-value-123", target)

    def test_refused_call_not_in_the_output(self):
        from crewdesk.adapters.agy_cli import AgyTranslator
        translator = AgyTranslator(make_turn(self.workdir))
        events = list(translator.feed(json.dumps({"event": "result", "result": {
            "conversation_id": "c", "status": "SUCCESS", "response": "",
            "denied_actions": [{"action": "read_file"}]}})))
        self.assertIn("read_file (the refused call itself was not in agy's output",
                      events[-1].message)

    def test_reply_after_an_auto_denial_is_kept(self):
        events = self.run_turn("subagent-denied", level=Level.READ)
        self.assertIsInstance(events[-1], FinalEvent)
        steps = [e.text for e in events if isinstance(e, StepEvent)]
        self.assertTrue(any("auto-denied" in s and "read_file" in s for s in steps))

    def test_unexpected_permission_mode_stops_the_run(self):
        events = self.run_turn("always-proceed")
        self.assertEqual(events[-1].category, ErrorCategory.DENIED)
        self.assertIn("always-proceed", events[-1].message)
        self.assertFalse(any(isinstance(e, FinalEvent) for e in events))

    def test_unknown_model_and_quota(self):
        events = self.run_turn(model="nope")
        self.assertEqual(len([e for e in events if isinstance(e, ErrorEvent)]), 1)
        self.assertEqual(events[-1].category, ErrorCategory.OTHER)
        self.assertEqual(self.run_turn("quota")[-1].category, ErrorCategory.QUOTA)

    def test_workspace_hooks_are_refused(self):
        os.makedirs(os.path.join(self.workdir, ".agents"))
        with open(os.path.join(self.workdir, ".agents", "hooks.json"), "w") as f:
            f.write("{}")
        events = self.run_turn()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].category, ErrorCategory.DENIED)
        self.assertFalse(os.path.exists(self.record))


class AgyDetectTests(unittest.TestCase):
    def test_signed_in_from_model_list(self):
        adapter = TestAgy(fake_command("fake_agy"))
        found = adapter.detect()
        self.assertEqual((found.installed, found.signed_in, found.version), (True, True, "1.5.25"))
        self.assertEqual(adapter.capabilities().models, ("gemini-fake-low", "gemini-fake-high"))

    def test_signed_out(self):
        with mock.patch.dict(os.environ, {"FAKE_SIGNED_OUT": "1"}):
            found = TestAgy(fake_command("fake_agy")).detect()
        self.assertIs(found.signed_in, False)

    def test_levels_only_where_verified(self):
        adapter = AgyCliAdapter()
        self.assertEqual(adapter.levels_for("linux"), tuple(Level))
        self.assertEqual(adapter.levels_for("darwin"), tuple(Level))
        self.assertEqual(adapter.levels_for("win32"), ())

    @unittest.skipIf(os.name == "nt", "symbolic links need extra rights on Windows")
    def test_relative_to_handles_symlinked_workdir(self):
        import tempfile
        from crewdesk.adapters.cli import relative_to
        with tempfile.TemporaryDirectory() as base:
            real_dir = os.path.realpath(os.path.join(base, "real-proj"))
            os.makedirs(real_dir)
            outside = os.path.join(base, "outside.txt")
            link_dir = os.path.join(base, "link-proj")
            os.symlink(real_dir, link_dir)
            self.assertEqual(relative_to(os.path.join(real_dir, "README.md"), link_dir),
                             "README.md")
            self.assertEqual(relative_to(outside, link_dir), outside)

    def test_account_verification_error_is_auth(self):
        from crewdesk.adapters.cli import classify_error
        msg = "Account verification is required for your personal Antigravity plan (403 VALIDATION_REQUIRED)"
        self.assertIs(classify_error(msg), ErrorCategory.AUTH)
        self.assertIs(classify_error("Please verify your account to continue"), ErrorCategory.AUTH)
        self.assertIs(classify_error("VALIDATION_REQUIRED"), ErrorCategory.AUTH)
        adapter = TestAgy(fake_command("fake_agy"))
        with mock.patch.object(adapter, "_models_output", return_value=(1, "", msg)):
            found = adapter.detect()
        self.assertTrue(found.installed)
        self.assertIs(found.signed_in, False)
        self.assertIn("Account verification", found.detail)

    @unittest.skipIf(os.name == "nt", "symbolic links need extra rights on Windows")
    def test_symlinked_workdir_covers_both_forms(self):
        import tempfile
        with tempfile.TemporaryDirectory() as base:
            real_dir = os.path.realpath(os.path.join(base, "real-proj"))
            os.makedirs(real_dir)
            link_dir = os.path.join(base, "link-proj")
            os.symlink(real_dir, link_dir)
            settings = level_settings(Level.RUN, link_dir)
            allow = settings["permissions"]["allow"]
            deny = settings["permissions"]["deny"]
            for root in (link_dir, real_dir):
                self.assertIn(f"read_file({os.path.join(root, '.git')})", allow)
                for name in (".agents", ".gemini", ".git"):
                    self.assertIn(f"write_file({os.path.join(root, name)})", deny)


if __name__ == "__main__":
    unittest.main()


class AgyRefusalInTranscriptTests(LoopTestCase):
    """The dispatcher's next prompt carries the refused calls, so it can brief again."""

    def adapters(self):
        out = super().adapters()
        out["cat-tool"] = TestAgy(fake_command("fake_agy"), exit_timeout=10)
        return out

    def test_dispatcher_sees_each_refused_call(self):
        with mock.patch.dict(os.environ, {"FAKE_AGY_SCENARIO": "git-denied"}):
            engine = self.start(assign("cat", "read"), finish("could not plan"))
            self.assertEqual(engine.advance(), "finished")
        failed = engine.state.assignments["a2"]
        self.assertEqual(failed.error["category"], "denied")
        prompt = self.dispatcher.prompts[1]
        self.assertIn("a2 by cat FAILED (denied): agy ended the turn without a reply", prompt)
        self.assertIn("1. run_command `ls -la", prompt)
        self.assertIn("2. read_file .git/HEAD (needs approval; auto-denied)", prompt)
        self.assert_replays()


class AgyUsageTests(TempDirTestCase):
    """The usage in agy's result, fed to the translator directly."""

    def usage(self, usage):
        translator = AgyTranslator(make_turn(self.workdir))
        line = json.dumps({"event": "result", "result": {
            "conversation_id": "c", "status": "SUCCESS", "response": "ok", "usage": usage}})
        return [e for e in translator.feed(line) if isinstance(e, UsageEvent)]

    def test_cache_reads_when_reported(self):
        self.assertEqual(self.usage({"input_tokens": 1000, "output_tokens": 50,
                                     "thinking_tokens": 10, "cache_read_tokens": 200}),
                         [UsageEvent(1200, 50, cache_read_tokens=200)])

    def test_absent_without_the_field(self):
        events = self.usage({"input_tokens": 1000, "output_tokens": 50})
        self.assertEqual(events, [UsageEvent(1000, 50)])
        self.assertIsNone(events[0].cache_read_tokens)
        self.assertIsNone(events[0].cache_write_tokens)
