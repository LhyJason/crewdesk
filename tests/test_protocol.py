import json
import os
import unittest

from crewdesk.protocol import (
    AgentEvent,
    AskUserDecision,
    AssignDecision,
    Billing,
    ErrorCategory,
    ErrorEvent,
    FileEvent,
    FinalEvent,
    FinishDecision,
    Level,
    LogRecord,
    Member,
    ProtocolError,
    RecordType,
    SessionEvent,
    Source,
    StepEvent,
    TextEvent,
    Turn,
    UsageEvent,
    decision_from_json,
)

ABS_DIR = os.path.abspath("project")


def through_json(obj):
    """Serialize and parse again, as a log file or a front end would."""
    return json.loads(json.dumps(obj, ensure_ascii=False))


class LevelTests(unittest.TestCase):
    def test_order(self):
        self.assertLess(Level.CHAT, Level.READ)
        self.assertLess(Level.READ, Level.EDIT)
        self.assertLess(Level.EDIT, Level.RUN)
        self.assertEqual(sorted([Level.RUN, Level.CHAT, Level.EDIT, Level.READ]),
                         [Level.CHAT, Level.READ, Level.EDIT, Level.RUN])
        self.assertGreaterEqual(Level.EDIT, Level.EDIT)

    def test_within_ceiling(self):
        self.assertTrue(Level.READ.within(Level.READ))
        self.assertTrue(Level.CHAT.within(Level.EDIT))
        self.assertFalse(Level.EDIT.within(Level.READ))
        self.assertFalse(Level.RUN.within(Level.EDIT))

    def test_not_comparable_with_strings(self):
        with self.assertRaises(TypeError):
            Level.READ < "edit"


class MemberTests(unittest.TestCase):
    FULL = {
        "id": "claude",
        "name": "Claude",
        "adapter": "claude-cli",
        "ceiling": "read",
        "billing": "subscription",
        "model": "some-model",
        "effort": "high",
        "budget": {"usd": 5},
        "strengths": "架构设计、代码审查",
    }

    def test_round_trip(self):
        member = Member.from_json(self.FULL)
        self.assertEqual(member.ceiling, Level.READ)
        self.assertEqual(member.billing, Billing.SUBSCRIPTION)
        self.assertEqual(member.budget_usd, 5)
        self.assertEqual(member.to_json(), self.FULL)
        self.assertEqual(Member.from_json(through_json(member.to_json())), member)

    def test_minimal(self):
        member = Member.from_json({"id": "ds", "adapter": "dsh-cli", "ceiling": "edit",
                                   "billing": "api"})
        self.assertEqual(member.name, "ds")
        self.assertIsNone(member.budget_usd)
        self.assertEqual(Member.from_json(member.to_json()), member)

    def test_invalid(self):
        cases = {
            "missing ceiling": ({k: v for k, v in self.FULL.items() if k != "ceiling"},
                                "member.ceiling: required"),
            "unknown ceiling": (dict(self.FULL, ceiling="admin"), "expected one of chat, read"),
            "unknown field": (dict(self.FULL, ceilling="read"), "unknown field(s): ceilling"),
            "path in id": (dict(self.FULL, id="../etc"), "member.id"),
            "empty id": (dict(self.FULL, id=""), "member.id"),
            "zero budget": (dict(self.FULL, budget={"usd": 0}), "member.budget.usd: must be > 0"),
            "bool budget": (dict(self.FULL, budget={"usd": True}), "expected a number"),
            "budget extra": (dict(self.FULL, budget={"usd": 1, "eur": 1}), "unknown field(s): eur"),
            "bad billing": (dict(self.FULL, billing="free"), "member.billing"),
            "number name": (dict(self.FULL, name=3), "member.name: expected a string"),
            "not an object": ([], "expected a JSON object, got array"),
        }
        for label, (obj, message) in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError) as ctx:
                    Member.from_json(obj)
                self.assertIn(message, str(ctx.exception))

    def test_constructor_validates(self):
        with self.assertRaises(ProtocolError):
            Member(id="x", name="X", adapter="a", ceiling="read", billing=Billing.API)


