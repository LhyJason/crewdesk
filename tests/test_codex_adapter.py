"""The Codex CLI adapter against tests/fake_clis/fake_codex.py (offline).

The real adapter declares read and run on Linux only (verified on a real
model on 2026-12-14); the run tests use a subclass that declares every level
here, so they also run on Windows (only read and run are mapped, so only
those become available). The box is replaced by a recording wrapper on every
platform. No test runs the real codex: adapters whose capabilities are asked
point at the fake or at a missing program.
"""

import errno
import json
import os
import shlex
import sys
import tempfile
import unittest
from unittest import mock

from crewdesk.adapters import box
from crewdesk.adapters.base import (
    COST_NONE,
    MODELS_BUNDLED,
    MODELS_LIVE,
    MODELS_NONE,
    Limits,
    UnsupportedLevel,
    late_events,
)
from crewdesk.adapters.cli import platform_key
from crewdesk.adapters.codex_cli import (
    BUNDLED_MODELS_COMMAND,
    BUNDLED_MODELS_TEXT,
    BUNDLED_NOTE,
    CODEX_FOLDER,
    COMMON_FLAGS,
    LEVEL_SANDBOX,
    LIVE_MODELS_COMMAND,
    LIVE_MODELS_TEXT,
    PRIVACY_CONFIG,
    SANDBOX_LEFTOVERS,
    STALE_CODEX_NOTE,
    CodexCliAdapter,
    CodexTranslator,
    ProjectLock,
    SandboxLeftovers,
    catalog_signature,
    codex_folder_refusal,
    error_category,
    parse_model_catalog,
    plain_empty_dir,
    relative_to_fd,
    remove_empty_dir,
)
from crewdesk.adapters.proc import NETWORK_HINT, StopScope
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    FileEvent,
    FinalEvent,
    Level,
    ModelEvent,
    ProtocolError,
    RecordType,
    SessionEvent,
    StepEvent,
    TextEvent,
    UsageEvent,
)
from crewdesk.settings import (
    ADAPTER_TYPES,
    BUILTIN_CLI,
    AdapterSpec,
    Settings,
    build_adapter,
    template,
)
from support import (
    TempDirTestCase,
    all_levels_here,
    fake_command,
    make_member,
    make_turn,
    read_json,
)

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

TestCodex = all_levels_here(CodexCliAdapter)
# A program that does not exist, for adapters whose capabilities are asked
# without needing a model list (never the real codex on PATH).
MISSING = [os.path.join(tempfile.gettempdir(), "crewdesk-no-such-codex", "codex")]
# What fake_codex's bundled catalog lists: fake-hidden is "hide", fake-a
# repeats, and the entries without a usable slug are skipped.
FAKE_MODELS = ("fake-b", "fake-a", "fake-c")
# What its account catalog (`debug models` without --bundled) lists.
FAKE_LIVE_MODELS = ("fake-a", "fake-live")


def record_wrapper(specs):
    def wrapper(argv, spec):
        specs.append(spec)
        return argv
    return wrapper


class CodexLevelTests(unittest.TestCase):
    def test_only_read_and_run_are_mapped(self):
        self.assertEqual(set(LEVEL_SANDBOX), {Level.READ, Level.RUN})
        self.assertEqual(LEVEL_SANDBOX[Level.READ], "read-only")
        self.assertEqual(LEVEL_SANDBOX[Level.RUN], "workspace-write")

    def test_read_and_run_are_declared_on_linux_and_darwin(self):
        # Verified on real models: Linux (codex-cli 0.177.4, WSL, 2026-12-14)
        # and macOS (codex-cli 0.180.0, 2026-12-28).
        self.assertEqual(CodexCliAdapter.VERIFIED_LEVELS, {
            "linux": (Level.READ, Level.RUN),
            "darwin": (Level.READ, Level.RUN),
        })
        adapter = CodexCliAdapter(MISSING, wrapper=record_wrapper([]))
        for platform in ("linux", "darwin"):
            self.assertEqual(adapter.supported_levels(platform), (Level.READ, Level.RUN))
            self.assertEqual(adapter.capabilities(platform).levels, (Level.READ, Level.RUN))
        self.assertEqual(adapter.supported_levels("win32"), ())
        self.assertEqual(adapter.capabilities("win32").levels, ())
        # Without the test wrapper, native Windows never gets a level.
        plain = CodexCliAdapter(MISSING)
        self.assertEqual(plain.supported_levels("win32"), ())
        self.assertIn("no level on native Windows; use Linux or WSL",
                      plain.capabilities("win32").notes)
        notes = " ".join(adapter.capabilities("linux").notes)
        self.assertIn("read and run verified on a real model on Linux", notes)
        self.assertIn("chat and edit are not offered", notes)
        self.assertNotIn("not verified", notes)

    def test_verified_table_never_adds_chat_or_edit(self):
        adapter = TestCodex(["codex"], wrapper=record_wrapper([]))
        self.assertEqual(adapter.supported_levels(), (Level.READ, Level.RUN))

    def test_native_windows_declares_nothing(self):
        cls = type("WinCodex", (CodexCliAdapter,), {"VERIFIED_LEVELS": {"win32": tuple(Level)}})
        adapter = cls(MISSING)
        self.assertEqual(adapter.supported_levels("win32"), ())
        self.assertIn("no level on native Windows; use Linux or WSL",
                      adapter.capabilities("win32").notes)

    def test_no_bwrap_no_levels(self):
        cls = type("HereCodex", (CodexCliAdapter,),
                   {"VERIFIED_LEVELS": {"linux": tuple(Level)}})
        with mock.patch("crewdesk.adapters.codex_cli.platform_key", return_value="linux"), \
                mock.patch("crewdesk.adapters.cli.platform_key", return_value="linux"), \
                mock.patch.object(box, "find_bwrap", return_value=None):
            self.assertEqual(cls(["codex"]).supported_levels("linux"), ())

    def test_unsupported_levels_raise(self):
        with TempDirTestCase_dir() as workdir:
            adapter = TestCodex(fake_command("fake_codex"), wrapper=record_wrapper([]))
            for level in (Level.CHAT, Level.EDIT):
                with self.assertRaises(UnsupportedLevel):
                    adapter.run(make_turn(workdir, level=level))
            # The real adapter: chat and edit are refused, never run at a
            # lower level, on every platform; on native Windows read and run too.
            real = CodexCliAdapter(fake_command("fake_codex"))
            refused = [Level.CHAT, Level.EDIT]
            if platform_key() == "win32":
                refused += [Level.READ, Level.RUN]
            for level in refused:
                with self.assertRaises(UnsupportedLevel) as ctx:
                    real.run(make_turn(workdir, level=level))
                self.assertEqual(ctx.exception.level, level)

    def test_efforts(self):
        # Every listed model in the 0.177.4 bundled catalog supports these
        # four and none lists minimal; one list per adapter.
        self.assertEqual(CodexCliAdapter.EFFORTS, ("low", "medium", "high", "xhigh"))
        caps = CodexCliAdapter(MISSING).capabilities("linux")
        self.assertEqual(caps.efforts, CodexCliAdapter.EFFORTS)


class TempDirTestCase_dir:
    """A throwaway folder for the few tests that are not TempDirTestCases."""

    def __enter__(self):
        import tempfile
        self.path = os.path.realpath(tempfile.mkdtemp(prefix="crewdesk-test-"))
        return self.path

    def __exit__(self, *exc):
        import shutil
        shutil.rmtree(self.path, ignore_errors=True)


