"""The message box in the engine (DESIGN section 19): messages for the
dispatcher, the user's direct assignments ("@name ..."), their queue, a run
started with "@name", and replay of all of it."""

import os
import unittest

from crewdesk.engine.log import replay, replay_file
from crewdesk.engine.loop import WAITING_FOR_MESSAGE, Engine, EngineError
from crewdesk.engine.messages import (
    MAX_MESSAGE_CHARS,
    MessageError,
    Target,
    addressee,
    direct_target,
)
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.protocol import (
    Billing,
    Level,
    LogRecord,
    Member,
    ProtocolError,
    RecordType,
    validate_record_data,
)
from loop_support import LoopTestCase, ask, assign, finish, team

IDS = ["lead", "ann", "bob", "cat"]


class AddresseeTest(unittest.TestCase):
    """Who a message is for; every refusal is a MessageError."""

    def code(self, text, member=None):
        with self.assertRaises(MessageError) as cm:
            addressee(text, IDS, "lead", member)
        return cm.exception.code

    def test_plain_messages(self):
        for text in ("请把输出改成英文", "mail me at someone@ann.example", "ann@bob.org",
                     "Java's @Override is an annotation, not a member",
                     "/review this please",  # skills are not built: plain text
                     "see x@y and a@b"):
            with self.subTest(text=text):
                self.assertIsNone(addressee(text, IDS, "lead"))

    def test_a_name_at_the_start(self):
        for text in ("@ann look at it", "  @ann look", "@Ann, look", "@ann. look", "@ann-",
                     "@ANN请看一下", "@ann\nmore lines", "@ann"):
            with self.subTest(text=text):
                self.assertEqual(addressee(text, IDS, "lead"), "ann")

    def test_refusals(self):
        self.assertEqual(self.code(""), "empty")
        self.assertEqual(self.code("   \n"), "empty")
        self.assertEqual(self.code("@zed do it"), "unknown_member")
        self.assertEqual(self.code("@ann.py is broken"), "unknown_member")
        self.assertEqual(self.code("@ann and @bob both"), "two_members")
        self.assertEqual(self.code("@ann tell @lead"), "two_members")
        self.assertEqual(self.code("@lead tell @ann"), "two_members")
        self.assertEqual(self.code("please ask @bob to test"), "mention_inside")
        self.assertEqual(self.code("please ask @lead to plan"), "mention_inside")
        self.assertEqual(self.code("(@cat) review"), "mention_inside")
        self.assertEqual(self.code("@ann do it", member="bob"), "two_members")
        self.assertEqual(self.code("do it", member="zed"), "unknown_member")

    def test_the_dispatchers_member_is_named_like_any_member(self):
        # "@lead" is the user's direct assignment of lead's member;
        # a message without @ is still for the dispatcher to decide.
        for text in ("@lead what next?", "@Lead, look", "  @lead"):
            with self.subTest(text=text):
                self.assertEqual(addressee(text, IDS, "lead"), "lead")
        self.assertEqual(addressee("do it", IDS, "lead", member="lead"), "lead")
        self.assertIsNone(addressee("lead, what next?", IDS, "lead"))
        # The list of names in a refusal names every member, the dispatcher's too.
        with self.assertRaises(MessageError) as cm:
            addressee("@zed x", IDS, "lead")
        self.assertIn("@lead (the dispatcher's member), @ann, @bob, @cat", str(cm.exception))

    def test_same_member_twice_and_member_field(self):
        self.assertEqual(addressee("@ann redo what @ann did", IDS, "lead"), "ann")
        self.assertEqual(addressee("do it", IDS, "lead", member="ANN"), "ann")
        self.assertEqual(addressee("@ann do it", IDS, "lead", member="ann"), "ann")

    def test_names_that_differ_only_in_case(self):
        with self.assertRaises(MessageError) as cm:
            addressee("@ann x", ["lead", "ann", "Ann"], "lead")
        self.assertEqual(cm.exception.code, "ambiguous_member")


