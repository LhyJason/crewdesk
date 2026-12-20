"""The dispatch loop driven by a scripted fake dispatcher.

Every test checks at the end that replaying the log gives the live state, so
everything the loop decided is rebuildable from the log alone.
"""

import os
import unittest

from crewdesk.engine.loop import Engine, EngineError
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.engine.log import EventLog
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    Level,
    RecordType,
    Source,
    Turn,
)
from fake_clis.adapter import FakeCliAdapter
from fake_clis.fake_cli import OUTPUT_FILE
from loop_support import LoopTestCase, ask, assign, finish, team


class HappyPathTests(LoopTestCase):
    def test_full_task_with_question_approval_test_and_review(self):
        engine = self.start(
            assign("ann", "read", "plan", "make a plan"),
            ask("错误信息用中文还是英文？"),
            assign("ann", "edit", "write", "implement it"),
            assign("bob", "edit", "test", "test app.py"),
            assign("cat", "read", "review", "review app.py and test_app.py"),
            finish("做完了"),
        )
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.kind, "question")
        engine.answer("q1", "中文")
        engine.reply("continue")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "write_approval")
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        # The engine adds the reviews and tests from the log to the report.
        self.assertEqual(engine.state.end, {"status": "finished", "say": "做完了", "checks": [
            {"step": "a7", "member": "bob", "name": "Bob", "role": "test", "status": "ok",
             "covers": ["a5"]},
            {"step": "a9", "member": "cat", "name": "Cat", "role": "review", "status": "ok",
             "covers": ["a5", "a7"]}]})
        self.assertEqual(self.guards(), [("write_approval", "pause")])

        # The user's answer reached the member directly.
        brief = self.members["ann"].turns[-1].brief
        self.assertIn("错误信息用中文还是英文？", brief)
        self.assertIn("Answer: 中文", brief)
        self.assertIn("implement it", brief)
        self.assertEqual(self.members["ann"].turns[-1].level, Level.EDIT)
        # The dispatcher saw the earlier results and is never above read.
        self.assertIn("a2 by ann finished", self.dispatcher.prompts[1])
        self.assertTrue(all(t.level == Level.READ for t in self.dispatcher.turns))
        # Who triggered what.
        sources = {r.type: r.source.value for r in engine.records}
        self.assertEqual(sources["decision"], "dispatcher")
        self.assertEqual(sources["guard"], "guard")
        self.assertEqual(sources["answer"], "user")
        self.assertEqual(sources["user_reply"], "user")
        self.assertEqual(sources["run_finished"], "dispatcher")
        work = engine.state.work()
        self.assertEqual([(a.member, a.checks) for a in work],
                         [("ann", False), ("ann", False), ("bob", True), ("cat", True)])
        self.assert_replays()

    def test_real_subprocess_member(self):
        self.adapters_extra = FakeCliAdapter("edit-file")
        engine = Engine.start(self.runs_dir, "write a greeting", team(write_approval="off"),
                              {"lead-tool": self.dispatcher, "ann-tool": self.adapters_extra,
                               "bob-tool": self.members["bob"], "cat-tool": self.members["cat"]},
                              self.workdir, run_id="run-1", fsync=False,
                              workspace=NoSnapshots())
        self.engine = engine
        self.dispatcher.add(assign("ann", "edit", "write", "write the greeting"),
                            assign("cat", "read", "review", "check it"), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertTrue(os.path.exists(os.path.join(self.workdir, OUTPUT_FILE)))
        self.assertEqual(engine.state.work()[0].files, [OUTPUT_FILE])
        self.assert_replays()


class MalformedDecisionTests(LoopTestCase):
    def test_one_bad_reply_is_retried_with_the_reason(self):
        engine = self.start("I think ann should plan.", assign("ann"), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("decision_format", "retry")])
        self.assertIn("could not read your decision", self.dispatcher.prompts[1])
        self.assertIn("does not end with a JSON object", self.dispatcher.prompts[1])
        self.assert_replays()

    def test_two_bad_replies_in_a_row_pause_instead_of_guessing(self):
        engine = self.start("no json here", '{"action": "assign", "to": "ann"}', assign("ann"),
                            finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("decision_format", "retry"),
                                         ("decision_format", "pause")])
        self.assertEqual(engine.state.pending.options, ["retry", "stop"])
        self.assertEqual(self.members["ann"].turns, [])  # nothing was guessed
        engine.reply("retry", "please end with the JSON block")
        self.assertEqual(engine.advance(), "finished")
        self.assertIn("please end with the JSON block", self.dispatcher.prompts[2])
        self.assert_replays()

    def test_unknown_fields_and_bad_values_are_malformed(self):
        engine = self.start(dict(assign("ann"), reason="extra field"),
                            dict(assign("ann"), level="admin"))
        self.assertEqual(engine.advance(), "waiting")
        reasons = [r.data["reason"] for r in self.records("guard")]
        self.assertIn("unknown field(s): reason", reasons[0])
        self.assertIn("expected one of chat, read, edit, run", reasons[1])
        self.assert_replays()

    def test_a_good_decision_resets_the_count(self):
        engine = self.start("bad", assign("ann"), "bad again", finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("decision_format", "retry"),
                                         ("decision_format", "retry")])

    def test_text_after_the_json_is_malformed(self):
        engine = self.start('{"action": "finish", "say": "x"}\nThanks!', finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("decision_format", "retry")])