class CodexArgvTests(unittest.TestCase):
    def setUp(self):
        self.adapter = TestCodex(["codex"], wrapper=record_wrapper([]))
        self.workdir = os.path.realpath(os.sep + "project")

    def argv(self, **kwargs):
        return self.adapter.argv(make_turn(self.workdir, **kwargs), ["codex"])

    def test_read(self):
        argv = self.argv(level=Level.READ)
        self.assertEqual(argv[:2], ["codex", "exec"])
        for flag in COMMON_FLAGS:
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertIn('approval_policy="never"', argv)
        self.assertNotIn("sandbox_workspace_write.network_access=false", argv)
        self.assertEqual(argv[-1], "-")
        self.assertFalse([a for a in argv if "dangerously" in a or a in ("--trust", "--search")])

    def test_run(self):
        argv = self.argv(level=Level.RUN)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertIn("sandbox_workspace_write.network_access=false", argv)

    def test_resume_sets_the_sandbox_through_config(self):
        argv = self.argv(level=Level.RUN, resume_session="0199-abc")
        self.assertEqual(argv[:3], ["codex", "exec", "resume"])
        self.assertNotIn("--sandbox", argv)
        self.assertIn('sandbox_mode="workspace-write"', argv)
        self.assertEqual(argv[-2:], ["0199-abc", "-"])

    def test_model_and_effort(self):
        argv = self.argv(model="gpt-test", effort="high")
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-test")
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertNotIn("-m", self.argv())

    def test_reporting_is_off_on_every_path(self):
        self.assertEqual(dict(PRIVACY_CONFIG), {
            "analytics.enabled": "false",
            "feedback.enabled": "false",
            "otel.exporter": '"none"',
            "otel.trace_exporter": '"none"',
            "otel.metrics_exporter": '"none"',
            "check_for_update_on_startup": "false",
        })
        for level in (Level.READ, Level.RUN):
            for resume in (None, "0199-abc"):
                argv = self.argv(level=level, resume_session=resume, model="m", effort="low")
                pairs = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
                for key, value in PRIVACY_CONFIG:
                    self.assertEqual(pairs.count(f"{key}={value}"), 1, (level, resume, key))
                # Options come before the session id and the stdin prompt.
                last_c = max(i for i, a in enumerate(argv) if a == "-c")
                self.assertLess(last_c, len(argv) - (3 if resume else 2))


class CodexRunCase(TempDirTestCase):
    """Runs turns of the test adapter against fake_codex (no tests of its own)."""

    def setUp(self):
        super().setUp()
        self.record = os.path.join(self.tmp, "record.json")
        self.home = os.path.join(self.tmp, "codex-home")
        os.makedirs(self.home)
        self.specs = []
        self.adapter = TestCodex(fake_command("fake_codex"), wrapper=record_wrapper(self.specs),
                                 exit_timeout=10)

    def run_turn(self, scenario="ok", **kwargs):
        env = {"FAKE_CODEX_SCENARIO": scenario, "FAKE_CLI_RECORD": self.record,
               "CODEX_HOME": self.home}
        with mock.patch.dict(os.environ, env):
            return list(self.adapter.run(make_turn(self.workdir, **kwargs)))


class CodexRunTests(CodexRunCase):
    def test_ok_stream(self):
        events = self.run_turn(brief="--你好 codex", model="gpt-test", effort="low")
        self.assertIsInstance(events[0], SessionEvent)
        self.assertTrue(events[0].session_id.startswith("0199-fake-"))
        self.assertIn(ModelEvent(None), events)
        self.assertEqual([e.text for e in events if isinstance(e, TextEvent)],
                         ["收到：--你好 codex"])
        # input_tokens includes the cached part; no cost (subscription).
        self.assertIn(UsageEvent(1200, 30, cache_read_tokens=1000), events)
        self.assertEqual(events[-1], FinalEvent("收到：--你好 codex"))
        record = read_json(self.record)
        self.assertEqual(record["stdin"], "--你好 codex")
        self.assertEqual(record["sandbox"], "read-only")
        self.assertEqual(os.path.realpath(record["cwd"]), self.workdir)

    def test_resume(self):
        events = self.run_turn(resume_session="0199-session-1", level=Level.RUN)
        # Without file locks (Windows) a run-level turn first says that
        # nothing will be removed; the session comes next.
        steps = 1 if fcntl is None else 0
        self.assertEqual([e for e in events[:steps] if isinstance(e, StepEvent)], events[:steps])
        self.assertEqual(events[steps], SessionEvent("0199-session-1"))
        self.assertTrue(events[-1].text.endswith("(resumed)"))
        self.assertEqual(read_json(self.record)["sandbox"], "workspace-write")

    def test_the_fake_receives_reporting_off(self):
        wanted = [f"{key}={value}" for key, value in PRIVACY_CONFIG]
        for level in (Level.READ, Level.RUN):
            for resume in (None, "0199-session-1"):
                events = self.run_turn(level=level, resume_session=resume)
                self.assertIsInstance(events[-1], FinalEvent, (level, resume))
                configs = read_json(self.record)["configs"]
                for pair in wanted:
                    self.assertIn(pair, configs, (level, resume))

    def test_a_key_codex_does_not_know_stops_the_start(self):
        # Like codex 0.177.4, the fake exits 1 on an unknown -c key, so a
        # reporting key a later Codex drops fails loudly instead of silently.
        bogus = PRIVACY_CONFIG + (("analytics.bogus", "false"),)
        with mock.patch("crewdesk.adapters.codex_cli.PRIVACY_CONFIG", bogus):
            events = self.run_turn()
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(len(errors), 1)
        self.assertIn("unknown configuration field `analytics.bogus`", errors[0].message)
        self.assertFalse([e for e in events if isinstance(e, FinalEvent)])

    def test_run_level_edits(self):
        events = self.run_turn("edit", level=Level.RUN)
        self.assertEqual([e for e in events if isinstance(e, FileEvent)], [FileEvent("out.txt")])
        self.assertTrue(any(isinstance(e, StepEvent) and e.text.startswith("command")
                            for e in events))
        self.assertEqual(events[-1], FinalEvent("done"))

    def test_read_level_cannot_write(self):
        events = self.run_turn("edit", level=Level.READ)
        self.assertFalse(os.path.exists(os.path.join(self.workdir, "out.txt")))
        self.assertFalse([e for e in events if isinstance(e, FileEvent)])
        self.assertIn("file change failed", " ".join(e.text for e in events
                                                     if isinstance(e, StepEvent)))

    def test_file_change_at_read_level_stops_the_run(self):
        events = self.run_turn("broken-sandbox", level=Level.READ)
        self.assertIsInstance(events[-1], ErrorEvent)
        self.assertEqual(events[-1].category, ErrorCategory.DENIED)
        self.assertIn("changed files at level 'read'", events[-1].message)
        self.assertFalse([e for e in events if isinstance(e, FinalEvent)])

    def test_mcp_call_stops_the_run(self):
        events = self.run_turn("mcp", level=Level.RUN)
        self.assertEqual(events[-1].category, ErrorCategory.DENIED)
        self.assertIn("MCP", events[-1].message)

    def test_errors(self):
        self.assertEqual(self.run_turn("auth-error")[-1].category, ErrorCategory.AUTH)
        quota = self.run_turn("quota")
        self.assertEqual(quota[-1].category, ErrorCategory.QUOTA)
        self.assertEqual(len([e for e in quota if isinstance(e, ErrorEvent)]), 1)
        events = self.run_turn("startup-error")
        self.assertEqual(len([e for e in events if isinstance(e, ErrorEvent)]), 1)
        self.assertIn("failed to load configuration", events[-1].message)
        no_final = self.run_turn("no-final")
        self.assertIn("without a final result", no_final[-1].message)

    def test_a_retried_error_is_not_the_result(self):
        events = self.run_turn("retry-then-ok")
        self.assertIsInstance(events[-1], FinalEvent)
        self.assertFalse([e for e in events if isinstance(e, ErrorEvent)])

    def test_refusals_before_start(self):
        bad = self.run_turn(effort="max")
        self.assertEqual(len(bad), 1)
        self.assertIn("does not accept effort", bad[0].message)
        self.assertFalse(os.path.exists(self.record))
        dashed = self.run_turn(resume_session="--last")
        self.assertIn("looks like an option", dashed[0].message)
        # A .codex folder with something in it may hold settings: refused.
        # (An empty one is not, see CodexLeftoverTests.)
        os.makedirs(os.path.join(self.workdir, ".codex"))
        with open(os.path.join(self.workdir, ".codex", "config.toml"), "w") as f:
            f.write('model = "x"\n')
        refused = self.run_turn()
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0].category, ErrorCategory.DENIED)
        self.assertIn("contains a .codex folder", refused[0].message)
        self.assertFalse(os.path.exists(self.record))
        self.assertTrue(os.path.isfile(os.path.join(self.workdir, ".codex", "config.toml")))

    def assert_refused_and_kept(self, kind, check_kept):
        for level in (Level.READ, Level.RUN):
            refused = self.run_turn(level=level)
            self.assertEqual(len(refused), 1, level)
            self.assertEqual(refused[0].category, ErrorCategory.DENIED)
            self.assertIn(f"the project contains a .codex {kind}", refused[0].message)
            self.assertIn("while anything named .codex is in the project", refused[0].message)
            self.assertFalse(os.path.exists(self.record))
            check_kept()

    def test_a_codex_file_is_refused_and_kept(self):
        path = os.path.join(self.workdir, ".codex")
        with open(path, "w") as f:
            f.write("not a folder\n")
        self.assert_refused_and_kept("file", lambda: self.assertTrue(os.path.isfile(path)))

    @unittest.skipIf(os.name == "nt", "symbolic links need extra rights on Windows")
    def test_a_codex_link_that_points_nowhere_is_refused_and_kept(self):
        path = os.path.join(self.workdir, ".codex")
        os.symlink(os.path.join(self.tmp, "no-such-folder"), path)
        self.assertFalse(os.path.exists(path))  # os.path.exists would let it through
        self.assert_refused_and_kept("symbolic link",
                                     lambda: self.assertTrue(os.path.islink(path)))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "no-such-folder")))

    def test_codex_folder_refusal_names_what_is_there(self):
        self.assertIsNone(codex_folder_refusal(self.workdir))
        os.makedirs(os.path.join(self.workdir, CODEX_FOLDER))
        self.assertIn("contains a .codex folder", codex_folder_refusal(self.workdir).message)

    def test_minimal_effort_is_refused_before_starting(self):
        # minimal was dropped: an error, never a lower effort.
        events = self.run_turn(effort="minimal")
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], ErrorEvent)
        self.assertEqual(events[0].category, ErrorCategory.OTHER)
        self.assertIn("does not accept effort 'minimal'", events[0].message)
        self.assertIn("low, medium, high, xhigh", events[0].message)
        self.assertFalse(os.path.exists(self.record))

    def test_box_spec_per_level(self):
        os.makedirs(os.path.join(self.workdir, ".git"))
        self.run_turn(level=Level.READ)
        self.run_turn(level=Level.RUN)
        read_spec, run_spec = self.specs
        self.assertEqual(read_spec.writable, (self.home,))
        self.assertIn(self.workdir, read_spec.readonly)
        self.assertIn(self.workdir, run_spec.writable)
        self.assertIn(os.path.join(self.workdir, ".git"), run_spec.readonly)
        for spec in self.specs:
            self.assertTrue(spec.private_tmp)
            self.assertEqual(spec.hidden, box.user_data_paths())

    def test_without_bwrap_it_refuses(self):
        adapter = TestCodex(fake_command("fake_codex"))
        with mock.patch("crewdesk.adapters.codex_cli.platform_key", return_value="linux"), \
                mock.patch("crewdesk.adapters.box.sys.platform", "linux"), \
                mock.patch.object(box, "require_bwrap",
                                  side_effect=box.BoxUnavailable("no bwrap here")), \
                mock.patch.dict(os.environ, {"CODEX_HOME": self.home}):
            events = list(adapter._run(make_turn(self.workdir)))
        self.assertEqual(events[-1].category, ErrorCategory.DENIED)
        self.assertIn("refusing to run codex", events[-1].message)


