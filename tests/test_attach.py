"""Attaching earlier results ("attach" in an assign decision): the engine puts
the complete final replies of the named assignments into the member's brief.

Covers the decision format, every rejection and the allow case, what the
member and the dispatcher see, the anti-loop key, and replay and resume.
"""

import unittest

from crewdesk.engine.decision import DecisionError, extract_decision
from crewdesk.engine.guards import check_assign
from crewdesk.engine.log import replay_file
from crewdesk.protocol import (
    AssignDecision,
    ErrorCategory,
    ErrorEvent,
    GuardSettings,
    Level,
    ProtocolError,
    RunConfig,
    decision_from_json,
)
from loop_support import LoopTestCase, assign, finish, team

PLAN = "PLAN-START " + "step; " * 2000 + " PLAN-END"  # far above max_result_chars
CRITIQUE = "CRITIQUE: the plan misses empty files."


def attach_reasons(engine):
    return [r.data["reason"] for r in engine.records
            if r.type == "guard" and r.data["rule"] == "attach"]


class FormatTests(unittest.TestCase):
    def parse(self, **extra):
        obj = {"action": "assign", "to": "ann", "brief": "b", "level": "read"}
        obj.update(extra)
        return decision_from_json(obj)

    def test_valid_attach_round_trips_in_order(self):
        decision = self.parse(attach=["a4", "a2"])
        self.assertEqual(decision.attach, ("a4", "a2"))
        self.assertEqual(decision.to_json()["attach"], ["a4", "a2"])
        self.assertEqual(decision_from_json(decision.to_json()), decision)

    def test_null_and_empty_list_mean_absent(self):
        for value in (None, []):
            with self.subTest(value=value):
                decision = self.parse(attach=value)
                self.assertEqual(decision.attach, ())
                self.assertNotIn("attach", decision.to_json())

    def test_old_decisions_without_the_field_still_parse(self):
        self.assertEqual(self.parse().attach, ())

    def test_bad_shapes_are_malformed(self):
        cases = {
            "a string": ("a2", "decision.attach: expected an array of strings"),
            "a number inside": ([2], "decision.attach[0]: expected a string"),
            "an empty id": (["a2", " "], "decision.attach[1]: must not be empty"),
            "an object": ({"id": "a2"}, "expected an array of strings"),
        }
        for name, (value, message) in cases.items():
            with self.subTest(name):
                with self.assertRaises(ProtocolError) as ctx:
                    self.parse(attach=value)
                self.assertIn(message, str(ctx.exception))

    def test_bad_shape_in_a_reply(self):
        reply = ('```json\n{"action": "assign", "to": "ann", "brief": "b", "level": "read", '
                 '"attach": "a2"}\n```')
        with self.assertRaises(DecisionError) as ctx:
            extract_decision(reply)
        self.assertIn("decision.attach", str(ctx.exception))
        ok = extract_decision(reply.replace('"a2"', '["a2"]'))
        self.assertEqual(ok.attach, ("a2",))

    def test_attach_on_other_actions_is_an_unknown_field(self):
        with self.assertRaises(ProtocolError) as ctx:
            decision_from_json({"action": "finish", "say": "x", "attach": ["a2"]})
        self.assertIn("unknown field(s): attach", str(ctx.exception))

    def test_constructor_checks_items(self):
        with self.assertRaises(ProtocolError):
            AssignDecision(to="ann", brief="b", level=Level.READ, attach=("",))

    def test_size_limit_setting(self):
        self.assertEqual(GuardSettings().max_attach_chars, 60000)
        self.assertEqual(GuardSettings.from_json({"max_attach_chars": 9000}).max_attach_chars,
                         9000)
        with self.assertRaises(ProtocolError):
            GuardSettings(max_attach_chars=100)
        # A run configuration written before the setting existed still loads.
        old = team().to_json()
        del old["guards"]["max_attach_chars"]
        self.assertEqual(RunConfig.from_json(old).guards.max_attach_chars, 60000)


