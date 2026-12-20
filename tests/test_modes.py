"""Debates, races and splits in the dispatch loop (DESIGN section 19, second batch).

Debates, read-only races and splits run without snapshots (``NoSnapshots``);
races that change files run in real temp git repositories with scripted
members that really change files. No model is called.
"""

import os
import unittest

from crewdesk.engine.log import LogRecord, read_log, replay, replay_file
from crewdesk.engine.loop import Engine, EngineError
from crewdesk.engine.messages import MessageError, ModeRequest
from crewdesk.engine.modes import parse_split, parse_verdict, recommendation
from crewdesk.engine.prompts import describe_record, share
from crewdesk.engine.undo import UndoError, step_entries, steps_text, undo
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    Level,
    ProtocolError,
    RecordType,
    validate_record_data,
)
from fake_clis.scripted import ScriptedDispatcher, ScriptedMember
from loop_support import LoopTestCase, assign, finish, team
from support import TempDirTestCase
from test_gitsafe import GIT, make_repo
from test_undo import put


def verdict(say="两边都有道理，我倾向于先做简单的版本。", questions=None):
    out = {"action": "verdict", "say": say}
    if questions:
        out["questions"] = questions
    return out


def split(*parts, say="分成两部分"):
    return {"action": "split", "say": say,
            "parts": [{"to": to, "part": text} for to, text in parts]}


class ModeLoopCase(LoopTestCase):
    def start_mode(self, request, mode, *replies, config=None, **guards):
        self.dispatcher.add(*replies)
        self.engine = Engine.start(self.runs_dir, request, config or team(**guards),
                                   self.adapters(), self.workdir, run_id="run-1", fsync=False,
                                   on_record=self.seen.append, workspace=NoSnapshots(),
                                   mode=mode)
        return self.engine

    def steps(self, engine=None):
        """(assignment id, member, step) of every step of a mode."""
        engine = engine or self.engine
        return [(a.id, a.member, a.step) for a in engine.state.assignments.values()
                if a.step is not None]

    def mode_events(self):
        return [r.data["event"] for r in self.records(RecordType.MODE)]


# ---------------------------------------------------------------------------
# Debates


class DebateTest(ModeLoopCase):
    def test_a_run_started_by_a_debate(self):
        self.start_mode("要不要把配置文件改成 TOML？", ModeRequest("debate", ("ann", "bob", "cat")),
                        verdict())
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.steps(), [
            ("a1", "ann", "debate1"), ("a2", "bob", "debate1"), ("a3", "cat", "debate1"),
            ("a4", "ann", "debate2"), ("a5", "bob", "debate2"), ("a6", "cat", "debate2"),
            ("a7", "lead", "judge")])
        state = self.engine.state
        mode = state.modes["m1"]
        self.assertEqual(mode.status, "done")
        self.assertEqual(mode.verdict["say"], verdict()["say"])
        self.assertEqual(self.mode_events(), ["started", "verdict", "ended"])
        # Read only (cat's ceiling is read; ann and bob are not asked to edit).
        for aid in ("a1", "a2", "a3", "a4", "a5", "a6"):
            self.assertEqual(state.assignments[aid].turn["level"], "read")
            self.assertFalse(state.assignments[aid].checks)
        # Round 1 alone; round 2 sees every round-1 statement.
        first = self.members["ann"].turns[0].brief
        second = self.members["ann"].turns[1].brief
        self.assertIn("Your stance: FOR", first)
        self.assertIn("Your stance: AGAINST", self.members["bob"].turns[0].brief)
        self.assertIn("Your stance: NEUTRAL", self.members["cat"].turns[0].brief)
        self.assertNotIn("Round 1 statements", first)
        self.assertIn("Round 1 statements", second)
        self.assertIn("a2, round 1, bob (against)", second)
        self.assertIn("Word for word.", second)
        judge = self.dispatcher.prompts[0]
        self.assertIn("now you are the judge", judge)
        self.assertIn("a6, round 2, cat (neutral)", judge)
        self.assertEqual(self.dispatcher.turns[0].role, "dispatcher")
        # Started by a debate: like "@name", the run then waits for the user,
        # and says it was started with a debate.
        self.assertEqual(state.pending.kind, "message")
        self.assertTrue(state.direct_only)
        self.assertIn("started with a debate", state.pending.reason)
        self.assertNotIn("@name)", state.pending.reason)
        self.assert_replays()

    def test_a_debate_sent_during_an_assignment_runs_next_and_the_run_goes_on(self):
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "先辩论一下用不用缓存", mode="debate", members=["ann", "bob"]))
        self.start(assign("cat"), verdict(), finish())
        self.assertEqual(self.engine.advance(), "finished")
        work = [(a.member, a.step, a.purpose) for a in self.engine.state.assignments.values()]
        self.assertEqual(work, [
            ("lead", None, "dispatch"), ("cat", None, "work"),
            ("ann", "debate1", "work"), ("bob", "debate1", "work"),
            ("ann", "debate2", "work"), ("bob", "debate2", "work"),
            ("lead", "judge", "dispatch"), ("lead", None, "dispatch")])
        # The dispatcher's next turn sees the debate and its verdict.
        last = self.dispatcher.prompts[-1]
        self.assertIn("m1", last)
        self.assertIn("verdict", last)
        self.assertEqual(self.engine.state.message("m1").status, "started")
        self.assert_replays()

    def test_too_few_members_and_other_refusals_write_nothing(self):
        self.start(finish())
        before = len(read_log(self.engine.log.path).records)
        for kwargs, code in (
                ({"members": ["ann"]}, "too_few_members"),
                ({"members": ["ann", "ann"]}, "duplicate_member"),
                ({"members": ["ann", "lead"]}, "dispatcher"),
                ({"members": ["ann", "zed"]}, "unknown_member"),
                ({"members": ["ann", "bob"], "level": "read"}, "bad_request"),
                ({"members": ["ann", "bob"], "member": "ann"}, "mode_with_name")):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(MessageError) as cm:
                    self.engine.send_message("辩论一下", mode="debate", **kwargs)
                self.assertEqual(cm.exception.code, code)
        with self.assertRaises(MessageError) as cm:
            self.engine.send_message("@ann 辩论一下", mode="debate", members=["ann", "bob"])
        self.assertEqual(cm.exception.code, "mode_with_name")
        self.assertEqual(len(read_log(self.engine.log.path).records), before)

    def test_a_failing_member_is_marked_and_the_debate_goes_on(self):
        self.members["bob"] = ScriptedMember(fail=ErrorEvent(ErrorCategory.OTHER, "tool broke"))
        self.start_mode("辩论", ModeRequest("debate", ("ann", "bob")), verdict())
        self.engine.advance()
        state = self.engine.state
        self.assertEqual([state.assignments[a].ok for a in ("a1", "a2", "a3", "a4")],
                         [True, False, True, False])
        self.assertEqual(state.modes["m1"].status, "done")
        judge = self.dispatcher.prompts[0]
        self.assertIn("a1, round 1, ann (for)", judge)
        self.assertNotIn("a2, round 1", judge)
        self.assert_replays()

    def test_every_statement_failing_ends_the_debate_without_a_judge(self):
        for mid in ("ann", "bob"):
            self.members[mid] = ScriptedMember(fail=ErrorEvent(ErrorCategory.OTHER, "down"))
        self.start_mode("辩论", ModeRequest("debate", ("ann", "bob")))
        self.engine.advance()
        mode = self.engine.state.modes["m1"]
        self.assertEqual(mode.status, "failed")
        self.assertIn("no debater", mode.reason)
        self.assertEqual(self.dispatcher.prompts, [])
        self.assert_replays()

    def test_the_judge_may_ask_and_the_answers_reach_the_dispatcher(self):
        q = [{"question": "先做哪一个？", "options": ["TOML", "YAML"]}]
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "辩论格式", mode="debate", members=["ann", "bob"]))
        self.start(assign("cat"), verdict(questions=q), finish())
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.kind, pause.message_id, pause.question_ids), ("question", "m1",
                                                                             ["q1"]))
        self.engine.answer("q1", "TOML")
        self.engine.reply("continue")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.engine.state.modes["m1"].status, "done")
        self.assertIn("TOML", self.dispatcher.prompts[-1])
        self.assert_replays()

    def test_an_unusable_verdict_pauses_and_retry_asks_again(self):
        self.start_mode("辩论", ModeRequest("debate", ("ann", "bob")),
                        "没有 JSON 的回复", {"action": "finish", "say": "x"}, verdict())
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.kind, pause.message_id), ("mode", "m1"))
        self.assertEqual(pause.options, ["retry", "back", "stop"])
        self.engine.reply("retry")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertIn("action 'finish'", self.engine.state.pending.reason)
        self.engine.reply("retry")
        self.engine.advance()
        self.assertEqual(self.engine.state.modes["m1"].status, "done")
        self.assertEqual(len(self.steps()), 7)
        self.assert_replays()

    def test_back_at_the_judges_pause_ends_the_debate(self):
        self.start_mode("辩论", ModeRequest("debate", ("ann", "bob")), "no json")
        self.engine.advance()
        self.engine.reply("back")
        self.assertEqual(self.engine.advance(), "waiting")
        mode = self.engine.state.modes["m1"]
        self.assertEqual(mode.status, "stopped")
        self.assertEqual(self.engine.state.pending.kind, "message")
        self.assert_replays()

    def test_a_budget_hit_mid_debate_pauses_with_the_message(self):
        self.start_mode("辩论", ModeRequest("debate", ("ann", "bob")), verdict(), max_steps=3)
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.kind, pause.message_id), ("guard", "m1"))
        guard = self.records(RecordType.GUARD)[-1].data
        self.assertEqual((guard["message_id"], guard["step"]), ("m1", "debate2"))
        self.assertIn("raise", pause.options)
        self.engine.reply("raise", value=10)
        self.engine.advance()
        self.assertEqual(self.engine.state.modes["m1"].status, "done")
        self.assert_replays()

    def test_resume_after_a_crash_mid_debate(self):
        def crash(turn):
            raise KeyboardInterrupt
        self.members["bob"].actions.append(crash)
        self.start_mode("辩论", ModeRequest("debate", ("ann", "bob")), verdict())
        with self.assertRaises(KeyboardInterrupt):
            self.engine.advance()
        self.resume()
        self.assertEqual(self.engine.advance(), "waiting")
        state = self.engine.state
        self.assertEqual(state.assignments["a2"].status, "error")
        self.assertEqual(self.steps()[2:], [("a3", "ann", "debate2"), ("a4", "bob", "debate2"),
                                            ("a5", "lead", "judge")])
        self.assertEqual(state.modes["m1"].status, "done")
        self.assert_replays()

    def test_long_statements_are_shared_within_max_attach_chars(self):
        self.members["ann"].reply = "甲" * 3000
        self.members["bob"].reply = "短"
        self.start_mode("辩论", ModeRequest("debate", ("ann", "bob")), verdict(),
                        max_attach_chars=1000)
        self.engine.advance()
        brief = self.members["bob"].turns[1].brief
        self.assertIn("Shortened to fit the limit of 1000 characters", brief)
        self.assertLess(brief.count("甲"), 1100)
        texts, cut = share(["a" * 10, "b" * 500, "c" * 900], 600)
        self.assertTrue(cut)
        self.assertEqual(texts[0], "a" * 10)
        self.assertLessEqual(sum(len(t) for t in texts), 700)

    def test_stop_mid_debate(self):
        self.start_mode("辩论", ModeRequest("debate", ("ann", "bob")), "no json")
        self.engine.advance()
        self.engine.stop("够了")
        state = self.engine.state
        self.assertEqual(state.status, "stopped")
        self.assertEqual(state.modes["m1"].status, "stopped")
        self.assert_replays()


