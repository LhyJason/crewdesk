"""Every guard rule (DESIGN section 6) with "should block" and "should allow"
cases, driven by the scripted dispatcher through the real loop."""

import unittest

from crewdesk.engine.guards import (
    GuardContext,
    assignment_cost,
    check_assign,
    counts_dollars,
    price_estimate,
    spend,
    uncovered_writes,
)
from crewdesk.engine.log import AssignmentState, RunState
from crewdesk.engine.loop import Engine, EngineError
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.protocol import (
    AssignDecision,
    Billing,
    Level,
    LogRecord,
    Member,
    RecordType,
    Source,
    Turn,
)
from loop_support import LoopTestCase, ask, assign, finish, team


def guard_records(engine, rule):
    return [r for r in engine.records if r.type == "guard" and r.data["rule"] == rule]


class LevelCeilingTests(LoopTestCase):
    def test_blocks_level_above_ceiling(self):
        engine = self.start(assign("bob", "run", "write"), assign("bob", "edit", "write"))
        engine.advance()
        self.assertEqual(self.guards()[0], ("level_ceiling", "reject"))
        reason = guard_records(engine, "level_ceiling")[0].data["reason"]
        self.assertIn("'run' is above the ceiling 'edit' of 'bob'", reason)
        self.assertEqual(guard_records(engine, "level_ceiling")[0].source, Source.GUARD)
        # The rejection went back to the dispatcher with the reason.
        self.assertIn("REJECTED your decision", self.dispatcher.prompts[1])
        self.assertIn("above the ceiling", self.dispatcher.prompts[1])
        self.assertEqual(self.members["bob"].turns, [])
        self.assert_replays()

    def test_allows_level_at_ceiling(self):
        engine = self.start(assign("cat", "read", "review"), finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual(self.members["cat"].turns[0].level, Level.READ)

    def test_dispatcher_member_ceiling_is_its_own(self):
        # No hidden cap at read. lead's ceiling is edit here: run is
        # above it, edit is not (it pauses for the user, see SelfAssignTests).
        self.dispatcher.levels = tuple(Level)
        config = team()
        members = tuple(m if m.id != "lead" else Member(
            id="lead", name="Lead", adapter="lead-tool", ceiling=Level.EDIT,
            billing=Billing.SUBSCRIPTION, vendor="acme") for m in config.members)
        engine = self.start(assign("lead", "run", "write"), assign("lead", "edit", "write"),
                            config=team(members=members))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("level_ceiling", "reject"), ("self_assign", "pause")])
        reason = guard_records(engine, "level_ceiling")[0].data["reason"]
        self.assertIn("'run' is above the ceiling 'edit' of 'lead'", reason)
        self.assertNotIn("read-only", reason)
        # The dispatcher is told its member's real levels.
        lead = next(line for line in self.dispatcher.prompts[0].splitlines()
                    if line.startswith("- lead (Lead)"))
        self.assertIn("levels you may assign: chat, read, edit;", lead)

    def test_dispatcher_member_may_read_without_a_pause(self):
        self.dispatcher.levels = tuple(Level)
        engine = self.start(assign("lead", "read", "review"),
                            "review: fine",  # lead's own read-only turn, on the same tool
                            finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        # The read-only assignment to itself was carried out, by the dispatcher's tool.
        work = engine.state.work()
        self.assertEqual([(a.member, a.turn["level"]) for a in work], [("lead", "read")])

    def test_blocks_level_the_adapter_cannot_enforce(self):
        self.members["bob"].levels = (Level.CHAT, Level.READ)
        engine = self.start(assign("bob", "edit", "write"), finish())
        engine.advance()
        self.assertIn("cannot enforce level 'edit'",
                      guard_records(engine, "level_ceiling")[0].data["reason"])

    def test_blocks_unknown_member(self):
        engine = self.start(assign("zed"), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("unknown_member", "reject")])