class DirectTargetTest(unittest.TestCase):
    def setUp(self):
        members = list(team().members) + [
            Member(id="dee", name="Dee", adapter="dee-tool", ceiling=Level.CHAT,
                   billing=Billing.API, vendor="dot")]
        self.config = team(members=members)
        self.levels = {m.id: tuple(Level) for m in members}
        self.levels["lead"] = (Level.CHAT, Level.READ)

    def target(self, text, **kw):
        return direct_target(text, self.config, self.levels, **kw)

    def test_the_dispatchers_member_up_to_its_own_ceiling(self):
        # lead's tool enforces chat and read here; its ceiling (run) is its own.
        self.assertEqual(self.target("@lead look"), Target("lead", Level.READ))
        with self.assertRaises(MessageError) as cm:
            self.target("@lead x", level="edit")
        self.assertEqual(cm.exception.code, "level_ceiling")
        self.levels["lead"] = tuple(Level)
        self.assertEqual(self.target("@lead x", level="run"), Target("lead", Level.RUN))

    def test_default_level_is_read_and_chat_only_gets_chat(self):
        self.assertEqual(self.target("@ann look"), Target("ann", Level.READ))
        self.assertEqual(self.target("@dee hello"), Target("dee", Level.CHAT))
        self.assertIsNone(self.target("hello dispatcher"))

    def test_levels_up_to_the_ceiling(self):
        self.assertEqual(self.target("@ann x", level="run"), Target("ann", Level.RUN))
        self.assertEqual(self.target("@bob x", level="edit"), Target("bob", Level.EDIT))
        for text, level, code in (("@bob x", "run", "level_ceiling"),
                                  ("@cat x", "edit", "level_ceiling"),
                                  ("@dee x", "read", "level_ceiling"),
                                  ("@ann x", "fly", "bad_level"),
                                  ("plain", "read", "level_without_member")):
            with self.subTest(text=text, level=level):
                with self.assertRaises(MessageError) as cm:
                    self.target(text, level=level)
                self.assertEqual(cm.exception.code, code)

    def test_adapter_levels_count(self):
        self.levels["ann"] = (Level.CHAT, Level.READ)
        with self.assertRaises(MessageError) as cm:
            self.target("@ann x", level="edit")
        self.assertIn("read", str(cm.exception))
        del self.levels["bob"]
        with self.assertRaises(MessageError) as cm:
            self.target("@bob x")
        self.assertEqual(cm.exception.code, "member_unusable")


class RecordFormatTest(unittest.TestCase):
    def test_user_message_record(self):
        ok = [{"message_id": "m1", "text": "hi", "mode": "normal"},
              {"message_id": "m12", "text": "@ann x", "mode": "normal", "to": "ann",
               "level": "read"}]
        for data in ok:
            validate_record_data(RecordType.USER_MESSAGE, data)
        bad = [{"message_id": "m0", "text": "hi", "mode": "normal"},
               {"message_id": "m1", "text": "", "mode": "normal"},
               {"message_id": "m1", "text": "hi", "mode": "race"},
               {"message_id": "m1", "text": "hi", "mode": "normal", "to": "ann"},
               {"message_id": "m1", "text": "hi", "mode": "normal", "level": "read"},
               {"message_id": "m1", "text": "hi", "mode": "normal", "to": "ann",
                "level": "fly"},
               {"message_id": "m1", "text": "hi", "mode": "normal", "extra": 1}]
        for data in bad:
            with self.subTest(data=data):
                with self.assertRaises(ProtocolError):
                    validate_record_data(RecordType.USER_MESSAGE, data)

    def test_run_started_and_pause_fields(self):
        validate_record_data(RecordType.RUN_STARTED, {"run_id": "r", "request": "@ann x",
                                                      "to": "ann", "level": "read"})
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.RUN_STARTED, {"run_id": "r", "request": "x",
                                                          "to": "ann"})
        # A question pause may name a message since the second batch (the
        # judge of a debate asks); a pause of a race must name one.
        validate_record_data(RecordType.PAUSED, {
            "pause_id": "p1", "kind": "question", "reason": "r", "options": ["stop"],
            "question_id": "q1", "message_id": "m1"})
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.PAUSED, {
                "pause_id": "p1", "kind": "race", "reason": "r", "options": ["stop"]})
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.PAUSED, {
                "pause_id": "p1", "kind": "message", "reason": "r", "options": ["stop"],
                "message_id": "m1"})
        validate_record_data(RecordType.PAUSED, {"pause_id": "p1", "kind": "message",
                                                 "reason": "r", "options": ["stop"]})