# ---------------------------------------------------------------------------
# Read-only races and splits (no snapshots)


class ReadRaceTest(ModeLoopCase):
    def test_a_read_only_race_needs_no_snapshots_and_puts_nothing_back(self):
        self.members["cat"].reply = "两份都看了\nPICK: a2"
        self.start(finish())
        self.engine.send_message("找出启动慢的原因", mode="race", members=["ann", "bob"],
                                 level="read")
        self.assertEqual(self.engine.advance(), "waiting")
        state = self.engine.state
        self.assertEqual(self.steps(), [("a1", "ann", "racer"), ("a2", "bob", "racer"),
                                        ("a3", "cat", "compare")])
        mode = state.modes["m1"]
        self.assertEqual(mode.comparer, "cat")  # the first who does not race
        self.assertEqual(recommendation(state, mode), "a2")
        pause = state.pending
        self.assertEqual((pause.kind, pause.options), ("race", ["pick", "none", "stop"]))
        self.assertIn("cat recommends a2", pause.reason)
        with self.assertRaises(EngineError):
            self.engine.reply("pick", pick="a3")
        self.engine.reply("pick", pick="a2")
        self.dispatcher.add(finish())
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual((mode.status, mode.pick), ("done", "a2"))
        self.assertEqual(state.undos, {})
        self.assertIn("racer 1 of 2", self.members["ann"].turns[0].role)
        self.assert_replays()

    def test_no_comparer_skips_the_comparison_and_says_so(self):
        self.start(finish())
        self.engine.send_message("找原因", mode="race", members=["ann", "bob"], level="read",
                                 comparer=None)
        self.engine.advance()
        self.assertIn("nobody compared", self.engine.state.pending.reason)
        self.assertEqual(len(self.steps()), 2)

    def test_the_dispatchers_member_may_compare(self):
        # It may compare, read-only, as an ordinary
        # assignment through the guards (it may also race).
        self.start("两份都看了\nPICK: a2")
        self.engine.send_message("找出启动慢的原因", mode="race", members=["ann", "bob"],
                                 level="read", comparer="lead")
        self.assertEqual(self.engine.advance(), "waiting")
        state = self.engine.state
        self.assertEqual(self.steps(), [("a1", "ann", "racer"), ("a2", "bob", "racer"),
                                        ("a3", "lead", "compare")])
        a3 = state.assignments["a3"]
        self.assertEqual((a3.purpose, a3.level, a3.checks), ("work", Level.READ, False))
        self.assertIn("You did not race", self.dispatcher.turns[0].brief)
        self.assertIn("lead recommends a2", state.pending.reason)
        self.engine.reply("pick", pick="a2")
        self.dispatcher.add(finish())
        self.assertEqual(self.engine.advance(), "finished")
        self.assert_replays()

    def test_the_default_comparer_is_the_dispatchers_member_when_nobody_else_can(self):
        self.start("PICK: a1")
        self.engine.send_message("找原因", mode="race", members=["ann", "bob", "cat"],
                                 level="read")
        self.assertEqual(self.engine.state.message("m1").comparer, "lead")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.steps()[-1], ("a4", "lead", "compare"))
        self.assertIn("lead recommends a1", self.engine.state.pending.reason)
        self.assert_replays()

    def test_the_dispatchers_member_races_like_any_member(self):
        # The user may tick it as a racer. Its racer step is work
        # as a member (a session of its own, the user's choice, no
        # self_assign); then it cannot compare, so the default comparer is
        # the first other member who does not race.
        self.dispatcher.levels = tuple(Level)
        self.start("lead 的答案", finish())
        sent = self.engine.send_message("找出启动慢的原因", mode="race", members=["lead", "ann"],
                                        level="read")
        self.assertEqual((sent.members, sent.comparer), (["lead", "ann"], "bob"))
        self.assertEqual(self.engine.advance(), "waiting")
        state = self.engine.state
        self.assertEqual(self.steps(), [("a1", "lead", "racer"), ("a2", "ann", "racer"),
                                        ("a3", "bob", "compare")])
        a1 = state.assignments["a1"]
        self.assertEqual((a1.purpose, a1.level, a1.source, a1.checks),
                         ("work", Level.READ, "user", False))
        turn = self.dispatcher.turns[0]
        self.assertEqual((turn.role, turn.resume_session), ("racer 1 of 2", None))
        self.assertIn("You are Lead, one member of a team", turn.brief)
        self.assertIn("You are racer 1 of 2", turn.brief)
        self.assertIn("### Copy 1: a1 by lead (finished)", self.members["bob"].turns[0].brief)
        self.assertEqual(state.pending.kind, "race")
        self.engine.reply("pick", pick="a1")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        # The dispatcher's record reads like any racer's step.
        prompt = self.dispatcher.prompts[-1]
        self.assertIn("a1 started: lead at level read, role racer 1 of 2, racer 1 of 2 of message "
                      "m1", prompt)
        self.assertIn("a1 by lead finished.", prompt)
        self.assertIn("The race m1 is over: the user kept the copy of a1.", prompt)
        self.assertIn("The user may tick your member as a racer", prompt)
        self.assert_replays()

    def test_nobody_compares_when_everyone_races(self):
        self.start(finish())
        sent = self.engine.send_message("赛", mode="race", members=["lead", "ann", "bob", "cat"],
                                        level="read")
        self.assertIsNone(sent.comparer)

    def test_race_refusals(self):
        self.start(finish())
        for kwargs, code in (
                ({"members": ["ann", "cat"], "level": "edit"}, "level_ceiling"),
                ({"members": ["ann", "bob"], "level": "edit"}, "no_repo"),
                ({"members": ["ann", "bob"], "level": "read", "comparer": "ann"},
                 "comparer_racer"),
                # lead may race, but never compare its own race.
                ({"members": ["ann", "lead"], "level": "read", "comparer": "lead"},
                 "comparer_racer"),
                # lead's tool enforces chat and read here.
                ({"members": ["ann", "lead"], "level": "edit"}, "level_ceiling"),
                ({"members": ["ann", "bob"], "level": "fly"}, "bad_level"),
                ({"members": ["ann"], "level": "read"}, "too_few_members")):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(MessageError) as cm:
                    self.engine.send_message("赛一下", mode="race", **kwargs)
                self.assertEqual(cm.exception.code, code)

    def test_every_racer_failing_ends_the_race(self):
        for mid in ("ann", "bob"):
            self.members[mid] = ScriptedMember(fail=ErrorEvent(ErrorCategory.OTHER, "down"))
        self.start_mode("赛", ModeRequest("race", ("ann", "bob"), level=Level.READ,
                                          comparer="cat"))
        self.engine.advance()
        mode = self.engine.state.modes["m1"]
        self.assertEqual(mode.status, "failed")
        self.assertEqual(self.steps(), [("a1", "ann", "racer"), ("a2", "bob", "racer")])
        self.assert_replays()