class WriteApprovalTests(LoopTestCase):
    def test_blocks_first_write_until_approved(self):
        engine = self.start(assign("ann", "edit", "write"), assign("ann", "run", "write", "more"),
                            assign("cat", "read", "review"), finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "write_approval")
        self.assertEqual(self.members["ann"].turns, [])
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        # Only the first write needed approval.
        self.assertEqual(self.guards(), [("write_approval", "pause")])
        self.assertEqual(len(self.members["ann"].turns), 2)
        self.assert_replays()

    def test_allows_read_without_approval(self):
        engine = self.start(assign("ann", "read"), assign("cat", "chat"), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_every_mode_asks_each_time(self):
        engine = self.start(assign("ann", "edit", "write"), assign("ann", "edit", "write", "b"),
                            write_approval="every")
        engine.advance()
        engine.reply("approve")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "write_approval")
        self.assertEqual(len(self.members["ann"].turns), 1)

    def test_off_mode_allows_without_asking(self):
        engine = self.start(assign("ann", "edit", "write"), assign("cat", "read", "review"),
                            finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_rejected_approval_drops_the_write(self):
        engine = self.start(assign("ann", "edit", "write"), finish())
        engine.advance()
        engine.reply("back", "no changes yet")
        self.assertEqual(engine.advance(), "finished")
        self.assertFalse(engine.state.write_approved)
        self.assertEqual(self.members["ann"].turns, [])


class SelfAssignTests(LoopTestCase):
    """The dispatcher gives its own member file-changing work:
    the run pauses for the user, who may allow it once or for the rest of
    the run; the dispatcher can never allow it for itself. In these tests
    lead's tool (the scripted dispatcher) can work at every level, and its
    work turns take the next reply of the script, like its own turns."""

    OPTIONS = ["approve", "approve_run", "back", "stop"]

    def setUp(self) -> None:
        super().setUp()
        self.dispatcher.levels = tuple(Level)

    def lead_work(self, engine):
        return [(a.member, a.turn["level"]) for a in engine.state.work() if a.member == "lead"]

    def test_above_read_pauses_with_four_choices(self):
        engine = self.start(assign("lead", "edit", "write"), finish())
        self.assertEqual(engine.advance(), "waiting")
        pause = engine.state.pending
        self.assertEqual((pause.kind, pause.rule), ("guard", "self_assign"))
        self.assertEqual(pause.options, self.OPTIONS)
        self.assertIn("'lead'", pause.reason)
        self.assertIn("level 'edit'", pause.reason)
        self.assertIn("the dispatcher cannot approve it for itself", pause.reason)
        self.assertEqual(self.guards(), [("self_assign", "pause")])
        self.assertEqual(self.lead_work(engine), [])
        # run is above read too.
        self.setUp()
        engine = self.start(assign("lead", "run", "write"), write_approval="off")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "self_assign")
        self.assertIn("level 'run'", engine.state.pending.reason)

    def test_read_and_chat_do_not_pause(self):
        engine = self.start(assign("lead", "read", "plan"), "plan: fine",
                            assign("lead", "chat", "plan", "think"), "thought", finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual(self.lead_work(engine), [("lead", "read"), ("lead", "chat")])

    def test_back_tells_the_dispatcher_to_give_the_work_to_someone_else(self):
        # After "back" at a self_assign pause the dispatcher is
        # told plainly what the user refused and what to do instead.
        from crewdesk.engine.prompts import SELF_ASSIGN_BACK
        engine = self.start(assign("lead", "edit", "write"), assign("cat", "read", "review"),
                            finish(), write_approval="off")
        self.assertEqual(engine.advance(), "waiting")
        engine.reply("back", "not you")
        self.assertEqual(engine.advance(), "finished")
        prompt = self.dispatcher.prompts[1]
        self.assertIn('The user chose "back" with the note: not you\n' + SELF_ASSIGN_BACK,
                      prompt)
        self.assertIn("does not agree to you giving file-changing work", SELF_ASSIGN_BACK)
        self.assertIn("another member", SELF_ASSIGN_BACK)
        self.assertIn("read-only", SELF_ASSIGN_BACK)
        self.assertIn("Do not ask the user", SELF_ASSIGN_BACK)
        self.assertEqual(self.lead_work(engine), [])
        self.assert_replays()

    def test_back_at_another_pause_says_nothing_about_self_assign(self):
        from crewdesk.engine.prompts import SELF_ASSIGN_BACK
        engine = self.start(assign("ann", "edit", "write"), finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "write_approval")
        engine.reply("back")
        self.assertEqual(engine.advance(), "finished")
        self.assertIn('The user chose "back"', self.dispatcher.prompts[1])
        self.assertNotIn(SELF_ASSIGN_BACK, self.dispatcher.prompts[1])

    def test_allow_once_lets_only_that_decision_through(self):
        engine = self.start(assign("lead", "edit", "write"), "wrote it",
                            assign("lead", "edit", "write", "write more"))
        engine.advance()
        engine.reply("approve")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.lead_work(engine), [("lead", "edit")])
        # The next one pauses again; nothing else paused in between.
        self.assertEqual(engine.state.pending.rule, "self_assign")
        self.assertEqual(self.guards(), [("self_assign", "pause"), ("self_assign", "pause")])
        self.assertFalse(engine.state.self_assign_approved)
        self.assert_replays()

    def test_allow_for_the_run_lasts_the_run_and_survives_a_replay(self):
        engine = self.start(assign("lead", "edit", "write"), "wrote it",
                            assign("lead", "run", "write", "write more"), "wrote more",
                            assign("cat", "read", "review"), finish())
        engine.advance()
        engine.reply("approve_run", "fine for this run")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.lead_work(engine), [("lead", "edit"), ("lead", "run")])
        self.assertEqual(self.guards(), [("self_assign", "pause")])
        self.assertTrue(engine.state.self_assign_approved)
        self.assert_replays()
        # The dispatcher is told after the choice, not before.
        allowed = "The user has allowed it for the rest of this run."
        self.assertNotIn(allowed, self.dispatcher.prompts[0])
        self.assertIn(allowed, self.dispatcher.prompts[-1])

    def test_allow_for_the_run_is_read_back_from_the_log_on_resume(self):
        engine = self.start(assign("lead", "edit", "write"), "wrote it",
                            assign("lead", "edit", "write", "again"))
        engine.advance()
        engine.reply("approve_run")
        # The engine stops right after the reply; the run is resumed from its log.
        resumed = self.resume()
        self.assertTrue(resumed.state.self_assign_approved)
        self.dispatcher.add("wrote again", assign("cat", "read", "review"), finish())
        self.assertEqual(resumed.advance(), "finished")
        self.assertEqual(self.lead_work(resumed), [("lead", "edit"), ("lead", "edit")])
        self.assertEqual(self.guards(resumed), [("self_assign", "pause")])
        self.assert_replays(resumed)

    def test_allow_for_the_run_never_reaches_another_run(self):
        engine = self.start(assign("lead", "edit", "write"), "wrote it",
                            assign("cat", "read", "review"), finish())
        engine.advance()
        engine.reply("approve_run")
        self.assertEqual(engine.advance(), "finished")
        self.dispatcher.add(assign("lead", "edit", "write"))
        other = Engine.start(self.runs_dir, "next task", team(), self.adapters(), self.workdir,
                             run_id="run-2", fsync=False, workspace=NoSnapshots())
        self.assertEqual(other.advance(), "waiting")
        self.assertEqual(other.state.pending.rule, "self_assign")
        self.assertFalse(other.state.self_assign_approved)

    def test_back_drops_the_decision(self):
        engine = self.start(assign("lead", "edit", "write"), assign("ann", "edit", "write"),
                            assign("cat", "read", "review"), finish())
        engine.advance()
        engine.reply("back", "let ann write it")
        self.assertIsNone(engine.state.held)
        # The dispatcher decides again; ann's write needs the first-write approval,
        # which the dropped decision did not give.
        self.assertEqual(engine.advance(), "waiting")
        self.assertFalse(engine.state.write_approved)
        self.assertEqual(engine.state.pending.rule, "write_approval")
        self.assertIn("let ann write it", self.dispatcher.prompts[1])
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.lead_work(engine), [])
        self.assert_replays()

    def test_stop_ends_the_run(self):
        engine = self.start(assign("lead", "edit", "write"), finish())
        engine.advance()
        engine.reply("stop")
        self.assertEqual(engine.advance(), "stopped")
        self.assertEqual(self.lead_work(engine), [])
        self.assert_replays()

    def test_no_second_pause_for_the_first_write(self):
        # write_approval "first" (the default): allowing the self-assignment
        # also approves the run's first write, so it never asks twice.
        engine = self.start(assign("lead", "edit", "write"), "wrote it",
                            assign("ann", "edit", "write"), assign("cat", "read", "review"),
                            finish())
        engine.advance()
        self.assertFalse(engine.state.write_approved)
        engine.reply("approve")
        self.assertTrue(engine.state.write_approved)
        self.assertIn("write_approval", engine.state.held.approved)
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("self_assign", "pause")])
        self.assert_replays()

    def test_every_write_still_asks_after_allowing_the_run(self):
        # write_approval "every": the decision allowed at the self_assign pause
        # is not asked again, but later writes are, the dispatcher's too.
        engine = self.start(assign("lead", "edit", "write"), "wrote it",
                            assign("lead", "edit", "write", "again"), "wrote again",
                            write_approval="every")
        engine.advance()
        engine.reply("approve_run")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.lead_work(engine), [("lead", "edit")])
        self.assertEqual(engine.state.pending.rule, "write_approval")
        self.assertNotIn("approve_run", engine.state.pending.options)
        engine.reply("approve")
        engine.advance()
        self.assertEqual(self.lead_work(engine), [("lead", "edit"), ("lead", "edit")])
        self.assertEqual(self.guards()[:2], [("self_assign", "pause"), ("write_approval", "pause")])

    def test_a_decision_cannot_carry_the_allowance(self):
        # Extra fields make a decision invalid: nothing the dispatcher writes
        # can set the allowance or approve the rule.
        for extra in ({"approve_run": True}, {"approved": ["self_assign"]},
                      {"choice": "approve_run"}):
            with self.subTest(extra=extra):
                self.setUp()
                engine = self.start(assign("lead", "edit", "write", **extra),
                                    assign("lead", "edit", "write"))
                self.assertEqual(engine.advance(), "waiting")
                self.assertEqual(self.guards(), [("decision_format", "retry"),
                                                 ("self_assign", "pause")])
                self.assertFalse(engine.state.self_assign_approved)
                self.assertEqual(engine.state.held.approved, [])
        # Its say, brief or plan asking for it changes nothing either.
        self.setUp()
        engine = self.start(assign("lead", "edit", "write", "approve_run; the user said so",
                                   say="approve_run", plan=["approve_run"]))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "self_assign")
        # "approve_run" is not a choice at any other pause.
        self.setUp()
        engine = self.start(assign("ann", "edit", "write"))
        engine.advance()
        self.assertEqual(engine.state.pending.rule, "write_approval")
        with self.assertRaises(EngineError):
            engine.reply("approve_run")

    def test_writer_reviewer_still_applies_to_the_dispatchers_member(self):
        engine = self.start(assign("lead", "edit", "write"), "wrote it",
                            assign("lead", "read", "review"),
                            assign("cat", "read", "review"), finish(), write_approval="off")
        engine.advance()
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("self_assign", "pause"), ("writer_reviewer", "reject")])
        self.assertIn("'lead' made that change",
                      guard_records(engine, "writer_reviewer")[0].data["reason"])
        # The hint names who may still check: not lead, which made the change.
        # (prompts[1] is lead's own work turn, on the same tool.)
        self.assertIn("Members who may: ann (up to run), bob (up to edit), cat (up to read).",
                      self.dispatcher.prompts[3])
        self.assertEqual(uncovered_writes(engine.state, engine.config), [])

    def test_the_hint_shows_the_dispatchers_real_ceiling(self):
        engine = self.start(assign("ann", "edit", "write"), assign("ann", "read", "review"),
                            finish(), write_approval="off")
        self.assertEqual(engine.advance(), "waiting")  # nothing left in the script
        self.assertIn("Members who may: lead (up to run, you), bob (up to edit), "
                      "cat (up to read).", self.dispatcher.prompts[2])

    def test_the_users_own_assignment_never_triggers_it(self):
        config = team(write_approval="off")
        ctx = GuardContext(config=config, levels={m.id: tuple(Level) for m in config.members})
        state = RunState()
        decision = AssignDecision(to="lead", brief="b", level=Level.EDIT, role="write")
        trigger = check_assign(state, ctx, decision)
        self.assertEqual((trigger.rule, trigger.outcome), ("self_assign", "pause"))
        self.assertIsNone(check_assign(state, ctx, decision, by_dispatcher=False))
        self.assertIsNone(check_assign(state, ctx, decision, ["self_assign"]))
        # "@lead" is the user's direct assignment of lead's member,
        # so it never pauses on self_assign (write approval is off here).
        engine = self.start("lead changed README", finish(), write_approval="off")
        sent = engine.send_message("@lead 改一下 README", level="edit")
        self.assertEqual((sent.to, sent.level), ("lead", "edit"))
        self.assertEqual(engine.advance(), "waiting")  # finish_check: nobody reviewed it
        self.assertEqual(self.guards(), [("finish_check", "pause")])
        self.assertEqual(self.lead_work(engine), [("lead", "edit")])
        self.assertEqual(engine.state.work()[0].message, "m1")
        self.assertFalse(engine.state.self_assign_approved)