class MessageLoopTestCase(LoopTestCase):
    def send(self, text, member=None, level=None):
        return self.engine.send_message(text, member, level)

    def start_direct(self, request="@cat 看看这个项目", member="cat", level=Level.READ, **kw):
        self.engine = Engine.start(self.runs_dir, request, team(**kw), self.adapters(),
                                   self.workdir, run_id="run-1", fsync=False,
                                   on_record=self.seen.append, workspace=NoSnapshots(),
                                   direct=Target(member, level))
        return self.engine

    def started(self):
        """(assignment id, member, purpose, message) of every assignment, in order."""
        return [(r.data["assignment_id"], r.data["member"], r.data.get("purpose", "work"),
                 r.data.get("message")) for r in self.records("assignment_started")]


class PlainMessageTest(MessageLoopTestCase):
    def test_a_message_during_an_assignment_reaches_the_dispatcher_and_members(self):
        sent = []
        self.members["cat"].actions.append(lambda turn: sent.append(self.send("请用英文输出")))
        self.start(assign("cat"), assign("ann", brief="write it"), finish())
        status = self.engine.advance()
        self.assertEqual(status, "finished")
        self.assertEqual(sent[0].id, "m1")
        self.assertEqual(sent[0].status, "noted")
        prompts = self.dispatcher.prompts
        # Not in the first prompt (sent later), in the second as new, and in
        # the third only in the record.
        self.assertNotIn("Messages from the user", prompts[0])
        self.assertIn("## New messages since your last decision\n- m1: 请用英文输出", prompts[1])
        self.assertIn("The user wrote to you (message m1):\n请用英文输出", prompts[1])
        self.assertIn("## New messages since your last decision\n- none", prompts[2])
        # The member after it gets it in its brief.
        brief = self.members["ann"].turns[0].brief
        self.assertIn("## Messages the user wrote during the run (in order)\n- 请用英文输出",
                      brief)
        self.assertNotIn("Messages the user wrote", self.members["cat"].turns[0].brief)
        # The running member was not interrupted.
        self.assertEqual([a.status for a in self.engine.state.work()], ["ok", "ok"])
        self.assert_replays()

    def test_runs_without_messages_keep_their_prompts(self):
        self.start(assign("cat"), finish())
        self.engine.advance()
        for prompt in self.dispatcher.prompts:
            self.assertNotIn("Messages from the user", prompt)
            self.assertNotIn("New messages", prompt)
        self.assertNotIn("Messages the user wrote", self.members["cat"].turns[0].brief)
        self.assertEqual(self.engine.state.messages, [])
        self.assertFalse(self.engine.state.direct_only)
        self.assertEqual(self.records("user_message"), [])

    def test_a_message_during_a_pause_leaves_the_pause_as_it_was(self):
        self.start(ask(), finish())
        self.assertEqual(self.engine.advance(), "waiting")
        before = self.engine.state.pending
        self.send("顺便说一句：先别改 README")
        self.assertEqual(self.engine.state.pending, before)
        self.assertFalse(self.engine.can_advance())
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(len(self.dispatcher.prompts), 1)
        self.engine.answer("q1", "中文")
        self.engine.reply("continue")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertIn("- m1: 顺便说一句：先别改 README", self.dispatcher.prompts[1])
        self.assert_replays()

    def test_a_finish_decided_before_a_message_is_decided_again(self):
        def finish_after_message(prompt):
            self.send("等等，还要加一个测试")
            return finish("done")
        self.start(finish_after_message, finish("now really done"))
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.guards(), [("finish_check", "reject")])
        self.assertIn("m1", self.records("guard")[0].data["reason"])
        self.assertIn("- m1: 等等，还要加一个测试", self.dispatcher.prompts[1])
        self.assertEqual(self.engine.state.end["say"], "now really done")
        self.assert_replays()

    def test_refusals_write_nothing(self):
        self.start(ask())
        self.engine.advance()
        count = len(self.engine.records)
        # "@lead" names the dispatcher's member; its tool here
        # enforces only chat and read, so edit is refused like for anyone.
        for text, kw in (("", {}), ("@lead hi", {"level": "edit"}), ("@zed hi", {}),
                         ("hi @bob", {}),
                         ("@cat x", {"level": "edit"}), ("x" * (MAX_MESSAGE_CHARS + 1), {})):
            with self.subTest(text=text[:20]):
                with self.assertRaises(MessageError):
                    self.engine.send_message(text, **kw)
        with self.assertRaises(MessageError):
            self.engine.send_message("hi", mode="race")
        self.assertEqual(len(self.engine.records), count)
        self.engine.reply("stop")
        with self.assertRaises(EngineError):
            self.send("too late")
        self.assertEqual(len(self.engine.records), count + 1)
        self.assertFalse(self.engine.can_advance())