class LeftoverHelperTests(TempDirTestCase):
    def test_plain_empty_dir_and_remove_empty_dir(self):
        empty = os.path.join(self.tmp, "empty")
        full = os.path.join(self.tmp, "full")
        os.makedirs(empty)
        os.makedirs(os.path.join(full, "inner"))  # an empty folder inside is not empty
        plain = os.path.join(self.tmp, "file")
        with open(plain, "w") as f:
            f.write("x")
        self.assertTrue(plain_empty_dir(empty))
        for path in (full, plain, os.path.join(self.tmp, "missing")):
            self.assertFalse(plain_empty_dir(path), path)
            self.assertFalse(remove_empty_dir(path), path)
        self.assertTrue(os.path.isdir(os.path.join(full, "inner")))
        self.assertTrue(remove_empty_dir(empty))
        self.assertFalse(os.path.exists(empty))

    @unittest.skipIf(os.name == "nt", "symbolic links need extra rights on Windows")
    def test_a_link_to_an_empty_folder_is_not_one(self):
        target = os.path.join(self.tmp, "target")
        link = os.path.join(self.tmp, "link")
        os.makedirs(target)
        os.symlink(target, link)
        self.assertFalse(plain_empty_dir(link))
        self.assertFalse(remove_empty_dir(link))
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.isdir(target))

    @unittest.skipIf(fcntl is None, "no file locks on this system")
    def test_project_lock(self):
        one, two = ProjectLock(self.workdir), ProjectLock(self.workdir)
        self.addCleanup(one.close)
        self.addCleanup(two.close)
        self.assertIsNone(one.unsupported)
        self.assertTrue(one.shared())
        self.assertTrue(two.shared())  # shared holds go together
        self.assertFalse(two.exclusive())
        one.release()
        two.release()
        self.assertTrue(two.exclusive())
        self.assertFalse(one.shared(wait=0.2))
        self.assertFalse(one.exclusive())
        self.assertTrue(two.shared())  # exclusive becomes shared
        self.assertTrue(one.shared())
        # Nothing is written into the project.
        self.assertEqual(os.listdir(self.workdir), [])

    def test_no_file_locks(self):
        with mock.patch.dict(sys.modules, {"fcntl": None}):
            lock = ProjectLock(self.workdir)
        self.assertEqual(lock.unsupported, "this system has no file locks")
        self.assertFalse(lock.exclusive())
        self.assertFalse(lock.shared())
        lock.release()
        lock.close()

    def test_the_names(self):
        # Plain names at the root of the project, each looked up on its own.
        self.assertEqual(len(set(SANDBOX_LEFTOVERS)), len(SANDBOX_LEFTOVERS))
        for name in SANDBOX_LEFTOVERS:
            self.assertTrue(name.startswith(".") and len(name) > 1, name)
            self.assertEqual(os.path.basename(name), name)
            self.assertNotIn("/", name)
            self.assertNotIn("\\", name)
            self.assertNotIn(name, (".", ".."))
        # The name the start check refuses is one the sandbox leaves, so a
        # left one can be removed and does not refuse every later start.
        self.assertIn(CODEX_FOLDER, SANDBOX_LEFTOVERS)
        os.makedirs(os.path.join(self.workdir, CODEX_FOLDER))
        self.assertIsNotNone(codex_folder_refusal(self.workdir))
        for name in SANDBOX_LEFTOVERS:
            if name != CODEX_FOLDER:
                os.makedirs(os.path.join(self.tmp, "other", name))
                self.assertIsNone(codex_folder_refusal(os.path.join(self.tmp, "other")))

    @unittest.skipIf(fcntl is None, "no file locks on this system")
    def test_without_the_shared_hold_nothing_is_watched_or_removed(self):
        other = ProjectLock(self.workdir)  # another turn removing folders here
        self.addCleanup(other.close)
        self.assertTrue(other.exclusive())
        leftovers = SandboxLeftovers(self.workdir)
        with mock.patch("crewdesk.adapters.codex_cli.LOCK_WAIT", 0.2):
            self.assertEqual(leftovers.start(), (False, None))
            self.assertFalse(leftovers.held)
            self.assertIn("could not be had within 0.2 s", leftovers.unwatched_note())
        other.release()  # free again before the turn ends: still nothing removed
        leftovers.watch()
        os.makedirs(os.path.join(self.workdir, ".agents"))
        self.assertIsNone(leftovers.finish())
        self.assertTrue(os.path.isdir(os.path.join(self.workdir, ".agents")))

    @unittest.skipIf(fcntl is None or os.name == "nt" or not relative_to_fd(0),
                     "removing relative to an open folder needs Linux")
    def test_a_project_path_swapped_for_a_link_does_not_lead_elsewhere(self):
        elsewhere = os.path.join(self.tmp, "elsewhere")
        moved = os.path.join(self.tmp, "moved")
        leftovers = SandboxLeftovers(self.workdir)
        self.assertEqual(leftovers.start(), (False, None))
        leftovers.watch()
        os.makedirs(os.path.join(self.workdir, ".agents"))  # made during the turn
        # The project path now leads to another folder with its own empty
        # .agents and .codex.
        os.rename(self.workdir, moved)
        os.makedirs(os.path.join(elsewhere, ".agents"))
        os.makedirs(os.path.join(elsewhere, ".codex"))
        os.symlink(elsewhere, self.workdir)
        note = leftovers.finish()
        self.assertIn("removed the empty .agents", note)
        self.assertNotIn(".codex", note)
        self.assertTrue(os.path.isdir(os.path.join(elsewhere, ".agents")))
        self.assertTrue(os.path.isdir(os.path.join(elsewhere, ".codex")))
        self.assertFalse(os.path.exists(os.path.join(moved, ".agents")))
        # The same for the empty .codex removed at the start.
        os.makedirs(os.path.join(moved, ".codex"))
        os.unlink(self.workdir)
        os.rename(moved, self.workdir)
        leftovers = SandboxLeftovers(self.workdir)
        os.rename(self.workdir, moved)
        os.symlink(elsewhere, self.workdir)
        self.assertEqual(leftovers.start(), (True, None))
        leftovers.finish()
        self.assertFalse(os.path.exists(os.path.join(moved, ".codex")))
        self.assertTrue(os.path.isdir(os.path.join(elsewhere, ".codex")))
        os.unlink(self.workdir)
        os.rename(moved, self.workdir)