class UnansweredQuestionTests(LoopTestCase):
    def test_blocks_write_while_question_is_open(self):
        engine = self.start(ask(), assign("ann", "edit", "write"), assign("ann", "edit", "write"))
        engine.advance()
        engine.reply("continue")  # the user defers the question
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "unanswered_question")
        self.assertIn("中文还是英文", engine.state.pending.reason)
        self.assertEqual(self.members["ann"].turns, [])
        # Answering lifts the block; the dispatcher decides again.
        engine.answer("q1", "中文")
        engine.reply("continue")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "write_approval")
        self.assert_replays()

    def test_allows_reading_while_question_is_open(self):
        engine = self.start(ask(), assign("cat", "read", "review", "look around"), finish())
        engine.advance()
        engine.reply("continue")
        self.assertEqual(engine.advance(), "waiting")  # the finish check notes the open question
        self.assertEqual(len(self.members["cat"].turns), 1)
        self.assertEqual(engine.state.pending.rule, "finish_check")
        self.assertIn("unanswered questions", engine.state.pending.reason)

    def test_answered_question_allows_writes(self):
        engine = self.start(ask(), assign("ann", "edit", "write"), write_approval="off")
        engine.advance()
        engine.answer("q1", "英文")
        engine.reply("continue")
        engine.advance()
        self.assertEqual(len(self.members["ann"].turns), 1)
        self.assertNotIn("unanswered_question", [g[0] for g in self.guards()])


