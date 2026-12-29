"""The DeepSeek Harness adapter against tests/fake_clis/fake_dsh.py (offline).

The box is replaced by a recording wrapper on every platform; on Linux with
bubblewrap one more test runs the fake inside the real box.
"""

import json
import os
import secrets
import sys
import unittest
from unittest import mock

from crewdesk.adapters import box
from crewdesk.adapters.dsh_cli import (
    LEVEL_DISABLED_ROWS,
    DshCliAdapter,
    DshTranslator,
    level_patch,
    permission_preset,
)
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    FileEvent,
    FinalEvent,
    Level,
    SessionEvent,
    TextEvent,
    UsageEvent,
)
from support import TempDirTestCase, all_levels_here, fake_command, make_turn, read_json

TestDsh = all_levels_here(DshCliAdapter)
NO_KEY = "CREWDESK_TEST_KEY_THAT_IS_NOT_SET"


class DshPatchTests(unittest.TestCase):
    def ids(self, rows, disabled=True):
        return {r["id"] for r in rows if bool(r.get("disabled")) == disabled}

    def test_telemetry_is_always_off(self):
        for level in Level:
            self.assertTrue({"session-telemetry-otel", "otel"} <= self.ids(level_patch(level, None, None)))

    def test_chat_has_no_tools(self):
        off = self.ids(level_patch(Level.CHAT, None, None))
        self.assertTrue({"tool-fs", "tool-fs-search", "tool-bash", "tool-web"} <= off)

    def test_read_and_edit_have_no_shell(self):
        for level in (Level.READ, Level.EDIT):
            off = self.ids(level_patch(level, None, None))
            self.assertIn("tool-bash", off)
            self.assertIn("tool-jobs", off)
            self.assertNotIn("tool-fs", off)
        read_fs = [r for r in level_patch(Level.READ, None, None) if r["id"] == "tool-fs"]
        self.assertEqual(read_fs[0]["config"]["write"], False)
        self.assertEqual(LEVEL_DISABLED_ROWS[Level.RUN], ())

    def test_model_and_effort(self):
        rows = level_patch(Level.CHAT, "deepseek-v4-pro", "max")
        model = [r for r in rows if r["id"] == "agent-default-model"][0]["config"]
        self.assertEqual(model, {"provider": "deepseek-official", "model": "deepseek-v4-pro",
                                 "reasoningEffort": "max"})
        self.assertFalse([r for r in level_patch(Level.CHAT, None, None)
                          if r["id"] == "agent-default-model"])


class DshRunTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.record = os.path.join(self.tmp, "record.json")
        self.specs = []
        self.home = os.path.join(self.tmp, "dsh-home")
        os.makedirs(self.home)

        def wrapper(argv, spec):
            self.specs.append(spec)
            return argv

        self.adapter = TestDsh(fake_command("fake_dsh"), key_env=NO_KEY, wrapper=wrapper,
                               exit_timeout=10)

    def run_turn(self, scenario="ok", **kwargs):
        env = {"FAKE_DSH_SCENARIO": scenario, "FAKE_CLI_RECORD": self.record,
               "DSH_HOME": self.home}
        with mock.patch.dict(os.environ, env):
            return list(self.adapter.run(make_turn(self.workdir, **kwargs)))

    def test_ok_stream(self):
        events = self.run_turn(brief="--你好 dsh", model="deepseek-flash", effort="low")
        self.assertIsInstance(events[0], SessionEvent)
        self.assertEqual([e.text for e in events if isinstance(e, TextEvent)], ["收到：--你好 dsh"])
        # 500 uncached + 100 read from the cache; cacheWriteTokens is not used.
        self.assertIn(UsageEvent(600, 40, cache_read_tokens=100), events)
        self.assertEqual(events[-1], FinalEvent("收到：--你好 dsh"))
        record = read_json(self.record)
        self.assertEqual(record["stdin"], "--你好 dsh")
        self.assertEqual(record["telemetry"], "DISABLED")
        argv = record["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "read-only")
        self.assertEqual(argv[argv.index("--approval-policy") + 1], "never")
        self.assertEqual(argv[-1], "-")

    def test_patch_file_is_removed_afterwards(self):
        self.run_turn()
        patch = read_json(self.record)["argv"][2]
        self.assertFalse(os.path.exists(patch))

    def test_resume(self):
        events = self.run_turn(resume_session="session-1")
        self.assertEqual(events[0], SessionEvent("session-1"))
        self.assertTrue(events[-1].text.endswith("(resumed)"))

    def test_box_spec_per_level(self):
        os.makedirs(os.path.join(self.workdir, ".git"))
        self.run_turn(level=Level.READ)
        self.run_turn(level=Level.EDIT)
        read_spec, edit_spec = self.specs
        self.assertIn(self.home, read_spec.writable)
        if sys.platform == "darwin":
            self.assertEqual(len(read_spec.writable), 2)
        else:
            self.assertEqual(read_spec.writable, (self.home,))
        self.assertIn(self.workdir, read_spec.readonly)
        self.assertIn(self.workdir, edit_spec.writable)
        self.assertIn(os.path.join(self.workdir, ".git"), edit_spec.readonly)
        self.assertTrue(edit_spec.private_tmp)
        for spec in self.specs:
            self.assertEqual(spec.hidden, box.user_data_paths())

    def test_edit_level_tools(self):
        events = self.run_turn("edit", level=Level.EDIT)
        self.assertEqual([e for e in events if isinstance(e, FileEvent)], [FileEvent("out.txt")])
        argv = read_json(self.record)["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "workspace-write")
        self.assertNotIn("bash", str([e for e in events]))

    def test_errors(self):
        self.assertEqual(self.run_turn("auth-error")[-1].category, ErrorCategory.AUTH)
        self.assertEqual(self.run_turn("balance")[-1].category, ErrorCategory.QUOTA)
        events = self.run_turn("startup-error")
        self.assertEqual(len([e for e in events if isinstance(e, ErrorEvent)]), 1)
        self.assertIn("unknown option", events[-1].message)

    def test_unknown_effort(self):
        events = self.run_turn(effort="medium")
        self.assertEqual(len(events), 1)
        self.assertIn("off, low, high, max", events[0].message)


class DshBoxRefusalTests(TempDirTestCase):
    def test_refuses_without_bubblewrap(self):
        linux_cls = type("LinuxDsh", (DshCliAdapter,), {"VERIFIED_LEVELS": {"linux": tuple(Level)}})
        adapter = linux_cls(fake_command("fake_dsh"), key_env=NO_KEY)
        with mock.patch("crewdesk.adapters.dsh_cli.platform_key", return_value="linux"), \
                mock.patch("crewdesk.adapters.cli.platform_key", return_value="linux"), \
                mock.patch("crewdesk.adapters.box.sys.platform", "linux"), \
                mock.patch.object(box, "find_bwrap", return_value=None), \
                mock.patch.dict(os.environ, {"DSH_HOME": self.tmp}):
            self.assertEqual(adapter.levels_for(), ())
            self.assertTrue(any("bubblewrap" in n for n in adapter.capabilities().notes))
            events = list(DshCliAdapter._run(adapter, make_turn(self.workdir)))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].category, ErrorCategory.DENIED)
        self.assertIn("bubblewrap", events[0].message)

    def test_refuses_without_sandbox_exec_on_darwin(self):
        darwin_cls = type("DarwinDsh", (DshCliAdapter,), {"VERIFIED_LEVELS": {"darwin": tuple(Level)}})
        adapter = darwin_cls(fake_command("fake_dsh"), key_env=NO_KEY)
        with mock.patch("crewdesk.adapters.dsh_cli.platform_key", return_value="darwin"), \
                mock.patch("crewdesk.adapters.cli.platform_key", return_value="darwin"), \
                mock.patch("crewdesk.adapters.box.sys.platform", "darwin"), \
                mock.patch.object(box, "find_sandbox_exec", return_value=None), \
                mock.patch.dict(os.environ, {"DSH_HOME": self.tmp}):
            self.assertEqual(adapter.levels_for("darwin"), ())
            self.assertTrue(any("sandbox-exec" in n for n in adapter.capabilities("darwin").notes))
            events = list(DshCliAdapter._run(adapter, make_turn(self.workdir)))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].category, ErrorCategory.DENIED)
        self.assertIn("sandbox-exec", events[0].message)

    def test_detect_without_key(self):
        found = TestDsh(fake_command("fake_dsh"), key_env=NO_KEY).detect()
        self.assertEqual((found.installed, found.signed_in, found.version),
                         (True, False, "0.2.2-rc.5"))
        self.assertIn(NO_KEY, found.detail)

    def test_levels_only_where_verified(self):
        adapter = DshCliAdapter(wrapper=lambda argv, spec: argv)
        self.assertEqual(adapter.levels_for("linux"), tuple(Level))
        self.assertEqual(adapter.levels_for("win32"), ())