class CodexWithoutFileLocksTests(CodexRunCase):
    """Where there are no file locks (Windows, or ``fcntl`` made unavailable
    here) CrewDesk removes nothing and says why. Runs on every platform."""

    def test_nothing_is_removed_and_the_steps_say_why(self):
        codex = os.path.join(self.workdir, ".codex")
        os.makedirs(codex)
        env = {"FAKE_CODEX_LEFTOVER": "empty"}
        with mock.patch.dict(sys.modules, {"fcntl": None}), mock.patch.dict(os.environ, env):
            refused = self.run_turn(level=Level.RUN)
            self.assertEqual(len(refused), 1)
            self.assertIn("contains an empty .codex folder", refused[0].message)
            self.assertIn("did not remove it: this system has no file locks", refused[0].message)
            self.assertTrue(os.path.isdir(codex))
            self.assertFalse(os.path.exists(self.record))
            os.rmdir(codex)
            events = self.run_turn("command-killed", level=Level.RUN)
        present = [n for n in SANDBOX_LEFTOVERS if os.path.lexists(os.path.join(self.workdir, n))]
        self.assertEqual(present, list(SANDBOX_LEFTOVERS))
        steps = [e.text for e in events if isinstance(e, StepEvent)]
        self.assertIn("CrewDesk will not remove the empty folders Codex's sandbox may leave in "
                      "the project during this turn: this system has no file locks", steps)
        self.assertFalse([s for s in steps if s.startswith(("removed", "left"))])