class TurnTests(unittest.TestCase):
    def full(self):
        return {
            "member": "antigravity",
            "brief": "按上面的规格表实现 wordcount.py",
            "level": "edit",
            "workdir": ABS_DIR,
            "role": "编写",
            "model": "m-1",
            "effort": "high",
            "resume_session": "sess-123",
        }

    def test_round_trip(self):
        turn = Turn.from_json(self.full())
        self.assertEqual(turn.level, Level.EDIT)
        self.assertEqual(turn.to_json(), self.full())
        self.assertEqual(Turn.from_json(through_json(turn.to_json())), turn)

    def test_optional_fields_omitted(self):
        turn = Turn(member="a", brief="b", level=Level.CHAT, workdir=ABS_DIR)
        self.assertEqual(set(turn.to_json()), {"member", "brief", "level", "workdir"})

    def test_invalid(self):
        cases = {
            "relative workdir": (dict(self.full(), workdir="project"), "absolute path"),
            "bad level": (dict(self.full(), level="write"), "turn.level"),
            "empty brief": (dict(self.full(), brief="  "), "turn.brief: must not be empty"),
            "missing brief": ({k: v for k, v in self.full().items() if k != "brief"},
                              "turn.brief: required"),
            "unknown field": (dict(self.full(), scenario="ok"), "unknown field(s): scenario"),
            "empty session": (dict(self.full(), resume_session=""), "turn.resume_session"),
        }
        for label, (obj, message) in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError) as ctx:
                    Turn.from_json(obj)
                self.assertIn(message, str(ctx.exception))


class EventTests(unittest.TestCase):
    EVENTS = [
        SessionEvent("sess-1"),
        TextEvent("你好"),
        TextEvent(""),
        StepEvent("正在读 a.py"),
        FileEvent("src/a.py"),
        UsageEvent(1200, 30),
        UsageEvent(1200, 30, cost_usd=0.25),
        ErrorEvent(ErrorCategory.AUTH, "not signed in"),
        ErrorEvent(ErrorCategory.QUOTA, "limit"),
        ErrorEvent(ErrorCategory.DENIED, "denied"),
        ErrorEvent(ErrorCategory.NETWORK, "could not reach the model"),
        ErrorEvent(ErrorCategory.OTHER, "boom"),
        FinalEvent("完成"),
    ]

    def test_round_trip(self):
        for event in self.EVENTS:
            with self.subTest(event=event):
                obj = event.to_json()
                self.assertEqual(obj["kind"], event.kind)
                self.assertEqual(AgentEvent.from_json(through_json(obj)), event)

    def test_every_kind_covered(self):
        self.assertEqual({e.kind for e in self.EVENTS},
                         {"session", "text", "step", "file", "usage", "error", "final"})

    def test_invalid(self):
        cases = {
            "unknown kind": ({"kind": "thought", "text": "x"}, "event.kind: expected one of"),
            "no kind": ({"text": "x"}, "event.kind: required"),
            "bad category": ({"kind": "error", "category": "fatal", "message": "x"},
                             "auth, quota, denied, network, other"),
            "empty message": ({"kind": "error", "category": "other", "message": ""},
                              "message: must not be empty"),
            "negative tokens": ({"kind": "usage", "input_tokens": -1, "output_tokens": 0},
                                "must be >= 0"),
            "bool tokens": ({"kind": "usage", "input_tokens": True, "output_tokens": 0},
                            "expected an integer"),
            "float tokens": ({"kind": "usage", "input_tokens": 1.5, "output_tokens": 0},
                             "expected an integer"),
            "nan cost": ({"kind": "usage", "input_tokens": 1, "output_tokens": 0,
                          "cost_usd": float("nan")}, "finite"),
            "missing text": ({"kind": "final"}, "event.text: required"),
            "extra field": ({"kind": "file", "path": "a", "mode": "w"}, "unknown field(s): mode"),
            "empty session": ({"kind": "session", "session_id": ""}, "session_id"),
        }
        for label, (obj, message) in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError) as ctx:
                    AgentEvent.from_json(obj)
                self.assertIn(message, str(ctx.exception))