@unittest.skipUnless(box.find_bwrap(), "needs Linux with bubblewrap (bwrap) installed")
class DshInRealBoxTests(TempDirTestCase):
    def test_fake_dsh_inside_the_box(self):
        home = os.path.join(self.tmp, "dsh-home")
        os.makedirs(os.path.join(self.workdir, ".git"))
        record = os.path.join(home, "record.json")
        adapter = TestDsh(fake_command("fake_dsh"), key_env=NO_KEY, exit_timeout=10)
        env = {"FAKE_DSH_SCENARIO": "edit", "FAKE_CLI_RECORD": record, "DSH_HOME": home}
        with mock.patch.dict(os.environ, env):
            events = list(adapter.run(make_turn(self.workdir, level=Level.EDIT)))
            self.assertIsInstance(events[-1], FinalEvent)
            self.assertTrue(os.path.exists(os.path.join(self.workdir, "out.txt")))
            # read level: the project is read-only inside the box
            os.remove(os.path.join(self.workdir, "out.txt"))
            events = list(adapter.run(make_turn(self.workdir, level=Level.READ)))
        self.assertFalse(os.path.exists(os.path.join(self.workdir, "out.txt")))
        self.assertEqual(adapter.last_process.argv[0], box.find_bwrap())

    def test_home_is_hidden_at_every_level(self):
        home = os.path.join(self.tmp, "dsh-home")
        os.makedirs(home)
        project_file = os.path.join(self.workdir, "README.md")
        with open(project_file, "w", encoding="utf-8") as f:
            f.write("PROJECT-FILE")
        marker = os.path.join(os.path.expanduser("~"),
                              f"crewdesk-dsh-hidden-{secrets.token_hex(4)}")
        with open(marker, "w", encoding="utf-8") as f:
            f.write("HOME-MARKER")
        adapter = TestDsh(fake_command("fake_dsh"), key_env=NO_KEY, exit_timeout=10)
        env = {"FAKE_DSH_SCENARIO": "read", "DSH_HOME": home,
               "FAKE_DSH_READ": os.pathsep.join([project_file, marker])}
        try:
            with mock.patch.dict(os.environ, env):
                for level in Level:
                    events = list(adapter.run(make_turn(self.workdir, level=level)))
                    self.assertIsInstance(events[-1], FinalEvent, events)
                    self.assertIn("PROJECT-FILE", events[-1].text)
                    self.assertNotIn("HOME-MARKER", events[-1].text)
                    self.assertIn("unreadable", events[-1].text)
        finally:
            os.remove(marker)


class DshUsageTests(TempDirTestCase):
    """The usage in dsh's step_end status, fed to the translator directly."""

    def usage(self, usage):
        translator = DshTranslator(make_turn(self.workdir))
        line = json.dumps({"type": "status", "phase": "step_end", "turn": 1, "step": 1,
                           "usage": usage})
        return [e for e in translator.feed(line) if isinstance(e, UsageEvent)]

    def test_cache_reads_when_reported(self):
        self.assertEqual(self.usage({"inputTokens": 500, "outputTokens": 40,
                                     "cacheReadTokens": 100, "cacheWriteTokens": 0,
                                     "totalTokens": 540}),
                         [UsageEvent(600, 40, cache_read_tokens=100)])

    def test_absent_without_the_field(self):
        events = self.usage({"inputTokens": 500, "outputTokens": 40})
        self.assertEqual(events, [UsageEvent(500, 40)])
        self.assertIsNone(events[0].cache_read_tokens)
        # cacheWriteTokens is never used (whether inputTokens counts it is not known).
        events = self.usage({"inputTokens": 500, "outputTokens": 40, "cacheWriteTokens": 30})
        self.assertIsNone(events[0].cache_write_tokens)