@unittest.skipIf(fcntl is None, "no file locks (Windows): CrewDesk removes nothing there")
class CodexLeftoverTests(CodexRunCase):
    """The empty folders Codex's sandbox leaves in the project when codex is
    stopped while a command runs (fake_codex's "command-*" scenarios)."""

    def setUp(self):
        super().setUp()
        self.link_target = os.path.join(self.tmp, "elsewhere")

    def env(self, scenario, leftover="empty"):
        return mock.patch.dict(os.environ, {
            "FAKE_CODEX_SCENARIO": scenario, "FAKE_CLI_RECORD": self.record,
            "CODEX_HOME": self.home, "FAKE_CODEX_LEFTOVER": leftover,
            "FAKE_CODEX_LINK_TARGET": self.link_target})

    def turn(self, scenario, level=Level.RUN, leftover="empty", adapter=None):
        with self.env(scenario, leftover):
            return list((adapter or self.adapter).run(make_turn(self.workdir, level=level)))

    def at(self, name):
        return os.path.join(self.workdir, name)

    def present(self):
        return [n for n in SANDBOX_LEFTOVERS if os.path.lexists(self.at(n))]

    def started_command(self, event):
        return isinstance(event, StepEvent) and event.text.startswith("command")

    def test_codex_that_removes_them_itself_leaves_no_note(self):
        events = self.turn("command-cleans")
        self.assertEqual(self.present(), [])
        self.assertEqual(events[-1], FinalEvent("slept"))
        self.assertFalse([e for e in events if isinstance(e, StepEvent)
                          and ("removed" in e.text or "left" in e.text)])

    def test_left_at_a_normal_end_they_are_removed(self):
        events = self.turn("command-leaves")
        self.assertEqual(self.present(), [])
        self.assertIn(FinalEvent("slept"), events)
        self.assertIsInstance(events[-1], StepEvent)
        self.assertIn("removed the empty .codex, .agents, .aws that Codex's sandbox made",
                      events[-1].text)
        self.assertIsInstance(self.turn("ok")[-1], FinalEvent)

    def test_left_by_a_killed_codex_they_are_removed(self):
        events = self.turn("command-killed")
        self.assertEqual(self.present(), [])
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(len(errors), 1)
        self.assertIn("exited with code 1", errors[0].message)
        self.assertIn("removed the empty .codex, .agents, .aws", events[-1].text)
        # Codex starts again in this project: the .codex check does not refuse.
        again = self.turn("ok")
        self.assertIsInstance(again[-1], FinalEvent)
        self.assertFalse([e for e in again if isinstance(e, ErrorEvent)])

    def test_left_by_a_codex_stopped_for_a_timeout_they_are_removed(self):
        adapter = TestCodex(fake_command("fake_codex"), wrapper=record_wrapper([]),
                            idle_timeout=1.5, exit_timeout=10)
        events = self.turn("command-hangs", adapter=adapter)
        self.assertEqual(self.present(), [])
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(len(errors), 1)
        self.assertIn("idle timeout", errors[0].message)
        self.assertIn("removed the empty .codex, .agents, .aws", events[-1].text)

    def test_removed_when_the_user_stops_codex(self):
        # The page's stop button: the run's StopScope stops codex, and the
        # stream goes on to its end.
        events = []
        with self.env("command-hangs"), StopScope() as scope:
            for event in self.adapter.run(make_turn(self.workdir, level=Level.RUN)):
                events.append(event)
                if self.started_command(event):
                    self.assertEqual(self.present(), list(SANDBOX_LEFTOVERS))
                    scope.stop()
        self.assertEqual(self.present(), [])
        self.assertIsInstance(events[-2], ErrorEvent)
        self.assertIn("the process was stopped", events[-2].message)
        self.assertNotIn("because it did not exit", events[-2].message)
        self.assertNotIn("turn.started", events[-2].message)
        self.assertEqual(self.adapter.last_ignored, [])
        self.assertIn("removed the empty .codex, .agents, .aws", events[-1].text)

    def test_removed_when_the_stream_is_closed(self):
        # Stopped between two events: the stream is closed, which stops
        # codex; the note can no longer be yielded and goes to report_late.
        with self.env("command-hangs"), late_events() as late:
            stream = self.adapter.run(make_turn(self.workdir, level=Level.RUN))
            for event in stream:
                if self.started_command(event):
                    break
            self.assertEqual(self.present(), list(SANDBOX_LEFTOVERS))
            stream.close()
        self.assertEqual(self.present(), [])
        self.assertEqual(len(late), 1)
        self.assertIn("removed the empty .codex, .agents, .aws", late[0].text)

    def test_removed_on_keyboard_interrupt(self):
        with self.env("command-hangs"), late_events() as late:
            stream = self.adapter.run(make_turn(self.workdir, level=Level.RUN))
            for event in stream:
                if self.started_command(event):
                    break
            with self.assertRaises(KeyboardInterrupt):
                stream.throw(KeyboardInterrupt())
        self.assertEqual(self.present(), [])
        self.assertEqual(len(late), 1)
        self.assertIn("removed the empty", late[0].text)

    def test_without_a_collector_the_note_is_dropped_quietly(self):
        with self.env("command-hangs"):
            stream = self.adapter.run(make_turn(self.workdir, level=Level.RUN))
            for event in stream:
                if self.started_command(event):
                    break
            stream.close()
        self.assertEqual(self.present(), [])

    def test_the_executor_records_the_note_of_a_stopped_turn(self):
        from crewdesk.engine.executor import Executor
        from crewdesk.engine.log import EventLog, read_log, replay_file
        from crewdesk.server import StopRequested, _Interruptible

        class Handle:
            stop = False

            def check(self):
                if self.stop:
                    raise StopRequested()

        handle = Handle()

        def on_record(record):
            event = record.data.get("event") if record.type == RecordType.AGENT_EVENT else None
            if event and event["kind"] == "step" and event["text"].startswith("command"):
                handle.stop = True  # pressed while codex runs the command

        log = EventLog.create(self.runs_dir, "run-x", "stop codex mid-command")
        executor = Executor(log, {self.adapter.id: _Interruptible(self.adapter, handle)},
                            on_record=on_record)
        member = make_member(ceiling=Level.RUN, adapter=self.adapter.id)
        with self.env("command-hangs"), self.assertRaises(StopRequested):
            executor.run_assignment(member, make_turn(self.workdir, level=Level.RUN))
        self.assertEqual(self.present(), [])
        records = read_log(log.path).records
        self.assertEqual(records[-1].type, RecordType.ASSIGNMENT_FINISHED)
        self.assertEqual(records[-1].data["error"]["message"], "interrupted: StopRequested")
        self.assertEqual(records[-2].data["event"]["kind"], "step")
        self.assertIn("removed the empty .codex, .agents, .aws", records[-2].data["event"]["text"])
        self.assertEqual(replay_file(log.path), executor.state)
        self.assertIn(records[-2].data["event"]["text"], executor.state.assignments["a1"].steps)

    def test_folders_there_before_the_turn_are_never_removed(self):
        os.makedirs(self.at(".agents"))  # empty
        os.makedirs(self.at(".aws"))
        with open(self.at(os.path.join(".aws", "config")), "w") as f:
            f.write("[default]\n")
        events = self.turn("command-killed")
        self.assertEqual(self.present(), [".agents", ".aws"])
        self.assertTrue(os.path.isfile(self.at(os.path.join(".aws", "config"))))
        self.assertIn("removed the empty .codex that", events[-1].text)
        self.assertNotIn(".agents", events[-1].text)
        # Nor at the next start: only an empty .codex is ever removed there.
        self.assertIsInstance(self.turn("ok")[-1], FinalEvent)
        self.assertEqual(self.present(), [".agents", ".aws"])

    def test_an_empty_codex_found_at_the_start_is_removed_and_said(self):
        # Left by a codex stopped when CrewDesk itself could not clean up
        # (killed with SIGKILL): an empty folder holds no settings.
        for level in (Level.READ, Level.RUN):
            os.makedirs(self.at(".codex"))
            events = self.turn("ok", level=level)
            self.assertEqual(events[0], StepEvent(STALE_CODEX_NOTE), level)
            self.assertIsInstance(events[-1], FinalEvent, level)
            self.assertFalse(os.path.lexists(self.at(".codex")), level)

    def test_a_codex_with_something_in_it_is_never_removed(self):
        os.makedirs(self.at(os.path.join(".codex", "hooks")))  # holds an (empty) folder
        refused = self.turn("ok")
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0].category, ErrorCategory.DENIED)
        self.assertIn("contains a .codex folder", refused[0].message)
        self.assertTrue(os.path.isdir(self.at(os.path.join(".codex", "hooks"))))
        self.assertFalse(os.path.exists(self.record))

    def test_a_new_codex_that_is_not_empty_is_kept_and_refused_next_time(self):
        events = self.turn("command-killed", leftover="nonempty")
        self.assertEqual(self.present(), [".codex"])
        note = events[-1].text
        self.assertIn("removed the empty .agents, .aws", note)
        self.assertIn("left .codex in the project: made during this turn but not an empty "
                      "folder; Codex will not start in this project while .codex is there", note)
        refused = self.turn("ok")
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0].category, ErrorCategory.DENIED)
        self.assertIn("contains a .codex folder", refused[0].message)
        self.assertTrue(os.path.isfile(self.at(os.path.join(".codex", "config.toml"))))

    def test_links_are_neither_followed_nor_removed(self):
        os.makedirs(self.link_target)  # an empty folder outside the project
        events = self.turn("command-killed", leftover="symlink")
        self.assertTrue(os.path.islink(self.at(".codex")))
        self.assertTrue(os.path.isdir(self.link_target))
        self.assertEqual(self.present(), [".codex"])
        self.assertIn("left .codex in the project", events[-1].text)
        # Nor at the next start: a link to an empty folder is not an empty folder.
        refused = self.turn("ok")
        self.assertEqual(len(refused), 1)
        self.assertIn("contains a .codex symbolic link", refused[0].message)
        self.assertTrue(os.path.islink(self.at(".codex")))
        self.assertTrue(os.path.isdir(self.link_target))

    def test_folders_another_codex_turn_may_use_are_kept(self):
        other = ProjectLock(self.workdir)  # another Codex turn of CrewDesk works here
        self.addCleanup(other.close)
        self.assertTrue(other.shared())
        events = self.turn("command-killed")
        self.assertEqual(self.present(), list(SANDBOX_LEFTOVERS))
        self.assertIn("left .codex, .agents, .aws in the project, made by Codex's sandbox "
                      "during this turn: another Codex turn of CrewDesk is working in this "
                      "project", events[-1].text)
        refused = self.turn("ok")
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0].category, ErrorCategory.DENIED)
        self.assertIn("contains an empty .codex folder", refused[0].message)
        self.assertIn("rmdir " + shlex.quote(self.at(".codex")), refused[0].message)
        self.assertTrue(os.path.isdir(self.at(".codex")))
        other.release()
        # Once the other turn is over, the next start removes the empty
        # .codex; .agents and .aws stay (they were there before that turn).
        events = self.turn("ok")
        self.assertEqual(events[0], StepEvent(STALE_CODEX_NOTE))
        self.assertIsInstance(events[-1], FinalEvent)
        self.assertEqual(self.present(), [".agents", ".aws"])

    def test_without_file_locks_nothing_is_removed(self):
        os.makedirs(self.at(".codex"))
        with mock.patch("fcntl.flock", side_effect=OSError(errno.ENOLCK, "No locks available")):
            refused = self.turn("ok")
            self.assertEqual(len(refused), 1)
            self.assertIn("contains an empty .codex folder", refused[0].message)
            self.assertIn("this file system has no file locks", refused[0].message)
            os.rmdir(self.at(".codex"))
            events = self.turn("command-killed")
        self.assertEqual(self.present(), list(SANDBOX_LEFTOVERS))
        steps = [e.text for e in events if isinstance(e, StepEvent)]
        self.assertTrue(steps[0].startswith("CrewDesk will not remove the empty folders"), steps)
        self.assertIn("this file system has no file locks", steps[0])
        self.assertFalse([s for s in steps if s.startswith(("removed", "left"))])

    def test_without_the_shared_hold_codex_starts_and_nothing_is_removed(self):
        other = ProjectLock(self.workdir)  # another turn holds it exclusive
        self.addCleanup(other.close)
        self.assertTrue(other.exclusive())
        with mock.patch("crewdesk.adapters.codex_cli.LOCK_WAIT", 0.2):
            events = self.turn("command-leaves")
        other.release()
        self.assertEqual(self.present(), list(SANDBOX_LEFTOVERS))
        self.assertTrue(os.path.exists(self.record))  # codex was started
        self.assertIn(FinalEvent("slept"), events)
        steps = [e.text for e in events if isinstance(e, StepEvent)]
        self.assertIn("CrewDesk will not remove the empty folders Codex's sandbox may leave in "
                      "the project during this turn: the project's lock could not be had "
                      "within 0.2 s", steps[0])
        self.assertFalse([s for s in steps if s.startswith(("removed", "left"))])
        self.assertIsInstance(events[-1], FinalEvent)
        # At the read level nothing would be removed anyway: no step.
        for name in SANDBOX_LEFTOVERS:
            os.rmdir(self.at(name))
        self.assertTrue(other.exclusive())
        with mock.patch("crewdesk.adapters.codex_cli.LOCK_WAIT", 0.2):
            events = self.turn("ok", level=Level.READ)
        self.assertIsInstance(events[-1], FinalEvent)
        self.assertFalse([e for e in events if isinstance(e, StepEvent)
                          and "will not remove" in e.text])

    def test_a_turn_refused_for_another_reason_keeps_the_empty_codex(self):
        os.makedirs(self.at(".codex"))
        bad_effort = self.turn_with(effort="max")
        self.assertIn("does not accept effort", bad_effort[0].message)
        dashed = self.turn_with(resume_session="--last")
        self.assertIn("looks like an option", dashed[0].message)
        missing = TestCodex(MISSING, wrapper=record_wrapper([]))
        with mock.patch.object(missing, "base_command", return_value=None):  # not on PATH
            not_found = self.turn("ok", adapter=missing)
        self.assertIn("was not found on PATH", not_found[0].message)
        def fail_box(_argv, _spec):
            raise box.BoxUnavailable("no bwrap here")

        no_box = TestCodex(fake_command("fake_codex"), wrapper=fail_box)
        boxless = self.turn("ok", adapter=no_box)
        self.assertIn("refusing to run codex: no bwrap here", boxless[0].message)
        with self.assertRaises(UnsupportedLevel):
            self.turn("ok", level=Level.CHAT)
        for events in (bad_effort, dashed, not_found, boxless):
            self.assertEqual(len(events), 1, events)
            self.assertIsInstance(events[0], ErrorEvent)
        self.assertTrue(plain_empty_dir(self.at(".codex")))
        self.assertFalse(os.path.exists(self.record))
        # A turn that passes them removes it and starts.
        events = self.turn("ok")
        self.assertEqual(events[0], StepEvent(STALE_CODEX_NOTE))
        self.assertIsInstance(events[-1], FinalEvent)

    def turn_with(self, **kwargs):
        with self.env("ok"):
            return list(self.adapter.run(make_turn(self.workdir, level=Level.RUN, **kwargs)))