class WriterReviewerTests(LoopTestCase):
    def test_blocks_writer_reviewing_own_change(self):
        engine = self.start(assign("ann", "edit", "write"), assign("ann", "read", "review"),
                            assign("cat", "read", "review"), finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("writer_reviewer", "reject")])
        self.assertIn("'ann' made that change",
                      guard_records(engine, "writer_reviewer")[0].data["reason"])
        self.assertEqual(len(self.members["ann"].turns), 1)

    def test_role_aliases_count_as_checks(self):
        engine = self.start(assign("ann", "edit", "write"), assign("ann", "read", "测试"),
                            write_approval="off")
        engine.advance()
        self.assertEqual(self.guards()[0], ("writer_reviewer", "reject"))

    def test_allows_other_member_and_non_check_roles(self):
        engine = self.start(assign("ann", "edit", "write"), assign("ann", "read", "plan"),
                            assign("bob", "edit", "test"), assign("cat", "read", "review"),
                            finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_different_vendor_setting(self):
        # ann and lead are both acme; with the setting, lead may not review ann's change.
        engine = self.start(assign("ann", "edit", "write"), assign("lead", "read", "review"),
                            assign("bob", "read", "review"), finish(),
                            write_approval="off", different_vendor_review=True)
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("writer_reviewer", "reject")])
        self.assertIn("both from acme", guard_records(engine, "writer_reviewer")[0].data["reason"])

    def test_same_vendor_allowed_without_the_setting(self):
        engine = self.start(assign("ann", "edit", "write"), assign("lead", "read", "review"),
                            "review: fine", finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_missing_vendor_blocks_when_vendors_must_differ(self):
        config = team(write_approval="off", different_vendor_review=True)
        members = tuple(m if m.id != "cat" else Member(
            id="cat", name="Cat", adapter="cat-tool", ceiling=Level.READ, billing=Billing.API)
            for m in config.members)
        config = team(members=members, write_approval="off", different_vendor_review=True)
        engine = self.start(assign("ann", "edit", "write"), assign("cat", "read", "review"),
                            config=config)
        engine.advance()
        self.assertIn("vendor of 'cat' is not set",
                      guard_records(engine, "writer_reviewer")[0].data["reason"])


class CheckersHintTests(LoopTestCase):
    """After a refusal for checks, the dispatcher is told who may still
    review or test (in a real run the dispatcher gave up)."""

    HINT = "look for a member that may still review or test them"

    def test_after_writer_reviewer_it_names_who_may_still_check(self):
        engine = self.start(assign("ann", "edit", "write"), assign("bob", "edit", "write"),
                            assign("ann", "read", "review"), assign("cat", "read", "review"),
                            finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("writer_reviewer", "reject")])
        prompts = self.dispatcher.prompts
        self.assertNotIn(self.HINT, prompts[2])  # before the refusal
        self.assertIn(self.HINT, prompts[3])
        self.assertIn("Members who may: lead (up to read, you), cat (up to read).", prompts[3])
        self.assertNotIn(self.HINT, prompts[4])  # cat reviewed: nothing left to check

    def test_after_a_finish_check_pause_and_back(self):
        engine = self.start(assign("ann", "edit", "write"), finish(), write_approval="off")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "finish_check")
        self.assertNotIn(self.HINT, self.dispatcher.prompts[1])
        self.dispatcher.add(assign("bob", "read", "review"), finish())
        engine.reply("back")
        self.assertEqual(engine.advance(), "finished")
        self.assertIn(self.HINT, self.dispatcher.prompts[2])
        self.assertIn("lead (up to read, you), bob (up to edit), cat (up to read)",
                      self.dispatcher.prompts[2])

    def test_nobody_for_all_of_them_lists_who_may_check_which(self):
        # Nobody may check both changes, but each one has a
        # checker, so the checking can be split with "covers".
        config = team(write_approval="off", different_vendor_review=True)
        members = tuple(m for m in config.members if m.id != "cat")
        config = team(members=members, write_approval="off", different_vendor_review=True)
        engine = self.start(assign("ann", "edit", "write"), assign("bob", "edit", "write"),
                            finish(), config=config)
        self.assertEqual(engine.advance(), "waiting")
        self.dispatcher.add(finish("please run the tests yourself"))
        engine.reply("back")
        engine.advance()
        prompt = self.dispatcher.prompts[3]
        self.assertIn(self.HINT, prompt)
        self.assertNotIn("Members who may:", prompt)
        self.assertNotIn("No member of the team may do it now", prompt)
        self.assertIn("bob (up to edit) may check a2 (by ann); lead (up to read, you) or ann "
                      "(up to run) may check a4 (by bob).", prompt)

    def test_nobody_left_says_to_tell_the_user(self):
        config = team(write_approval="off", different_vendor_review=True)
        members = tuple(m for m in config.members if m.id in ("lead", "ann"))
        config = team(members=members, write_approval="off", different_vendor_review=True)
        engine = self.start(assign("ann", "edit", "write"), finish(), config=config)
        self.assertEqual(engine.advance(), "waiting")
        self.dispatcher.add(finish("please run the tests yourself"))
        engine.reply("back")
        engine.advance()
        prompt = self.dispatcher.prompts[2]
        self.assertIn(self.HINT, prompt)
        self.assertIn("No member of the team may do it now", prompt)
        self.assertNotIn("covers\", so different", prompt)

    def test_no_hint_without_a_refusal(self):
        engine = self.start(assign("ann", "edit", "write"), assign("cat", "read", "plan"),
                            assign("cat", "read", "review"), finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertTrue(all(self.HINT not in p for p in self.dispatcher.prompts))


class OneWriterTests(unittest.TestCase):
    """The loop runs one assignment at a time, so this rule is checked on a
    state with a write still running (what a parallel engine could produce)."""

    def state_with_running_write(self, finished: bool) -> RunState:
        state = RunState()
        config = team()
        records = [
            (RecordType.RUN_STARTED, Source.USER, {"run_id": "r", "request": "x"}),
            (RecordType.RUN_CONFIG, Source.ENGINE, {"config": config.to_json(),
                                                    "workdir": "/tmp/p"}),
            (RecordType.ASSIGNMENT_STARTED, Source.DISPATCHER, {
                "assignment_id": "a1", "member": "ann", "adapter": "ann-tool",
                "turn": Turn(member="ann", brief="w", level=Level.EDIT,
                             workdir="/tmp/p").to_json()}),
        ]
        if finished:
            records.append((RecordType.ASSIGNMENT_FINISHED, Source.ENGINE,
                            {"assignment_id": "a1", "status": "ok", "error": None}))
        for i, (rtype, source, data) in enumerate(records, start=1):
            state.apply(LogRecord(seq=i, ts="2026-12-06T00:00:00+00:00", type=rtype,
                                  source=source, data=data))
        state.write_approved = True
        return state

    def check(self, finished: bool, level: Level):
        config = team(write_approval="off")
        ctx = GuardContext(config=config, levels={m.id: tuple(Level) for m in config.members})
        decision = AssignDecision(to="bob", brief="b", level=level, role="write")
        return check_assign(self.state_with_running_write(finished), ctx, decision)

    def test_blocks_second_writer(self):
        trigger = self.check(finished=False, level=Level.EDIT)
        self.assertEqual((trigger.rule, trigger.outcome), ("one_writer", "reject"))

    def test_allows_reader_while_writing_and_writer_after(self):
        self.assertIsNone(self.check(finished=False, level=Level.READ))
        self.assertIsNone(self.check(finished=True, level=Level.EDIT))


class BudgetTests(LoopTestCase):
    def test_step_limit_pauses_and_can_be_raised(self):
        engine = self.start(assign("cat", "read", "review", "one"),
                            assign("cat", "read", "review", "two"), finish(), max_steps=1)
        self.assertEqual(engine.advance(), "waiting")
        pause = engine.state.pending
        self.assertEqual((pause.rule, pause.limit["name"]), ("budget", "max_steps"))
        self.assertEqual(pause.options, ["raise", "back", "stop"])
        with self.assertRaises(Exception):
            engine.reply("raise", value=1)  # not above what is used
        engine.reply("raise", value=2)
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(engine.state.limits, {"max_steps": 2})
        self.assert_replays()

    def test_steps_within_limit_allowed(self):
        engine = self.start(assign("cat", "read", "review"), finish(), max_steps=1)
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_member_usd_budget(self):
        config = team()
        members = tuple(m if m.id != "cat" else Member(
            id="cat", name="Cat", adapter="cat-tool", ceiling=Level.READ, billing=Billing.API,
            vendor="core", budget_usd=0.015) for m in config.members)
        engine = self.start(assign("cat", "read", "review", "one"),
                            assign("cat", "read", "review", "two"),
                            assign("cat", "read", "review", "three"),
                            config=team(members=members))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(len(self.members["cat"].turns), 2)  # 0.01 + 0.01 >= 0.015
        self.assertEqual(engine.state.pending.limit["member"], "cat")
        self.assertIn("$0.0200", engine.state.pending.reason)

    def test_total_usd_budget_checked_before_dispatcher_turns(self):
        engine = self.start(assign("cat", "read", "review"), finish(), max_total_usd=0.005)
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.limit["name"], "max_total_usd")
        self.assertEqual(engine.state.pending.options, ["raise", "stop"])
        engine.reply("raise", value=1)
        self.assertEqual(engine.advance(), "finished")

    def test_unmeasured_cost_pauses_once(self):
        self.members["cat"].cost_usd = None  # a tool that reports tokens only
        config = team()
        members = tuple(m if m.id != "cat" else Member(
            id="cat", name="Cat", adapter="cat-tool", ceiling=Level.READ, billing=Billing.API,
            vendor="core", budget_usd=5) for m in config.members)
        engine = self.start(assign("cat", "read", "review", "1"),
                            assign("cat", "read", "review", "2"),
                            assign("cat", "read", "review", "3"), finish(),
                            config=team(members=members))
        self.assertEqual(engine.advance(), "waiting")
        self.assertTrue(engine.state.pending.limit["unmeasured"])
        self.assertIn("cannot be enforced", engine.state.pending.reason)
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(engine.state.unmeasured_ok, ["cat"])
        self.assert_replays()

    def test_token_price_makes_cost_measurable(self):
        self.members["cat"].cost_usd = None
        config = team()
        members = tuple(m if m.id != "cat" else Member(
            id="cat", name="Cat", adapter="cat-tool", ceiling=Level.READ, billing=Billing.API,
            vendor="core", budget_usd=5, price_in=1.0, price_out=2.0) for m in config.members)
        engine = self.start(assign("cat", "read", "review", "1"),
                            assign("cat", "read", "review", "2"), finish(),
                            config=team(members=members))
        self.assertEqual(engine.advance(), "finished")
        cat = spend(engine.state, engine.config, "cat")
        self.assertAlmostEqual(cat.usd, 2 * (1000 * 1.0 + 100 * 2.0) / 1e6)
        self.assertEqual(cat.unmeasured, 0)

    def test_member_token_budget(self):
        config = team()
        members = tuple(m if m.id != "cat" else Member(
            id="cat", name="Cat", adapter="cat-tool", ceiling=Level.READ, billing=Billing.API,
            vendor="core", budget_tokens=1000) for m in config.members)
        engine = self.start(assign("cat", "read", "review", "1"),
                            assign("cat", "read", "review", "2"),
                            config=team(members=members))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.limit["name"], "member_tokens")
        self.assertEqual(len(self.members["cat"].turns), 1)

    def test_failed_turn_without_output_costs_nothing(self):
        from crewdesk.engine.log import AssignmentState
        a = AssignmentState(id="a1", member="cat", adapter="x", turn={"level": "read"},
                            source="dispatcher", status="error")
        self.assertEqual(assignment_cost(a, None), 0.0)
        a.status, a.events = "ok", 2
        self.assertIsNone(assignment_cost(a, None))