class UsageCacheTests(unittest.TestCase):
    """The optional cache parts of a usage event: input tokens written to and
    read from the tool's prompt cache, both counted in input_tokens."""

    def test_round_trip(self):
        for event in (UsageEvent(1200, 30, cost_usd=0.25, cache_write_tokens=100,
                                 cache_read_tokens=900),
                      UsageEvent(1200, 30, cache_read_tokens=0),
                      UsageEvent(1200, 30, cache_write_tokens=1200),
                      UsageEvent(0, 0, cache_write_tokens=0, cache_read_tokens=0)):
            with self.subTest(event=event):
                obj = event.to_json()
                self.assertEqual(AgentEvent.from_json(through_json(obj)), event)
        obj = UsageEvent(1200, 30, cache_write_tokens=100, cache_read_tokens=900).to_json()
        self.assertEqual(obj, {"kind": "usage", "input_tokens": 1200, "output_tokens": 30,
                               "cache_write_tokens": 100, "cache_read_tokens": 900})

    def test_absent_when_not_reported(self):
        event = UsageEvent(1200, 30, cost_usd=0.25)
        self.assertIsNone(event.cache_write_tokens)
        self.assertIsNone(event.cache_read_tokens)
        self.assertEqual(event.to_json(), {"kind": "usage", "input_tokens": 1200,
                                           "output_tokens": 30, "cost_usd": 0.25})
        only_read = UsageEvent(1200, 30, cache_read_tokens=5).to_json()
        self.assertNotIn("cache_write_tokens", only_read)

    def test_old_records_without_the_fields_still_load(self):
        # The shape written before these fields existed.
        event = AgentEvent.from_json({"kind": "usage", "input_tokens": 160, "output_tokens": 20,
                                      "cost_usd": 0.0012})
        self.assertEqual(event, UsageEvent(160, 20, 0.0012))
        self.assertIsNone(event.cache_write_tokens)
        self.assertIsNone(event.cache_read_tokens)
        # null is the same as leaving the field out, as for cost_usd.
        event = AgentEvent.from_json({"kind": "usage", "input_tokens": 1, "output_tokens": 0,
                                      "cache_read_tokens": None})
        self.assertIsNone(event.cache_read_tokens)

    def test_invalid(self):
        base = {"kind": "usage", "input_tokens": 100, "output_tokens": 0}
        cases = {
            "negative write": (dict(base, cache_write_tokens=-1),
                               "event.cache_write_tokens: must be >= 0"),
            "negative read": (dict(base, cache_read_tokens=-5),
                              "event.cache_read_tokens: must be >= 0"),
            "float read": (dict(base, cache_read_tokens=1.5), "expected an integer"),
            "bool write": (dict(base, cache_write_tokens=True), "expected an integer"),
            "string read": (dict(base, cache_read_tokens="10"), "expected an integer"),
            "more than the input": (dict(base, cache_write_tokens=60, cache_read_tokens=41),
                                    "(101) is more than input_tokens (100)"),
            "misspelt field": (dict(base, cache_tokens=1), "unknown field(s): cache_tokens"),
        }
        for label, (obj, message) in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError) as ctx:
                    AgentEvent.from_json(obj)
                self.assertIn(message, str(ctx.exception))
        with self.assertRaises(ProtocolError):
            UsageEvent(10, 0, cache_read_tokens=11)
        with self.assertRaises(ProtocolError):
            UsageEvent(10, 0, cache_write_tokens=-1)
        # Exactly the input is fine: every input token came from or went to the cache.
        self.assertEqual(UsageEvent(100, 0, cache_write_tokens=60,
                                    cache_read_tokens=40).input_tokens, 100)