class CodexNetworkTests(CodexRunCase):
    """Codex that cannot reach its servers reports "network",
    with the hint about the network and WSL's VPN, like claude, agy and dsh.
    The texts in fake_codex are made up from reqwest's wording."""

    def assert_network(self, events):
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(len(errors), 1, events)
        self.assertEqual(errors[0].category, ErrorCategory.NETWORK, errors[0].message)
        self.assertEqual(errors[0].message.count(NETWORK_HINT), 1)
        self.assertFalse([e for e in events if isinstance(e, FinalEvent)])
        return errors[0]

    def test_turn_failed_offline(self):
        error = self.assert_network(self.run_turn("offline"))
        self.assertTrue(error.message.startswith("codex turn failed: stream disconnected"))
        self.assertIn("error sending request", error.message)

    def test_error_event_without_turn_failed(self):
        error = self.assert_network(self.run_turn("offline-dns"))
        self.assertIn("codex reported an error", error.message)

    def test_nonzero_exit_with_a_network_error_on_stderr(self):
        # The path of CliAdapter._stream (no JSON event at all).
        error = self.assert_network(self.run_turn("offline-stderr"))
        self.assertIn("exited with code 1", error.message)

    def test_other_errors_stay_as_they_were(self):
        for scenario, category in (("auth-error", ErrorCategory.AUTH),
                                   ("quota", ErrorCategory.QUOTA),
                                   ("startup-error", ErrorCategory.OTHER)):
            with self.subTest(scenario=scenario):
                errors = [e for e in self.run_turn(scenario) if isinstance(e, ErrorEvent)]
                self.assertEqual(errors[-1].category, category)
                self.assertNotIn(NETWORK_HINT, errors[-1].message)

    def test_error_category(self):
        for text in ("stream disconnected before completion: error sending request for url (x)",
                     "error trying to connect: tcp connect error",
                     "Connection refused (os error 111)",
                     "dns error: Temporary failure in name resolution"):
            with self.subTest(text=text):
                self.assertIs(error_category(text), ErrorCategory.NETWORK)
        # The server may have closed the stream after answering.
        self.assertIs(error_category("stream disconnected before completion"),
                      ErrorCategory.OTHER)
        self.assertIs(error_category("unexpected status 401 Unauthorized"), ErrorCategory.AUTH)
        self.assertIs(error_category("You've hit your usage limit."), ErrorCategory.QUOTA)

    def test_stderr_check(self):
        adapter = CodexCliAdapter(["codex"])
        self.assertTrue(adapter.stderr_says_offline("Error: error sending request for url (x)"))
        self.assertFalse(adapter.stderr_says_offline(""))
        self.assertFalse(adapter.stderr_says_offline("Error: failed to load configuration"))


class CodexLimitsTests(unittest.TestCase):
    def test_the_four_values(self):
        # No network and no .git writes at run, and no cost, as
        # measured in the real trial; a refused action does not end
        # the turn (the help of `-a never`, consistent with the trial).
        self.assertEqual(CodexCliAdapter.LIMITS, Limits(False, False, False, COST_NONE))
        adapter = CodexCliAdapter(MISSING, wrapper=record_wrapper([]))
        for platform in ("linux", "win32"):
            self.assertEqual(adapter.capabilities(platform).limits.to_json(), {
                "run_network": False, "run_writes_git": False, "approval_ends_turn": False,
                "cost": "none"})