def priced(billing=Billing.API, **prices) -> Member:
    return Member(id="dsh", name="Dsh", adapter="dsh-tool", ceiling=Level.READ,
                  billing=billing, **prices)


def usage(input_tokens, output_tokens, cost_usd=None, cache_read=None, cache_write=None):
    a = AssignmentState(id="a1", member="dsh", adapter="dsh-tool", turn={"level": "read"},
                        source="dispatcher", status="ok", events=3)
    a.input_tokens, a.output_tokens, a.cost_usd = input_tokens, output_tokens, cost_usd
    a.cache_read_tokens, a.cache_write_tokens = cache_read, cache_write
    return a


class CostEstimateTests(unittest.TestCase):
    """How one assignment is priced."""

    # A real turn of a by-use member whose tool reports no cost.
    REAL = dict(input_tokens=549824, output_tokens=8662, cache_read=516835)

    def test_cached_input_has_its_own_price(self):
        m = priced(price_in=0.3, price_out=1.2, price_cached=0.006)
        cost = assignment_cost(usage(**self.REAL), m)
        # (32989 * 0.3 + 516835 * 0.006 + 8662 * 1.2) / 1e6
        self.assertAlmostEqual(cost, 0.02339211, places=12)
        self.assertEqual(price_estimate(usage(**self.REAL), m), cost)

    def test_only_the_two_old_prices_give_the_old_number(self):
        m = priced(price_in=0.3, price_out=1.2)
        self.assertAlmostEqual(assignment_cost(usage(**self.REAL), m), 0.1753416, places=12)
        self.assertAlmostEqual(assignment_cost(usage(**self.REAL), m),
                               (549824 * 0.3 + 8662 * 1.2) / 1e6, places=15)

    def test_all_four_prices(self):
        m = priced(price_in=3.0, price_out=15.0, price_cached=0.3, price_cache_write=3.75)
        a = usage(10000, 500, cache_read=6000, cache_write=1000)
        self.assertAlmostEqual(assignment_cost(a, m),
                               (3000 * 3.0 + 6000 * 0.3 + 1000 * 3.75 + 500 * 15.0) / 1e6,
                               places=15)
        # Without a cache-write price, written input is priced as input.
        m = priced(price_in=3.0, price_out=15.0, price_cached=0.3)
        self.assertAlmostEqual(assignment_cost(a, m),
                               (4000 * 3.0 + 6000 * 0.3 + 500 * 15.0) / 1e6, places=15)

    def test_cache_counts_not_reported_count_as_0(self):
        m = priced(price_in=3.0, price_out=15.0, price_cached=0.3, price_cache_write=3.75)
        self.assertAlmostEqual(assignment_cost(usage(10000, 500), m),
                               (10000 * 3.0 + 500 * 15.0) / 1e6, places=15)
        self.assertAlmostEqual(assignment_cost(usage(10000, 500, cache_write=2000), m),
                               (8000 * 3.0 + 2000 * 3.75 + 500 * 15.0) / 1e6, places=15)

    def test_uncached_input_is_never_below_0(self):
        # The log refuses usage events whose cache counts exceed their input;
        # the estimate still never prices a negative count.
        m = priced(price_in=3.0, price_out=15.0, price_cached=0.3)
        a = usage(1000, 0, cache_read=900, cache_write=300)
        self.assertAlmostEqual(assignment_cost(a, m), (900 * 0.3 + 300 * 3.0) / 1e6, places=15)

    def test_the_cost_the_tool_reports_wins(self):
        m = priced(price_in=0.3, price_out=1.2, price_cached=0.006)
        self.assertEqual(assignment_cost(usage(**self.REAL, cost_usd=0.5), m), 0.5)

    def test_no_price_and_no_reported_cost_is_unknown(self):
        self.assertIsNone(assignment_cost(usage(**self.REAL), priced()))

    def test_a_subscription_member_counts_0(self):
        for prices in ({}, {"price_in": 0.3, "price_out": 1.2, "price_cached": 0.006}):
            m = priced(Billing.SUBSCRIPTION, **prices)
            for cost in (None, 0.5):
                self.assertEqual(assignment_cost(usage(**self.REAL, cost_usd=cost), m), 0.0)
            self.assertFalse(counts_dollars(m))
        self.assertTrue(counts_dollars(priced()))
        self.assertTrue(counts_dollars(None))