class SplitTest(ModeLoopCase):
    def test_the_dispatcher_proposes_the_user_changes_and_approves(self):
        self.start(assign("cat"), split(("ann", "写解析"), ("bob", "写测试")),
                   assign("ann", level="edit", role="implement", brief="写解析", part=1),
                   assign("bob", level="edit", role="test", brief="写测试", part=2),
                   assign("cat", role="review", brief="审查"), finish(),
                   write_approval="off")
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "做一个 CSV 导入", mode="split"))
        self.assertEqual(self.engine.advance(), "waiting")
        state = self.engine.state
        pause = state.pending
        self.assertEqual((pause.kind, pause.message_id), ("split", "m1"))
        self.assertIn("1. ann: 写解析", pause.reason)
        self.assertIn("propose the split", self.dispatcher.prompts[1])
        # The user changes part 2 and approves.
        with self.assertRaises(EngineError):
            self.engine.reply("approve", parts=[{"member": "ann", "text": "只有一部分"}])
        self.engine.reply("approve", parts=[{"member": "ann", "text": "写解析"},
                                            {"member": "bob", "text": "写测试，含空文件"}])
        self.assertEqual(self.engine.advance(), "finished")
        mode = state.modes["m1"]
        self.assertEqual(mode.status, "done")
        self.assertEqual([p["done_by"] for p in mode.parts], ["a5", "a7"])
        # The dispatcher saw the approved split as the user's decision.
        self.assertIn("The split the user approved (message m1)", self.dispatcher.prompts[2])
        self.assertIn("part 2, bob [not done]: 写测试，含空文件", self.dispatcher.prompts[2])
        self.assertEqual(self.steps(), [("a3", "lead", "split_plan")])
        self.assert_replays()

    def test_the_timeline_says_which_part_an_assignment_carries_out(self):
        # The page shows "part N" on the decision and on the
        # start of the work; other assignments have none.
        from crewdesk.server import record_view
        self.start(assign("cat"), split(("ann", "写解析"), ("bob", "写测试")),
                   assign("ann", level="edit", role="implement", brief="写解析", part=1),
                   assign("bob", level="edit", role="test", brief="写测试", part=2),
                   assign("cat", role="review", brief="审查"), finish(),
                   write_approval="off")
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "做一个 CSV 导入", mode="split"))
        self.engine.advance()
        self.engine.reply("approve")
        self.assertEqual(self.engine.advance(), "finished")
        views = [record_view(r, self.engine.state, {}) for r in self.engine.records]
        decisions = [v["decision"] for v in views
                     if v and v["kind"] == "decision" and v["action"] == "assign"]
        self.assertEqual([(d["to"], d.get("part")) for d in decisions],
                         [("cat", None), ("ann", 1), ("bob", 2), ("cat", None)])
        starts = [v for v in views if v and v["kind"] == "work_start"]
        self.assertEqual([(v["member"], v["part"]) for v in starts],
                         [("cat", None), ("ann", 1), ("bob", 2), ("cat", None)])

    def test_the_user_writes_the_parts_and_the_guards_hold_the_dispatcher_to_them(self):
        self.start_mode("做导入", ModeRequest("split", split="user",
                                              parts=(("ann", "写解析"), ("bob", "写测试"))),
                        assign("bob", level="edit", role="test", brief="写测试", part=1),
                        finish(),
                        assign("ann", level="edit", role="implement", brief="写解析", part=1),
                        assign("bob", level="edit", role="test", brief="写测试", part=2),
                        assign("cat", role="review", brief="审查"), finish(),
                        write_approval="off")
        self.assertEqual(self.engine.advance(), "waiting")
        rules = self.guards()
        self.assertIn(("split", "reject"), rules)  # bob is not the member of part 1
        self.assertEqual(rules[-1], ("finish_check", "pause"))  # parts were not done
        self.assertIn("part 1: ann; part 2: bob", self.engine.state.pending.reason)
        self.engine.reply("back")
        self.assertEqual(self.engine.advance(), "finished")
        mode = self.engine.state.modes["m1"]
        self.assertEqual(mode.status, "done")
        self.assertFalse(self.engine.state.direct_only)
        self.assert_replays()

    def test_a_part_assigned_without_its_number_is_not_done(self):
        # Seen in a real run: a real dispatcher twice assigned another
        # member's part without "part" (the reply format did not list the field
        # and said to add no other fields). The work is then not counted for the
        # part and finish_check pauses. The engine still does not guess the
        # part; the prompt now lists the field and says every part needs it.
        self.start_mode("做导入", ModeRequest("split", split="user",
                                              parts=(("ann", "写解析"), ("bob", "写测试"))),
                        assign("ann", level="edit", role="implement", brief="写解析", part=1),
                        assign("bob", level="edit", role="test", brief="写测试"),
                        assign("cat", role="review", brief="审查"), finish(),
                        write_approval="off")
        self.assertEqual(self.engine.advance(), "waiting")
        mode = self.engine.state.modes["m1"]
        self.assertEqual([p["done_by"] for p in mode.parts], ["a2", None])
        pause = self.engine.state.pending
        self.assertEqual(pause.rule, "finish_check")
        self.assertIn("parts of the split the user approved that are not done (part 2: bob)",
                      pause.reason)
        for prompt in self.dispatcher.prompts:
            self.assertIn('"part": <optional, splits only: the approved part it carries out, '
                          'as a number, e.g. 2>,', prompt)
            self.assertIn("Every part needs its number, whichever member it belongs to: work "
                          "assigned without it does not count for the part, which stays \"not "
                          "done\" until an assignment with its number finishes.", prompt)
            # Said once, in the split section, not again in the note on modes.
            self.assertEqual(prompt.count('"part": <its number>'), 1)
            self.assertIn("its parts and how to carry them out are listed below", prompt)
        self.assertIn("- part 2, bob [not done]: 写测试", self.dispatcher.prompts[-1])
        self.engine.reply("approve")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertIsNone(self.engine.state.modes["m1"].parts[1]["done_by"])
        self.assert_replays()

    def test_the_reply_format_lists_part_in_every_run(self):
        # The format is the same text in every run; a run without a split
        # has no split section, and "part" there is refused by the guard.
        self.start(assign("cat", part=1), finish())
        self.assertEqual(self.engine.advance(), "finished")
        first = self.dispatcher.prompts[0]
        shape = first[first.index('{"action": "assign"'):first.index('{"action": "ask_user"')]
        self.assertIn('"covers": ["<optional, reviews and tests only', shape)
        self.assertIn('"part": <optional, splits only: the approved part it carries out, as a '
                      'number, e.g. 2>', shape)
        self.assertNotIn("## The split", first)
        self.assertEqual(self.guards(), [("split", "reject")])
        self.assertIn("there is no approved split going on, so leave \"part\" out",
                      self.engine.state.guard_events[0]["reason"])

    def test_a_part_the_user_wrote_for_the_dispatchers_member(self):
        # The user may give the dispatcher's member a part. That is
        # the user's choice, so the dispatcher carrying out exactly that part
        # does not pause on self_assign; the first write is approved as for any
        # part. Other file-changing work it gives itself still pauses, and a
        # part that is not its own is refused.
        self.dispatcher.levels = tuple(Level)
        self.start_mode("做导入", ModeRequest("split", split="user",
                                              parts=(("lead", "写解析"), ("bob", "写测试"))),
                        assign("lead", level="edit", role="write", brief="写测试", part=2),
                        assign("lead", level="edit", role="implement", brief="写解析", part=1),
                        "lead 写好了解析",
                        assign("lead", level="edit", role="write", brief="再改一点"),
                        assign("lead", level="edit", role="write", brief="再改一点", part=1),
                        assign("bob", level="edit", role="test", brief="写测试", part=2),
                        assign("cat", role="review", brief="审查"), finish())
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("split", "reject"), ("write_approval", "pause")])
        self.assertIn("part 2 of the split m1 is bob's",
                      self.engine.state.guard_events[0]["reason"])
        self.engine.reply("approve")
        # Its part is done; more file-changing work for itself pauses as before.
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual((pause.rule, pause.message_id), ("self_assign", None))
        self.engine.reply("back")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.guards(), [("split", "reject"), ("write_approval", "pause"),
                                         ("self_assign", "pause"), ("split", "reject")])
        self.assertIn("already done", self.engine.state.guard_events[-1]["reason"])
        self.assertFalse(self.engine.state.self_assign_approved)
        mode = self.engine.state.modes["m1"]
        self.assertEqual(mode.status, "done")
        done = [self.engine.state.assignments[p["done_by"]] for p in mode.parts]
        self.assertEqual([(a.member, a.level) for a in done],
                         [("lead", Level.EDIT), ("bob", Level.EDIT)])
        # The dispatcher was told the part is its own and what that allows.
        prompt = self.dispatcher.prompts[1]
        self.assertIn("- part 1, lead, you [not done]: 写解析", prompt)
        self.assertIn("Part 1 is yours: the user's approval of the split covers it", prompt)
        self.assert_replays()

    def test_the_dispatcher_proposes_a_part_for_itself_and_approving_is_the_approval(self):
        self.dispatcher.levels = tuple(Level)
        self.start(assign("cat"), split(("lead", "写解析"), ("bob", "写测试")),
                   assign("lead", level="edit", role="implement", brief="写解析", part=1),
                   "lead 写好了解析",
                   assign("bob", level="edit", role="test", brief="写测试", part=2),
                   assign("cat", role="review", brief="审查"), finish(),
                   write_approval="first")
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "做一个 CSV 导入", mode="split"))
        self.assertEqual(self.engine.advance(), "waiting")
        pause = self.engine.state.pending
        self.assertEqual(pause.kind, "split")
        self.assertIn("Part 1 is the dispatcher's own (lead): approving the split also lets it "
                      "do that work itself, file-changing work included, with no second "
                      "question about giving itself work.", pause.reason)
        # The proposal turn was told it may give itself a part.
        proposal = self.dispatcher.prompts[1]
        self.assertIn("You may give yourself a part like any member, but do not prefer "
                      "yourself for being the dispatcher", proposal)
        self.assertIn("- lead (Lead)", proposal)
        self.engine.reply("approve")
        self.assertEqual(self.engine.advance(), "waiting")
        # Only the first write of the run, as for any member's part.
        self.assertEqual(self.engine.state.pending.rule, "write_approval")
        self.engine.reply("approve")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.guards(), [("write_approval", "pause")])
        self.assertFalse(self.engine.state.self_assign_approved)
        self.assertEqual(self.engine.state.modes["m1"].status, "done")
        self.assertEqual(self.engine.state.assignments["a5"].member, "lead")
        self.assert_replays()
        # Replayed from the log alone, the same.
        self.assertEqual(replay(read_log(self.engine.log.path).records), self.engine.state)

    def test_what_counts_is_what_the_user_approved(self):
        # The dispatcher proposed ann for part 1; the user gave it to lead.
        self.dispatcher.levels = tuple(Level)
        self.start(assign("cat"), split(("ann", "写解析"), ("bob", "写测试")),
                   assign("ann", level="edit", role="implement", brief="写解析", part=1),
                   assign("lead", level="edit", role="implement", brief="写解析", part=1),
                   "lead 写好了解析",
                   assign("bob", level="edit", role="test", brief="写测试", part=2),
                   assign("cat", role="review", brief="审查"), finish(),
                   write_approval="off")
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "做一个 CSV 导入", mode="split"))
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertNotIn("dispatcher's own", self.engine.state.pending.reason)
        self.engine.reply("approve", parts=[{"member": "lead", "text": "写解析"},
                                            {"member": "bob", "text": "写测试"}])
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.guards(), [("split", "reject")])
        self.assertIn("part 1 of the split m1 is lead's", self.engine.state.guard_events[0]["reason"])
        self.assertEqual([a.member for a in self.engine.state.work()], ["cat", "lead", "bob", "cat"])
        self.assert_replays()

    def test_a_split_sent_back_waives_nothing(self):
        self.dispatcher.levels = tuple(Level)
        self.start(assign("cat"), split(("lead", "写解析"), ("bob", "写测试")),
                   assign("lead", level="edit", role="implement", brief="写解析", part=1),
                   assign("lead", level="edit", role="implement", brief="写解析"),
                   write_approval="off")
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "做一个 CSV 导入", mode="split"))
        self.assertEqual(self.engine.advance(), "waiting")
        self.engine.reply("back")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.modes["m1"].status, "stopped")
        self.assertEqual(self.guards(), [("split", "reject"), ("self_assign", "pause")])
        self.assertIn("no approved split", self.engine.state.guard_events[0]["reason"])
        self.assertNotIn("lead", [a.member for a in self.engine.state.work()])
        self.assertFalse(self.engine.state.self_assign_approved)
        self.assert_replays()

    def test_no_split_and_back_end_the_split(self):
        self.start(assign("cat"), {"action": "no_split", "say": "太小了，不值得拆"}, finish())
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "改个错字", mode="split"))
        self.assertEqual(self.engine.advance(), "finished")
        mode = self.engine.state.modes["m1"]
        self.assertEqual(mode.status, "failed")
        self.assertIn("太小了", mode.reason)
        self.assert_replays()

    def test_back_at_the_split_card(self):
        self.start(assign("cat"), split(("ann", "a"), ("bob", "b")), finish())
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "拆一下", mode="split"))
        self.engine.advance()
        self.engine.reply("back")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.engine.state.modes["m1"].status, "stopped")
        self.assert_replays()

    def test_split_refusals(self):
        self.start(finish())
        for kwargs, code in (
                ({"split": "user", "parts": [{"member": "ann", "text": "x"}]},
                 "too_few_members"),
                ({"split": "user", "parts": [{"member": "ann", "text": "x"},
                                             {"member": "ann", "text": "y"}]},
                 "duplicate_member"),
                ({"split": "nobody"}, "bad_split"),
                ({"split": "dispatcher", "parts": [{"member": "ann", "text": "x"}]},
                 "bad_split"),
                ({"members": ["ann", "bob"], "comparer": "cat"}, "bad_request")):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(MessageError) as cm:
                    self.engine.send_message("拆", mode="split", **kwargs)
                self.assertEqual(cm.exception.code, code)

    def test_a_queued_mode_waits_for_the_pause_and_the_active_mode(self):
        """A debate sent while a split waits for its card starts after it."""
        self.start(assign("cat"), split(("ann", "a"), ("bob", "b")),
                   assign("ann", part=1), assign("bob", part=2), verdict(), finish())
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "拆一下", mode="split"))
        self.engine.advance()
        self.engine.send_message("辩论一下", mode="debate", members=["ann", "bob"])
        self.assertFalse(self.engine.can_advance())
        self.engine.reply("approve")
        # The split's working phase: the debate still waits for the split.
        self.assertEqual(self.engine.advance(), "finished")
        order = [(a.member, a.step) for a in self.engine.state.assignments.values()
                 if a.purpose == "work"]
        self.assertEqual(order[:2], [("cat", None), ("ann", None)])
        self.assertEqual(self.engine.state.modes["m1"].status, "done")
        self.assertEqual(self.engine.state.modes["m2"].status, "done")
        self.assertLess(self.engine.state.modes["m1"].ended_seq,
                        self.engine.state.modes["m2"].started_seq)
        self.assert_replays()

    def test_parse_helpers(self):
        config = team()
        levels = {m.id: tuple(Level) for m in config.members}
        with self.assertRaises(ValueError):
            parse_verdict('{"action": "verdict", "say": ""}')
        with self.assertRaises(ValueError):
            parse_verdict('{"action": "verdict", "say": "x", "to": "ann"}')
        self.assertEqual(parse_verdict('{"action": "verdict", "say": "x"}'), ("x", []))
        with self.assertRaises(ValueError):
            parse_split('{"action": "split", "say": "", "parts": [{"to": "ann", "part": "a"}]}',
                        config, levels)
        kind, parts, _ = parse_split(
            '{"action": "split", "parts": [{"to": "ann", "part": "a"}, {"to": "bob", '
            '"part": "b"}]}', config, levels)
        self.assertEqual((kind, len(parts)), ("split", 2))
        # The dispatcher may propose a part for itself.
        kind, parts, _ = parse_split(
            '{"action": "split", "parts": [{"to": "lead", "part": "a"}, {"to": "bob", '
            '"part": "b"}]}', config, levels)
        self.assertEqual([p["member"] for p in parts], ["lead", "bob"])


