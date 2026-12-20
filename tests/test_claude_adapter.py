"""The Claude Code adapter against tests/fake_clis/fake_claude.py (offline)."""

import json
import os
import unittest
from unittest import mock

from crewdesk.adapters.base import UnsupportedLevel
from crewdesk.adapters.claude_cli import (
    LEVEL_MODES,
    LEVEL_TOOLS,
    ClaudeCliAdapter,
    ClaudeTranslator,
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
from support import TempDirTestCase, all_levels_here, fake_command, make_turn, read_json

TestClaude = all_levels_here(ClaudeCliAdapter)


class ClaudeArgvTests(TempDirTestCase):
    def argv(self, level, **kwargs):
        adapter = ClaudeCliAdapter()
        return adapter.argv(make_turn(self.workdir, level=level, **kwargs), ["claude"])

    def test_every_level_is_restricted_and_never_asks(self):
        for level in Level:
            argv = self.argv(level)
            for flag in ("--restricted", "--strict-mcp-config", "--disable-slash-commands"):
                self.assertIn(flag, argv)
            self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
            self.assertEqual(argv[argv.index("--permission-mode") + 1], LEVEL_MODES[level])
            self.assertEqual(argv[argv.index("--tools") + 1], ",".join(LEVEL_TOOLS[level]))
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertTrue(settings["disableAllHooks"])
            self.assertNotIn("--dangerously-skip-permissions", argv)
            self.assertNotIn("bypassPermissions", argv)

    def test_tools_per_level(self):
        self.assertEqual(LEVEL_TOOLS[Level.CHAT], ())
        self.assertNotIn("Bash", LEVEL_TOOLS[Level.EDIT])
        self.assertNotIn("Write", LEVEL_TOOLS[Level.READ])
        self.assertIn("Bash", LEVEL_TOOLS[Level.RUN])

    def test_run_forces_the_sandbox(self):
        settings = json.loads(self.argv(Level.RUN)[self.argv(Level.RUN).index("--settings") + 1])
        self.assertEqual(settings["sandbox"], {"enabled": True, "failIfUnavailable": True,
                                               "allowUnsandboxedCommands": False,
                                               "autoAllowBashIfSandboxed": True})
        edit = json.loads(self.argv(Level.EDIT)[self.argv(Level.EDIT).index("--settings") + 1])
        self.assertNotIn("sandbox", edit)

    def test_model_effort_resume(self):
        argv = self.argv(Level.CHAT, model="haiku", effort="low", resume_session="abc")
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertEqual(argv[argv.index("--resume") + 1], "abc")

    def test_brief_is_not_on_the_command_line(self):
        argv = self.argv(Level.CHAT, brief="--dangerously-skip-permissions")
        self.assertEqual(argv.count("--dangerously-skip-permissions"), 0)


class ClaudeCapabilityTests(unittest.TestCase):
    def test_levels_only_where_verified(self):
        adapter = ClaudeCliAdapter()
        self.assertEqual(adapter.capabilities("linux").levels, tuple(Level))
        self.assertEqual(adapter.capabilities("win32").levels, ())
        self.assertEqual(adapter.capabilities("darwin").levels, ())
        self.assertTrue(any("WSL" in n for n in adapter.capabilities("win32").notes))
        self.assertIn("haiku", adapter.capabilities("linux").models)
        self.assertIn("xhigh", adapter.capabilities("linux").efforts)


class ClaudeRunTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.record = os.path.join(self.tmp, "record.json")
        self.adapter = TestClaude(fake_command("fake_claude"), exit_timeout=10)

    def run_turn(self, scenario="ok", **kwargs):
        env = {"FAKE_CLAUDE_SCENARIO": scenario, "FAKE_CLI_RECORD": self.record}
        with mock.patch.dict(os.environ, env):
            return list(self.adapter.run(make_turn(self.workdir, **kwargs)))

    def test_ok_stream(self):
        events = self.run_turn(level=Level.READ, brief="你好 claude")
        self.assertIsInstance(events[0], SessionEvent)
        self.assertEqual("".join(e.text for e in events if isinstance(e, TextEvent)),
                         "收到：你好 claude")
        usage = [e for e in events if isinstance(e, UsageEvent)]
        # 10 uncached + 100 written to the cache + 50 read from it.
        self.assertEqual(usage, [UsageEvent(160, 20, 0.0012, cache_write_tokens=100,
                                            cache_read_tokens=50)])
        self.assertEqual(events[-1], FinalEvent("收到：你好 claude"))
        record = read_json(self.record)
        self.assertEqual(record["stdin"], "你好 claude")
        self.assertEqual(record["env"]["DISABLE_TELEMETRY"], "1")

    def test_resume_reuses_the_session(self):
        events = self.run_turn(resume_session="sess-1")
        self.assertEqual(events[0], SessionEvent("sess-1"))
        self.assertTrue(events[-1].text.endswith("(resumed)"))

    def test_edit_reports_files_and_denials(self):
        events = self.run_turn("edit", level=Level.EDIT)
        self.assertIn(FileEvent("out.txt"), events)
        self.assertEqual(sum(isinstance(e, FileEvent) for e in events), 1)
        steps = [e.text for e in events if isinstance(e, StepEvent)]
        self.assertTrue(any(s.startswith("denied Write") for s in steps))
        self.assertTrue(os.path.exists(os.path.join(self.workdir, "out.txt")))
        self.assertIsInstance(events[-1], FinalEvent)

    def test_unexpected_tool_stops_the_run(self):
        events = self.run_turn("extra-tool", level=Level.READ)
        self.assertIsInstance(events[-1], ErrorEvent)
        self.assertEqual(events[-1].category, ErrorCategory.DENIED)
        self.assertIn("WebFetch", events[-1].message)
        self.assertFalse(any(isinstance(e, FinalEvent) for e in events))

    def test_run_without_sandbox_is_stopped(self):
        events = self.run_turn("no-sandbox", level=Level.RUN)
        self.assertEqual(events[-1].category, ErrorCategory.DENIED)
        self.assertIn("sandbox", events[-1].message)
        self.assertFalse(any(isinstance(e, FinalEvent) for e in events))

    def test_error_categories(self):
        for scenario, category in (("auth-error", ErrorCategory.AUTH),
                                   ("quota", ErrorCategory.QUOTA),
                                   ("model-error", ErrorCategory.OTHER)):
            with self.subTest(scenario):
                events = self.run_turn(scenario)
                errors = [e for e in events if isinstance(e, ErrorEvent)]
                self.assertEqual(len(errors), 1)
                self.assertEqual(errors[0].category, category)
                self.assertFalse(any(isinstance(e, FinalEvent) for e in events))

    def test_unknown_effort_is_refused_before_starting(self):
        events = self.run_turn(effort="extreme")
        self.assertEqual(len(events), 1)
        self.assertIn("effort", events[0].message)
        self.assertFalse(os.path.exists(self.record))

    def test_idle_timeout_stops_a_silent_tool(self):
        self.adapter.idle_timeout = 1.0
        events = self.run_turn("hang")
        self.assertIsInstance(events[-1], ErrorEvent)
        self.assertIn("idle timeout", events[-1].message)
        self.assertTrue(self.adapter.last_process.killed)

    def test_undeclared_platform_refuses(self):
        adapter = type("Nowhere", (ClaudeCliAdapter,), {"VERIFIED_LEVELS": {}})(
            fake_command("fake_claude"))
        with self.assertRaises(UnsupportedLevel):
            adapter.run(make_turn(self.workdir, level=Level.CHAT))
        self.assertIsNone(adapter.last_process)


class ClaudeUsageTests(TempDirTestCase):
    """The usage in claude's result line, fed to the translator directly."""

    def usage(self, usage):
        translator = ClaudeTranslator(make_turn(self.workdir))
        line = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                           "result": "ok", "session_id": "s", "usage": usage,
                           "model_usage_since_last_result": {"m": {"costUSD": 0.01}}})
        return [e for e in translator.feed(line) if isinstance(e, UsageEvent)]

    def test_with_cache_numbers(self):
        self.assertEqual(self.usage({"input_tokens": 3, "cache_creation_input_tokens": 4000,
                                     "cache_read_input_tokens": 12000, "output_tokens": 7}),
                         [UsageEvent(16003, 7, 0.01, cache_write_tokens=4000,
                                     cache_read_tokens=12000)])

    def test_reported_zero_is_kept(self):
        self.assertEqual(self.usage({"input_tokens": 3, "cache_creation_input_tokens": 0,
                                     "cache_read_input_tokens": 0, "output_tokens": 7}),
                         [UsageEvent(3, 7, 0.01, cache_write_tokens=0, cache_read_tokens=0)])

    def test_without_cache_numbers(self):
        events = self.usage({"input_tokens": 3, "output_tokens": 7})
        self.assertEqual(events, [UsageEvent(3, 7, 0.01)])
        self.assertIsNone(events[0].cache_write_tokens)
        self.assertIsNone(events[0].cache_read_tokens)
        # Only one of the two reported: the other stays absent.
        self.assertEqual(self.usage({"input_tokens": 3, "cache_read_input_tokens": 5,
                                     "output_tokens": 7}),
                         [UsageEvent(8, 7, 0.01, cache_read_tokens=5)])
        self.assertEqual(self.usage({"input_tokens": 3, "cache_creation_input_tokens": None,
                                     "output_tokens": 7}),
                         [UsageEvent(3, 7, 0.01)])


class ClaudeDetectTests(unittest.TestCase):
    def test_signed_in_and_version(self):
        found = TestClaude(fake_command("fake_claude")).detect()
        self.assertTrue(found.installed)
        self.assertIs(found.signed_in, True)
        self.assertEqual(found.version, "2.1.337")

    def test_signed_out(self):
        with mock.patch.dict(os.environ, {"FAKE_SIGNED_OUT": "1"}):
            found = TestClaude(fake_command("fake_claude")).detect()
        self.assertIs(found.signed_in, False)

    def test_not_installed(self):
        adapter = type("Missing", (ClaudeCliAdapter,), {"executable": "crewdesk-no-such-tool"})()
        found = adapter.detect()
        self.assertFalse(found.installed)
        self.assertIsNone(found.signed_in)


if __name__ == "__main__":
    unittest.main()
