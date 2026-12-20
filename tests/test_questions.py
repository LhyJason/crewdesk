"""Several questions in one ask_user: format, replay, guards, briefs, terminal."""

import json
import os
import unittest

from crewdesk import cli
from crewdesk.engine.decision import DecisionError, extract_decision
from crewdesk.engine.log import ReplayError, replay_file
from crewdesk.protocol import (
    MAX_QUESTIONS_PER_ASK,
    AskUserDecision,
    ProtocolError,
    RecordType,
    Source,
    UserQuestion,
    decision_from_json,
    validate_record_data,
)
from loop_support import LoopTestCase, assign, finish
from test_cli import CliTestCase, Typist
from test_records import START, build, dispatch_turn, done


def asks(*questions, say=None) -> dict:
    """An ask_user decision with several questions; each item is a question
    text or a (question, options, why) tuple."""
    items = []
    for q in questions:
        if isinstance(q, str):
            items.append({"question": q})
        else:
            text, options, why = q
            item = {"question": text}
            if options:
                item["options"] = list(options)
            if why:
                item["why"] = why
            items.append(item)
    out = {"action": "ask_user", "questions": items}
    if say:
        out["say"] = say
    return out


NAME = ("程序叫什么名字？", ("wc.py", "wordcount.py"), "命名归用户定")
LANG = ("错误信息用中文还是英文？", ("中文", "英文"), None)
EMPTY = ("空文件输出什么？", (), "行为归用户定")


def reply(decision: dict) -> str:
    return "Let me ask.\n```json\n" + json.dumps(decision, ensure_ascii=False) + "\n```"


class DecisionFormatTests(unittest.TestCase):
    def test_several_questions(self):
        decision = extract_decision(reply(asks(NAME, LANG, EMPTY, say="先定三件事")))
        self.assertIsInstance(decision, AskUserDecision)
        self.assertEqual(decision.say, "先定三件事")
        self.assertEqual(decision.questions, (
            UserQuestion("程序叫什么名字？", ("wc.py", "wordcount.py"), "命名归用户定"),
            UserQuestion("错误信息用中文还是英文？", ("中文", "英文")),
            UserQuestion("空文件输出什么？", (), "行为归用户定"),
        ))
        self.assertEqual(decision.to_json(), asks(NAME, LANG, EMPTY, say="先定三件事"))
        self.assertEqual(decision_from_json(decision.to_json()), decision)

    def test_the_old_single_form_still_works(self):
        old = {"action": "ask_user", "question": "中文还是英文？", "options": ["中文", "英文"],
               "why": "w"}
        decision = decision_from_json(old)
        self.assertEqual(decision.questions, (UserQuestion("中文还是英文？", ("中文", "英文"), "w"),))
        self.assertEqual(decision.to_json(), old)
        self.assertEqual(AskUserDecision.single("中文还是英文？", ("中文", "英文"), "w").to_json(),
                         old)

    def test_one_question_in_a_list_is_written_in_the_single_form(self):
        decision = decision_from_json(asks(LANG))
        self.assertEqual(decision.to_json(), {"action": "ask_user",
                                              "question": "错误信息用中文还是英文？",
                                              "options": ["中文", "英文"]})

    def test_empty_options_and_null_fields_mean_left_out(self):
        decision = decision_from_json({"action": "ask_user", "question": None, "questions": [
            {"question": "a", "options": [], "why": None}, {"question": "b"}]})
        self.assertEqual(decision.questions, (UserQuestion("a"), UserQuestion("b")))

    def test_the_limit_is_accepted_and_one_more_is_rejected(self):
        many = [f"question {i}" for i in range(MAX_QUESTIONS_PER_ASK)]
        self.assertEqual(len(decision_from_json(asks(*many)).questions), MAX_QUESTIONS_PER_ASK)
        with self.assertRaises(ProtocolError) as ctx:
            decision_from_json(asks(*many, "one too many"))
        self.assertIn(f"at most {MAX_QUESTIONS_PER_ASK} questions", str(ctx.exception))
        with self.assertRaises(ProtocolError):
            AskUserDecision(questions=tuple(UserQuestion(q) for q in many + ["x"]))

    def test_invalid_shapes(self):
        two = asks("a", "b")
        cases = {
            "both forms": (dict(two, question="c"), "not both"),
            "options next to the list": (dict(two, options=["x"]), "not both"),
            "why next to the list": (dict(two, why="w"), "not both"),
            "empty list": ({"action": "ask_user", "questions": []}, "must not be empty"),
            "not a list": ({"action": "ask_user", "questions": "a? b?"},
                           "expected an array of questions"),
            "item not an object": ({"action": "ask_user", "questions": ["a?"]},
                                   "questions[0]: expected a JSON object"),
            "item without question": ({"action": "ask_user", "questions": [
                {"question": "a"}, {"options": ["x"]}]}, "questions[1].question: required"),
            "item with an empty question": ({"action": "ask_user", "questions": [
                {"question": "  "}]}, "must not be empty"),
            "item with an unknown field": ({"action": "ask_user", "questions": [
                {"question": "a", "default": "x"}]}, "unknown field(s): default"),
            "item options not a list": ({"action": "ask_user", "questions": [
                {"question": "a", "options": "x"}]}, "expected an array of strings"),
            "item with an empty option": ({"action": "ask_user", "questions": [
                {"question": "a", "options": ["x", ""]}]}, "must not be empty"),
            "the same question twice": (asks("a?", " a? "), "asked twice"),
            "no question at all": ({"action": "ask_user", "say": "hm"},
                                   "decision.question: required"),
            "unknown top-level field": (dict(two, default="x"), "unknown field(s): default"),
        }
        for name, (obj, message) in cases.items():
            with self.subTest(name):
                with self.assertRaises(DecisionError) as ctx:
                    extract_decision(reply(obj))
                self.assertIn(message, str(ctx.exception))