class CodexModelListTests(TempDirTestCase):
    """The model list: the account's catalog from `codex debug models`, else
    the bundled catalog from `codex debug models --bundled`, marked as such,
    else none (fake_codex)."""

    def setUp(self):
        super().setUp()
        self.calls = os.path.join(self.tmp, "calls.jsonl")

    def models(self, outcome="ok", adapter=None, timeout=None, live="ok"):
        adapter = adapter or CodexCliAdapter(fake_command("fake_codex"))
        env = {"FAKE_CODEX_MODELS": outcome, "FAKE_CODEX_LIVE": live,
               "FAKE_CODEX_CALLS": self.calls}
        with mock.patch.dict(os.environ, env):
            if timeout is None:
                return adapter.model_list()
            with mock.patch("crewdesk.adapters.codex_cli.MODELS_TIMEOUT", timeout):
                return adapter.model_list()

    def call_args(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def assert_no_leak(self, found):
        # codex's own output (FAKE_KEY_LINE) never shows up in the reason.
        for leak in ("sk-", "Logged in", "SECRET", "FAKE"):
            self.assertNotIn(leak, found.reason)

    def assert_none(self, found, reason_part):
        self.assertEqual(found.models, ())
        self.assertEqual(found.source, MODELS_NONE)
        self.assertIn(reason_part, found.reason)
        self.assertIn("write a model name in the settings file", found.reason)
        self.assert_no_leak(found)

    def assert_bundled(self, found, reason_part):
        self.assertEqual(found.models, FAKE_MODELS)
        self.assertEqual(found.source, MODELS_BUNDLED)
        self.assertIn(reason_part, found.reason)
        self.assertIn(BUNDLED_NOTE, found.reason)
        self.assertIn("not checked against this account", found.reason)
        self.assert_no_leak(found)

    def test_the_accounts_list_when_codex_gives_it(self):
        found = self.models()
        self.assertEqual(found.models, FAKE_LIVE_MODELS)
        self.assertEqual(found.source, MODELS_LIVE)
        self.assertEqual(found.reason, "")
        # Hidden entries are left out, including one the bundled list has.
        self.assertNotIn("fake-b", found.models)
        self.assertNotIn("fake-reserve", found.models)

    def test_the_commands_have_reporting_off(self):
        self.models()
        live, bundled = self.call_args()  # the bundled one only to compare
        self.assertEqual(list(LIVE_MODELS_COMMAND), ["debug", "models"])
        self.assertEqual(list(BUNDLED_MODELS_COMMAND), ["debug", "models", "--bundled"])
        self.assertNotIn("--bundled", live)
        self.assertEqual(bundled[0], "--bundled")
        for args in (live, bundled):
            pairs = [args[i + 1] for i, a in enumerate(args) if a == "-c"]
            self.assertEqual(pairs, [f"{key}={value}" for key, value in PRIVACY_CONFIG])

    def test_a_live_list_is_kept_and_a_fallback_is_not(self):
        adapter = CodexCliAdapter(fake_command("fake_codex"))
        self.assertEqual(self.models(adapter=adapter).models, FAKE_LIVE_MODELS)
        self.assertEqual(self.models(adapter=adapter).models, FAKE_LIVE_MODELS)
        self.assertEqual(len(self.call_args()), 2)
        # Another adapter (as /api/models/refresh builds) asks again.
        self.models()
        self.assertEqual(len(self.call_args()), 4)
        failing = CodexCliAdapter(fake_command("fake_codex"))
        self.assertEqual(self.models(adapter=failing, live="exit").source, MODELS_BUNDLED)
        self.assertEqual(self.models(adapter=failing, live="exit").source, MODELS_BUNDLED)
        self.assertEqual(len(self.call_args()), 8)  # live and bundled, each time
        # Once the account's list comes, it is kept.
        self.assertEqual(self.models(adapter=failing).models, FAKE_LIVE_MODELS)

    def test_a_failed_live_list_falls_back_to_the_bundled_one_and_says_so(self):
        text = "`codex debug models`"
        cases = (("exit", f"{text} exited with code 2"),
                 ("bad-json", f"the output of {text} is not JSON"),
                 ("wrong-shape", f'the output of {text} is not the expected JSON'),
                 ("all-hidden", f'{text} listed no model with visibility "list"'),
                 ("same", f"{text} gave exactly the catalog shipped with codex"))
        for live, reason in cases:
            with self.subTest(live=live):
                self.assert_bundled(self.models(live=live), reason)

    def test_a_slow_live_list_falls_back_too(self):
        found = self.models(live="slow", timeout=0.5)
        self.assert_bundled(found, "`codex debug models` did not finish within 0.5 s")

    def test_both_failing_give_no_list_with_both_reasons(self):
        cases = (("exit", "`codex debug models --bundled` exited with code 2"),
                 ("bad-json", "the output of `codex debug models --bundled` is not JSON"),
                 ("wrong-shape", 'is not the expected JSON (no "models" list)'),
                 ("all-hidden", 'listed no model with visibility "list"'))
        for outcome, reason in cases:
            with self.subTest(outcome=outcome):
                found = self.models(outcome, live="exit")
                self.assert_none(found, reason)
                self.assertIn("`codex debug models` exited with code 2", found.reason)

    def test_the_live_list_stands_when_the_bundled_one_cannot_be_read(self):
        # Nothing to compare with: what codex gave for the account is used.
        found = self.models("exit")
        self.assertEqual((found.models, found.source), (FAKE_LIVE_MODELS, MODELS_LIVE))

    def test_timeout(self):
        found = self.models("slow", timeout=0.5, live="slow")
        self.assert_none(found, "`codex debug models --bundled` did not finish within 0.5 s")
        self.assertIn("`codex debug models` did not finish within 0.5 s", found.reason)

    def test_not_installed(self):
        found = self.models(adapter=CodexCliAdapter(MISSING))
        self.assert_none(found, "`codex debug models --bundled` could not be started")
        self.assertIn("`codex debug models` could not be started", found.reason)
        with mock.patch("shutil.which", return_value=None):
            self.assert_none(self.models(adapter=CodexCliAdapter()), "codex not found on PATH")

    def test_the_notes_say_where_the_list_comes_from(self):
        notes = " ".join(CodexCliAdapter(MISSING).notes("linux"))
        self.assertIn("`codex debug models`", notes)
        self.assertIn("not checked against the account", notes)

    def test_capabilities_carry_the_list_on_every_platform(self):
        adapter = CodexCliAdapter(fake_command("fake_codex"), wrapper=record_wrapper([]))
        with mock.patch.dict(os.environ, {"FAKE_CODEX_MODELS": "ok", "FAKE_CODEX_LIVE": "ok"}):
            for platform in ("linux", "win32"):
                caps = adapter.capabilities(platform)
                self.assertEqual((caps.models, caps.models_source, caps.models_reason),
                                 (FAKE_LIVE_MODELS, MODELS_LIVE, ""))
        self.assertEqual(caps.levels, ())  # win32: a list, but no level
        fallback = CodexCliAdapter(fake_command("fake_codex"), wrapper=record_wrapper([]))
        with mock.patch.dict(os.environ, {"FAKE_CODEX_MODELS": "ok", "FAKE_CODEX_LIVE": "exit"}):
            caps = fallback.capabilities("linux")
        self.assertEqual((caps.models, caps.models_source), (FAKE_MODELS, MODELS_BUNDLED))
        self.assertIn(BUNDLED_NOTE, caps.models_reason)

    def test_catalog_signature(self):
        a = json.dumps({"models": [{"slug": "a", "visibility": "list", "x": 1}, "odd"]})
        b = json.dumps({"models": [{"slug": "a", "visibility": "list", "x": 2}, 7]})
        c = json.dumps({"models": [{"slug": "a", "visibility": "hide"}, "odd"]})
        self.assertEqual(catalog_signature(a), catalog_signature(b))
        self.assertNotEqual(catalog_signature(a), catalog_signature(c))
        self.assertIsNone(catalog_signature("not json"))
        self.assertIsNone(catalog_signature('{"data": []}'))

    def test_parse_model_catalog(self):
        def entry(slug, visibility="list"):
            return {"slug": slug, "visibility": visibility}
        ok = json.dumps({"models": [entry("a"), entry("b", "hide"), entry("c"), entry("a"),
                                    entry(""), entry(7), {"visibility": "list"}, None,
                                    entry("x y"), entry("--flag"), entry("d", None)]})
        self.assertEqual(parse_model_catalog(ok), (("a", "c"), ""))
        for text in ("", "not json", "{", "[1, 2]", '"models"', '{"models": {}}',
                     '{"data": []}'):
            with self.subTest(text=text):
                models, reason = parse_model_catalog(text)
                self.assertEqual(models, ())
                self.assertTrue(reason)
        self.assertIn('visibility "list"', parse_model_catalog('{"models": []}')[1])
        # The reason names the command it was given.
        self.assertIn(LIVE_MODELS_TEXT, parse_model_catalog("x", LIVE_MODELS_TEXT)[1])
        self.assertIn(BUNDLED_MODELS_TEXT, parse_model_catalog("x")[1])


class CodexDetectTests(TempDirTestCase):
    def detect(self, login="in", command=None):
        adapter = CodexCliAdapter(command or fake_command("fake_codex"))
        with mock.patch.dict(os.environ, {"FAKE_CODEX_LOGIN": login}):
            return adapter.detect()

    def test_installed_and_signed_in_are_separate(self):
        found = self.detect("in")
        self.assertTrue(found.installed)
        self.assertIs(found.signed_in, True)
        self.assertEqual(found.version, "0.177.4")
        out = self.detect("out")
        self.assertTrue(out.installed)
        self.assertIs(out.signed_in, False)
        self.assertEqual(out.version, "0.177.4")

    def test_status_output_is_never_shown(self):
        for login in ("in", "out"):
            detail = self.detect(login).detail
            self.assertNotIn("sk-", detail)
            self.assertNotIn("Logged in", detail)
            self.assertIn("output is not read", detail)

    def test_not_installed(self):
        missing = self.detect(command=[os.path.join(self.tmp, "no-such-codex")])
        self.assertFalse(missing.installed)
        self.assertIsNone(missing.signed_in)
        with mock.patch("shutil.which", return_value=None):
            self.assertFalse(CodexCliAdapter().detect().installed)


class CodexTranslatorTests(unittest.TestCase):
    def feed(self, *objs, level=Level.RUN):
        import json
        translator = CodexTranslator(make_turn(os.path.realpath(os.sep + "p"), level=level))
        events = []
        for obj in objs:
            events += list(translator.feed(json.dumps(obj)))
        return events

    def test_usage_without_cache_and_with_cache_reported_apart(self):
        events = self.feed({"type": "turn.completed",
                            "usage": {"input_tokens": 10, "output_tokens": 2}})
        self.assertEqual(events[0], UsageEvent(10, 2))
        events = self.feed({"type": "turn.completed",
                            "usage": {"input_tokens": 10, "cached_input_tokens": 50,
                                      "output_tokens": 2}})
        self.assertEqual(events[0], UsageEvent(60, 2, cache_read_tokens=50))
        self.assertEqual(events[-1], FinalEvent(""))

    def test_last_agent_message_is_the_final(self):
        events = self.feed(
            {"type": "item.completed", "item": {"type": "agent_message", "text": "a"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "b"}},
            {"type": "turn.completed"})
        self.assertEqual(events[-1], FinalEvent("b"))

    def test_unknown_lines_are_skipped(self):
        self.assertEqual(self.feed({"type": "turn.started"}, {"type": "what"}, [1]), [])

    def test_command_execution_reports_exit_and_scrubbed_output(self):
        with mock.patch.dict(os.environ, {"FAKE_SECRET_TOKEN": "top-secret-999"}):
            ok_events = self.feed(
                {"type": "item.started", "item": {"type": "command_execution",
                                                  "command": "echo hi"}},
                {"type": "item.updated", "item": {"type": "command_execution",
                                                  "command": "echo hi"}},
                {"type": "item.completed", "item": {"type": "command_execution",
                                                    "command": "echo hi",
                                                    "exit_code": 0,
                                                    "status": "completed",
                                                    "aggregated_output": "hi top-secret-999\n"}},
            )
            fail_events = self.feed(
                {"type": "item.completed", "item": {"type": "command_execution",
                                                    "command": "false",
                                                    "exit_code": 2,
                                                    "status": "failed",
                                                    "aggregated_output": "boom top-secret-999"}},
            )
        self.assertEqual([e.text for e in ok_events if isinstance(e, StepEvent)], [
            "command echo hi",
            "command done (exit 0): echo hi — hi [redacted]",
        ])
        self.assertNotIn("top-secret-999", ok_events[-1].text)
        self.assertEqual([e.text for e in fail_events if isinstance(e, StepEvent)], [
            "command failed (exit 2): false — boom [redacted]",
        ])
        # Known no-op turn.started is marked recognised; unknown event is not.
        translator = CodexTranslator(make_turn(os.path.realpath(os.sep + "p"), level=Level.RUN))
        translator._recognised = False
        self.assertEqual(list(translator.feed(json.dumps({"type": "turn.started"}))), [])
        self.assertTrue(translator._recognised)
        translator._recognised = False
        self.assertEqual(list(translator.feed(json.dumps({"type": "what"}))), [])
        self.assertFalse(translator._recognised)


class CodexSettingsTests(unittest.TestCase):
    def test_builtin_entry(self):
        self.assertEqual(BUILTIN_CLI["codex-cli"], ("codex", "Codex", "openai", "subscription"))
        self.assertIn("codex-cli", ADAPTER_TYPES)
        self.assertIsInstance(build_adapter(AdapterSpec("codex-cli", "codex-cli")),
                              CodexCliAdapter)
        built = build_adapter(AdapterSpec("codex-cli", "codex-cli", command=("my-codex",)))
        self.assertEqual(built.command, ["my-codex"])

    def test_template_member(self):
        member = template(found=["codex-cli"]).members[0]
        self.assertEqual((member.id, member.adapter, member.vendor, member.billing.value),
                         ("codex", "codex-cli", "openai", "subscription"))
        self.assertEqual(member.ceiling, Level.READ)
        adapters = Settings(members=(member,)).build_adapters()
        self.assertIsInstance(adapters["codex-cli"], CodexCliAdapter)

    def test_no_key_env(self):
        with self.assertRaises(ProtocolError):
            AdapterSpec.from_json("codex-cli", {"type": "codex-cli", "key_env": "OPENAI_KEY"},
                                  "adapters.codex-cli")


class CodexDarwinSeatbeltTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.record = os.path.join(self.tmp, "record.json")
        self.home = os.path.join(self.tmp, "codex-home")
        os.makedirs(self.home)

    def _darwin_adapter(self, command=None):
        cls = type("DarwinCodex", (CodexCliAdapter,),
                   {"VERIFIED_LEVELS": {"darwin": (Level.READ, Level.RUN)}})
        return cls(command or fake_command("fake_codex"))

    def test_real_adapter_declares_darwin_with_seatbelt_notes(self):
        adapter = CodexCliAdapter(MISSING)
        self.assertEqual(adapter.VERIFIED_LEVELS, {
            "linux": (Level.READ, Level.RUN),
            "darwin": (Level.READ, Level.RUN),
        })
        self.assertEqual(adapter.supported_levels("darwin"), (Level.READ, Level.RUN))
        self.assertEqual(adapter.supported_levels("win32"), ())
        notes = " ".join(adapter.notes("darwin"))
        self.assertIn("Seatbelt", notes)
        self.assertIn("GIT_CONFIG_GLOBAL=/dev/null", notes)
        self.assertNotIn("bubblewrap", notes)

    def test_darwin_levels_do_not_require_bwrap(self):
        adapter = self._darwin_adapter(["codex"])
        with mock.patch("crewdesk.adapters.codex_cli.platform_key", return_value="darwin"), \
                mock.patch("crewdesk.adapters.cli.platform_key", return_value="darwin"), \
                mock.patch.object(box, "find_bwrap", return_value=None):
            self.assertEqual(adapter.levels_for("darwin"), (Level.READ, Level.RUN))

    def test_darwin_argv_uses_permissions_profile_without_sandbox_override(self):
        from crewdesk.adapters.codex_cli import DARWIN_PERMISSION_PROFILE, DARWIN_PERMISSIONS
        adapter = self._darwin_adapter(["codex"])
        for level in (Level.READ, Level.RUN):
            for resume in (None, "0199-mac"):
                argv = adapter.argv(make_turn(self.workdir, level=level, resume_session=resume),
                                    ["codex"], platform="darwin")
                self.assertNotIn("--sandbox", argv)
                configs = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
                self.assertIn('approval_policy="never"', configs)
                self.assertIn(f'default_permissions="{DARWIN_PERMISSION_PROFILE}"', configs)
                perm = next(c for c in configs if c.startswith(f"permissions.{DARWIN_PERMISSION_PROFILE}="))
                self.assertEqual(perm, f"permissions.{DARWIN_PERMISSION_PROFILE}={DARWIN_PERMISSIONS[level]}")
                self.assertIn('"/Users"="deny"', perm)
                self.assertIn('"/Volumes"="deny"', perm)
                self.assertIn("network={enabled=false}", perm)
                if level is Level.RUN:
                    self.assertIn('".git"="read"', perm)
                self.assertFalse([c for c in configs if c.startswith("sandbox_mode=")])
                self.assertFalse([c for c in configs if c.startswith("sandbox_workspace_write.")])

    def test_darwin_end_to_end_skips_bwrap_and_runs_read_run_resume(self):
        adapter = self._darwin_adapter()
        env = {"FAKE_CLI_RECORD": self.record, "CODEX_HOME": self.home}
        with mock.patch("crewdesk.adapters.codex_cli.platform_key", return_value="darwin"), \
                mock.patch("crewdesk.adapters.cli.platform_key", return_value="darwin"), \
                mock.patch.object(box, "find_bwrap", return_value=None), \
                mock.patch.object(box, "wrap", side_effect=AssertionError("must not call bwrap")):
            with mock.patch.dict(os.environ, dict(env, FAKE_CODEX_SCENARIO="edit")):
                read_events = list(adapter.run(make_turn(self.workdir, level=Level.READ)))
            self.assertFalse(os.path.exists(os.path.join(self.workdir, "out.txt")))
            self.assertFalse([e for e in read_events if isinstance(e, FileEvent)])
            self.assertIn("file change failed",
                          " ".join(e.text for e in read_events if isinstance(e, StepEvent)))
            self.assertEqual(read_json(self.record)["sandbox"], "read-only")

            with mock.patch.dict(os.environ, dict(env, FAKE_CODEX_SCENARIO="edit")):
                run_events = list(adapter.run(make_turn(self.workdir, level=Level.RUN)))
            self.assertEqual([e for e in run_events if isinstance(e, FileEvent)], [FileEvent("out.txt")])
            self.assertEqual(run_events[-1], FinalEvent("done"))
            self.assertEqual(read_json(self.record)["sandbox"], "workspace-write")

            with mock.patch.dict(os.environ, dict(env, FAKE_CODEX_SCENARIO="ok")):
                resumed = list(adapter.run(make_turn(self.workdir, level=Level.RUN,
                                                     resume_session="0199-mac-1")))
            self.assertTrue(resumed[-1].text.endswith("(resumed)"))
            self.assertEqual(read_json(self.record)["sandbox"], "workspace-write")

    def test_darwin_launch_sets_git_config_global_to_devnull(self):
        adapter = self._darwin_adapter(["codex"])
        turn = make_turn(self.workdir, level=Level.READ)
        with mock.patch("crewdesk.adapters.codex_cli.platform_key", return_value="darwin"), \
                mock.patch("crewdesk.adapters.cli.platform_key", return_value="darwin"), \
                mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "/Users/x/.gitconfig"},
                                clear=False):
            self.assertEqual(adapter.launch(turn, ["codex"]).env["GIT_CONFIG_GLOBAL"],
                             "/dev/null")
        with mock.patch("crewdesk.adapters.codex_cli.platform_key", return_value="darwin"), \
                mock.patch("crewdesk.adapters.cli.platform_key", return_value="darwin"), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIT_CONFIG_GLOBAL", None)
            self.assertEqual(adapter.launch(turn, ["codex"]).env["GIT_CONFIG_GLOBAL"],
                             "/dev/null")
        linux_adapter = CodexCliAdapter(["codex"], wrapper=record_wrapper([]))
        with mock.patch("crewdesk.adapters.codex_cli.platform_key", return_value="linux"), \
                mock.patch("crewdesk.adapters.cli.platform_key", return_value="linux"), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIT_CONFIG_GLOBAL", None)
            self.assertNotIn("GIT_CONFIG_GLOBAL", linux_adapter.launch(turn, ["codex"]).env)



if __name__ == "__main__":
    unittest.main()