class SplitRemovedTest(ModeLoopCase):
    """Seen in a real run: a part of the dispatcher's proposal the
    user leaves empty at approval is work the user does not want done. It is
    recorded with the approval and rebuilt on replay; the dispatcher is told
    in every later turn of the run (the split over or not) and every member's
    brief after the approval says it. Prompt text with a record, not a guard."""

    REMOVED_HEAD = "## Parts the user removed from your split"
    MEMBER_HEAD = "## Work the user removed from the task"
    PROPOSAL = split(("ann", "写解析"), ("bob", "写测试"), ("cat", "写 README"))

    def propose(self, *later, **guards):
        """A run whose first step is cat's; meanwhile the user asks for a split,
        which the dispatcher proposes in three parts. Returns at the card."""
        self.start(assign("cat"), self.PROPOSAL, *later, **guards)
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "做一个 CSV 导入，写好 README", mode="split"))
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.kind, "split")

    def approvals(self):
        return [r.data for r in self.records(RecordType.USER_REPLY)
                if r.data["choice"] == "approve"]

    def test_an_emptied_part_is_recorded_replayed_and_told(self):
        from crewdesk import server
        from crewdesk.engine.log import UserMessage
        from crewdesk.engine.prompts import message_brief
        self.propose(assign("ann", level="edit", role="implement", brief="写解析", part=1),
                     assign("bob", level="edit", role="test", brief="写测试", part=2),
                     # After the split: the stray assignment of that real run.
                     assign("cat", role="review", brief="审查，再看看 README"),
                     finish(), write_approval="off")
        before = self.dispatcher.prompts[1]
        self.assertNotIn(self.REMOVED_HEAD, before)
        self.engine.reply("approve", parts=[{"member": "ann", "text": "写解析"},
                                            {"member": "bob", "text": "写测试"},
                                            {"member": "cat", "text": " \n "}])
        removed = [{"member": "cat", "text": "写 README"}]
        self.assertEqual(self.approvals()[0]["removed"], removed)
        self.assertEqual([p["member"] for p in self.approvals()[0]["parts"]], ["ann", "bob"])
        self.assertEqual(self.engine.advance(), "finished")
        state = self.engine.state
        self.assertEqual(state.modes["m1"].removed, removed)
        self.assertEqual(state.removed_parts(), [dict(removed[0], message="m1")])
        self.assertEqual(state.modes["m1"].status, "done")
        # The dispatcher: during the split (with the approved parts) and after
        # it ended (no split section any more), once per prompt.
        prompts = self.dispatcher.prompts
        self.assertEqual(len(prompts), 6)
        during, after = prompts[2], prompts[4]
        self.assertIn("## The split the user approved (message m1)", during)
        self.assertNotIn("## The split the user approved", after)
        for prompt in (during, after, prompts[5]):
            self.assertEqual(prompt.count(self.REMOVED_HEAD), 1)
            self.assertIn("split you proposed (message m1):\n- cat: 写 README\n", prompt)
            self.assertIn("do not assign it, to anyone, as a part or as ordinary work, even "
                          "though the original request mentions it", prompt)
            # "left out" only for what in the end was not done.
            self.assertIn("say that a removed part was left out at the user's choice only if "
                          "it was in the end not done", prompt)
            self.assertIn("folded into another part that was done, report it as done", prompt)
        # Members: the part assignments and the ordinary one after the split;
        # not cat's first step, given before the approval.
        cat_first, cat_after = (t.brief for t in self.members["cat"].turns)
        self.assertNotIn(self.MEMBER_HEAD, cat_first)
        for brief in (self.members["ann"].turns[0].brief, self.members["bob"].turns[0].brief,
                      cat_after):
            self.assertEqual(brief.count(self.MEMBER_HEAD), 1)
            self.assertIn("do not do it even if it seems to be missing, unless your assignment "
                          "below asks for it:\n- 写 README (proposed for cat)", brief)
        # The user's own "@name" gets it too, in its own words.
        direct = message_brief(self.engine.config, state, UserMessage(
            id="m9", text="@cat 看看", seq=999, to="cat", level="read"))
        self.assertIn("unless the user's message to you below asks for it:", direct)
        # The same after replaying the log and after a restart.
        self.assert_replays()
        self.assertEqual(replay(read_log(self.engine.log.path).records).removed_parts(),
                         state.removed_parts())
        # The page: the reply in the timeline and the split's state.
        replayer = server.Replayer()
        views = [replayer.apply(r)["view"] for r in self.engine.records]
        reply = [v for v in views if v and v["kind"] == "reply" and v["choice"] == "approve"][0]
        self.assertEqual(reply["removed"], removed)
        st = replayer.state_json({"by": "here"})
        self.assertEqual(st["modes"][0]["removed"], removed)

    def test_removed_parts_are_seen_by_a_restarted_run(self):
        self.propose(assign("ann", level="edit", role="implement", brief="写解析", part=1),
                     write_approval="off")
        self.engine.reply("approve", parts=[{"member": "ann", "text": "写解析"},
                                            {"member": "bob", "text": ""},
                                            {"member": "cat", "text": "写 README"}])
        engine = self.resume()
        self.assertEqual(engine.state.removed_parts(),
                         [{"member": "bob", "text": "写测试", "message": "m1"}])
        self.dispatcher.add(assign("cat", role="review", brief="审查", part=2), finish())
        engine.advance()
        self.assertIn("- bob: 写测试\n", self.dispatcher.prompts[2])
        self.assertIn("- 写测试 (proposed for bob)", self.members["ann"].turns[0].brief)

    def test_approving_unchanged_or_changed_parts_removes_nothing(self):
        from crewdesk.engine.prompts import dispatcher_prompt, member_brief
        from crewdesk.protocol import AssignDecision
        cases = {
            "as proposed, no rows": None,
            "the same rows": [{"member": "ann", "text": "写解析"},
                              {"member": "bob", "text": "写测试"},
                              {"member": "cat", "text": "写 README"}],
            # Who does a row and what it says changed: not removed (the
            # dispatcher sees the approved parts as they are).
            "changed rows": [{"member": "ann", "text": "写解析，含出错的行"},
                             {"member": "cat", "text": "写测试"},
                             {"member": "bob", "text": "写 README 和用法"}],
        }
        for name, rows in cases.items():
            with self.subTest(name):
                self.setUp()
                self.propose()
                self.engine.reply("approve", parts=rows)
                self.assertNotIn("removed", self.approvals()[0])
                state = self.engine.state
                self.assertEqual(state.modes["m1"].removed, [])
                self.assertEqual(state.removed_parts(), [])
                prompt = dispatcher_prompt(self.engine.config, state, self.engine.records,
                                           self.engine.ctx.levels)
                self.assertNotIn(self.REMOVED_HEAD, prompt)
                self.assertIn("## The split the user approved", prompt)
                brief = member_brief(self.engine.config, state, AssignDecision(
                    to="ann", brief="写解析", level=Level.READ, part=1))
                self.assertNotIn(self.MEMBER_HEAD, brief)
                self.assert_replays()

    def test_rows_that_cannot_be_matched_by_position_are_refused(self):
        self.propose()
        before = len(read_log(self.engine.log.path).records)
        for rows in ([{"member": "ann", "text": "写解析"}, {"member": "bob", "text": "写测试"}],
                     [{"member": "ann", "text": "写解析"}, {"member": "bob", "text": "写测试"},
                      {"member": "cat", "text": ""}, {"member": "lead", "text": "x"}]):
            with self.subTest(rows=len(rows)):
                with self.assertRaises(EngineError) as cm:
                    self.engine.reply("approve", parts=rows)
                self.assertIn("one row per proposed part", str(cm.exception))
        self.assertEqual(len(read_log(self.engine.log.path).records), before)
        self.assertEqual(self.engine.state.pending.kind, "split")

    def test_an_old_log_without_the_field_replays(self):
        self.propose()
        self.engine.reply("approve", parts=[{"member": "ann", "text": "写解析"},
                                            {"member": "bob", "text": "写测试"},
                                            {"member": "cat", "text": ""}])
        records = read_log(self.engine.log.path).records
        # Before 2026-12-13 an approval carried the kept parts only.
        old = [LogRecord(r.seq, r.ts, r.type, r.source,
                         {k: v for k, v in r.data.items() if k != "removed"})
               for r in records]
        self.assertNotEqual([r.data for r in old], [r.data for r in records])
        state = replay(old)
        self.assertTrue(state.modes["m1"].approved)
        self.assertEqual(state.modes["m1"].removed, [])
        self.assertEqual(state.removed_parts(), [])

    def test_the_record_is_checked(self):
        part = {"member": "cat", "text": "写 README"}
        parts = [{"member": "ann", "text": "a"}, {"member": "bob", "text": "b"}]
        validate_record_data(RecordType.USER_REPLY, {
            "pause_id": "p1", "choice": "approve", "parts": parts, "removed": [part]})
        for data in ({"pause_id": "p1", "choice": "approve", "removed": [part]},
                     {"pause_id": "p1", "choice": "approve", "parts": parts, "removed": []},
                     {"pause_id": "p1", "choice": "approve", "parts": parts,
                      "removed": [{"member": "cat"}]}):
            with self.subTest(data=data):
                with self.assertRaises(ProtocolError):
                    validate_record_data(RecordType.USER_REPLY, data)

    def test_a_split_the_user_writes_removes_nothing(self):
        self.start_mode("做导入", ModeRequest("split", split="user",
                                              parts=(("ann", "写解析"), ("bob", "写测试"))),
                        assign("ann", level="edit", role="implement", brief="写解析", part=1),
                        assign("bob", level="edit", role="test", brief="写测试", part=2),
                        assign("cat", role="review", brief="审查"), finish(),
                        write_approval="off")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.engine.state.removed_parts(), [])
        for prompt in self.dispatcher.prompts:
            self.assertNotIn(self.REMOVED_HEAD, prompt)
        for mid in ("ann", "bob", "cat"):
            for turn in self.members[mid].turns:
                self.assertNotIn(self.MEMBER_HEAD, turn.brief)
        self.assert_replays()

    def test_a_split_sent_back_then_proposed_again(self):
        # Back at the card removes nothing (no approval); the split the user
        # asks for again is proposed again, and its approval is what counts.
        self.propose(assign("cat", brief="再看看"), self.PROPOSAL)
        self.engine.reply("back")
        self.members["cat"].actions.append(lambda turn: self.engine.send_message(
            "还是拆开做吧", mode="split"))
        self.assertEqual(self.engine.advance(), "waiting")
        state = self.engine.state
        self.assertEqual(state.modes["m1"].status, "stopped")
        self.assertEqual(state.removed_parts(), [])
        self.assertNotIn(self.REMOVED_HEAD, self.dispatcher.prompts[2])
        self.assertEqual((state.pending.kind, state.pending.message_id), ("split", "m2"))
        self.engine.reply("approve", parts=[{"member": "ann", "text": "写解析"},
                                            {"member": "bob", "text": ""},
                                            {"member": "cat", "text": "写 README"}])
        self.assertEqual(state.removed_parts(),
                         [{"member": "bob", "text": "写测试", "message": "m2"}])
        self.assertEqual(state.modes["m1"].removed, [])
        self.assert_replays()

    def test_a_later_split_proposal_is_told_and_steps_of_other_modes_are_not(self):
        from crewdesk.engine.log import ModeState
        from crewdesk.engine.prompts import (
            compare_brief, debate_brief, judge_prompt, racer_brief, split_prompt)
        self.propose()
        self.engine.reply("approve", parts=[{"member": "ann", "text": "写解析"},
                                            {"member": "bob", "text": "写测试"},
                                            {"member": "cat", "text": ""}])
        config, state = self.engine.config, self.engine.state
        later = ModeState(message="m1", mode="split", split="dispatcher")
        self.assertEqual(split_prompt(config, state, self.engine.records, self.engine.ctx.levels,
                                      later).count(self.REMOVED_HEAD), 1)
        race = ModeState(message="m1", mode="race", members=["ann", "bob"], level="read",
                         comparer="cat")
        debate = ModeState(message="m1", mode="debate", members=["ann", "bob"])
        for text in (racer_brief(config, state, race, "ann", Level.READ),
                     compare_brief(config, state, race, Level.READ, []),
                     debate_brief(config, state, debate, "ann", 1, Level.READ),
                     judge_prompt(config, state, debate)):
            self.assertNotIn(self.MEMBER_HEAD, text)
            self.assertNotIn(self.REMOVED_HEAD, text)