class DirectAssignmentTest(MessageLoopTestCase):
    def test_at_each_level_with_its_guards(self):
        self.start(ask(), finish(), write_approval="first")
        self.assertEqual(self.engine.advance(), "waiting")
        question = self.engine.state.pending.id
        # read: starts at once, the question pause stays.
        self.send("@cat 看看 README")
        self.assertTrue(self.engine.can_advance())
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.id, question)
        a = self.engine.state.assignments["a2"]
        self.assertEqual((a.member, a.level, a.source, a.message, a.purpose),
                         ("cat", Level.READ, "user", "m1", "work"))
        self.assertIsNone(a.turn.get("role"))
        self.assertFalse(a.checks)
        self.assertEqual(a.decision, {"action": "assign", "to": "cat", "brief": "@cat 看看 README",
                                      "level": "read"})
        brief = self.members["cat"].turns[0].brief
        self.assertIn("## The user's message to you\n@cat 看看 README", brief)
        self.assertIn("## The user's request\n写一个统计字数的小工具", brief)
        self.assertIn("## Questions the user has not answered yet", brief)
        self.assertIn("The user wrote to you directly", brief)
        # edit while a pause waits: queued behind the pause.
        self.send("@bob 改一下", level="edit")
        self.assertFalse(self.engine.can_advance())
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.message("m2").status, "queued")
        self.engine.answer("q1", "中文")
        self.engine.reply("continue")
        # Now its own guard: the first write needs approval.
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.rule, pause.message_id), ("write_approval", "m2"))
        self.assertEqual(pause.options, ["approve", "back", "stop"])
        self.engine.reply("approve")
        # run: ann, after bob; then the dispatcher finishes but must first
        # see the review problem (finish_check pause) - approve it.
        self.send("@ann 跑一下测试", level="run")
        status = self.engine.advance()
        self.assertEqual(status, "waiting")
        self.assertEqual(self.engine.state.pending.rule, "finish_check")
        self.engine.reply("approve")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual([(m, msg) for _, m, p, msg in self.started() if p == "work"],
                         [("cat", "m1"), ("bob", "m2"), ("ann", "m3")])
        self.assertEqual(self.engine.state.assignments["a4"].level, Level.RUN)
        self.assertTrue(self.engine.state.write_approved)
        # The dispatcher saw what the user did.
        prompt = self.dispatcher.prompts[-1]
        self.assertIn("a3 started: bob at level edit, assigned by the user (message m2)", prompt)
        self.assertIn("m2, a direct assignment of bob at level edit (carried out as a3)", prompt)
        self.assert_replays()

    def test_a_read_message_waits_while_the_run_waits_on_a_budget_pause(self):
        # DESIGN section 19, item 6: the budget guard
        # governs every assignment, so a read-only "@name" sent while the run
        # waits on a budget pause is queued until that pause is handled.
        self.start(assign("ann", brief="read it"), assign("ann", brief="read it again"),
                   finish(), max_steps=1)
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.rule, pause.message_id), ("budget", None))
        self.send("@cat 看看", level="read")
        self.assertFalse(self.engine.can_advance())
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.id, pause.id)
        self.assertEqual(self.engine.state.message("m1").status, "queued")
        self.engine.reply("raise", value=3)
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual([(m, msg) for _, m, p, msg in self.started() if p == "work"],
                         [("ann", None), ("cat", "m1"), ("ann", None)])
        self.assert_replays()

    def test_an_edit_message_waits_behind_the_dispatchers_pause(self):
        # The dispatcher wants ann to edit; that waits on write approval. The
        # user's own edit assignment of bob waits for that pause, then on its
        # own approval; "back" there drops only the message.
        self.start(assign("ann", level="edit", brief="write"), finish(), write_approval="every")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.rule, "write_approval")
        self.assertIsNone(self.engine.state.pending.message_id)
        self.send("@bob 先改测试", level="edit")
        self.assertFalse(self.engine.can_advance())
        self.engine.reply("back")  # the dispatcher's decision is dropped
        self.assertIsNone(self.engine.state.held)
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.rule, pause.message_id), ("write_approval", "m1"))
        self.engine.reply("back")
        self.assertEqual(self.engine.state.message("m1").status, "dropped")
        self.assertEqual(self.engine.advance(), "finished")
        self.assert_replays()

    def budget_run(self):
        """ann reads (step 1 of 1); during the dispatcher's next turn the user
        sends "@cat"; the dispatcher's next decision is held behind it."""
        def queue_during_dispatch(prompt):
            self.send("@cat 也看看")
            return assign("ann", brief="read it again")
        self.start(assign("ann", brief="read it"), queue_during_dispatch, finish(), max_steps=1)
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.rule, pause.message_id), ("budget", "m1"))
        self.assertEqual(pause.options, ["raise", "back", "stop"])
        return self.engine.state.held.decision

    def test_raise_at_a_message_pause_keeps_the_held_decision(self):
        held = self.budget_run()
        self.engine.reply("raise", value=3)
        self.assertEqual(self.engine.state.held.decision, held)
        self.assertEqual(self.engine.advance(), "finished")
        work = [(m, msg) for _, m, p, msg in self.started() if p == "work"]
        self.assertEqual(work, [("ann", None), ("cat", "m1"), ("ann", None)])
        self.assert_replays()

    def test_back_drops_the_message_and_keeps_the_held_decision(self):
        held = self.budget_run()
        self.engine.reply("back")
        self.assertEqual(self.engine.state.message("m1").status, "dropped")
        self.assertEqual(self.engine.state.held.decision, held)
        # The dispatcher's own decision now meets the same limit.
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertIsNone(self.engine.state.pending.message_id)
        self.engine.reply("raise", value=2)
        self.assertEqual(self.engine.advance(), "finished")
        work = [(m, msg) for _, m, p, msg in self.started() if p == "work"]
        self.assertEqual(work, [("ann", None), ("ann", None)])
        self.assert_replays()

    def test_an_open_question_holds_an_edit_message_until_answered(self):
        def during_turn(prompt):
            self.send("@bob 改文件", level="edit")
            return assign("cat")
        self.start(ask(), during_turn, finish(), write_approval="off")
        self.engine.advance()
        self.engine.reply("continue")  # the question stays open
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.rule, pause.message_id), ("unanswered_question", "m1"))
        self.assertEqual(pause.options, ["continue", "back", "stop"])
        self.engine.reply("continue")  # still open: the same check again
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.message_id, "m1")
        self.engine.answer("q1", "中文")
        self.engine.reply("continue")
        self.assertEqual(self.engine.advance(), "waiting")  # bob wrote; nobody reviewed
        self.assertEqual(self.engine.state.pending.rule, "finish_check")
        work = [(m, msg) for _, m, p, msg in self.started() if p == "work"]
        self.assertEqual(work, [("bob", "m1"), ("cat", None)])
        self.assert_replays()

    def test_a_guard_refusal_is_recorded_with_its_reason(self):
        # The message waits behind a running assignment; the engine stops
        # (a crash) and the run is resumed without cat's tool.
        def crash(turn):
            self.send("@cat 看看")
            raise KeyboardInterrupt
        self.members["ann"].actions.append(crash)
        self.start(assign("ann"), finish())
        with self.assertRaises(KeyboardInterrupt):
            self.engine.advance()
        self.assertEqual(self.engine.state.message("m1").status, "queued")
        del self.members["cat"]
        self.resume()
        self.assertEqual(self.engine.advance(), "finished")
        m = self.engine.state.message("m1")
        self.assertEqual(m.status, "refused")
        self.assertIn("no usable adapter", m.reason)
        guard = self.records("guard")[0].data
        self.assertEqual((guard["rule"], guard["outcome"], guard["message_id"]),
                         ("unknown_member", "reject", "m1"))
        self.assertEqual(self.engine.state.reject_streak, 0)
        self.assert_replays()


