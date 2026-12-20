"""A review or test that names the changes it checks ("covers" in an assign
decision).

In a real run, once two writers had both changed files, every test assignment to
either of them was refused, even "test only the other one's changes". With
"covers" the member must be independent only of the makers of the named
steps, and the check counts only for them. Without it nothing changes.
"""

import unittest

from crewdesk.engine.decision import DecisionError, extract_decision
from crewdesk.engine.guards import uncovered_writes
from crewdesk.engine.prompts import describe_record
from crewdesk.engine.undo import step_entries, steps_text
from crewdesk.engine.workspace import GitWorkspace
from crewdesk.engine.log import replay_file
from crewdesk.engine.loop import Engine
from crewdesk.protocol import (
    AssignDecision,
    Billing,
    Level,
    Member,
    ProtocolError,
    RecordType,
    decision_from_json,
)
from crewdesk.server import record_view
from fake_clis.scripted import ScriptedMember
from loop_support import LoopTestCase, ask, assign, finish, team
from test_undo import SnapshotRunCase, nothing, put


def reasons(engine, rule="writer_reviewer"):
    return [r.data["reason"] for r in engine.records
            if r.type == RecordType.GUARD and r.data["rule"] == rule]


def review(to, covers=None, level="read", role="review", brief="check the change", **extra):
    out = assign(to, level, role, brief, **extra)
    if covers is not None:
        out["covers"] = covers
    return out


class FormatTest(unittest.TestCase):
    def parse(self, **fields):
        obj = {"action": "assign", "to": "ann", "brief": "b", "level": "read", "role": "test"}
        obj.update(fields)
        return decision_from_json(obj)

    def test_round_trip_in_order(self):
        decision = self.parse(covers=["a7", "a14"])
        self.assertEqual(decision.covers, ("a7", "a14"))
        self.assertEqual(decision.to_json()["covers"], ["a7", "a14"])
        self.assertEqual(decision_from_json(decision.to_json()), decision)

    def test_null_and_empty_list_mean_absent(self):
        for value in (None, []):
            with self.subTest(value=value):
                decision = self.parse(covers=value)
                self.assertEqual(decision.covers, ())
                self.assertNotIn("covers", decision.to_json())
        self.assertEqual(self.parse().covers, ())  # old decisions

    def test_bad_shapes_are_malformed(self):
        for value, message in (("a7", "decision.covers: expected an array of strings"),
                               ([7], "decision.covers[0]: expected a string"),
                               (["a7", ""], "decision.covers[1]: must not be empty")):
            with self.subTest(value=value):
                with self.assertRaises(ProtocolError) as ctx:
                    self.parse(covers=value)
                self.assertIn(message, str(ctx.exception))
        with self.assertRaises(DecisionError):
            extract_decision('{"action": "assign", "to": "ann", "brief": "b", "level": "read", '
                             '"covers": "a2"}')

    def test_only_assign_has_it(self):
        with self.assertRaises(ProtocolError):
            decision_from_json({"action": "finish", "say": "x", "covers": ["a2"]})

    def test_the_constructor_checks_it(self):
        with self.assertRaises(ProtocolError):
            AssignDecision(to="ann", brief="b", level=Level.READ, covers="a2")