class DispatcherFailureTests(LoopTestCase):
    def test_failed_dispatcher_turn_pauses_and_can_be_retried(self):
        engine = self.start(ErrorEvent(ErrorCategory.QUOTA, "usage limit reached"), finish())
        self.assertEqual(engine.advance(), "waiting")
        pause = engine.state.pending
        self.assertEqual((pause.kind, pause.source), ("dispatcher_error", "engine"))
        self.assertIn("usage limit reached", pause.reason)
        engine.reply("retry")
        self.assertEqual(engine.advance(), "finished")
        self.assert_replays()

    def test_dispatcher_exception_pauses(self):
        engine = self.start(RuntimeError("boom"))
        self.assertEqual(engine.advance(), "waiting")
        self.assertIn("RuntimeError: boom", engine.state.pending.reason)

    def test_dispatcher_level_not_supported_pauses(self):
        self.dispatcher.levels = (Level.CHAT,)
        engine = self.start(finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertIn("cannot run at level 'read'", engine.state.pending.reason)
        self.assertEqual(self.dispatcher.prompts, [])


class UserReplyTests(LoopTestCase):
    def test_stop_ends_the_run(self):
        engine = self.start(ask())
        engine.advance()
        engine.reply("stop", "never mind")
        self.assertEqual(engine.advance(), "stopped")
        self.assertEqual(engine.state.end, {"status": "stopped", "say": "never mind"})
        self.assert_replays()

    def test_reply_must_be_an_offered_choice(self):
        engine = self.start(ask())
        engine.advance()
        with self.assertRaises(EngineError):
            engine.reply("approve")
        with self.assertRaises(EngineError):
            engine.answer("q9", "x")
        with self.assertRaises(EngineError):
            engine.answer("q1", "   ")

    def test_reply_when_not_waiting_is_refused(self):
        engine = self.start(finish())
        engine.advance()
        with self.assertRaises(EngineError):
            engine.reply("continue")

    def test_back_sends_the_note_to_the_dispatcher(self):
        engine = self.start(assign("ann", "edit", "write"), assign("cat"), finish())
        engine.advance()
        engine.reply("back", "plan first please")
        self.assertEqual(engine.advance(), "finished")
        self.assertIn("plan first please", self.dispatcher.prompts[1])
        self.assertEqual(self.members["ann"].turns, [])
        self.assert_replays()

    def test_stop_while_running(self):
        engine = self.start()
        engine.stop("changed my mind")
        self.assertEqual(engine.state.status, "stopped")
        self.assertEqual(self.records("run_finished")[0].source, Source.USER)


class ResumeTests(LoopTestCase):
    def test_resume_while_waiting_keeps_the_pause(self):
        engine = self.start(assign("ann", "edit", "write"))
        self.assertEqual(engine.advance(), "waiting")
        pause = engine.state.pending
        engine = self.resume()
        self.assertEqual(engine.state.pending, pause)
        self.dispatcher.add(assign("cat", "read", "review"), finish())
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(len(self.members["ann"].turns), 1)
        self.assertEqual(engine.state.resumes, 1)
        self.assert_replays()

    def test_resume_closes_an_assignment_cut_off_by_a_crash(self):
        engine = self.start(assign("ann"))
        engine.advance()  # dispatcher script exhausted -> paused
        # Simulate a crash in the middle of a later assignment.
        engine.reply("retry")
        turn = Turn(member="ann", brief="x", level=Level.EDIT, workdir=self.workdir)
        engine.log.append(RecordType.ASSIGNMENT_STARTED, Source.DISPATCHER, {
            "assignment_id": "a9", "member": "ann", "adapter": "ann-tool",
            "turn": turn.to_json()})
        with open(engine.log.path, "ab") as f:
            f.write(b'{"seq": 99, "trunc')  # half-written line
        engine = self.resume()
        a9 = engine.state.assignments["a9"]
        self.assertEqual(a9.status, "error")
        self.assertIn("interrupted", a9.error["message"])
        self.assertEqual(engine.state.recoveries, 1)
        # The cut-off write counts as an unchecked change.
        self.dispatcher.add(finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "finish_check")
        self.assert_replays()

    def test_interrupt_inside_a_member_leaves_a_resumable_run(self):
        self.members["ann"].raise_exc = KeyboardInterrupt()
        engine = self.start(assign("ann"))
        with self.assertRaises(KeyboardInterrupt):
            engine.advance()
        self.assertIn("interrupted", engine.state.work()[0].error["message"])
        self.members["ann"].raise_exc = None
        engine = self.resume()
        self.dispatcher.add(finish())
        self.assertEqual(engine.advance(), "finished")
        self.assert_replays()

    def test_resume_uses_the_config_in_the_log(self):
        engine = self.start(assign("ann", "edit", "write"), write_approval="every", max_steps=7)
        engine.advance()
        engine = self.resume()
        self.assertEqual(engine.config.guards.max_steps, 7)
        self.assertEqual(engine.config.guards.write_approval, "every")

    def test_a_plain_executor_log_cannot_be_resumed_as_a_run(self):
        log = EventLog.create(self.runs_dir, "plain", "x", fsync=False)
        with self.assertRaises(EngineError):
            Engine.resume(log.path, self.adapters())


class MemberFailureTests(LoopTestCase):
    def test_member_error_goes_back_to_the_dispatcher(self):
        self.members["cat"].fail = ErrorEvent(ErrorCategory.AUTH, "not signed in")
        engine = self.start(assign("cat"), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertIn("FAILED (auth): not signed in", self.dispatcher.prompts[1])
        self.assert_replays()


if __name__ == "__main__":
    unittest.main()