class DecisionTests(unittest.TestCase):
    # The two examples from DESIGN section 5.
    ASSIGN = {
        "say": "方案已确认，现在交给 Antigravity 实现。",
        "action": "assign",
        "to": "antigravity",
        "role": "编写",
        "brief": "按上面的规格表实现 wordcount.py 和测试……",
        "level": "edit",
        "model": "gemini-4-hydrogen-high",
        "plan": ["实现", "DeepSeek 测试", "Claude 审查"],
    }
    ASK = {"action": "ask_user", "question": "错误信息用中文还是英文？", "options": ["中文", "英文"],
           "why": "argparse 自带的报错是英文"}

    def test_design_examples(self):
        assign = decision_from_json(self.ASSIGN)
        self.assertIsInstance(assign, AssignDecision)
        self.assertEqual(assign.level, Level.EDIT)
        self.assertEqual(assign.plan, ("实现", "DeepSeek 测试", "Claude 审查"))
        self.assertEqual(assign.to_json(), self.ASSIGN)

        ask = decision_from_json(self.ASK)
        self.assertIsInstance(ask, AskUserDecision)
        self.assertEqual(ask.questions[0].options, ("中文", "英文"))
        self.assertEqual(ask.to_json(), self.ASK)

    def test_round_trip(self):
        decisions = [
            AssignDecision(to="ds", brief="写测试", level=Level.RUN, effort="max"),
            AskUserDecision.single("继续吗？"),
            FinishDecision(say="全部完成，改了 2 个文件。"),
        ]
        for decision in decisions:
            with self.subTest(decision=decision):
                self.assertEqual(decision_from_json(through_json(decision.to_json())), decision)

    def test_invalid(self):
        cases = {
            "unknown action": ({"action": "delegate"}, "assign, ask_user, finish"),
            "missing action": ({"to": "x"}, "decision.action: required"),
            "assign without to": ({"action": "assign", "brief": "b", "level": "read"},
                                  "decision.to: required"),
            "assign bad level": ({"action": "assign", "to": "x", "brief": "b", "level": "root"},
                                 "decision.level"),
            "assign extra key": (dict(self.ASSIGN, confidence=0.9), "unknown field(s): confidence"),
            "ask without question": ({"action": "ask_user", "options": ["a"]},
                                     "decision.question: required"),
            "options not a list": ({"action": "ask_user", "question": "q", "options": "a,b"},
                                   "expected an array of strings"),
            "option not a string": ({"action": "ask_user", "question": "q", "options": [1]},
                                    "decision.options[0]"),
            "finish without say": ({"action": "finish"}, "decision.say: required"),
            "finish empty say": ({"action": "finish", "say": ""}, "decision.say: must not be empty"),
            "plan item": (dict(self.ASSIGN, plan=["ok", None]), "decision.plan[1]"),
            "string": ("assign", "expected a JSON object, got string"),
        }
        for label, (obj, message) in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError) as ctx:
                    decision_from_json(obj)
                self.assertIn(message, str(ctx.exception))


class LogRecordTests(unittest.TestCase):
    def record(self, **overrides):
        obj = {
            "seq": 1,
            "ts": "2026-12-06T10:00:00.000+00:00",
            "type": "run_started",
            "source": "user",
            "data": {"run_id": "r1", "request": "做一个小工具"},
        }
        obj.update(overrides)
        return obj

    def test_round_trip(self):
        record = LogRecord.from_json(self.record())
        self.assertEqual(record.source, Source.USER)
        self.assertEqual(record.to_json(), self.record())

        turn = Turn(member="w", brief="b", level=Level.READ, workdir=ABS_DIR)
        for record_type, data in [
            (RecordType.ASSIGNMENT_STARTED,
             {"assignment_id": "a1", "member": "w", "adapter": "x", "turn": turn.to_json()}),
            (RecordType.AGENT_EVENT, {"assignment_id": "a1", "event": TextEvent("hi").to_json()}),
            (RecordType.ASSIGNMENT_FINISHED, {"assignment_id": "a1", "status": "ok", "error": None}),
            (RecordType.ASSIGNMENT_FINISHED,
             {"assignment_id": "a1", "status": "error",
              "error": {"category": "quota", "message": "limit"}}),
            (RecordType.LOG_RECOVERED, {"dropped_bytes": 10}),
        ]:
            with self.subTest(record_type):
                obj = self.record(type=record_type, source="engine", data=data)
                self.assertEqual(LogRecord.from_json(through_json(obj)).to_json(), obj)

    def test_invalid(self):
        cases = {
            "seq zero": (self.record(seq=0), "record.seq: must be >= 1"),
            "bad source": (self.record(source="ai"), "user, dispatcher, guard, engine"),
            "bad type": (self.record(type="chat"), "record.type: expected one of"),
            "bad ts": (self.record(ts="yesterday"), "ISO 8601"),
            "data mismatch": (self.record(data={"run_id": "r1"}), "record.data.request: required"),
            "data extra": (self.record(data={"run_id": "r1", "request": "x", "key": "v"}),
                           "unknown field(s): key"),
            "ok with error": (self.record(type="assignment_finished", data={
                "assignment_id": "a1", "status": "ok",
                "error": {"category": "other", "message": "x"}}), "must be null"),
            "error without error": (self.record(type="assignment_finished", data={
                "assignment_id": "a1", "status": "error"}), "required when status is 'error'"),
            "bad nested event": (self.record(type="agent_event", data={
                "assignment_id": "a1", "event": {"kind": "text"}}), "record.data.event.text"),
            "missing data": ({k: v for k, v in self.record().items() if k != "data"},
                             "record.data"),
        }
        for label, (obj, message) in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProtocolError) as ctx:
                    LogRecord.from_json(obj)
                self.assertIn(message, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