class CoversGuardTest(LoopTestCase):
    """ann (acme) writes app.py, bob (bolt) writes test_app.py; cat (core)
    reads; lead (acme) dispatches. No snapshots here: read-level checks."""

    def two_writers(self, *then, **guards):
        guards.setdefault("write_approval", "off")
        return self.start(assign("ann", "edit", "write"), assign("bob", "edit", "write"),
                          *then, **guards)

    def test_cross_checks_with_covers_end_the_run_without_a_finish_check(self):
        engine = self.two_writers(review("ann", ["a4"]), review("bob", ["a2"]), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual(uncovered_writes(engine.state, engine.config), [])
        self.assertEqual(engine.state.assignments["a6"].covers, ["a4"])
        self.assertTrue(engine.state.assignments["a6"].checks)
        brief = self.members["ann"].turns[1].brief
        self.assertIn("## The changes you are asked to check\n- a4 by bob: test_app.py\n", brief)
        self.assertIn("not yours to certify", brief)
        self.assertIn("whole test suite", brief)
        self.assertNotIn("a2 by ann", brief)
        self.assert_replays()

    def test_without_covers_the_old_rejection_stays(self):
        engine = self.two_writers(review("ann"), review("bob"), finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("writer_reviewer", "reject")] * 2
                         + [("finish_check", "pause")])
        self.assertIn("'ann' cannot review or test the change of a2 by 'ann'", reasons(engine)[0])
        self.assertIn("'bob' cannot review or test the change of a4 by 'bob'", reasons(engine)[1])
        self.assertEqual(len(self.members["ann"].turns), 1)

    def test_a_check_covers_only_the_steps_it_named(self):
        engine = self.two_writers(review("ann", ["a4"]), finish())
        self.assertEqual(engine.advance(), "waiting")
        reason = engine.state.pending.reason
        self.assertEqual(engine.state.pending.rule, "finish_check")
        self.assertIn("(a2 by ann)", reason)
        self.assertNotIn("a4", reason)

    def test_a_check_without_covers_still_covers_everything_before_it(self):
        engine = self.two_writers(review("cat"), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertIsNone(engine.state.assignments["a6"].covers)

    def test_a_later_change_is_not_covered_by_an_earlier_check(self):
        engine = self.two_writers(review("ann", ["a4"]), review("bob", ["a2"]),
                                  assign("ann", "edit", "write", "more"), finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertIn("(a10 by ann)", engine.state.pending.reason)

    def test_a_failed_check_with_covers_does_not_count(self):
        from crewdesk.protocol import ErrorCategory, ErrorEvent
        engine = self.two_writers(review("cat", ["a2", "a4"]), finish())
        self.members["cat"].fail = ErrorEvent(ErrorCategory.OTHER, "broke")
        self.assertEqual(engine.advance(), "waiting")
        self.assertIn("a2 by ann, a4 by bob", engine.state.pending.reason)

    def test_naming_its_own_change_is_refused(self):
        engine = self.two_writers(review("ann", ["a4", "a2"]), review("cat", ["a2", "a4"]),
                                  finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("writer_reviewer", "reject")])
        self.assertIn("'ann' cannot review or test the change of a2 by 'ann': 'ann' made that "
                      "change", reasons(engine)[0])

    def test_the_vendor_rule_applies_to_the_named_steps_only(self):
        # lead and ann are both acme: lead may check bob's change, not ann's.
        engine = self.two_writers(review("lead", ["a2"]),
                                  review("lead", ["a4"]), "review: fine",
                                  review("cat", ["a2"]), finish(),
                                  different_vendor_review=True)
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("writer_reviewer", "reject")])
        self.assertIn("both from acme", reasons(engine)[0])
        self.assertEqual(uncovered_writes(engine.state, engine.config), [])

    def test_bad_ids_are_refused_with_the_changes_that_may_be_named(self):
        cases = [
            (["a99"], "there is no step 'a99' in this run"),
            (["a1"], "a1 was one of your own dispatcher turns"),
            (["a6"], "a6 by 'cat' worked at level 'read', so it changed no files"),
            (["u1"], "there is no step 'u1' in this run"),
            (["a2", "a2"], "'a2' is listed more than once in \"covers\""),
        ]
        engine = self.two_writers(assign("cat", "read", "plan"),
                                  *[review("bob", covers) for covers, _ in cases],
                                  finish("stop here"), finish_check="warn",
                                  max_rejections_in_a_row=10)
        self.assertEqual(engine.advance(), "finished")
        found = reasons(engine)
        self.assertEqual(len(found), len(cases), found)
        for (covers, message), reason in zip(cases, found):
            with self.subTest(covers=covers):
                self.assertIn(message, reason)
                if covers != ["a2", "a2"]:
                    self.assertIn("(changes that may be named: a2 by ann, a4 by bob)", reason)
        self.assertEqual(len(self.members["bob"].turns), 1)

    def test_covers_on_a_role_that_is_not_a_check_is_refused(self):
        engine = self.two_writers(assign("bob", "read", "plan", covers=["a2"]),
                                  assign("bob", "read", None, covers=["a2"]),
                                  review("bob", ["a2"]), review("ann", ["a4"]), finish())
        self.assertEqual(engine.advance(), "finished")
        found = reasons(engine)
        self.assertIn("role 'plan' is not marked [checks]", found[0])
        self.assertIn("the assignment has no role", found[1])
        self.assertIn("leave \"covers\" out", found[0])

    def test_same_brief_with_other_covers_is_not_the_same_assignment(self):
        engine = self.two_writers(review("cat", ["a2"]), review("cat", ["a4"]), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertNotIn("anti_loop", [g[0] for g in self.guards()])

    def test_the_dispatcher_sees_the_field_and_who_may_check_which(self):
        engine = self.two_writers(review("ann"), review("ann", ["a4"]), review("bob", ["a2"]),
                                  finish())
        self.assertEqual(engine.advance(), "finished")
        prompts = self.dispatcher.prompts
        self.assertIn('"covers": ["<optional, reviews and tests only', prompts[0])
        self.assertIn("with \"covers\" it counts only for the steps named there", prompts[0])
        hint = prompts[3]  # after ann's refusal
        self.assertIn("Members who may: lead (up to read, you), cat (up to read).", hint)
        self.assertIn("A check may also name the changes it checks in \"covers\", so different "
                      "members can check different changes: bob (up to edit) may check a2 (by "
                      "ann); ann (up to run) may check a4 (by bob).", hint)
        self.assertIn("a7 started: ann at level read, role review, checking a4", prompts[4])

    def test_a_change_nobody_may_check_is_named(self):
        # Vendors must differ and zed's vendor is not set: nobody may check
        # zed's change, while bob may still check ann's.
        config = team(write_approval="off", different_vendor_review=True)
        members = tuple(m for m in config.members if m.id != "cat") + (
            Member(id="zed", name="Zed", adapter="zed-tool", ceiling=Level.EDIT,
                   billing=Billing.API),)
        config = team(members=members, write_approval="off", different_vendor_review=True)
        self.members["zed"] = ScriptedMember(files=("z.py",))
        engine = self.start(assign("ann", "edit", "write"), assign("zed", "edit", "write"),
                            review("bob"), finish("x"), config=config)
        engine.advance()
        hint = self.dispatcher.prompts[3]
        self.assertNotIn("Members who may:", hint)
        self.assertIn("bob (up to edit) may check a2 (by ann).", hint)
        self.assertIn("Nobody may check a4 (by zed); say so in your report", hint)

    def test_the_terminal_and_the_page_show_what_a_check_covers(self):
        engine = self.two_writers(review("ann", ["a4"]), review("bob", ["a2"]), finish())
        engine.advance()
        lines = [describe_record(r, engine.state).get("what") or "" for r in engine.records]
        self.assertIn("assign ann (review, level read, checking a4): ann next", lines)
        self.assertTrue(any(x.startswith("a6 ann starts at level read, checking a4")
                            for x in lines), lines)
        views = [record_view(r, engine.state, {}) for r in engine.records]
        decisions = [v for v in views if v and v["kind"] == "decision"]
        self.assertEqual(decisions[2]["decision"]["covers"], ["a4"])
        starts = [v for v in views if v and v["kind"] == "work_start"]
        self.assertEqual([v.get("covers") for v in starts], [None, None, ["a4"], ["a2"]])

    def test_the_page_gets_covers_on_a_refusal(self):
        engine = self.two_writers(review("ann", ["a2"]), review("cat", ["a2", "a4"]), finish())
        engine.advance()
        views = [record_view(r, engine.state, {}) for r in engine.records]
        guards = [v for v in views if v and v["kind"] == "guard"]
        self.assertEqual((guards[0]["to"], guards[0]["covers"]), ("ann", ["a2"]))


class TrialFourTest(SnapshotRunCase):
    """The team of that real run: lead is the dispatcher and a read-only member
    (its ceiling says run, the engine keeps it at read); agy and dsh write
    and can run commands. Real git snapshots, so tests that change nothing
    do not count as changes."""

    def setUp(self):
        super().setUp()
        self.members = {
            "agy": ScriptedMember(files=(), actions=[put("x.py", b"x\n")]),
            "dsh": ScriptedMember(files=(), actions=[put("y.py", b"y\n"), put("z.py", b"z\n")]),
        }

    def config(self, **guards):
        guards.setdefault("write_approval", "off")
        members = (
            Member(id="lead", name="Lead", adapter="lead-tool", ceiling=Level.RUN,
                   billing=Billing.SUBSCRIPTION, vendor="acme"),
            Member(id="agy", name="Agy", adapter="agy-tool", ceiling=Level.RUN,
                   billing=Billing.SUBSCRIPTION, vendor="gale"),
            Member(id="dsh", name="Dsh", adapter="dsh-tool", ceiling=Level.RUN,
                   billing=Billing.API, vendor="deep"),
        )
        return team(members=members, **guards)

    def start(self, *replies, **guards):
        self.dispatcher.add(*replies)
        self.engine = Engine.start(self.runs_dir, "task", self.config(**guards), self.adapters(),
                                   self.workdir, run_id="run-1", fsync=False)
        return self.engine

    WRITES = (assign("agy", "edit", "write", "part one"), assign("dsh", "edit", "write", "part two"),
              assign("dsh", "edit", "write", "part three"))

    def test_cross_tests_after_two_refusals_and_the_run_finishes(self):
        self.members["agy"].actions.append(nothing)
        self.members["dsh"].actions.append(nothing)
        engine = self.start(*self.WRITES,
                            review("agy", level="run", role="test", brief="run the tests"),
                            review("dsh", level="run", role="test", brief="run the tests"),
                            review("agy", ["a4", "a6"], "run", "test", "test dsh's changes"),
                            review("dsh", ["a2"], "run", "test", "test agy's change"),
                            finish())
        self.assertEqual(engine.advance(), "finished")
        state = engine.state
        self.assertEqual([(g["rule"], g["outcome"]) for g in state.guard_events],
                         [("writer_reviewer", "reject")] * 2)
        self.assertEqual([(a.id, a.member) for a in state.work()],
                         [("a2", "agy"), ("a4", "dsh"), ("a6", "dsh"), ("a10", "agy"),
                          ("a12", "dsh")])
        self.assertTrue(state.assignments["a10"].changed_nothing)
        self.assertEqual(uncovered_writes(state, engine.config), [])
        # After the refusals the dispatcher is told how to split the checking.
        hint = self.dispatcher.prompts[5]  # after both refusals
        self.assertIn("Members who may: lead (up to read, you).", hint)
        self.assertIn("dsh (up to run) may check a2 (by agy); agy (up to run) may check a4, a6 "
                      "(by dsh).", hint)
        brief = self.members["agy"].turns[1].brief
        self.assertIn("- a4 by dsh: added y.py\n- a6 by dsh: added z.py\n", brief)
        lines = steps_text(self.state(), GitWorkspace(self.workdir))
        self.assertIn("      checks the changes of a4, a6", lines)
        entries = {e["id"]: e for e in step_entries(self.state(), None)}
        self.assertEqual(entries["a12"]["covers"], ["a2"])
        self.assertIsNone(entries["a2"]["covers"])
        self.assertEqual(replay_file(engine.log.path), state)

    def test_the_read_only_dispatcher_member_checks_one_side(self):
        self.members["agy"].actions.append(nothing)
        engine = self.start(*self.WRITES,
                            review("agy", ["a4", "a6"], "run", "test", "test dsh's changes"),
                            review("lead", ["a2"], brief="review agy's change"), "a2 looks fine",
                            finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(engine.state.guard_events, [])

    def test_without_covers_nobody_can_test(self):
        engine = self.start(*self.WRITES,
                            review("agy", level="run", role="test"),
                            review("dsh", level="run", role="test"),
                            finish("please run the tests yourself"))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual([(g["rule"], g["outcome"]) for g in engine.state.guard_events],
                         [("writer_reviewer", "reject")] * 2 + [("finish_check", "pause")])
        self.assertIn("a2 by agy, a4 by dsh, a6 by dsh", engine.state.pending.reason)

    def test_a_test_that_changed_files_is_a_change_of_its_own(self):
        # agy's test wrote a file: it covers dsh's steps, and is itself a
        # change by agy that someone else must check.
        self.members["agy"].actions.append(put("cache.txt", b"1\n"))
        engine = self.start(*self.WRITES,
                            review("agy", ["a4", "a6"], "run", "test"),
                            review("lead", ["a2"]), "fine", finish())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "finish_check")
        self.assertIn("(a8 by agy)", engine.state.pending.reason)


class UndoneAndNoChangeTest(SnapshotRunCase):
    def test_an_undone_step_cannot_be_named(self):
        from crewdesk.engine.undo import undo
        self.members["ann"].actions = [put("app.py", b"1\n")]
        engine = self.start(assign("ann", "edit", "write"), ask())
        engine.advance()
        undo(engine.log.path, "a2", fsync=False)
        engine = self.resume()
        engine.answer("q1", "ok")
        engine.reply("continue")
        self.dispatcher.add(review("bob", ["a2"]), finish())
        self.assertEqual(engine.advance(), "finished")
        found = reasons(engine)
        self.assertIn("the changes of a2 by 'ann' were undone (u1)", found[0])
        self.assertIn("(changes that may be named: none)", found[0])

    def test_a_step_that_changed_nothing_cannot_be_named(self):
        self.members["ann"].actions = [nothing]
        engine = self.start(assign("ann", "edit", "write"), review("bob", ["a2"]), finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertIn("a2 by 'ann' changed nothing (its snapshots before and after are the "
                      "same)", reasons(engine)[0])


class RaceTest(SnapshotRunCase):
    def test_the_kept_copy_is_named_by_its_racer_step(self):
        def send(turn):
            self.engine.send_message("赛一下", mode="race", members=["ann", "bob"],
                                     comparer=None)
        self.members["ann"].actions = [put("a.txt", b"ann\n")]
        self.members["bob"].actions = [put("a.txt", b"bob\n")]
        self.members["cat"].actions = [send]
        self.dispatcher.add(assign("cat"), review("cat", ["u3"]), review("cat", ["a4"]),
                            review("cat", ["a3"]), finish())
        self.engine = Engine.start(self.runs_dir, "看看", team(write_approval="off"),
                                   self.adapters(), self.workdir, run_id="run-1", fsync=False)
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.kind, "race")
        self.engine.reply("pick", pick="a3")
        self.assertEqual(self.engine.advance(), "finished")
        state = self.engine.state
        self.assertEqual(state.modes["m1"].putback, "u3")
        found = reasons(self.engine)
        self.assertEqual(len(found), 2, found)
        self.assertIn("u3 put back the copy picked in the race m1; that copy counts as the "
                      "change of a3, so name a3 instead", found[0])
        self.assertIn("a4 by 'bob' is a copy from the race m1 that is not in the project",
                      found[1])
        self.assertIn("(changes that may be named: a3 by ann)", found[1])
        self.assertEqual(uncovered_writes(state, self.engine.config), [])
        self.assertEqual(replay_file(self.engine.log.path), state)


if __name__ == "__main__":
    unittest.main()