class QueueTest(MessageLoopTestCase):
    def test_queued_behind_a_running_assignment_and_run_at_the_next_step(self):
        self.members["ann"].actions.append(lambda turn: self.send("@cat 检查一下 ann 的结果"))
        self.start(assign("ann"), finish())
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.started(), [("a1", "lead", "dispatch", None),
                                          ("a2", "ann", "work", None),
                                          ("a3", "cat", "work", "m1"),
                                          ("a4", "lead", "dispatch", None)])
        self.assert_replays()

    def test_queued_during_the_dispatchers_turn_runs_before_its_decision(self):
        def decide(prompt):
            self.send("@cat 先看一眼")
            self.send("@ann 再看一眼")
            return assign("bob", brief="test it")
        self.start(decide, finish())
        self.assertEqual(self.engine.advance(), "finished")
        work = [(m, msg) for _, m, p, msg in self.started() if p == "work"]
        self.assertEqual(work, [("cat", "m1"), ("ann", "m2"), ("bob", None)])
        self.assert_replays()

    def test_resume_after_a_crash_runs_the_queued_message(self):
        def crash(turn):
            self.send("@cat 帮我看看")
            raise KeyboardInterrupt
        self.members["ann"].actions.append(crash)
        self.start(assign("ann"), finish())
        with self.assertRaises(KeyboardInterrupt):
            self.engine.advance()
        state = replay_file(self.engine.log.path)
        self.assertEqual([m.status for m in state.messages], ["queued"])
        self.resume()
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.engine.state.assignments["a2"].status, "error")
        self.assertEqual(self.engine.state.message("m1").assignment, "a3")
        self.assertEqual(self.engine.state.assignments["a3"].member, "cat")
        self.assert_replays()