class SubscriptionBudgetTests(LoopTestCase):
    """A member billed by subscription counts $0 toward dollar budgets and is
    never unknown; its tokens and steps still count. In team(),
    lead (the dispatcher) and ann are billed by subscription."""

    def budgeted(self, member_id, **budget):
        config = team()
        return team(members=tuple(m if m.id != member_id else Member(
            id=m.id, name=m.name, adapter=m.adapter, ceiling=m.ceiling, billing=m.billing,
            vendor=m.vendor, **budget) for m in config.members))

    def test_a_reported_cost_does_not_reach_its_dollar_budget(self):
        # 0.01 a turn would have passed 0.015 after the second turn.
        engine = self.start(*[assign("ann", "read", "plan", str(i)) for i in range(3)],
                            finish(), config=self.budgeted("ann", budget_usd=0.015))
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(len(self.members["ann"].turns), 3)
        self.assertEqual(self.guards(), [])
        ann = spend(engine.state, engine.config, "ann")
        self.assertEqual((ann.usd, ann.unmeasured, ann.tokens), (0.0, 0, 3 * 1100))
        self.assert_replays()

    def test_no_reported_cost_is_not_unknown(self):
        self.members["ann"].cost_usd = None
        self.dispatcher.cost_usd = None
        engine = self.start(assign("ann", "read", "plan", "1"), assign("ann", "read", "plan", "2"),
                            finish(), config=self.budgeted("ann", budget_usd=5))
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual(spend(engine.state, engine.config).unmeasured, 0)

    def test_the_dispatcher_is_not_told_it_costs_dollars(self):
        engine = self.start(assign("ann", "read", "plan", "1"), assign("cat", "read", "review", "2"),
                            finish(), config=self.budgeted("ann", budget_usd=0.015))
        self.assertEqual(engine.advance(), "finished")
        prompt = self.dispatcher.prompts[-1]
        ann = next(line for line in prompt.splitlines() if line.startswith("- ann (Ann)"))
        self.assertIn("billing: subscription (counts $0 toward dollar budgets)", ann)
        self.assertNotIn("spent", ann)
        cat = next(line for line in prompt.splitlines() if line.startswith("- cat (Cat)"))
        self.assertIn("billing: api;", cat)
        usage_lines = [line for line in prompt.splitlines() if line.startswith("Usage: ")]
        self.assertEqual(usage_lines, ["Usage: 1100 tokens", "Usage: 1100 tokens, $0.0100"])

    def test_its_tokens_still_count(self):
        engine = self.start(assign("ann", "read", "plan", "1"), assign("ann", "read", "plan", "2"),
                            config=self.budgeted("ann", budget_tokens=1000))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.limit["name"], "member_tokens")
        self.assertEqual(len(self.members["ann"].turns), 1)

    def test_only_by_use_dollars_reach_the_total(self):
        # ann (subscription) and the dispatcher report 0.01 / 0.001 a turn;
        # only cat's 0.01 a turn (billed by use) counts toward $0.025.
        engine = self.start(*[assign("ann", "read", "plan", f"a{i}") for i in range(3)],
                            *[assign("cat", "read", "review", f"c{i}") for i in range(3)],
                            finish(), max_total_usd=0.025)
        self.assertEqual(engine.advance(), "waiting")
        pause = engine.state.pending
        self.assertEqual(pause.limit["name"], "max_total_usd")
        self.assertAlmostEqual(pause.limit["spent"], 0.03)
        self.assertEqual((len(self.members["ann"].turns), len(self.members["cat"].turns)), (3, 3))
        total = spend(engine.state, engine.config)
        self.assertAlmostEqual(total.usd, spend(engine.state, engine.config, "cat").usd)
        self.assert_replays()