class AllowTests(LoopTestCase):
    def test_full_reply_reaches_the_member_labelled(self):
        self.members["ann"].reply = PLAN
        engine = self.start(assign("ann", "read", "plan", "make a plan"),
                            assign("bob", "edit", "write", "implement the plan",
                                   attach=["a2"]),
                            finish(), write_approval="off", finish_check="warn")
        self.assertEqual(engine.advance(), "finished")
        full = engine.state.assignments["a2"].final
        self.assertGreater(len(full), engine.config.max_result_chars)
        brief = self.members["bob"].turns[0].brief
        self.assertIn(full, brief)  # complete and word for word
        self.assertIn("## Earlier results attached by the dispatcher", brief)
        self.assertIn("### a2, step 1, by Ann (ann), role plan\n----- start of a2 -----\n"
                      + full + "\n----- end of a2 -----", brief)
        # The attachments come before the assignment itself.
        self.assertLess(brief.index("start of a2"), brief.index("## Your assignment"))
        self.assertEqual(attach_reasons(engine), [])
        self.assertEqual(engine.state.work()[1].decision["attach"], ["a2"])
        self.assert_replays()

    def test_several_attachments_in_the_order_given(self):
        self.members["ann"].reply = PLAN
        self.members["bob"].reply = CRITIQUE
        engine = self.start(assign("ann", "read", "plan", "make a plan"),
                            assign("bob", "read", "critique", "find holes"),
                            assign("cat", "read", None, "decide", attach=["a4", "a2"]),
                            finish())
        self.assertEqual(engine.advance(), "finished")
        brief = self.members["cat"].turns[0].brief
        self.assertIn("### a4, step 2, by Bob (bob), role critique", brief)
        self.assertIn("### a2, step 1, by Ann (ann), role plan", brief)
        self.assertLess(brief.index("start of a4"), brief.index("start of a2"))
        self.assertIn(engine.state.assignments["a2"].final, brief)
        self.assertIn(engine.state.assignments["a4"].final, brief)
        self.assert_replays()

    def test_no_role_is_labelled(self):
        engine = self.start(assign("ann", "read", None, "look"),
                            assign("cat", "read", "review", "check", attach=["a2"]), finish())
        engine.advance()
        self.assertIn("### a2, step 1, by Ann (ann), no role given",
                      self.members["cat"].turns[0].brief)

    def test_without_attach_the_brief_has_no_attachment_section(self):
        engine = self.start(assign("ann"), assign("cat"), finish())
        engine.advance()
        self.assertNotIn("attached by the dispatcher", self.members["cat"].turns[0].brief)

    def test_a_member_may_get_its_own_earlier_reply(self):
        engine = self.start(assign("ann", "read", "plan"),
                            assign("ann", "edit", "write", "do it", attach=["a2"]),
                            assign("cat", "read", "review"), finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertIn("start of a2", self.members["ann"].turns[1].brief)

    def test_attachments_within_the_size_limit_pass(self):
        self.members["ann"].reply = "x" * 300
        engine = self.start(assign("ann"), assign("cat", attach=["a2"]), finish(),
                            max_attach_chars=400)
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(attach_reasons(engine), [])


class RejectTests(LoopTestCase):
    def run_rejected(self, decision, *before, **guards):
        """Run ``before``, then ``decision`` (expected to be rejected), then finish."""
        engine = self.start(*before, decision, finish(), **guards)
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual([g for g in self.guards() if g[0] == "attach"], [("attach", "reject")])
        guard = [r for r in self.records("guard") if r.data["rule"] == "attach"][0]
        self.assertEqual(guard.source.value, "guard")
        self.assertEqual(guard.data["decision"]["attach"], decision["attach"])
        # The dispatcher's next prompt tells it why.
        self.assertIn("Guard attach REJECTED your decision", self.dispatcher.prompts[-1])
        self.assert_replays()
        return guard.data["reason"]

    def test_unknown_id(self):
        reason = self.run_rejected(assign("cat", attach=["a9"]), assign("ann"))
        self.assertIn("there is no assignment 'a9' in this run", reason)
        self.assertIn("results you can attach: a2", reason)
        self.assertEqual(self.members["cat"].turns, [])

    def test_unknown_id_before_any_result(self):
        reason = self.run_rejected(assign("cat", attach=["a1x"]))
        self.assertIn("results you can attach: none yet", reason)

    def test_dispatcher_turn(self):
        reason = self.run_rejected(assign("cat", attach=["a1"]), assign("ann"))
        self.assertIn("a1 was one of your own dispatcher turns", reason)
        self.assertEqual(self.members["cat"].turns, [])

    def test_failed_assignment(self):
        self.members["bob"].fail = ErrorEvent(ErrorCategory.QUOTA, "limit reached")
        reason = self.run_rejected(assign("cat", attach=["a2"]), assign("bob"))
        self.assertIn("a2 by 'bob' failed, so it has no final reply", reason)

    def test_repeated_id(self):
        reason = self.run_rejected(assign("cat", attach=["a2", "a2"]), assign("ann"))
        self.assertIn("'a2' is listed more than once", reason)

    def test_too_large_in_all_is_rejected_not_cut(self):
        self.members["ann"].reply = "x" * 300
        self.members["bob"].reply = "y" * 300
        reason = self.run_rejected(assign("cat", attach=["a2", "a4"]), assign("ann"),
                                   assign("bob"), max_attach_chars=400)
        a2 = len(self.engine.state.assignments["a2"].final)
        a4 = len(self.engine.state.assignments["a4"].final)
        self.assertIn(f"{a2 + a4} characters in all (a2: {a2}, a4: {a4})", reason)
        self.assertIn("above the limit of 400 (setting guards.max_attach_chars)", reason)
        self.assertEqual(self.members["cat"].turns, [])

    def test_running_and_empty_replies(self):
        # The loop runs one assignment at a time, so these are checked on a state.
        engine = self.start(assign("ann"), finish())
        engine.advance()
        a2 = engine.state.assignments["a2"]
        decision = AssignDecision(to="cat", brief="b", level=Level.READ, attach=("a2",))
        self.assertIsNone(check_assign(engine.state, engine.ctx, decision))
        state = engine.state.snapshot()
        state.assignments["a2"].status = "running"
        trigger = check_assign(state, engine.ctx, decision)
        self.assertEqual((trigger.rule, trigger.outcome), ("attach", "reject"))
        self.assertIn("has not finished yet", trigger.reason)
        state = engine.state.snapshot()
        state.assignments["a2"].final = "  \n"
        self.assertIn("finished with an empty reply", check_assign(state, engine.ctx,
                                                                   decision).reason)
        self.assertEqual(a2.status, "ok")  # the live state was not touched

    def test_rejections_count_towards_the_anti_loop_pause(self):
        bad = assign("cat", attach=["a9"])
        engine = self.start(bad, bad, bad, finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "anti_loop")
        self.assertEqual(len(attach_reasons(engine)), 3)


class DispatcherViewTests(LoopTestCase):
    def test_results_are_labelled_and_shortening_is_announced(self):
        self.members["ann"].reply = PLAN
        engine = self.start(assign("ann", "read", "plan", "make a plan"),
                            assign("cat", "read", "review", "check", attach=["a2"]), finish())
        engine.advance()
        prompt = self.dispatcher.prompts[1]
        full = len(engine.state.assignments["a2"].final)
        self.assertIn("a2 by ann finished.", prompt)
        self.assertIn(f"Reply (shortened for you; {full} characters in all; attach a2 to give "
                      "a member the full text):", prompt)
        self.assertNotIn("PLAN-START " + "step; " * 2000, prompt)
        # The next prompt shows what was attached and that the short reply was not cut.
        prompt = self.dispatcher.prompts[2]
        self.assertIn("a4 started: cat at level read, role review, with a2 attached", prompt)
        self.assertIn('"attach": ["a2"]', prompt)
        self.assertIn("a4 by cat finished.", prompt)
        self.assertIn("Reply:\ndone (cat, review)", prompt)

    def test_prompt_explains_attach(self):
        engine = self.start(finish())
        engine.advance()
        prompt = self.dispatcher.prompts[0]
        self.assertIn('"attach": ["<optional: ids of earlier results, e.g. a2>"]', prompt)
        self.assertIn('list their ids in "attach"', prompt)
        self.assertIn("at most 60000 characters in all", prompt)


class AntiLoopTests(LoopTestCase):
    def test_same_assignment_with_the_same_attachments_pauses(self):
        same = assign("cat", "read", "review", "check", attach=["a2"])
        engine = self.start(assign("ann"), same, dict(same, say="again"), finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "anti_loop")

    def test_different_attachments_make_a_different_assignment(self):
        engine = self.start(assign("ann"), assign("bob"),
                            assign("cat", "read", "review", "check", attach=["a2"]),
                            assign("cat", "read", "review", "check", attach=["a4"]), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])