class StartedByMessageTest(MessageLoopTestCase):
    def test_waits_for_the_next_message_without_calling_the_dispatcher(self):
        self.start_direct()
        first = self.records("run_started")[0].data
        self.assertEqual((first["to"], first["level"]), ("cat", "read"))
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.kind, pause.options, pause.reason),
                         ("message", ["stop"], WAITING_FOR_MESSAGE))
        self.assertEqual(self.dispatcher.prompts, [])
        brief = self.members["cat"].turns[0].brief
        self.assertNotIn("## The user's request", brief)
        self.assertIn("## The user's message to you\n@cat 看看这个项目", brief)
        # Another direct assignment: the pause ends, ann works, it waits again.
        self.send("@ann 也看看")
        self.assertIsNone(self.engine.state.pending)
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.kind, "message")
        self.assertEqual(self.engine.state.pending.id, "p2")
        self.assertEqual(self.dispatcher.prompts, [])
        self.assert_replays()
        # A message for the dispatcher: it takes over.
        self.dispatcher.add(finish("好了"))
        self.send("接下来你安排")
        self.assertFalse(self.engine.state.direct_only)
        self.assertEqual(self.engine.advance(), "finished")
        prompt = self.dispatcher.prompts[0]
        self.assertIn("The user started the run with a direct assignment of cat at level read "
                      "(message m1):\n@cat 看看这个项目", prompt)
        self.assertIn("- m3: 接下来你安排", prompt)
        self.assertIn("- m1, a direct assignment of cat at level read (carried out as a1)",
                      prompt)
        self.assert_replays()

    def test_stop_from_the_waiting_state_and_resume_keeps_waiting(self):
        self.start_direct()
        self.engine.advance()
        self.resume()
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.kind, "message")
        self.assertEqual(self.engine.state.pauses, 1)
        self.engine.stop("enough")
        self.assertEqual(self.engine.state.status, "stopped")
        self.assert_replays()

    def test_a_refused_first_message_still_waits(self):
        self.members["cat"].levels = (Level.CHAT,)
        with self.assertRaises(EngineError):
            self.start_direct()
        self.assertFalse(os.path.exists(self.runs_dir))
        self.members["cat"].levels = tuple(Level)
        self.start_direct(request="@bob 改一下", member="bob", level=Level.EDIT,
                          write_approval="first")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual((self.engine.state.pending.rule, self.engine.state.pending.message_id),
                         ("write_approval", "m1"))
        self.engine.reply("back")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.kind, "message")
        self.assertEqual(self.engine.state.message("m1").status, "dropped")
        self.assert_replays()

    def test_start_checks_the_direct_target_before_writing(self):
        # lead's tool enforces only chat and read in these tests.
        for request, member, level in (("@lead hi", "lead", Level.EDIT),
                                       ("@cat x", "cat", Level.EDIT),
                                       ("@cat and @ann", "cat", Level.READ)):
            with self.subTest(request=request):
                with self.assertRaises(EngineError):
                    self.start_direct(request=request, member=member, level=level)
        self.assertFalse(os.path.exists(self.runs_dir))