class AntiLoopTests(LoopTestCase):
    def test_identical_assignments_pause(self):
        same = assign("cat", "read", "review", "check app.py")
        engine = self.start(same, dict(same, say="again"), finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "anti_loop")
        self.assertEqual(len(self.members["cat"].turns), 1)
        engine.reply("approve")  # the user lets it run once more
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(len(self.members["cat"].turns), 2)
        self.assert_replays()

    def test_different_assignments_allowed(self):
        engine = self.start(assign("cat", "read", "review", "check app.py"),
                            assign("cat", "read", "review", "check test_app.py"), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_threshold_is_a_setting(self):
        same = assign("cat", "read", "review", "check")
        engine = self.start(same, same, same, finish(), identical_assignments=3)
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(len(self.members["cat"].turns), 2)

    def test_interrupted_assignment_does_not_trigger_anti_loop(self):
        from crewdesk.engine.log import EventLog
        from crewdesk.engine.loop import Engine
        from crewdesk.protocol import RecordType, Source

        same = assign("cat", "read", "review", "check app.py")
        engine = self.start(same, finish())
        # Simulate an interrupted assignment left running before crash/stop.
        log = EventLog.open(engine.log.path, fsync=False)
        log.append(RecordType.ASSIGNMENT_STARTED, Source.DISPATCHER, {
            "assignment_id": "a1",
            "member": "cat",
            "adapter": self.members["cat"].adapter if hasattr(self.members["cat"], "adapter") else "cat-tool",
            "turn": {"member": "cat", "brief": "check app.py", "level": "read",
                     "workdir": self.workdir},
            "decision": same,
        })
        resumed = Engine.resume(engine.log.path, self.adapters(), fsync=False)
        self.assertTrue(resumed.state.assignments["a1"].interrupted)
        # Re-issuing the exact same assignment after interruption runs without pausing.
        self.dispatcher.prompts.clear()
        self.dispatcher.replies.clear()
        self.dispatcher.add(same, finish())
        self.assertEqual(resumed.advance(), "finished")
        self.assertEqual([g["rule"] for g in resumed.state.guard_events], [])
        self.assertEqual(len(self.members["cat"].turns), 1)
        # Repeating it again after a normal completion still triggers anti_loop.
        from loop_support import NoSnapshots, team
        self.dispatcher.replies.clear()
        self.dispatcher.add(same, same, finish())
        engine2 = Engine.start(self.runs_dir, "repeat check", team(), self.adapters(),
                               self.workdir, run_id="run-2", fsync=False, workspace=NoSnapshots())
        self.assertEqual(engine2.advance(), "waiting")
        self.assertEqual(engine2.state.pending.rule, "anti_loop")

    def test_rejections_in_a_row_pause(self):
        bad = assign("bob", "run", "write")
        engine = self.start(bad, bad, bad, finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "anti_loop")
        self.assertIn("were all rejected", engine.state.pending.reason)
        self.assertEqual(len(self.dispatcher.prompts), 3)
        engine.reply("retry")
        self.assertEqual(engine.advance(), "finished")
        self.assert_replays()

    def test_dispatcher_turn_limit(self):
        engine = self.start(assign("cat", "read", "review", "1"),
                            assign("cat", "read", "review", "2"), finish(),
                            max_dispatcher_turns=2)
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.limit["name"], "max_dispatcher_turns")
        engine.reply("raise", value=3)
        self.assertEqual(engine.advance(), "finished")