class DshDarwinSeatbeltTests(TempDirTestCase):
    def test_real_adapter_declares_darwin_with_seatbelt_box(self):
        adapter = DshCliAdapter(wrapper=lambda argv, spec: argv)
        self.assertEqual(adapter.VERIFIED_LEVELS, {
            "linux": tuple(Level),
            "darwin": tuple(Level),
        })
        self.assertEqual(adapter.supported_levels("darwin"), tuple(Level))
        self.assertEqual(adapter.supported_levels("win32"), ())
        notes = " ".join(adapter.notes("darwin"))
        self.assertIn("sandbox-exec", notes)

    def test_darwin_presets_and_sibling_temp_dir(self):
        self.assertEqual(permission_preset(Level.CHAT, "darwin"), "read-only")
        self.assertEqual(permission_preset(Level.READ, "darwin"), "read-only")
        self.assertEqual(permission_preset(Level.EDIT, "darwin"), "workspace-write")
        self.assertEqual(permission_preset(Level.RUN, "darwin"), "danger-full-access")
        self.assertEqual(permission_preset(Level.RUN, "linux"), "workspace-write")

        specs = []
        home = os.path.join(self.tmp, "dsh-home")
        os.makedirs(home)

        def wrapper(argv, spec):
            specs.append(spec)
            return argv

        adapter = TestDsh(fake_command("fake_dsh"), key_env=NO_KEY, wrapper=wrapper)
        with mock.patch("crewdesk.adapters.dsh_cli.platform_key", return_value="darwin"), \
                mock.patch("crewdesk.adapters.cli.platform_key", return_value="darwin"), \
                mock.patch.dict(os.environ, {"DSH_HOME": home}):
            launch = adapter.launch(make_turn(self.workdir, level=Level.RUN),
                                    fake_command("fake_dsh"))
        try:
            argv = launch.argv
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "danger-full-access")
            self.assertEqual(launch.env["GIT_CONFIG_GLOBAL"], "/dev/null")
            ptmp = launch.env["TMPDIR"]
            patch_dir = os.path.dirname(argv[argv.index("--patch") + 1])
            self.assertIn(ptmp, specs[0].writable)
            self.assertIn(patch_dir, specs[0].readonly)
            self.assertNotEqual(ptmp, patch_dir)
            self.assertFalse(ptmp.startswith(patch_dir + os.sep))
        finally:
            for step in launch.cleanup:
                step()

    @unittest.skipUnless(box.find_sandbox_exec(), "needs macOS with sandbox-exec")
    def test_fake_dsh_inside_darwin_seatbelt_box(self):
        home = os.path.join(self.tmp, "dsh-home")
        os.makedirs(home)
        git = os.path.join(self.workdir, ".git")
        os.makedirs(git)
        project_file = os.path.join(self.workdir, "README.md")
        with open(project_file, "w", encoding="utf-8") as f:
            f.write("PROJECT-FILE")
        marker = os.path.join(os.path.expanduser("~"),
                              f"crewdesk-dsh-hidden-{secrets.token_hex(4)}")
        with open(marker, "w", encoding="utf-8") as f:
            f.write("HOME-MARKER")
        adapter = TestDsh(fake_command("fake_dsh"), key_env=NO_KEY, exit_timeout=10)
        try:
            env = {"FAKE_DSH_SCENARIO": "read", "DSH_HOME": home,
                   "FAKE_DSH_READ": os.pathsep.join([project_file, marker])}
            with mock.patch.dict(os.environ, env):
                for level in Level:
                    events = list(adapter.run(make_turn(self.workdir, level=level)))
                    self.assertIsInstance(events[-1], FinalEvent, events)
                    self.assertIn("PROJECT-FILE", events[-1].text)
                    self.assertNotIn("HOME-MARKER", events[-1].text)
                    self.assertIn("unreadable", events[-1].text)

            env_edit = {"FAKE_DSH_SCENARIO": "edit", "DSH_HOME": home}
            with mock.patch.dict(os.environ, env_edit):
                events = list(adapter.run(make_turn(self.workdir, level=Level.EDIT)))
                self.assertIsInstance(events[-1], FinalEvent, events)
                self.assertTrue(os.path.exists(os.path.join(self.workdir, "out.txt")))
                os.remove(os.path.join(self.workdir, "out.txt"))

                events = list(adapter.run(make_turn(self.workdir, level=Level.RUN)))
                self.assertIsInstance(events[-1], FinalEvent, events)
                self.assertTrue(os.path.exists(os.path.join(self.workdir, "out.txt")))
                os.remove(os.path.join(self.workdir, "out.txt"))

                for level in (Level.CHAT, Level.READ):
                    events = list(adapter.run(make_turn(self.workdir, level=level)))
                    self.assertFalse(os.path.exists(os.path.join(self.workdir, "out.txt")), level)
            self.assertEqual(adapter.last_process.argv[0], box.find_sandbox_exec())
        finally:
            if os.path.exists(marker):
                os.remove(marker)


if __name__ == "__main__":
    unittest.main()