class DispatcherMemberTest(MessageLoopTestCase):
    """"@<the dispatcher's member>": the user's direct
    assignment of that member, exactly like "@name" for any other member:
    its own ceiling, the same guards, write approval as for anyone, and
    never ``self_assign`` (that is only for decisions of the dispatcher).
    lead's tool (the scripted dispatcher) can work at every level here; its
    work turns take the next reply of the script, like its own turns."""

    def setUp(self) -> None:
        super().setUp()
        self.dispatcher.levels = tuple(Level)

    def test_read_and_write_as_a_direct_assignment_never_self_assign(self):
        self.start(ask(), "lead read README: fine", "lead changed README", finish(),
                   write_approval="first")
        self.assertEqual(self.engine.advance(), "waiting")
        question = self.engine.state.pending.id
        # read: starts at once while the question waits, like "@cat".
        sent = self.send("@lead 看看 README")
        self.assertEqual((sent.to, sent.level), ("lead", "read"))
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.id, question)
        a2 = self.engine.state.assignments["a2"]
        self.assertEqual((a2.member, a2.level, a2.source, a2.message, a2.purpose),
                         ("lead", Level.READ, "user", "m1", "work"))
        self.assertIn("The user wrote to you directly", self.dispatcher.prompts[1])
        # edit: waits for the question, then the first-write approval as for
        # any member, and no self_assign pause.
        self.send("@lead 改一下 README", level="edit")
        self.engine.answer("q1", "中文")
        self.engine.reply("continue")
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.rule, pause.message_id, pause.options),
                         ("write_approval", "m2", ["approve", "back", "stop"]))
        self.engine.reply("approve")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.rule, "finish_check")  # nobody reviewed it
        self.engine.reply("approve")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertNotIn("self_assign", [rule for rule, _ in self.guards()])
        self.assertFalse(self.engine.state.self_assign_approved)
        work = [(a.member, a.level, a.message) for a in self.engine.state.work()]
        self.assertEqual(work, [("lead", Level.READ, "m1"), ("lead", Level.EDIT, "m2")])
        # Each turn of lead's tool, its own dispatcher turns and its work as a
        # member, is a fresh session: nothing is resumed, nothing shared.
        turns = self.dispatcher.turns
        self.assertEqual([t.role for t in turns], ["dispatcher", None, None, "dispatcher"])
        self.assertTrue(all(t.resume_session is None for t in turns))
        sessions = [a.session_id for a in self.engine.state.assignments.values()]
        self.assertEqual(len(set(sessions)), len(sessions))
        # The dispatcher's record reads like any member's direct assignment.
        prompt = self.dispatcher.prompts[-1]
        self.assertIn("The user assigned lead directly at level edit (message m2)", prompt)
        self.assertIn("a3 started: lead at level edit, assigned by the user (message m2)", prompt)
        self.assertIn("a3 by lead finished.", prompt)
        self.assertIn("m2, a direct assignment of lead at level edit (carried out as a3)", prompt)
        self.assertIn("The user may also name you this way (@lead)", prompt)
        # Its work counts as steps of the member, its own turns as dispatcher turns.
        purposes = [(a.member, a.purpose) for a in self.engine.state.assignments.values()]
        self.assertEqual(purposes, [("lead", "dispatch"), ("lead", "work"), ("lead", "work"),
                                    ("lead", "dispatch")])
        from crewdesk.server import cost_summary
        cost = cost_summary(self.engine.state)
        self.assertEqual([(r["member"], r["purpose"], r["turns"]) for r in cost["rows"]
                          if r["member"] == "lead"], [("lead", "work", 2), ("lead", "dispatch", 2)])
        self.assertEqual(cost["limits"]["max_steps"]["used"], 2)
        self.assertEqual(cost["limits"]["max_dispatcher_turns"]["used"], 2)
        self.assert_replays()

    def test_write_approval_off_runs_it_at_once(self):
        self.start(finish(), write_approval="off")
        self.dispatcher.replies.insert(0, "lead edited it")
        self.send("@lead 改一下", level="run")
        self.dispatcher.add(finish())
        self.assertEqual(self.engine.advance(), "waiting")  # finish_check: not reviewed
        self.assertEqual(self.guards()[-1], ("finish_check", "pause"))
        self.assertEqual([r for r, _ in self.guards()], ["finish_check"])
        self.assertEqual(self.engine.state.work()[0].level, Level.RUN)
        self.assert_replays()

    def test_a_run_can_start_with_it(self):
        self.dispatcher.add("lead looked")
        self.start_direct(request="@lead 先看看项目", member="lead", level=Level.READ)
        first = self.records("run_started")[0].data
        self.assertEqual((first["to"], first["level"]), ("lead", "read"))
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.kind, "message")
        # lead worked as a member; the dispatcher was not called.
        self.assertEqual([t.role for t in self.dispatcher.turns], [None])
        self.assertNotIn("dispatcher of a team", self.dispatcher.prompts[0])
        self.assertIn("## The user's message to you\n@lead 先看看项目", self.dispatcher.prompts[0])
        self.assert_replays()

    def test_a_mode_message_starting_with_it_is_refused(self):
        self.start(ask())
        self.engine.advance()
        count = len(self.engine.records)
        for mode, kw in (("race", {"members": ["ann", "bob"], "level": "read"}),
                         ("debate", {"members": ["ann", "bob"]}), ("split", {})):
            with self.subTest(mode=mode):
                with self.assertRaises(MessageError) as cm:
                    self.engine.send_message("@lead 一起做", mode=mode, **kw)
                self.assertEqual(cm.exception.code, "mode_with_name")
        # It still cannot debate (the dispatcher judges): the same refusal.
        with self.assertRaises(MessageError) as cm:
            self.engine.send_message("辩一下", mode="debate", members=["ann", "lead"])
        self.assertEqual(cm.exception.code, "dispatcher")
        self.assertEqual(str(cm.exception), "lead is the dispatcher; it cannot be a debater (it "
                                            "judges the debate). Nothing was sent.")
        self.assertEqual(len(self.engine.records), count)


