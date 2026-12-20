"""The executor against every fake CLI behaviour, checking the log each time."""

import os
import unittest
from unittest import mock

from crewdesk.adapters.base import Adapter, Capabilities, Detected, report_late
from crewdesk.engine.executor import Executor
from crewdesk.engine.log import EventLog, read_log, replay_file
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    FinalEvent,
    Level,
    RecordType,
    Source,
    StepEvent,
    TextEvent,
)
from fake_clis.adapter import FakeCliAdapter
from fake_clis.fake_cli import OUTPUT_FILE
from support import TempDirTestCase, make_member, make_turn


class ScriptedAdapter(Adapter):
    """In-process adapter yielding a fixed list; an exception in it is raised."""

    id = "scripted"
    kind = "api"

    def __init__(self, items):
        self.items = items
        self.closed = False

    def detect(self):
        return Detected(installed=True, signed_in=True)

    def capabilities(self, platform=None):
        return Capabilities(levels=tuple(Level))

    def _run(self, turn):
        try:
            for item in self.items:
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            self.closed = True


class ExecutorTestCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.log = EventLog.create(self.runs_dir, "run-x", "测试一次派工")

    def execute(self, adapter, *, ceiling=Level.EDIT, **turn_args):
        member = make_member(ceiling=ceiling, adapter=adapter.id)
        executor = Executor(self.log, {adapter.id: adapter})
        result = executor.run_assignment(member, make_turn(self.workdir, **turn_args))
        self.assert_replay_matches(executor)
        return result

    def assert_replay_matches(self, executor):
        records = read_log(self.log.path).records
        self.assertEqual(replay_file(self.log.path), executor.state)
        self.assertEqual(records[-1].type, RecordType.ASSIGNMENT_FINISHED)
        return records


class FakeCliBehaviourTests(ExecutorTestCase):
    def test_normal_completion(self):
        result = self.execute(FakeCliAdapter("ok"), brief="数一数行数", model="fake-small")
        self.assertTrue(result.ok)
        self.assertIsNone(result.error)
        self.assertEqual(result.final, "完成：数一数行数")
        self.assertEqual(result.text, "你好，这是假 CLI 的回复。")
        self.assertEqual((result.input_tokens, result.output_tokens), (120, 45))
        self.assertAlmostEqual(result.cost_usd, 0.0012)
        self.assertTrue(result.session_id.startswith("fake-"))
        self.assertIn("model=fake-small", result.steps[0])

        records = read_log(self.log.path).records
        self.assertEqual([r.type for r in records],
                         ["run_started", "assignment_started"] + ["agent_event"] * 6
                         + ["assignment_finished"])
        self.assertEqual([r.source.value for r in records[:3]], ["user", "dispatcher", "engine"])
        self.assertEqual([r.data["event"]["kind"] for r in records[2:-1]],
                         ["session", "step", "text", "text", "usage", "final"])
        self.assertEqual(records[1].data["turn"]["brief"], "数一数行数")

    def test_error_categories(self):
        for scenario, category in [("error-auth", "auth"), ("error-quota", "quota"),
                                   ("error-denied", "denied"), ("error-other", "other")]:
            with self.subTest(scenario):
                result = self.execute(FakeCliAdapter(scenario))
                self.assertEqual(result.status, "error")
                self.assertEqual(result.error["category"], category)
                self.assertEqual(result.errors, [result.error])
                self.assertIsNone(result.final)

    def test_crash_mid_stream(self):
        result = self.execute(FakeCliAdapter("crash"))
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error["category"], "other")
        self.assertIn("exited with code 3", result.error["message"])
        self.assertIn("simulated crash", result.error["message"])
        self.assertEqual(result.text, "开始写")

    def test_garbage_lines(self):
        result = self.execute(FakeCliAdapter("garbage"))
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "你好，这是假 CLI 的回复。")

    def test_exit_without_final(self):
        result = self.execute(FakeCliAdapter("no-final"))
        self.assertEqual(result.status, "error")
        self.assertIn("without a final result", result.error["message"])
        self.assertEqual(result.text, "说到一半")

    def test_changes_a_file(self):
        result = self.execute(FakeCliAdapter("edit-file"), level=Level.EDIT, brief="写入问候")
        self.assertTrue(result.ok)
        self.assertEqual(result.files, [OUTPUT_FILE])
        with open(os.path.join(self.workdir, OUTPUT_FILE), encoding="utf-8") as f:
            self.assertEqual(f.read(), "由假 CLI 写入：写入问候\n")

    def test_cli_denies_edit_at_read_level(self):
        result = self.execute(FakeCliAdapter("edit-file"), level=Level.READ)
        self.assertEqual(result.error["category"], "denied")
        self.assertEqual(result.files, [])
        self.assertFalse(os.path.exists(os.path.join(self.workdir, OUTPUT_FILE)))

    def test_resume_session(self):
        adapter = FakeCliAdapter("ok")
        member = make_member()
        executor = Executor(self.log, {adapter.id: adapter})
        first = executor.run_assignment(member, make_turn(self.workdir))
        session = executor.state.sessions[member.id]
        self.assertEqual(session, first.session_id)

        second = executor.run_assignment(member, make_turn(self.workdir, resume_session=session))
        self.assertTrue(second.ok)
        self.assertEqual(second.id, "a2")
        self.assertEqual(second.session_id, session)
        self.assertIn(f"续接会话 {session}", second.final)
        self.assertEqual(second.turn["resume_session"], session)
        self.assert_replay_matches(executor)

    def test_large_stderr(self):
        self.assertTrue(self.execute(FakeCliAdapter("stderr-noise")).ok)

    def test_missing_workdir(self):
        member = make_member()
        adapter = FakeCliAdapter("ok")
        turn = make_turn(os.path.join(self.tmp, "missing"))
        executor = Executor(self.log, {adapter.id: adapter})
        result = executor.run_assignment(member, turn)
        self.assertEqual(result.status, "error")
        self.assertIn("could not start", result.error["message"])
        self.assert_replay_matches(executor)