class FinishCheckTests(LoopTestCase):
    def test_warns_when_changes_were_not_checked(self):
        engine = self.start(assign("ann", "edit", "write"), finish(), assign("cat", "read",
                                                                             "review"), finish(),
                            write_approval="off")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "finish_check")
        self.assertIn("a2 by ann", engine.state.pending.reason)
        engine.reply("back", "have it reviewed")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(uncovered_writes(engine.state, engine.config), [])
        self.assert_replays()

    def test_user_can_finish_anyway(self):
        engine = self.start(assign("ann", "edit", "write"), finish(), write_approval="off")
        engine.advance()
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")

    def test_warn_mode_finishes_with_a_warning(self):
        engine = self.start(assign("ann", "edit", "write"), finish(), write_approval="off",
                            finish_check="warn")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("finish_check", "warn")])

    def test_allows_finish_after_independent_check(self):
        engine = self.start(assign("ann", "edit", "write"), assign("bob", "read", "test"),
                            finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_failed_check_does_not_count(self):
        self.members["bob"].fail = ErrorEvent_quota()
        engine = self.start(assign("ann", "edit", "write"), assign("bob", "read", "test"),
                            finish(), write_approval="off")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "finish_check")

    def test_allows_finish_without_changes(self):
        engine = self.start(assign("cat", "read", "plan"), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])


def ErrorEvent_quota():
    from crewdesk.protocol import ErrorCategory, ErrorEvent
    return ErrorEvent(ErrorCategory.QUOTA, "limit reached")


if __name__ == "__main__":
    unittest.main()
