"""The adapter interface and the subprocess handling, via the fake CLI."""

import os
import time
import unittest

from crewdesk.adapters.base import Adapter, Capabilities, Detected, UnsupportedLevel
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    FinalEvent,
    Level,
    SessionEvent,
    StepEvent,
    TextEvent,
)
from fake_clis.adapter import FakeCliAdapter
from support import TempDirTestCase, make_turn


class AdapterInterfaceTests(TempDirTestCase):
    def test_refuses_undeclared_level_before_starting_anything(self):
        adapter = FakeCliAdapter("ok", levels=(Level.CHAT, Level.READ))
        turn = make_turn(self.workdir, level=Level.EDIT)
        with self.assertRaises(UnsupportedLevel) as ctx:
            adapter.run(turn)
        self.assertIn("'edit'", str(ctx.exception))
        self.assertIn("supported: chat, read", str(ctx.exception))
        self.assertIsNone(adapter.last_process)

    def test_never_downgrades(self):
        # A turn at a declared level runs at exactly that level.
        adapter = FakeCliAdapter("ok")
        events = list(adapter.run(make_turn(self.workdir, level=Level.EDIT)))
        steps = [e.text for e in events if isinstance(e, StepEvent)]
        self.assertIn("level=edit", steps[0])

    def test_detect_reports_installed_and_signed_in_separately(self):
        found = FakeCliAdapter().detect()
        self.assertEqual(found, Detected(installed=True, signed_in=True, version="fake_cli 0.1.0"))

        signed_out = FakeCliAdapter(signed_in=False).detect()
        self.assertTrue(signed_out.installed)
        self.assertIs(signed_out.signed_in, False)

        missing = FakeCliAdapter(script=os.path.join(self.tmp, "nope.py")).detect()
        self.assertFalse(missing.installed)
        self.assertIsNone(missing.signed_in)

    def test_capabilities(self):
        caps = FakeCliAdapter(levels=(Level.READ,)).capabilities()
        self.assertIsInstance(caps, Capabilities)
        self.assertEqual(caps.levels, (Level.READ,))

    def test_interface_is_abstract(self):
        with self.assertRaises(TypeError):
            Adapter()


class SubprocessTests(TempDirTestCase):
    def test_utf8_both_ways(self):
        brief = "把 README 里的“你好”改成「再见」——测试 ✓"
        adapter = FakeCliAdapter("ok")
        events = list(adapter.run(make_turn(self.workdir, brief=brief, model="fake-large",
                                            effort="high")))
        self.assertIsInstance(events[0], SessionEvent)
        self.assertEqual(events[-1], FinalEvent(f"完成：{brief}"))
        self.assertEqual("".join(e.text for e in events if isinstance(e, TextEvent)),
                         "你好，这是假 CLI 的回复。")
        self.assertIn("model=fake-large effort=high", events[1].text)

    def test_brief_starting_with_dash_is_not_an_option(self):
        events = list(FakeCliAdapter("ok").run(make_turn(self.workdir, brief="--version")))
        self.assertEqual(events[-1], FinalEvent("完成：--version"))

    def test_large_stderr_does_not_block(self):
        adapter = FakeCliAdapter("stderr-noise")
        events = list(adapter.run(make_turn(self.workdir)))
        self.assertIsInstance(events[-1], FinalEvent)
        self.assertEqual(adapter.last_process.returncode, 0)
        self.assertIn("noise", adapter.last_process.stderr_text())

    def test_crash_reports_exit_code_stderr_and_truncation(self):
        adapter = FakeCliAdapter("crash")
        events = list(adapter.run(make_turn(self.workdir)))
        self.assertEqual(events[2], TextEvent("开始写"))
        last = events[-1]
        self.assertIsInstance(last, ErrorEvent)
        self.assertEqual(last.category, ErrorCategory.OTHER)
        self.assertIn("exited with code 3", last.message)
        self.assertIn("incomplete line", last.message)
        self.assertIn("fatal: simulated crash", last.message)
        self.assertFalse(any(isinstance(e, FinalEvent) for e in events))

    def test_garbage_lines_are_skipped(self):
        adapter = FakeCliAdapter("garbage")
        events = list(adapter.run(make_turn(self.workdir)))
        self.assertIsInstance(events[-1], FinalEvent)
        self.assertFalse(any(isinstance(e, ErrorEvent) for e in events))
        self.assertEqual(len(adapter.last_ignored), 6)
        self.assertIn("�", adapter.last_ignored[-1])

    def test_exit_without_final(self):
        events = list(FakeCliAdapter("no-final").run(make_turn(self.workdir)))
        self.assertEqual(events[-1].category, ErrorCategory.OTHER)
        self.assertIn("without a final result", events[-1].message)

    def test_stopping_early_kills_the_child(self):
        adapter = FakeCliAdapter("stream")
        events = adapter.run(make_turn(self.workdir))
        received = [next(events) for _ in range(4)]
        self.assertIsInstance(received[-1], TextEvent)
        proc = adapter.last_process
        self.assertIsNone(proc.returncode)

        started = time.monotonic()
        events.close()
        self.assertIsNotNone(proc.returncode)
        self.assertTrue(proc.killed)
        self.assertLess(time.monotonic() - started, 10)

    def test_missing_workdir(self):
        events = FakeCliAdapter("ok").run(make_turn(os.path.join(self.tmp, "missing")))
        with self.assertRaisesRegex(Exception, "could not start"):
            next(events)


if __name__ == "__main__":
    unittest.main()