# ---------------------------------------------------------------------------
# Races that change files


@unittest.skipIf(GIT is None, "git is not installed")
class FileRaceTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        make_repo(self.workdir)  # a.txt = "one\n"
        self.dispatcher = ScriptedDispatcher()
        self.members = {
            "ann": ScriptedMember(files=(), actions=[put("a.txt", b"ann\n")]),
            "bob": ScriptedMember(files=(), actions=[put("a.txt", b"bob\n"),
                                                     ]),
            "cat": ScriptedMember(files=(), reply="bob 的更好\nPICK: a2"),
        }
        self.members["bob"].actions[0] = self._bob

    @staticmethod
    def _bob(turn):
        put("a.txt", b"bob\n")(turn)
        put("b.txt", b"new\n")(turn)

    def adapters(self):
        out = {"lead-tool": self.dispatcher}
        out.update({f"{mid}-tool": m for mid, m in self.members.items()})
        return out

    def start(self, *replies, mode=None, **guards):
        self.dispatcher.add(*replies)
        self.engine = Engine.start(
            self.runs_dir, "把 a.txt 改好", team(**guards), self.adapters(), self.workdir,
            run_id="run-1", fsync=False,
            mode=mode or ModeRequest("race", ("ann", "bob"), level=Level.EDIT, comparer="cat"))
        return self.engine

    def resume(self):
        self.engine = Engine.resume(self.engine.log.path, self.adapters(), fsync=False)
        return self.engine

    def files(self):
        out = {}
        for name in sorted(os.listdir(self.workdir)):
            if name != ".git":
                with open(os.path.join(self.workdir, name), "rb") as f:
                    out[name] = f.read()
        return out

    def assert_replays(self):
        self.assertEqual(replay_file(self.engine.log.path), self.engine.state)

    def race_to_the_choice(self, **guards):
        self.start(**guards)
        self.assertEqual(self.engine.advance(), "waiting")
        if self.engine.state.pending.kind == "guard":
            self.engine.reply("approve")
            self.assertEqual(self.engine.advance(), "waiting")
        return self.engine.state

    def test_happy_path_with_one_approval_and_a_put_back(self):
        start = self.files()
        state = self.race_to_the_choice(write_approval="every")
        # One approval for the whole race, even with "every".
        guards = [r.data for r in self.engine.records if r.type == "guard"]
        self.assertEqual([g["rule"] for g in guards], ["write_approval"])
        self.assertIn("covers the whole race", guards[0]["reason"])
        self.assertEqual(self.files(), start)  # back at the start after each racer
        mode = state.modes["m1"]
        self.assertEqual(mode.restores, {"a1": "u1", "a2": "u2"})
        self.assertEqual([state.undos[u].purpose for u in ("u1", "u2")],
                         ["race_restore", "race_restore"])
        # Racer 2 started from the start, not from racer 1's copy.
        compare = self.members["cat"].turns[0].brief
        self.assertIn("-one\n+ann", compare)
        self.assertIn("-one\n+bob", compare)
        self.assertIn("b.txt", compare)
        self.assertEqual(self.members["cat"].turns[0].level, Level.READ)
        self.assertFalse(state.assignments["a3"].checks)
        self.assertIn("cat recommends a2", state.pending.reason)
        self.engine.reply("pick", pick="a2")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.files(), {"a.txt": b"bob\n", "b.txt": b"new\n"})
        self.assertEqual((mode.status, mode.pick, mode.putback), ("done", "a2", "u3"))
        self.assertEqual((state.undos["u3"].purpose, state.undos["u3"].target),
                         ("race_pick", "u2"))
        self.assertEqual(state.pending.kind, "message")  # started by a race
        self.assertIn("started with a race", state.pending.reason)
        lines = steps_text(state, None)
        self.assertTrue(any("race" in line and "u3" in line for line in lines), lines)
        entries = {e["id"]: e for e in step_entries(state, None)}
        self.assertEqual(entries["u3"]["purpose"], "race_pick")
        self.assertEqual(entries["u1"]["message"], "m1")
        self.assert_replays()
        # The put-back is undone like any undo.
        undo(self.engine.log.path, "u3", fsync=False)
        self.assertEqual(self.files(), start)

    def test_the_dispatchers_member_races_and_its_copy_is_kept(self):
        # lead races at edit beside ann. The race's one write
        # approval covers it too; no self_assign (the user ticked it).
        start = self.files()
        self.dispatcher.levels = tuple(Level)

        def lead_writes(brief):
            with open(os.path.join(self.workdir, "a.txt"), "wb") as f:
                f.write(b"lead\n")
            return "lead 改好了"

        self.start(lead_writes, mode=ModeRequest("race", ("lead", "ann"), level=Level.EDIT,
                                                 comparer="cat"))
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.rule, "write_approval")
        self.assertIn("lets lead, ann change files", self.engine.state.pending.reason)
        self.engine.reply("approve")
        self.assertEqual(self.engine.advance(), "waiting")
        state = self.engine.state
        self.assertEqual(state.pending.kind, "race")
        self.assertEqual([r.data["rule"] for r in self.engine.records if r.type == "guard"],
                         ["write_approval"])
        self.assertEqual(self.files(), start)
        self.assertEqual(state.modes["m1"].restores, {"a1": "u1", "a2": "u2"})
        compare = self.members["cat"].turns[0].brief
        self.assertIn("### Copy 1: a1 by lead (finished)", compare)
        self.assertIn("-one\n+lead", compare)
        self.engine.reply("pick", pick="a1")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.files()["a.txt"], b"lead\n")
        self.assertEqual((state.modes["m1"].status, state.modes["m1"].pick), ("done", "a1"))
        self.assertEqual(self.dispatcher.turns[0].role, "racer 1 of 2")
        self.assert_replays()

    def test_none_keeps_the_start(self):
        start = self.files()
        self.race_to_the_choice()
        self.engine.reply("none")
        self.engine.advance()
        self.assertEqual(self.files(), start)
        mode = self.engine.state.modes["m1"]
        self.assertEqual((mode.status, mode.pick), ("done", None))
        self.assertIn("none", mode.reason)
        self.assert_replays()

    def test_a_put_back_conflict_is_refused_and_the_choice_comes_back(self):
        state = self.race_to_the_choice()
        with open(os.path.join(self.workdir, "a.txt"), "wb") as f:
            f.write(b"mine\n")
        self.engine.reply("pick", pick="a1")
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.files()["a.txt"], b"mine\n")
        mode = state.modes["m1"]
        self.assertEqual(mode.refusals[0]["pick"], "a1")
        self.assertEqual(mode.refusals[0]["conflicts"][0]["path"], "a.txt")
        self.assertEqual(state.pending.kind, "race")
        self.assertIn("could not be put back", state.pending.reason)
        self.assertEqual(len(state.undos), 2)  # nothing was undone
        # After moving the change away, the same pick works.
        with open(os.path.join(self.workdir, "a.txt"), "wb") as f:
            f.write(b"one\n")
        self.engine.reply("pick", pick="a1")
        self.engine.advance()
        self.assertEqual(self.files()["a.txt"], b"ann\n")
        self.assertEqual(mode.pick, "a1")
        self.assert_replays()

    def test_a_failing_racer_is_marked_and_its_changes_taken_back(self):
        def half_then_fail(turn):
            put("a.txt", b"half\n")(turn)
        self.members["ann"] = ScriptedMember(files=(), actions=[half_then_fail],
                                             fail=ErrorEvent(ErrorCategory.OTHER, "broke"))
        start = self.files()
        state = self.race_to_the_choice()
        self.assertFalse(state.assignments["a1"].ok)
        self.assertEqual(state.modes["m1"].restores["a1"], "u1")
        self.assertIn("a2 (bob)", state.pending.reason)
        self.assertNotIn("a1 (ann)", state.pending.reason)
        self.assertIn("FAILED", self.members["cat"].turns[0].brief)
        with self.assertRaises(EngineError):
            self.engine.reply("pick", pick="a1")
        self.engine.reply("none")
        self.engine.advance()
        self.assertEqual(self.files(), start)
        self.assert_replays()

    def test_stop_mid_race_restores_the_start(self):
        """The server's stop: the racer is interrupted (the executor closes it,
        the engine takes the snapshot after), then ``stop``."""
        class Interrupted(BaseException):
            pass

        def write_then_stop(turn):
            put("a.txt", b"bob half\n")(turn)
            raise Interrupted()
        self.members["bob"].actions = [write_then_stop]
        start = self.files()
        self.start(write_approval="off")
        with self.assertRaises(Interrupted):
            self.engine.advance()
        self.assertEqual(self.files()["a.txt"], b"bob half\n")
        self.engine.stop("停")
        state = self.engine.state
        self.assertEqual(self.files(), start)
        self.assertEqual(state.status, "stopped")
        self.assertEqual(state.modes["m1"].status, "stopped")
        self.assertEqual(set(state.modes["m1"].restores), {"a1", "a2"})
        self.assert_replays()

    def test_stop_at_the_choice_keeps_the_start(self):
        start = self.files()
        self.race_to_the_choice()
        self.engine.reply("stop")
        self.assertEqual(self.files(), start)
        self.assertEqual(self.engine.state.modes["m1"].status, "stopped")
        self.assert_replays()

    def test_resume_after_a_crash_mid_race(self):
        def crash(turn):
            put("a.txt", b"ann half\n")(turn)
            raise KeyboardInterrupt
        self.members["ann"].actions = [crash]
        start = self.files()
        self.start(write_approval="off")
        with self.assertRaises(KeyboardInterrupt):
            self.engine.advance()
        # Only the log is read again.
        self.members["ann"].actions = []
        self.resume()
        self.assertEqual(self.engine.advance(), "waiting")
        state = self.engine.state
        self.assertEqual(self.engine.state.pending.kind, "race")
        self.assertEqual(set(state.modes["m1"].restores), {"a1", "a2"})
        self.assertEqual(self.files(), start)
        self.engine.reply("pick", pick="a2")
        self.engine.advance()
        self.assertEqual(self.files()["a.txt"], b"bob\n")
        self.assert_replays()

    def test_resume_after_a_crash_between_a_racer_and_its_restore(self):
        start = self.files()
        self.start(write_approval="off")
        engine = self.engine
        real = engine._race_restore
        calls = []

        def crash_once(mode, racer):
            if not calls:
                calls.append(racer)
                raise KeyboardInterrupt
            real(mode, racer)
        engine._race_restore = crash_once
        with self.assertRaises(KeyboardInterrupt):
            engine.advance()
        self.assertEqual(self.files()["a.txt"], b"ann\n")
        self.resume()
        self.engine.advance()
        self.assertEqual(self.files(), start)
        self.assertEqual(self.engine.state.pending.kind, "race")
        self.assert_replays()

    def test_back_at_the_budget_pause_ends_the_race_without_a_choice(self):
        start = self.files()
        self.start(write_approval="off", max_steps=1)
        self.assertEqual(self.engine.advance(), "waiting")
        self.assertEqual(self.engine.state.pending.kind, "guard")
        self.engine.reply("back")
        self.engine.advance()
        mode = self.engine.state.modes["m1"]
        self.assertEqual(mode.status, "stopped")
        self.assertEqual(self.files(), start)
        self.assertEqual(mode.restores, {"a1": "u1"})
        self.assert_replays()

    def test_a_race_message_queued_behind_a_running_assignment(self):
        def send(turn):
            self.engine.send_message("赛一下", mode="race", members=["ann", "bob"],
                                     comparer=None)
        self.members["cat"].actions = [send]
        self.dispatcher.add(assign("cat"), assign("cat", role="review", brief="审查"), finish())
        self.engine = Engine.start(self.runs_dir, "看看", team(write_approval="off"),
                                   self.adapters(), self.workdir, run_id="run-1", fsync=False)
        self.assertEqual(self.engine.advance(), "waiting")
        state = self.engine.state
        self.assertEqual(state.pending.kind, "race")
        self.assertEqual(state.modes["m1"].level, "edit")  # the default level
        self.engine.reply("pick", pick="a3")
        self.assertEqual(self.engine.advance(), "finished")
        self.assertEqual(self.files()["a.txt"], b"ann\n")
        self.assertIn("m1", self.dispatcher.prompts[-1])
        # The kept copy still needed a review: the second cat turn gave it.
        self.assertEqual(self.engine.state.assignments["a6"].checks, True)
        self.assert_replays()

    def test_show_lines(self):
        self.race_to_the_choice()
        self.engine.reply("pick", pick="a2")
        self.engine.advance()
        lines = [describe_record(r, self.engine.state).get("what") for r in self.engine.records]
        text = "\n".join(x for x in lines if x)
        self.assertIn("race", text)
        self.assertIn("a2", text)