class TerminalTest(MessageLoopTestCase):
    """``crewdesk show`` lines and ``crewdesk resume`` at "waiting for your
    next message" (no messages are typed in the terminal)."""

    def console(self, answers):
        import io
        from crewdesk.cli import Console
        out = io.StringIO()
        feed = list(answers)

        def ask(prompt):
            if not feed:
                raise EOFError
            return feed.pop(0)
        return Console(out, ask), out

    def test_show_lines(self):
        from crewdesk.engine.prompts import describe_record
        self.start_direct()
        self.engine.advance()
        self.send("@ann 也看看", level="read")
        self.send("你来安排")
        lines = [describe_record(r, self.engine.state).get("what") for r in self.engine.records]
        self.assertIn("request (m1, assigned to cat at level read): @cat 看看这个项目", lines)
        self.assertIn("a1 cat starts at level read, assigned by you (m1)", lines)
        self.assertIn("message m2 to ann (level read): @ann 也看看", lines)
        self.assertIn("message m3: 你来安排", lines)

    def test_resume_at_the_waiting_state_leaves_it_or_stops(self):
        from crewdesk.cli import EXIT_STOPPED, EXIT_WAITING, drive
        self.start_direct()
        console, out = self.console([""])
        self.assertEqual(drive(console, self.engine), EXIT_WAITING)
        self.assertIn("Messages are sent from the run's page", out.getvalue())
        self.assertEqual(self.engine.state.pending.kind, "message")
        console, out = self.console(["something else"])
        self.assertEqual(drive(console, self.resume()), EXIT_WAITING)
        console, out = self.console(["stop"])
        self.assertEqual(drive(console, self.resume()), EXIT_STOPPED)
        self.assertEqual(self.engine.state.status, "stopped")
        self.assert_replays()


class OldLogsTest(unittest.TestCase):
    def test_records_written_before_messages_replay_as_before(self):
        lines = [
            {"seq": 1, "ts": "2026-12-01T00:00:00.000+00:00", "type": "run_started",
             "source": "user", "data": {"run_id": "old", "request": "@ann 这是旧的请求"}},
        ]
        records = [LogRecord.from_json(obj) for obj in lines]
        state = replay(records)
        self.assertEqual(state.messages, [])
        self.assertFalse(state.direct_only)
        self.assertEqual(state.request, "@ann 这是旧的请求")


if __name__ == "__main__":
    unittest.main()