class EngineSideFailureTests(ExecutorTestCase):
    def test_level_above_member_ceiling(self):
        adapter = FakeCliAdapter("edit-file")
        result = self.execute(adapter, ceiling=Level.READ, level=Level.EDIT)
        self.assertEqual(result.error["category"], "denied")
        self.assertIn("exceeds the ceiling 'read'", result.error["message"])
        self.assertIsNone(adapter.last_process)
        self.assertFalse(os.path.exists(os.path.join(self.workdir, OUTPUT_FILE)))

    def test_level_the_adapter_does_not_declare(self):
        adapter = FakeCliAdapter("ok", levels=(Level.CHAT, Level.READ, Level.EDIT))
        result = self.execute(adapter, ceiling=Level.RUN, level=Level.RUN)
        self.assertEqual(result.error["category"], "denied")
        self.assertIn("does not support level 'run'", result.error["message"])
        self.assertIsNone(adapter.last_process)

    def test_unknown_adapter(self):
        member = make_member(adapter="nobody")
        executor = Executor(self.log, {})
        result = executor.run_assignment(member, make_turn(self.workdir))
        self.assertIn("no adapter registered as 'nobody'", result.error["message"])
        self.assert_replay_matches(executor)

    def test_adapter_exception_is_recorded(self):
        adapter = ScriptedAdapter([TextEvent("一半"), RuntimeError("socket closed")])
        result = self.execute(adapter)
        self.assertEqual(result.status, "error")
        self.assertEqual(result.text, "一半")
        self.assertIn("RuntimeError: socket closed", result.error["message"])
        self.assertTrue(adapter.closed)

    def test_adapter_yielding_a_non_event(self):
        adapter = ScriptedAdapter([{"kind": "text", "text": "dict, not event"}, TextEvent("x")])
        result = self.execute(adapter)
        self.assertIn("yielded dict, not an event", result.error["message"])
        self.assertEqual(result.text, "")
        self.assertTrue(adapter.closed)

    def test_interrupt_is_recorded_then_propagates(self):
        adapter = ScriptedAdapter([TextEvent("a"), KeyboardInterrupt()])
        member = make_member(adapter=adapter.id)
        executor = Executor(self.log, {adapter.id: adapter})
        with self.assertRaises(KeyboardInterrupt):
            executor.run_assignment(member, make_turn(self.workdir))
        self.assert_replay_matches(executor)
        state = replay_file(self.log.path)
        self.assertEqual(state.assignments["a1"].error["message"], "interrupted: KeyboardInterrupt")

    def test_notes_of_a_cleanup_after_the_stream_closed_are_recorded(self):
        # An adapter's cleanup that runs while KeyboardInterrupt goes through
        # its stream cannot yield: it hands its notes to report_late, and
        # they are recorded before the assignment is closed. Only notes:
        # a late error or final result does not change the result.
        class Cleaning(ScriptedAdapter):
            def _run(self, turn):
                try:
                    yield from super()._run(turn)
                finally:
                    report_late(StepEvent("cleaned up"))
                    report_late(ErrorEvent(ErrorCategory.OTHER, "late error"))
                    report_late(FinalEvent("late final"))

        adapter = Cleaning([TextEvent("a"), KeyboardInterrupt()])
        member = make_member(adapter=adapter.id)
        executor = Executor(self.log, {adapter.id: adapter})
        with self.assertRaises(KeyboardInterrupt):
            executor.run_assignment(member, make_turn(self.workdir))
        records = self.assert_replay_matches(executor)
        events = [r.data["event"] for r in records if r.type == RecordType.AGENT_EVENT]
        self.assertEqual(events[-1], {"kind": "step", "text": "cleaned up"})
        self.assertEqual(len(events), 2)
        a1 = executor.state.assignments["a1"]
        self.assertEqual(a1.steps, ["cleaned up"])
        self.assertEqual(a1.error["message"], "interrupted: KeyboardInterrupt")
        self.assertIsNone(a1.final)
        # Outside an executor nobody collects them.
        self.assertFalse(report_late(StepEvent("dropped")))

    def test_turn_for_another_member_is_a_bug(self):
        executor = Executor(self.log, {})
        with self.assertRaises(ValueError):
            executor.run_assignment(make_member("a"), make_turn(self.workdir, member_id="b"))

    def test_source_is_recorded(self):
        adapter = FakeCliAdapter("ok")
        executor = Executor(self.log, {adapter.id: adapter})
        executor.run_assignment(make_member(), make_turn(self.workdir), source=Source.USER)
        started = [r for r in read_log(self.log.path).records
                   if r.type == RecordType.ASSIGNMENT_STARTED]
        self.assertEqual(started[0].source, Source.USER)
        self.assertEqual(executor.state.assignments["a1"].source, "user")


class LogContinuityTests(ExecutorTestCase):
    def test_new_executor_resumes_from_the_log(self):
        adapter = FakeCliAdapter("ok")
        Executor(self.log, {adapter.id: adapter}).run_assignment(make_member(),
                                                                 make_turn(self.workdir))
        with open(self.log.path, "ab") as f:
            f.write(b'{"seq": 99, "type": "agent_ev')  # crash mid-write

        reopened = EventLog.open(self.log.path)
        executor = Executor(reopened, {adapter.id: adapter})
        self.assertEqual(executor.state.recoveries, 1)
        result = executor.run_assignment(make_member(), make_turn(self.workdir))
        self.assertEqual(result.id, "a2")
        self.assert_replay_matches(executor)

    def test_secrets_never_reach_the_log(self):
        secret = "tok-0123456789abcdef"
        with mock.patch.dict(os.environ, {"CREWDESK_TEST_SECRET": secret}):
            result = self.execute(FakeCliAdapter("ok"), brief=f"use {secret} please")
        self.assertTrue(result.ok)
        self.assertNotIn(secret, result.final)
        with open(self.log.path, "rb") as f:
            self.assertNotIn(secret.encode(), f.read())


if __name__ == "__main__":
    unittest.main()