def console(answers):
    import io
    from crewdesk.cli import Console
    out = io.StringIO()
    feed = list(answers)

    def ask(prompt):
        if not feed:
            raise EOFError
        return feed.pop(0)
    return Console(out, ask), out


class TerminalTest(ModeLoopCase):
    def test_resume_answers_a_race_and_a_split(self):
        from crewdesk.cli import EXIT_WAITING, drive
        self.members["cat"].reply = "看完了\nPICK: a1\n"
        self.start_mode("找原因", ModeRequest("race", ("ann", "bob"), level=Level.READ,
                                              comparer="cat"))
        con, out = console(["a9", "a1"])
        self.assertEqual(drive(con, self.engine), EXIT_WAITING)
        text = out.getvalue()
        self.assertIn("a1: the copy of ann (recommended)", text)
        self.assertIn("Please type one of: a1, a2, none, stop", text)
        self.assertEqual(self.engine.state.modes["m1"].pick, "a1")
        # The run (started by a race) now waits for a message; a split sent
        # from the page is approved in the terminal.
        self.engine.send_message("拆开做", mode="split")
        self.dispatcher.add(split(("ann", "a"), ("bob", "b")), assign("ann", part=1),
                            assign("bob", part=2), finish())
        con, out = console(["1", ""])
        from crewdesk.cli import EXIT_OK
        self.assertEqual(drive(con, self.resume()), EXIT_OK)
        self.assertIn("This is about your split m2", out.getvalue())
        self.assertEqual(self.engine.state.modes["m2"].status, "done")
        self.assert_replays()

    def test_stop_from_a_race_pause(self):
        from crewdesk.cli import EXIT_STOPPED, drive
        self.start_mode("找原因", ModeRequest("race", ("ann", "bob"), level=Level.READ))
        con, out = console(["stop"])
        self.assertEqual(drive(con, self.engine), EXIT_STOPPED)
        self.assertEqual(self.engine.state.modes["m1"].status, "stopped")