class ReplayAndResumeTests(LoopTestCase):
    def test_resume_before_the_attachment_gives_the_same_brief(self):
        self.members["ann"].reply = PLAN
        engine = self.start(assign("ann", "read", "plan", "make a plan"),
                            assign("bob", "edit", "write", "implement it", attach=["a2"]))
        # Paused on the first write's approval, with the decision held.
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "write_approval")
        self.assertEqual(engine.state.held.decision["attach"], ["a2"])
        expected_final = engine.state.assignments["a2"].final
        engine = self.resume()
        self.assertEqual(engine.state.held.decision["attach"], ["a2"])
        self.dispatcher.add(assign("cat", "read", "review", "review it", attach=["a4"]),
                            finish())
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        brief = self.members["bob"].turns[0].brief
        self.assertIn(expected_final, brief)
        # The brief the member got is in the log in full.
        logged = [a for a in replay_file(engine.log.path).work() if a.member == "bob"][0]
        self.assertEqual(logged.turn["brief"], brief)
        self.assertIn("start of a4", self.members["cat"].turns[0].brief)
        self.assert_replays()

    def test_resume_after_a_crash_rejects_the_interrupted_assignment(self):
        self.members["ann"].raise_exc = KeyboardInterrupt()
        engine = self.start(assign("ann"))
        with self.assertRaises(KeyboardInterrupt):
            engine.advance()
        self.members["ann"].raise_exc = None
        engine = self.resume()
        self.dispatcher.add(assign("cat", attach=["a2"]), assign("cat", "read", "review"),
                            finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertIn("a2 by 'ann' failed", attach_reasons(engine)[0])
        self.assert_replays()


if __name__ == "__main__":
    unittest.main()
