"""The dispatch-loop records: validation and replay consistency."""

import unittest

from crewdesk.engine.log import ReplayError, RunState
from crewdesk.protocol import (
    Billing,
    Level,
    LogRecord,
    Member,
    ProtocolError,
    RecordType,
    RunConfig,
    Source,
    Turn,
    validate_record_data,
)

CONFIG = RunConfig(dispatcher="lead", members=(
    Member(id="lead", name="Lead", adapter="t", ceiling=Level.READ, billing=Billing.API),
    Member(id="ann", name="Ann", adapter="t", ceiling=Level.EDIT, billing=Billing.API),
)).to_json()
ASK = {"action": "ask_user", "question": "中文还是英文？", "options": ["中文", "英文"]}
ASSIGN = {"action": "assign", "to": "ann", "brief": "b", "level": "edit", "role": "write"}


def dispatch_turn(aid="a1"):
    return (RecordType.ASSIGNMENT_STARTED, Source.ENGINE, {
        "assignment_id": aid, "member": "lead", "adapter": "t", "purpose": "dispatch",
        "turn": Turn(member="lead", brief="p", level=Level.READ, workdir="/p").to_json()})


def done(aid="a1"):
    return (RecordType.ASSIGNMENT_FINISHED, Source.ENGINE,
            {"assignment_id": aid, "status": "ok", "error": None})


START = [
    (RecordType.RUN_STARTED, Source.USER, {"run_id": "r1", "request": "x"}),
    (RecordType.RUN_CONFIG, Source.ENGINE, {"config": CONFIG, "workdir": "/p"}),
]


def build(records):
    state = RunState()
    for seq, (rtype, source, data) in enumerate(records, start=1):
        state.apply(LogRecord(seq=seq, ts="2026-12-06T00:00:00+00:00", type=rtype,
                              source=source, data=data))
    return state


class RecordValidationTests(unittest.TestCase):
    def test_valid_records(self):
        cases = [
            (RecordType.RUN_CONFIG, {"config": CONFIG, "workdir": "/p"}),
            (RecordType.DECISION, {"assignment_id": "a1", "decision": ASK}),
            (RecordType.GUARD, {"rule": "level_ceiling", "outcome": "reject", "reason": "r",
                                "decision": ASSIGN}),
            (RecordType.PAUSED, {"pause_id": "p1", "kind": "guard", "reason": "r",
                                 "options": ["raise", "stop"], "rule": "budget",
                                 "limit": {"name": "max_steps", "limit": 3, "spent": 3}}),
            (RecordType.PAUSED, {"pause_id": "p1", "kind": "question", "reason": "r",
                                 "options": ["continue", "stop"], "question_id": "q1"}),
            (RecordType.PAUSED, {"pause_id": "p1", "kind": "guard", "rule": "self_assign",
                                 "reason": "r", "options": ["approve", "approve_run", "back",
                                                            "stop"]}),
            (RecordType.USER_REPLY, {"pause_id": "p1", "choice": "approve_run"}),
            (RecordType.ANSWER, {"question_id": "q1", "text": "中文"}),
            (RecordType.USER_REPLY, {"pause_id": "p1", "choice": "raise", "value": 5}),
            (RecordType.RUN_RESUMED, {}),
            (RecordType.RUN_FINISHED, {"status": "finished", "say": "ok"}),
        ]
        for rtype, data in cases:
            with self.subTest(rtype):
                validate_record_data(rtype, data)

    def test_invalid_records(self):
        cases = [
            (RecordType.RUN_CONFIG, {"config": CONFIG, "workdir": "relative"}, "absolute"),
            (RecordType.RUN_CONFIG, {"config": dict(CONFIG, dispatcher="x"), "workdir": "/p"},
             "not a member"),
            (RecordType.DECISION, {"assignment_id": "a1", "decision": {"action": "x"}},
             "expected one of"),
            (RecordType.GUARD, {"rule": "made_up", "outcome": "reject", "reason": "r"},
             "expected one of"),
            (RecordType.GUARD, {"rule": "budget", "outcome": "ignore", "reason": "r"},
             "expected one of"),
            (RecordType.PAUSED, {"pause_id": "p1", "kind": "guard", "reason": "r",
                                 "options": ["approve"]}, "required for a guard pause"),
            (RecordType.PAUSED, {"pause_id": "p1", "kind": "question", "reason": "r",
                                 "options": ["continue"]}, "required for a question pause"),
            (RecordType.PAUSED, {"pause_id": "p1", "kind": "guard", "rule": "budget",
                                 "reason": "r", "options": []}, "must not be empty"),
            (RecordType.PAUSED, {"pause_id": "p1", "kind": "guard", "rule": "budget",
                                 "reason": "r", "options": ["maybe"]}, "expected one of"),
            # "approve_run" is offered only at a self_assign pause.
            (RecordType.PAUSED, {"pause_id": "p1", "kind": "guard", "rule": "write_approval",
                                 "reason": "r", "options": ["approve", "approve_run", "stop"]},
             "only offered at a self_assign pause"),
            (RecordType.PAUSED, {"pause_id": "p1", "kind": "mode", "message_id": "m1",
                                 "reason": "r", "options": ["approve_run", "stop"]},
             "only offered at a self_assign pause"),
            (RecordType.USER_REPLY, {"pause_id": "p1", "choice": "raise"}, "required when"),
            (RecordType.USER_REPLY, {"pause_id": "p1", "choice": "approve", "value": -1},
             "must be > 0"),
            (RecordType.RUN_FINISHED, {"status": "done"}, "expected one of"),
            (RecordType.ASSIGNMENT_STARTED, {
                "assignment_id": "a1", "member": "lead", "adapter": "t", "purpose": "fun",
                "turn": Turn(member="lead", brief="p", level=Level.READ,
                             workdir="/p").to_json()}, "expected one of work, dispatch"),
        ]
        for rtype, data, message in cases:
            with self.subTest(rtype, message=message):
                with self.assertRaises(ProtocolError) as ctx:
                    validate_record_data(rtype, data)
                self.assertIn(message, str(ctx.exception))