# ---------------------------------------------------------------------------
# Records


class ModeRecordTest(unittest.TestCase):
    def test_record_validation(self):
        ok = {"message_id": "m2", "text": "t", "mode": "race", "members": ["ann", "bob"],
              "level": "edit", "comparer": "cat"}
        validate_record_data(RecordType.USER_MESSAGE, ok)
        for bad in ({**ok, "members": ["ann"]}, {**ok, "comparer": "ann"},
                    {**ok, "to": "ann"}, {**ok, "mode": "debate"},
                    {"message_id": "m2", "text": "t", "mode": "split", "split": "user"}):
            with self.subTest(bad=bad), self.assertRaises(ProtocolError):
                validate_record_data(RecordType.USER_MESSAGE, bad)
        validate_record_data(RecordType.MODE, {"message_id": "m1", "event": "ended",
                                               "outcome": "done", "pick": "a2"})
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.MODE, {"message_id": "m1", "event": "ended",
                                                   "outcome": "maybe"})
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.UNDO, {
                "undo_id": "u1", "target": "a1", "mode": "alone", "undoes": ["a1"],
                "restores": [], "overwrote": [], "message_id": "m1"})

    def test_old_logs_replay_unchanged(self):
        lines = [
            {"seq": 1, "ts": "2026-12-01T00:00:00.000+00:00", "type": "run_started",
             "source": "user", "data": {"run_id": "old", "request": "旧的请求"}},
        ]
        state = replay([LogRecord.from_json(obj) for obj in lines])
        self.assertEqual(state.modes, {})
        self.assertIsNone(state.active_mode())


if __name__ == "__main__":
    unittest.main()