class PauseRecordTests(unittest.TestCase):
    PAUSE = {"pause_id": "p1", "kind": "question", "reason": "r", "options": ["continue", "stop"]}

    def test_valid(self):
        validate_record_data(RecordType.PAUSED, dict(self.PAUSE, question_ids=["q1", "q2"]))
        validate_record_data(RecordType.PAUSED, dict(self.PAUSE, question_id="q1"))
        validate_record_data(RecordType.DECISION, {"assignment_id": "a1",
                                                   "decision": asks("a", "b")})

    def test_invalid(self):
        cases = [
            (dict(self.PAUSE, question_id="q1", question_ids=["q1", "q2"]), "not both"),
            (dict(self.PAUSE, question_ids=["q1"]), "two or more"),
            (dict(self.PAUSE, question_ids=["q1", "q1"]), "listed twice"),
            (dict(self.PAUSE, question_ids="q1"), "expected an array"),
            (dict(self.PAUSE, kind="guard", rule="budget", question_ids=["q1", "q2"]),
             "only a question pause"),
            (dict(self.PAUSE, kind="guard", rule="budget", question_id="q1"),
             "only a question pause"),
        ]
        for data, message in cases:
            with self.subTest(message=message):
                with self.assertRaises(ProtocolError) as ctx:
                    validate_record_data(RecordType.PAUSED, data)
                self.assertIn(message, str(ctx.exception))


class ReplayTests(unittest.TestCase):
    def records(self):
        return START + [
            dispatch_turn(), done(),
            (RecordType.DECISION, Source.DISPATCHER,
             {"assignment_id": "a1", "decision": asks(NAME, LANG, EMPTY)}),
            (RecordType.PAUSED, Source.DISPATCHER, {
                "pause_id": "p1", "kind": "question", "reason": "3 questions",
                "question_ids": ["q1", "q2", "q3"], "options": ["continue", "stop"]}),
        ]

    def test_each_question_is_tracked_and_partial_answers_replay(self):
        records = self.records() + [
            (RecordType.ANSWER, Source.USER, {"question_id": "q1", "text": "wordcount.py"}),
            (RecordType.ANSWER, Source.USER, {"question_id": "q3", "text": "三个 0"}),
        ]
        state = build(records)
        self.assertEqual(state.pending.question_ids, ["q1", "q2", "q3"])
        self.assertEqual([(q.id, q.question, q.options, q.why) for q in state.questions.values()],
                         [("q1", "程序叫什么名字？", ["wc.py", "wordcount.py"], "命名归用户定"),
                          ("q2", "错误信息用中文还是英文？", ["中文", "英文"], None),
                          ("q3", "空文件输出什么？", [], "行为归用户定")])
        self.assertEqual([q.id for q in state.open_questions()], ["q2"])
        state = build(records + [
            (RecordType.USER_REPLY, Source.USER, {"pause_id": "p1", "choice": "continue"})])
        self.assertIsNone(state.pending)
        self.assertEqual([q.id for q in state.open_questions()], ["q2"])
        # An answer to a question that is already answered does not replay.
        with self.assertRaises(ReplayError):
            build(records + [(RecordType.ANSWER, Source.USER,
                              {"question_id": "q1", "text": "again"})])

    def test_a_pause_naming_an_unknown_question_fails(self):
        records = self.records()
        records[-1] = (RecordType.PAUSED, Source.DISPATCHER, {
            "pause_id": "p1", "kind": "question", "reason": "r",
            "question_ids": ["q1", "q9"], "options": ["continue", "stop"]})
        with self.assertRaises(ReplayError):
            build(records)

    def test_question_ids_continue_across_decisions(self):
        state = build(self.records() + [
            (RecordType.USER_REPLY, Source.USER, {"pause_id": "p1", "choice": "continue"}),
            dispatch_turn("a2"), done("a2"),
            (RecordType.DECISION, Source.DISPATCHER, {"assignment_id": "a2", "decision": {
                "action": "ask_user", "question": "README 要写吗？"}}),
            (RecordType.PAUSED, Source.DISPATCHER, {
                "pause_id": "p2", "kind": "question", "reason": "r", "question_id": "q4",
                "options": ["continue", "stop"]}),
        ])
        self.assertEqual(list(state.questions), ["q1", "q2", "q3", "q4"])
        self.assertEqual(state.pending.question_ids, ["q4"])