class ReplayConsistencyTests(unittest.TestCase):
    def test_question_answer_and_reply(self):
        state = build(START + [
            dispatch_turn(), done(),
            (RecordType.DECISION, Source.DISPATCHER, {"assignment_id": "a1", "decision": ASK}),
            (RecordType.PAUSED, Source.DISPATCHER, {
                "pause_id": "p1", "kind": "question", "reason": "q", "question_id": "q1",
                "options": ["continue", "stop"]}),
            (RecordType.ANSWER, Source.USER, {"question_id": "q1", "text": "中文"}),
            (RecordType.USER_REPLY, Source.USER, {"pause_id": "p1", "choice": "continue"}),
        ])
        self.assertEqual(state.status, "running")
        self.assertEqual(state.questions["q1"].answer, "中文")
        self.assertEqual(state.open_questions(), [])

    def test_inconsistent_sequences_fail(self):
        decision = (RecordType.DECISION, Source.DISPATCHER,
                    {"assignment_id": "a1", "decision": ASSIGN})
        pause = (RecordType.PAUSED, Source.GUARD, {
            "pause_id": "p1", "kind": "guard", "rule": "write_approval", "reason": "r",
            "options": ["approve", "back", "stop"]})
        cases = {
            "reply without pause": START + [
                (RecordType.USER_REPLY, Source.USER, {"pause_id": "p1", "choice": "stop"})],
            "choice not offered": START + [dispatch_turn(), done(), decision, pause,
                                           (RecordType.USER_REPLY, Source.USER,
                                            {"pause_id": "p1", "choice": "retry"})],
            "decision while waiting": START + [dispatch_turn(), done(), decision, pause,
                                               decision],
            "decision not from a dispatcher turn": START + [decision],
            "two configs": START + [START[1]],
            "loop record without config": START[:1] + [decision],
            "answer to unknown question": START + [
                (RecordType.ANSWER, Source.USER, {"question_id": "q1", "text": "x"})],
            "reject without decision": START + [
                (RecordType.GUARD, Source.GUARD, {"rule": "budget", "outcome": "reject",
                                                  "reason": "r"})],
            "record after the end": START + [
                (RecordType.RUN_FINISHED, Source.USER, {"status": "stopped"}),
                (RecordType.RUN_RESUMED, Source.USER, {})],
            "finish while waiting": START + [dispatch_turn(), done(), decision, pause,
                                             (RecordType.RUN_FINISHED, Source.DISPATCHER,
                                              {"status": "finished"})],
        }
        for name, records in cases.items():
            with self.subTest(name):
                with self.assertRaises(ReplayError):
                    build(records)

    def test_approve_and_raise_are_remembered(self):
        state = build(START + [
            dispatch_turn(), done(),
            (RecordType.DECISION, Source.DISPATCHER, {"assignment_id": "a1", "decision": ASSIGN}),
            (RecordType.GUARD, Source.GUARD, {"rule": "budget", "outcome": "pause",
                                              "reason": "r"}),
            (RecordType.PAUSED, Source.GUARD, {
                "pause_id": "p1", "kind": "guard", "rule": "budget", "reason": "r",
                "options": ["raise", "back", "stop"],
                "limit": {"name": "member_usd", "member": "ann", "limit": 1, "spent": 1}}),
            (RecordType.USER_REPLY, Source.USER, {"pause_id": "p1", "choice": "raise",
                                                  "value": 3}),
            (RecordType.GUARD, Source.GUARD, {"rule": "write_approval", "outcome": "pause",
                                              "reason": "r"}),
            (RecordType.PAUSED, Source.GUARD, {
                "pause_id": "p2", "kind": "guard", "rule": "write_approval", "reason": "r",
                "options": ["approve", "back", "stop"]}),
            (RecordType.USER_REPLY, Source.USER, {"pause_id": "p2", "choice": "approve"}),
        ])
        self.assertEqual(state.limits, {"member_usd:ann": 3})
        self.assertTrue(state.write_approved)
        self.assertEqual(state.held.approved, ["write_approval"])
        self.assertEqual([g["rule"] for g in state.guard_events], ["budget", "write_approval"])
        self.assertFalse(state.self_assign_approved)

    def self_assign(self, choice):
        """A run whose dispatcher assigned its own member file-changing work,
        replayed up to the user's ``choice`` at the self_assign pause."""
        own = dict(ASSIGN, to="lead", level="edit")
        return build(START + [
            dispatch_turn(), done(),
            (RecordType.DECISION, Source.DISPATCHER, {"assignment_id": "a1", "decision": own}),
            (RecordType.GUARD, Source.GUARD, {"rule": "self_assign", "outcome": "pause",
                                              "reason": "r"}),
            (RecordType.PAUSED, Source.GUARD, {
                "pause_id": "p1", "kind": "guard", "rule": "self_assign", "reason": "r",
                "options": ["approve", "approve_run", "back", "stop"]}),
            (RecordType.USER_REPLY, Source.USER, {"pause_id": "p1", "choice": choice}),
        ])

    def test_allowing_self_assignment_is_remembered(self):
        # Once: this decision only, and it is its write approval too.
        state = self.self_assign("approve")
        self.assertFalse(state.self_assign_approved)
        self.assertTrue(state.write_approved)
        self.assertEqual(state.held.approved, ["write_approval", "self_assign"])
        # For the rest of the run: the same, and the run remembers it.
        state = self.self_assign("approve_run")
        self.assertTrue(state.self_assign_approved)
        self.assertTrue(state.write_approved)
        self.assertEqual(state.held.approved, ["write_approval", "self_assign"])
        # Back and stop allow nothing.
        for choice in ("back", "stop"):
            state = self.self_assign(choice)
            self.assertFalse(state.self_assign_approved)
            self.assertFalse(state.write_approved)
            self.assertIsNone(state.held)

    def test_approve_run_answers_only_a_self_assign_pause_of_a_decision(self):
        # Offered at another pause: the record itself is refused.
        with self.assertRaises(ProtocolError):
            build(START + [(RecordType.PAUSED, Source.GUARD, {
                "pause_id": "p1", "kind": "guard", "rule": "write_approval", "reason": "r",
                "options": ["approve", "approve_run", "back", "stop"]})])
        # At a pause about the user's own message (which the engine never
        # makes): the replay refuses the reply.
        with self.assertRaises(ReplayError):
            build(START + [
                (RecordType.USER_MESSAGE, Source.USER, {"message_id": "m1", "text": "@ann x",
                                                        "mode": "normal", "to": "ann",
                                                        "level": "edit"}),
                (RecordType.PAUSED, Source.GUARD, {
                    "pause_id": "p1", "kind": "guard", "rule": "self_assign", "reason": "r",
                    "message_id": "m1", "options": ["approve", "approve_run", "back", "stop"]}),
                (RecordType.USER_REPLY, Source.USER, {"pause_id": "p1", "choice": "approve_run"}),
            ])


if __name__ == "__main__":
    unittest.main()