class LoopTests(LoopTestCase):
    def test_one_pause_for_all_questions_and_the_guard_per_question(self):
        engine = self.start(
            asks(NAME, LANG, EMPTY),
            assign("ann", "edit", "write", "implement it"),  # q2 is still open
            assign("cat", "read", "review", "look around"),  # reading is fine meanwhile
            assign("ann", "edit", "write", "implement it"),  # q2 is still open
            assign("ann", "edit", "write", "implement it now"),  # all answered
        )
        self.assertEqual(engine.advance(), "waiting")
        pause = engine.state.pending
        self.assertEqual((pause.kind, pause.question_ids), ("question", ["q1", "q2", "q3"]))
        self.assertEqual(engine.state.pauses, 1)
        self.assertIn("3 questions: q1: 程序叫什么名字？; q2: 错误信息用中文还是英文？; "
                      "q3: 空文件输出什么？", pause.reason)
        question_pauses = [r for r in self.records("paused") if r.data["kind"] == "question"]
        self.assertEqual(len(question_pauses), 1)
        self.assertEqual(question_pauses[0].data["question_ids"], ["q1", "q2", "q3"])
        self.assertNotIn("question_id", question_pauses[0].data)

        engine.answer("q1", "wordcount.py")
        engine.answer("q3", "输出三个 0")
        engine.reply("continue")
        self.assert_replays()
        # q2 is open: the write is blocked, and only q2 is named.
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "unanswered_question")
        self.assertIn("q2: 错误信息用中文还是英文？", engine.state.pending.reason)
        self.assertNotIn("q1", engine.state.pending.reason)
        self.assertEqual(self.members["ann"].turns, [])
        engine.reply("continue")  # still not answered
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(len(self.members["cat"].turns), 1)
        self.assertEqual(engine.state.pending.rule, "unanswered_question")
        engine.answer("q2", "中文")
        engine.reply("continue")
        # All answered: the next write only needs the usual first approval.
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "write_approval")
        engine.reply("approve")
        self.dispatcher.add(assign("cat", "read", "review", "review it"), finish("做完了"))
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(len(self.members["ann"].turns), 1)
        self.assert_replays()

        # The member got every answer, each with its question.
        brief = self.members["ann"].turns[0].brief
        for text in ("程序叫什么名字？\n  Answer: wordcount.py", "错误信息用中文还是英文？\n  Answer: 中文",
                     "空文件输出什么？\n  Answer: 输出三个 0"):
            self.assertIn(text, brief)
        self.assertNotIn("not answered yet", brief)

    def test_members_see_open_questions_and_the_dispatcher_sees_each(self):
        engine = self.start(asks(NAME, LANG), assign("cat", "read", "review", "look"), finish())
        engine.advance()
        engine.answer("q2", "英文")
        engine.reply("continue", "名字稍后再定")
        engine.advance()
        brief = self.members["cat"].turns[0].brief
        self.assertIn("## Decisions the user has made\n- 错误信息用中文还是英文？\n  Answer: 英文",
                      brief)
        self.assertIn("## Questions the user has not answered yet", brief)
        self.assertIn("- 程序叫什么名字？", brief)
        prompt = self.dispatcher.prompts[1]
        self.assertIn('"questions": [', prompt)  # the decision as made
        self.assertIn("q1: 程序叫什么名字？; q2: 错误信息用中文还是英文？", prompt)  # the pause
        self.assertIn('The user answered q2 ("错误信息用中文还是英文？"): 英文', prompt)
        self.assertIn("名字稍后再定", prompt)
        self.assertIn("## Open questions to the user\n- q1: 程序叫什么名字？\n\n", prompt)
        self.assertIn(f"(at most {MAX_QUESTIONS_PER_ASK})", prompt)
        # The finish check still names the open question.
        self.assertEqual(engine.state.pending.rule, "finish_check")
        self.assertIn("unanswered questions (程序叫什么名字？)", engine.state.pending.reason)
        self.assert_replays()

    def test_partial_answers_survive_a_resume(self):
        engine = self.start(asks(NAME, LANG, EMPTY))
        engine.advance()
        engine.answer("q1", "wc.py")
        engine = self.resume()
        self.assertEqual(engine.state.pending.question_ids, ["q1", "q2", "q3"])
        self.assertEqual([q.id for q in engine.state.open_questions()], ["q2", "q3"])
        engine.answer("q3", "什么都不输出")
        engine.reply("continue")
        self.dispatcher.add(asks("还要 README 吗？", "要支持 stdin 吗？"))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.question_ids, ["q4", "q5"])
        self.assertEqual([q.id for q in engine.state.open_questions()], ["q2", "q4", "q5"])
        self.assert_replays()

    def test_too_many_questions_is_a_format_error(self):
        too_many = asks(*[f"q {i}" for i in range(MAX_QUESTIONS_PER_ASK + 1)])
        engine = self.start(too_many, asks("a", "b"))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("decision_format", "retry")])
        self.assertIn(f"at most {MAX_QUESTIONS_PER_ASK} questions",
                      self.records("guard")[0].data["reason"])
        self.assertEqual(engine.state.pending.question_ids, ["q1", "q2"])
        self.assert_replays()

    def test_a_single_question_still_pauses_as_before(self):
        engine = self.start({"action": "ask_user", "question": "中文还是英文？",
                             "options": ["中文", "英文"], "why": "w"})
        engine.advance()
        pause = self.records("paused")[0].data
        self.assertEqual(pause["question_id"], "q1")
        self.assertNotIn("question_ids", pause)
        self.assertEqual(pause["reason"], "中文还是英文？ (why: w)")
        self.assertEqual(engine.state.pending.question_ids, ["q1"])


class TerminalTests(CliTestCase):
    def test_answer_some_now_and_leave_one_for_later(self):
        self.dispatcher.add(asks(NAME, LANG, EMPTY), finish("好"))
        typist = Typist("2", "", "输出三个 0", "先这样")
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=typist)
        self.assertIn("the dispatcher asks 3 questions (q1, q2, q3)", out)
        self.assertIn("Question q1 (1 of 3): 程序叫什么名字？", out)
        self.assertIn("Why you: 命名归用户定", out)
        self.assertIn("    2. wordcount.py", out)
        self.assertIn("Question q3 (3 of 3): 空文件输出什么？", out)
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertEqual({q.id: q.answer for q in state.questions.values()},
                         {"q1": "wordcount.py", "q2": None, "q3": "输出三个 0"})
        self.assertIn("先这样", self.dispatcher.prompts[-1])
        # The finish check asks about q2; input ends there, so the run waits.
        self.assertEqual(code, cli.EXIT_WAITING, out)
        self.assertEqual(state.pending.rule, "finish_check")

    def test_stop_part_way_keeps_the_answers_given(self):
        self.dispatcher.add(asks(NAME, LANG, EMPTY))
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=Typist("wc", "/stop"))
        self.assertEqual(code, cli.EXIT_STOPPED, out)
        state = replay_file(os.path.join(self.home, "runs", self.only_run() + ".jsonl"))
        self.assertEqual(state.questions["q1"].answer, "wc")
        self.assertEqual([q.id for q in state.open_questions()], ["q2", "q3"])
        self.assertEqual(state.status, "stopped")
        self.assertNotIn("Question q3", out)

    def test_end_of_input_part_way_keeps_the_pause(self):
        self.dispatcher.add(asks(NAME, LANG))
        code, out = self.crewdesk("run", "--yes", "--project", self.workdir, "task",
                                  typist=Typist("1"))
        self.assertEqual(code, cli.EXIT_WAITING, out)
        run_id = self.only_run()
        # Resuming asks only what is still open.
        self.dispatcher.add(finish())
        code, out = self.crewdesk("resume", run_id, typist=Typist("英文", ""))
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertNotIn("Question q1", out)
        self.assertIn("Question q2: 错误信息用中文还是英文？", out)
        state = replay_file(os.path.join(self.home, "runs", run_id + ".jsonl"))
        self.assertEqual(state.questions["q1"].answer, "wc.py")
        self.assertEqual(state.questions["q2"].answer, "英文")


if __name__ == "__main__":
    unittest.main()
