"""The dispatcher's final report and the reviews behind it (rule
``report_check``).

A real dispatcher was asked to have the change reviewed at the end. It read
three files in its own turn, assigned no review and reported that it had
reviewed the change; a test step by another member had covered the change,
so no check stopped it. Now a finish lists the review and test steps its
report relies on ("checks"), the engine refuses steps that are not
successful reviews or tests a member did, a review the user asked for that
nobody did stops the finish (once back to the dispatcher, then the user
decides), and the engine adds the reviews and tests from the log under the
report.
"""

import dataclasses
import json
import os
import subprocess
import unittest

from crewdesk.engine.decision import DecisionError, extract_decision
from crewdesk.engine.guards import (
    check_facts,
    end_checks,
    fact_text,
    review_role,
    validate_review_request,
)
from crewdesk.engine.log import read_log, replay
from crewdesk.engine.loop import Engine, EngineError
from crewdesk.engine.messages import MessageError, ModeRequest, Target, direct_target
from crewdesk.engine.project import markdown, prompt_section, run_entry
from crewdesk.engine.prompts import describe_record
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.protocol import (
    AssignDecision,
    Billing,
    ErrorCategory,
    ErrorEvent,
    FinishDecision,
    Level,
    Member,
    ProtocolError,
    RecordType,
    Source,
    Turn,
    decision_from_json,
    validate_record_data,
)
from crewdesk.server import record_view, state_json
from fake_clis.scripted import ScriptedMember
from loop_support import LoopTestCase, assign, finish, team
from test_page import NODE, WEB, function_of, run_logic, text_keys, web_text

REVIEW_REQUEST = "写一个统计字数的小工具，最后由 lead 审查"


def done(say="做完了", checks=None):
    out = finish(say)
    if checks is not None:
        out["checks"] = list(checks)
    return out


def review(to, level="read", role="review", brief="review the change", **extra):
    return assign(to, level, role, brief, **extra)


def reasons(engine, rule="report_check"):
    return [r.data["reason"] for r in engine.records
            if r.type == RecordType.GUARD and r.data["rule"] == rule]


def end_data(engine):
    return [r.data for r in engine.records if r.type == RecordType.RUN_FINISHED][-1]


FACT = {"step": "a4", "member": "cat", "name": "Cat", "role": "review", "status": "ok",
        "covers": ["a2"]}

# A stand-in for the few DOM calls el() makes, enough to read back the text.
_FAKE_DOM = """
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.className = ""; this.own = null; }
  set textContent(v) { this.own = String(v); this.children = []; }
  get textContent() { return this.own !== null ? this.own : this.children.map((c) => c.textContent).join(""); }
  append(c) { this.children.push(c); }
  setAttribute() {}
  addEventListener() {}
}
const document = { createElement: (tag) => new Node(tag),
                   createTextNode: (s) => { const n = new Node("#text"); n.own = s; return n; } };
"""


def run_check_facts(facts):
    """checkFacts of app.js run in Node.js, in both languages: {"zh": None
    or {"label", "items"}, "en": ...}."""
    app = web_text("app.js")
    src = "\n".join(function_of(app, name) for name in ("t", "has", "valueText", "el",
                                                         "checkFacts"))
    code = ("global.window = {}; require(process.argv[1]); const TEXT = window.CREWDESK_TEXT;"
            "const L = require(process.argv[2]);" + _FAKE_DOM +
            "let s = ''; process.stdin.on('data', (d) => { s += d; });"
            "process.stdin.on('end', () => { const data = JSON.parse(s); const out = {};"
            "for (const lang of ['zh', 'en']) { const app = { lang };"
            "  const checkFacts = new Function('TEXT', 'L', 'app', 'document', 'Node',"
            "    data.src + '; return checkFacts;')(TEXT, L, app, document, Node);"
            "  const box = checkFacts(data.facts);"
            "  out[lang] = box === null ? null : { label: box.children[0].textContent,"
            "    list: box.children[1].tag, items: box.children[1].children.map((li) => li.textContent) }; }"
            "process.stdout.write(JSON.stringify(out)); });")
    done = subprocess.run([NODE, "-e", code, os.path.join(WEB, "i18n.js"),
                           os.path.join(WEB, "logic.js")],
                          input=json.dumps({"src": src, "facts": facts}).encode("utf-8"),
                          capture_output=True, timeout=60)
    if done.returncode != 0:
        raise AssertionError(done.stderr.decode("utf-8", "replace"))
    out = json.loads(done.stdout.decode("utf-8"))
    for lang in ("zh", "en"):
        if out[lang] is not None:
            assert out[lang].pop("list") == "ul", out[lang]
    return out


# ---------------------------------------------------------------------------
# The format


class FormatTest(unittest.TestCase):
    def test_a_finish_carries_checks_in_order(self):
        decision = decision_from_json({"action": "finish", "say": "x", "checks": ["a9", "a4"]})
        self.assertEqual(decision.checks, ("a9", "a4"))
        self.assertEqual(decision.to_json(), {"action": "finish", "say": "x",
                                              "checks": ["a9", "a4"]})
        self.assertEqual(decision_from_json(decision.to_json()), decision)
        parsed = extract_decision('done\n{"action": "finish", "say": "x", "checks": ["a3"]}')
        self.assertEqual(parsed.checks, ("a3",))

    def test_null_and_empty_list_mean_absent(self):
        for value in (None, []):
            with self.subTest(value=value):
                decision = decision_from_json({"action": "finish", "say": "x", "checks": value})
                self.assertEqual(decision.checks, ())
                self.assertEqual(decision.to_json(), {"action": "finish", "say": "x"})
        self.assertEqual(FinishDecision(say="x").to_json(), {"action": "finish", "say": "x"})

    def test_bad_shapes_are_malformed(self):
        for value, message in (("a7", "decision.checks: expected an array of strings"),
                               ([7], "decision.checks[0]: expected a string"),
                               (["a7", ""], "decision.checks[1]: must not be empty")):
            with self.subTest(value=value):
                with self.assertRaises(ProtocolError) as ctx:
                    decision_from_json({"action": "finish", "say": "x", "checks": value})
                self.assertIn(message, str(ctx.exception))
        with self.assertRaises(ProtocolError):
            FinishDecision(say="x", checks="a2")

    def test_only_a_finish_has_it(self):
        for obj in ({"action": "assign", "to": "ann", "brief": "b", "level": "read",
                     "role": "review", "checks": ["a2"]},
                    {"action": "ask_user", "question": "q?", "checks": ["a2"]}):
            with self.subTest(action=obj["action"]):
                with self.assertRaises(ProtocolError) as ctx:
                    decision_from_json(obj)
                self.assertIn("decision.checks: only a finish decision", str(ctx.exception))
                with self.assertRaises(DecisionError):
                    extract_decision(str(obj).replace("'", '"'))

    def test_run_finished_with_and_without_facts(self):
        validate_record_data(RecordType.RUN_FINISHED, {"status": "finished", "say": "ok"})
        validate_record_data(RecordType.RUN_FINISHED, {"status": "stopped"})
        failed = dict(FACT, status="error", error="interrupted: the engine stopped")
        validate_record_data(RecordType.RUN_FINISHED, {"status": "finished", "say": "ok",
                                                       "checks": [FACT, failed]})
        for bad, message in (({**FACT, "status": "done"}, "status: expected one of ok, error"),
                             ({k: v for k, v in FACT.items() if k != "name"}, "name: required"),
                             ({**FACT, "extra": 1}, "unknown field(s): extra"),
                             ({**FACT, "covers": "a2"}, "covers: expected an array"),
                             ({**FACT, "member": "a b"}, "member: expected an id")):
            with self.subTest(message=message):
                with self.assertRaises(ProtocolError) as ctx:
                    validate_record_data(RecordType.RUN_FINISHED,
                                         {"status": "finished", "checks": [bad]})
                self.assertIn(message, str(ctx.exception))

    def test_an_old_log_replays_as_before(self):
        engine_free = [
            ("run_started", {"run_id": "run-1", "request": "x"}),
            ("run_finished", {"status": "finished", "say": "ok"}),
        ]
        from crewdesk.protocol import LogRecord
        records = [LogRecord(seq=i + 1, ts="2026-01-01T00:00:00+00:00", type=t,
                             source=Source.ENGINE, data=d) for i, (t, d) in enumerate(engine_free)]
        state = replay(records)
        self.assertEqual(state.end, {"status": "finished", "say": "ok"})
        self.assertFalse(state.report_check_approved)

    def test_the_fact_line(self):
        self.assertEqual(fact_text(FACT), "a4 review · Cat (cat) · checks a2 · finished")
        self.assertEqual(fact_text(dict(FACT, covers=[], status="error", error="boom")),
                         "a4 review · Cat (cat) · failed (boom)")
        self.assertEqual(fact_text(dict(FACT, covers=[], checked_nothing=True)),
                         "a4 review · Cat (cat) · checked none of the changes · finished")
        self.assertEqual(fact_text(dict(FACT, no_tool_activity=True)),
                         "a4 review · Cat (cat) · checks a2 · finished · no file-read or tool "
                         "activity observed")

    def test_checked_nothing_and_no_tool_activity_are_booleans(self):
        nothing = dict(FACT, covers=[], checked_nothing=True)
        validate_record_data(RecordType.RUN_FINISHED, {"status": "finished", "checks": [nothing]})
        with self.assertRaises(ProtocolError) as ctx:
            validate_record_data(RecordType.RUN_FINISHED,
                                 {"status": "finished", "checks": [dict(nothing,
                                                                        checked_nothing="yes")]})
        self.assertIn("checked_nothing: expected a boolean", str(ctx.exception))
        no_tool = dict(FACT, no_tool_activity=True)
        validate_record_data(RecordType.RUN_FINISHED, {"status": "finished", "checks": [no_tool]})
        with self.assertRaises(ProtocolError) as ctx:
            validate_record_data(RecordType.RUN_FINISHED,
                                 {"status": "finished", "checks": [dict(no_tool,
                                                                        no_tool_activity="yes")]})
        self.assertIn("no_tool_activity: expected a boolean", str(ctx.exception))

    def test_run_started_review_validation(self):
        validate_record_data(RecordType.RUN_STARTED,
                             {"run_id": "r1", "request": "x", "review": True})
        validate_record_data(RecordType.RUN_STARTED,
                             {"run_id": "r1", "request": "x", "review": False})
        validate_record_data(RecordType.RUN_STARTED,
                             {"run_id": "r1", "request": "x", "review": "cat"})
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.RUN_STARTED,
                                 {"run_id": "r1", "request": "x", "review": 123})
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.RUN_STARTED,
                                 {"run_id": "r1", "request": "x", "review": "bad id"})

    def test_direct_role_validation(self):
        validate_record_data(RecordType.USER_MESSAGE,
                             {"message_id": "m1", "text": "@cat check", "mode": "normal",
                              "to": "cat", "level": "read", "role": "review"})
        validate_record_data(RecordType.RUN_STARTED,
                             {"run_id": "r1", "request": "@cat check",
                              "to": "cat", "level": "read", "role": "review"})
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.USER_MESSAGE,
                                 {"message_id": "m1", "text": "hi", "mode": "normal",
                                  "role": "review"})
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.USER_MESSAGE,
                                 {"message_id": "m1", "text": "hi", "mode": "debate",
                                  "members": ["ann", "bob"], "role": "review"})


# ---------------------------------------------------------------------------
# The steps a finish relies on


class ChecksGuardTest(LoopTestCase):
    """ann (acme) writes app.py (a2), bob (bolt) tests it (a4); the
    dispatcher's turns are a1, a3, a5, ..."""

    def write_and_test(self, *then, request="写一个统计字数的小工具", **guards):
        guards.setdefault("write_approval", "off")
        return self.start(assign("ann", "edit", "write"), assign("bob", "read", "test"),
                          *then, request=request, **guards)

    def test_its_own_turn_is_refused(self):
        engine = self.write_and_test(done("Lead 审查了改动", ["a3"]), done())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("report_check", "reject")])
        self.assertIn("\"checks\" cannot name a3: a3 was one of your own dispatcher turns; what "
                      "you read in your own turn is not a review or test", reasons(engine)[0])
        self.assertIn("your own member 'lead' too, at level read", reasons(engine)[0])
        self.assertIn("(review and test steps that may be named: a4)", reasons(engine)[0])
        # The dispatcher is told why in its next turn.
        self.assertIn("Guard report_check REJECTED your decision", self.dispatcher.prompts[-1])
        self.assert_replays()

    def test_a_failed_step_is_refused_with_why(self):
        self.members["bob"].fail = ErrorEvent(ErrorCategory.OTHER, "took too long")
        engine = self.write_and_test(done("测过了", ["a4"]), done("测试失败了"))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("report_check", "reject"), ("finish_check", "pause")])
        self.assertIn("\"checks\" cannot name a4: a4 by 'bob' failed (took too long), so it "
                      "cannot back your report", reasons(engine)[0])
        self.assertIn("(review and test steps that may be named: none)", reasons(engine)[0])

    def test_a_step_that_does_not_exist_is_refused(self):
        engine = self.write_and_test(done("ok", ["a99"]), done("ok", ["a4", "a4"]), done())
        self.assertEqual(engine.advance(), "finished")
        self.assertIn("\"checks\" cannot name a99: there is no step 'a99' in this run",
                      reasons(engine)[0])
        self.assertEqual(reasons(engine)[1], "'a4' is listed more than once in \"checks\"")

    def test_a_step_that_is_not_a_check_is_refused(self):
        engine = self.write_and_test(done("ok", ["a2"]), done())
        self.assertEqual(engine.advance(), "finished")
        self.assertIn("\"checks\" cannot name a2: a2 by 'ann' is not a review or test: its role "
                      "'write' is not marked [checks]", reasons(engine)[0])

    def test_a_step_the_user_assigned_with_a_name_without_role_is_refused(self):
        engine = self.start(done("cat 看过了", ["a1"]), done())
        engine.send_message("@cat 看看 app.py 有没有问题")
        # The direct assignment comes first (a1), before the dispatcher's turn.
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(engine.state.assignments["a1"].message, "m1")
        self.assertEqual(self.guards(), [("report_check", "reject")])
        self.assertIn("\"checks\" cannot name a1: a1 was the user's direct assignment of 'cat' "
                      "(message m1); it has no [checks] role, so it does not count as a review or "
                      "test", reasons(engine)[0])
        self.assertNotIn("checks", end_data(engine))

    def test_a_direct_assignment_with_a_check_role_counts(self):
        engine = self.start(assign("ann", "edit", "write"),
                            done("cat 审查通过", ["a3"]),
                            write_approval="off", review="cat")
        self.members["ann"].actions.append(
            lambda turn: engine.send_message("@cat 审查 app.py", role="review"))
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        a3 = engine.state.assignments["a3"]
        self.assertEqual((a3.message, a3.checks, a3.turn["role"]), ("m1", True, "review"))
        self.assertEqual(end_data(engine)["checks"], [
            {"step": "a3", "member": "cat", "name": "Cat", "role": "review", "status": "ok",
             "covers": ["a2"]}])
        self.assert_replays()

    def test_a_direct_assignment_with_a_check_role_enforces_writer_reviewer(self):
        engine = self.start(assign("ann", "edit", "write"), done("ok"),
                            write_approval="off", finish_check="warn")
        self.members["ann"].actions.append(
            lambda turn: engine.send_message("@ann 审查自己写的", role="review"))
        self.assertEqual(engine.advance(), "finished")
        self.assertIn(("writer_reviewer", "reject"), self.guards())
        self.assertEqual(engine.state.message("m1").status, "refused")

    def test_a_direct_assignment_rejects_non_check_or_unknown_role(self):
        engine = self.start(done())
        with self.assertRaises(MessageError) as ctx:
            engine.send_message("@cat 干活", role="write")
        self.assertEqual(ctx.exception.code, "bad_role")
        with self.assertRaises(MessageError) as ctx:
            engine.send_message("@cat 干活", role="nope")
        self.assertEqual(ctx.exception.code, "bad_role")
        with self.assertRaises(MessageError) as ctx:
            engine.send_message("给调度者", role="review")
        self.assertEqual(ctx.exception.code, "role_without_member")

    def test_a_successful_review_or_test_lets_the_run_finish(self):
        engine = self.write_and_test(review("cat"), done("bob 测试、cat 审查都通过", ["a4", "a6"]))
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual(end_data(engine)["checks"], [
            {"step": "a4", "member": "bob", "name": "Bob", "role": "test", "status": "ok",
             "covers": ["a2"]},
            {"step": "a6", "member": "cat", "name": "Cat", "role": "review", "status": "ok",
             "covers": ["a2"]}])
        self.assert_replays()

    def test_without_checks_and_without_review_words_nothing_changes(self):
        # No check step at all: the end record is exactly as before.
        engine = self.start(assign("ann", "read", "plan"), done())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual(end_data(engine), {"status": "finished", "say": "做完了"})
        self.assertEqual(engine.state.end, {"status": "finished", "say": "做完了"})

    def test_without_checks_an_unchecked_change_still_gets_only_the_finish_check(self):
        engine = self.start(assign("ann", "edit", "write"), done(), write_approval="off")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("finish_check", "pause")])
        self.assertEqual(reasons(engine), [])

    def test_rejections_in_a_row_end_in_anti_loop(self):
        engine = self.write_and_test(done("ok", ["a3"]), done("ok", ["a5"]), done("ok", ["a7"]))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("report_check", "reject")] * 3 + [("anti_loop", "pause")])
        self.assertEqual(engine.state.pending.rule, "anti_loop")


class ModeStepTest(LoopTestCase):
    def test_a_step_of_a_debate_is_refused(self):
        self.dispatcher.add({"action": "verdict", "say": "先做简单的"})
        self.engine = Engine.start(self.runs_dir, "要不要先做简单的版本？",
                                   team(), self.adapters(), self.workdir, run_id="run-1",
                                   fsync=False, workspace=NoSnapshots(),
                                   mode=ModeRequest("debate", ("ann", "bob")))
        engine = self.engine
        self.assertEqual(engine.advance(), "waiting")  # waits for the user's next message
        self.dispatcher.add(done("辩论审查过了", ["a1"]), done("辩论结束"))
        engine.send_message("好，就这样结束吧")
        self.assertEqual(engine.advance(), "finished")
        self.assertIn("\"checks\" cannot name a1: a1 was a step of the user's debate m1; steps "
                      "of a debate, race or split do not count as a review or test",
                      reasons(engine)[0])
        self.assertNotIn("checks", end_data(engine))


# ---------------------------------------------------------------------------
# The real run, played again


class IncidentTest(LoopTestCase):
    def test_the_dispatcher_reviews_through_its_own_member(self):
        engine = self.start(
            assign("ann", "edit", "write", "implement it"),           # a2
            assign("bob", "read", "test", "test app.py"),               # a4
            done("Lead 审查了改动，测试也通过了", ["a3"]),              # a5: refused
            review("lead", brief="review app.py"),                      # a6 -> a7
            "审查结果：app.py 可以接受。",                              # lead's own member, a7
            done("Lead 审查了改动（a7），bob 测试通过（a4）", ["a7", "a4"]),  # a8
            request=REVIEW_REQUEST, write_approval="off", review="lead")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("report_check", "reject")])
        a7 = engine.state.assignments["a7"]
        self.assertEqual((a7.member, a7.level, a7.checks, a7.purpose),
                         ("lead", Level.READ, True, "work"))
        # Reading needs no approval: no self_assign pause.
        self.assertEqual(self.records(RecordType.PAUSED), [])
        self.assertEqual(end_data(engine)["checks"], [
            {"step": "a4", "member": "bob", "name": "Bob", "role": "test", "status": "ok",
             "covers": ["a2"]},
            {"step": "a7", "member": "lead", "name": "Lead", "role": "review", "status": "ok",
             "covers": ["a2"], "no_tool_activity": True}])
        self.assertEqual(engine.state.end["checks"], end_data(engine)["checks"])
        # The rules the dispatcher was given from its first turn on.
        first = self.dispatcher.prompts[0]
        self.assertIn("reading files in your own dispatcher turn is not a review", first)
        self.assertIn("this is you; work you assign yourself follows the rules below; what you "
                      "read in the turns where you decide is not a review or test", first)
        self.assertIn("ask the user with ask_user; do not choose someone else", first)
        self.assertIn('"checks": ["<optional: ids of the review and test steps your report '
                      'relies on, e.g. a9>"]', first)
        self.assertIn("REQUIRED REVIEW: the user required a review by 'lead'", first)
        self.assertIn("Finishing without one is rejected once; if you finish again without it, "
                      "the user is then asked", first)
        self.assert_replays()

    def test_another_member_reviews(self):
        members = team().members + (
            Member(id="codex", name="Codex", adapter="codex-tool", ceiling=Level.READ,
                   billing=Billing.SUBSCRIPTION, vendor="openai"),)
        self.members["codex"] = ScriptedMember(files=())
        engine = self.start(assign("ann", "edit", "write"), review("codex"),
                            done("Codex 审查了改动", ["a4"]),
                            config=team(members=members, write_approval="off"),
                            request="写一个小工具，最后由 codex 审查", review="codex")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual(end_data(engine)["checks"], [
            {"step": "a4", "member": "codex", "name": "Codex", "role": "review", "status": "ok",
             "covers": ["a2"]}])
        line = describe_record(self.records(RecordType.RUN_FINISHED)[0], engine.state)["what"]
        self.assertIn("\n- a4 review · Codex (codex) · checks a2 · finished", line)

    def test_a_failed_review_then_the_user_finishes_anyway(self):
        self.members["cat"].fail = ErrorEvent(ErrorCategory.OTHER, "the tool crashed")
        engine = self.start(assign("ann", "edit", "write"), review("cat"),
                            done("cat 的审查失败了"), done("cat 的审查失败了，没有审查"),
                            request=REVIEW_REQUEST, write_approval="off", review=True)
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("report_check", "reject"), ("report_check", "pause")])
        first, second = reasons(engine)
        self.assertTrue(first.startswith("the user required a review, but no member has "
                                         "finished a review step (role 'review') in this run"))
        self.assertIn("the user is then asked whether to finish anyway", first)
        # B3: report_check and finish_check are merged into one pause.
        self.assertIn("the dispatcher wants to finish, but the user required a review and no "
                      "member has finished a review step (role 'review') in this run", second)
        self.assertIn("changes without a review or test by another member (a2 by ann)", second)
        self.assertEqual(engine.state.pending.options, ["approve", "back", "stop"])
        engine.reply("approve")
        # Approving the merged pause lets the run finish immediately without a second pause.
        self.assertEqual(engine.advance(), "finished")
        self.assertTrue(engine.state.report_check_approved)
        self.assertEqual(end_data(engine)["checks"], [
            {"step": "a4", "member": "cat", "name": "Cat", "role": "review", "status": "error",
             "covers": ["a2"], "error": "the tool crashed"}])
        self.assert_replays()

    def test_a_review_done_before_an_interruption_still_counts(self):
        engine = self.start(assign("ann", "edit", "write"), review("cat"),
                            request=REVIEW_REQUEST, write_approval="off", review=True)
        engine.advance()  # the script runs out: the dispatcher's turn a5 fails
        self.assertEqual(engine.state.pending.kind, "dispatcher_error")
        engine.reply("retry")
        # The engine stops in the middle of bob's test (a6).
        turn = Turn(member="bob", brief="x", level=Level.READ, workdir=self.workdir, role="test")
        engine.log.append(RecordType.ASSIGNMENT_STARTED, Source.DISPATCHER, {
            "assignment_id": "a6", "member": "bob", "adapter": "bob-tool",
            "turn": turn.to_json(), "checks": True,
            "decision": assign("bob", "read", "test", "test app.py")})
        engine = self.resume()
        self.assertEqual(engine.state.assignments["a6"].status, "error")
        self.dispatcher.add(done("cat 审查通过；bob 的测试被打断", ["a4"]))
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        facts = end_data(engine)["checks"]
        self.assertEqual(facts[0], {"step": "a4", "member": "cat", "name": "Cat",
                                    "role": "review", "status": "ok", "covers": ["a2"]})
        self.assertEqual((facts[1]["step"], facts[1]["status"]), ("a6", "error"))
        self.assertTrue(facts[1]["error"].startswith("interrupted: the engine stopped"))
        self.assert_replays()

    def test_checks_naming_the_interrupted_step_is_refused(self):
        engine = self.start(assign("ann", "edit", "write"), write_approval="off")
        engine.advance()
        engine.reply("retry")
        turn = Turn(member="cat", brief="x", level=Level.READ, workdir=self.workdir,
                    role="review")
        engine.log.append(RecordType.ASSIGNMENT_STARTED, Source.DISPATCHER, {
            "assignment_id": "a4", "member": "cat", "adapter": "cat-tool",
            "turn": turn.to_json(), "checks": True, "decision": review("cat")})
        engine = self.resume()
        self.dispatcher.add(done("cat 审查过了", ["a4"]))
        engine.advance()
        self.assertIn("a4 by 'cat' failed (interrupted: the engine stopped", reasons(engine)[0])


# ---------------------------------------------------------------------------
# A review the user required


class AskedForReviewTest(LoopTestCase):
    def with_a_test(self, *then, request="写个小工具", review=True, **guards):
        guards.setdefault("write_approval", "off")
        return self.start(assign("ann", "edit", "write"), assign("bob", "read", "test"),
                          *then, request=request, review=review, **guards)

    def test_rejected_once_then_the_user_decides(self):
        engine = self.with_a_test(done("测过了"), done("测过了，没有审查"))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("report_check", "reject"), ("report_check", "pause")])
        self.assertEqual(engine.state.pending.rule, "report_check")
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(end_data(engine)["checks"][0]["role"], "test")
        self.assert_replays()

    def test_back_at_the_pause_and_a_review(self):
        engine = self.with_a_test(done(), done(), review("cat"), done("cat 审查通过", ["a8"]))
        self.assertEqual(engine.advance(), "waiting")
        engine.reply("back")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("report_check", "reject"), ("report_check", "pause")])
        self.assertEqual(end_data(engine)["checks"][1]["step"], "a8")

    def test_the_warn_setting_warns_the_second_time(self):
        engine = self.with_a_test(done(), done(), finish_check="warn")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("report_check", "reject"), ("report_check", "warn")])
        self.assertIn("the run then finishes with a warning", reasons(engine)[0])

    def test_warnings_of_both_rules_are_merged(self):
        engine = self.start(assign("ann", "edit", "write"), done(), done(),
                            request="写个小工具", review=True, write_approval="off",
                            finish_check="warn")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("report_check", "reject"), ("report_check", "warn")])
        self.assertIn("changes without a review or test by another member (a2 by ann)",
                      reasons(engine)[1])

    def test_named_reviewer_rejects_other_members_review(self):
        engine = self.with_a_test(review("bob"), done("bob 审查过了", ["a6"]),
                                  done("只有 bob 审查过"), review="cat")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("report_check", "reject"), ("report_check", "pause")])
        self.assertIn("'cat' has not finished a review step (role 'review') after the last change",
                      reasons(engine)[0])
        self.assertIn("other review steps: a6 by 'bob'", reasons(engine)[0])
        engine.reply("back")
        self.dispatcher.add(review("cat"), done("cat 审查通过", ["a10"]))
        self.assertEqual(engine.advance(), "finished")

    def test_review_words_without_structured_flag_do_not_trigger(self):
        engine = self.with_a_test(done("测过了"), request="写个小工具，最后请审查一下", review=None)
        engine.send_message("顺便 review 一下代码")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_a_test_is_not_a_review_but_an_alias_of_review_is(self):
        engine = self.with_a_test(review("cat", role="审查"), done("cat 审查通过"))
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual(end_data(engine)["checks"][1]["role"], "review")

    def test_without_review_flag_there_is_no_new_record(self):
        engine = self.with_a_test(done(), request="写个小工具", review=None)
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual(self.records(RecordType.PAUSED), [])

    def test_validate_review_request_rejects_missing_role_or_member(self):
        config = team(write_approval="off")
        no_review = dataclasses.replace(config, roles=tuple(r for r in config.roles
                                                            if r.id != "review"))
        self.assertIsNone(review_role(no_review))
        with self.assertRaises(ProtocolError):
            validate_review_request(no_review, True)
        with self.assertRaises(ProtocolError):
            validate_review_request(config, "nobody")
        with self.assertRaises(EngineError):
            Engine.start(self.runs_dir, "x", no_review, self.adapters(), self.workdir,
                         run_id="run-bad-rev", fsync=False, workspace=NoSnapshots(), review=True)

    def unmarked_review_config(self):
        config = team(write_approval="off")
        roles = tuple(dataclasses.replace(r, checks=False) if r.id == "review" else r
                      for r in config.roles)
        return dataclasses.replace(config, roles=roles)

    def test_a_review_role_without_its_mark_cannot_be_named_in_checks(self):
        engine = self.start(assign("ann", "edit", "write"), review("cat"), done("ok", ["a4"]),
                            done("ok"), config=self.unmarked_review_config(),
                            request="写个小工具，最后请审查一下")
        self.assertEqual(engine.advance(), "waiting")
        self.assertIn("\"checks\" cannot name a4: a4 by 'cat' is not a review or test: its role "
                      "'review' is not marked [checks]", reasons(engine)[0])
        # Then only the finish check's own pause (the change is unchecked).
        self.assertEqual(self.guards(), [("report_check", "reject"), ("finish_check", "pause")])

    def renamed_review_config(self):
        config = team(write_approval="off")
        roles = tuple(dataclasses.replace(r, id="audit", aliases=("review", "审查"))
                      if r.id == "review" else r for r in config.roles)
        return dataclasses.replace(config, roles=roles)

    def test_without_a_review_a_renamed_review_role_stops_nothing(self):
        config = self.renamed_review_config()
        self.assertIsNone(review_role(config))
        engine = self.start(assign("ann", "edit", "write"), done(), config=config,
                            request="写个小工具，最后请审查一下")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("finish_check", "pause")])

    def test_a_review_role_with_a_new_id_and_the_old_name_as_an_alias(self):
        config = self.renamed_review_config()
        engine = self.start(assign("ann", "edit", "write"), review("cat"),
                            done("cat 审查通过", ["a4"]), config=config,
                            request="写个小工具，最后请审查一下")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertTrue(engine.state.assignments["a4"].checks)
        self.assertEqual(end_data(engine)["checks"], [
            {"step": "a4", "member": "cat", "name": "Cat", "role": "audit", "status": "ok",
             "covers": ["a2"]}])
        self.assertNotIn("REQUIRED REVIEW", self.dispatcher.prompts[0])
        self.assertIn("with a role marked [checks], to the member the user named",
                      self.dispatcher.prompts[0])

    def test_the_prompt_under_the_warn_setting(self):
        engine = self.with_a_test(done(), done(), finish_check="warn")
        engine.advance()
        first = self.dispatcher.prompts[0]
        self.assertIn("REQUIRED REVIEW: the user required an independent review with the role "
                      "review after the last change. Finishing without one is rejected once; "
                      "if you finish again without it, the run then finishes with a warning",
                      first)
        self.assertNotIn("the user is then asked", first)

    def test_the_prompt_says_when_a_review_counts_and_who_does_it(self):
        engine = self.with_a_test(done())
        engine.advance()
        first = self.dispatcher.prompts[0]
        self.assertIn("If the user asks for a review without naming who does it, pick a member "
                      "that can review and did not make the change yourself; there is no need "
                      "to ask the user who.", first)
        self.assertIn("A review comes after the changes it reviews are done", first)
        self.assertIn("If files change again after a review, assign another review before you "
                      "finish.", first)

    def test_the_rejection_starts_with_fixed_words(self):
        from crewdesk.engine import guards
        self.assertEqual(guards._NO_REVIEW, "the user required a review")
        engine = self.with_a_test(done(), done())
        engine.advance()
        self.assertTrue(reasons(engine)[0].startswith("the user required a review, but "))

    def test_a_rejection_of_checks_is_not_the_one_time_rejection(self):
        engine = self.with_a_test(done("ok", ["a3"]), done(), done())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("report_check", "reject")] * 2
                         + [("report_check", "pause")])
        self.assertTrue(reasons(engine)[0].startswith("\"checks\" cannot name a3"))
        self.assertTrue(reasons(engine)[1].startswith("the user required a review, but "))


# ---------------------------------------------------------------------------
# A review done before the change


class ReviewBeforeChangeTest(LoopTestCase):
    """Reviewed by cat (core); ann (acme) writes, bob (bolt) tests."""

    def test_a_review_before_the_change_does_not_count(self):
        engine = self.start(review("cat"),                                   # a2
                            assign("ann", "edit", "write"),                  # a4
                            assign("bob", "read", "test"),                   # a6
                            done("Cat 审查了改动，bob 测试通过", ["a2", "a6"]),  # a7: refused
                            review("cat"),                                   # a8 -> a9
                            done("Cat 审查了改动（a9），bob 测试通过", ["a9", "a6"]),
                            request="写个工具，最后由 cat 审查", write_approval="off",
                            review="cat")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [("report_check", "reject")])
        first = reasons(engine)[0]
        self.assertTrue(first.startswith(
            "the user required a review, but the review by 'cat' was done before the change a4: "
            "the last review step (role 'review') by 'cat', a2, started before a4 by 'ann' and did "
            "not see it"), first)
        self.assertIn("Assign the review, after the changes it reviews are done", first)
        facts = end_data(engine)["checks"]
        self.assertEqual(facts[0], {"step": "a2", "member": "cat", "name": "Cat",
                                    "role": "review", "status": "ok", "covers": [],
                                    "checked_nothing": True})
        self.assertEqual(facts[2], {"step": "a9", "member": "cat", "name": "Cat",
                                    "role": "review", "status": "ok", "covers": ["a4"]})
        self.assertEqual(fact_text(facts[0]),
                         "a2 review · Cat (cat) · checked none of the changes · finished")
        self.assert_replays()

    def test_listing_an_early_review_in_checks_is_not_refused_by_itself(self):
        engine = self.start(review("cat"), assign("ann", "edit", "write"),
                            assign("bob", "read", "test"),
                            done("cat 审查、bob 测试都通过", ["a2", "a6"]),
                            request="写个工具", write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        facts = end_data(engine)["checks"]
        self.assertTrue(facts[0]["checked_nothing"])
        self.assertNotIn("checked_nothing", facts[1])
        line = describe_record(self.records(RecordType.RUN_FINISHED)[0], engine.state)["what"]
        self.assertIn("- a2 review · Cat (cat) · checked none of the changes · finished", line)
        self.assertIn("- a6 test · Bob (bob) · checks a4 · finished", line)

    def test_a_change_after_the_review_needs_another_review(self):
        engine = self.start(assign("ann", "edit", "write"),                  # a2
                            review("cat"),                                   # a4
                            assign("ann", "edit", "write", "fix a bug"),     # a6
                            assign("bob", "read", "test"),                   # a8
                            done("cat 审查通过", ["a4", "a8"]),               # refused
                            done("cat 审查通过"),                            # waits
                            request="写个工具，最后由 cat 审查", write_approval="off",
                            review="cat")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("report_check", "reject"), ("report_check", "pause")])
        first, second = reasons(engine)
        self.assertIn("the review by 'cat' was done before the change a6: the last review step "
                      "(role 'review') by 'cat', a4, started before a6 by 'ann'", first)
        self.assertEqual(second, "the dispatcher wants to finish, but the user required a review "
                                 "and the review by 'cat' was done before the change a6: the "
                                 "last review step (role 'review') by 'cat', a4, started before "
                                 "a6 by 'ann' and did not see it")
        self.assertEqual(engine.state.pending.rule, "report_check")
        # Back, and a second review after the last change lets it finish.
        self.dispatcher.add(review("cat"), done("cat 两次审查都通过", ["a12"]))
        engine.reply("back")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(end_data(engine)["checks"][-1]["step"], "a12")
        self.assert_replays()

    def test_without_changes_an_early_review_counts(self):
        engine = self.start(review("cat"), assign("ann", "read", "plan"),
                            done("cat 审查了方案", ["a2"]),
                            request="出个方案，最后由 cat 审查", review="cat")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        # No change in the run: an empty "covers" is not called out.
        self.assertEqual(end_data(engine)["checks"], [
            {"step": "a2", "member": "cat", "name": "Cat", "role": "review", "status": "ok",
             "covers": []}])

    def test_the_changes_that_count_are_those_of_the_other_rules(self):
        from crewdesk.engine.guards import last_change, reviews_after_changes
        engine = self.start(review("cat"), assign("ann", "edit", "write"), done(), done(),
                            request="写个工具，最后由 cat 审查", write_approval="off",
                            review="cat")
        engine.advance()
        state = engine.state
        self.assertEqual(last_change(state).id, "a4")
        self.assertEqual(reviews_after_changes(state, engine.config), [])
        nothing = {"snapshot_before": "s1", "snapshot_after": "s2", "changes": []}
        for what, fields in (("undone", {"undone_by": "u1"}), ("changed nothing", nothing)):
            with self.subTest(what=what):
                copy = state.snapshot()
                for field, value in fields.items():
                    setattr(copy.assignments["a4"], field, value)
                self.assertIsNone(last_change(copy))
                self.assertEqual([a.id for a in reviews_after_changes(copy, engine.config)],
                                 ["a2"])
                self.assertEqual(check_facts(copy, engine.config)[0]["covers"], [])
                self.assertNotIn("checked_nothing", check_facts(copy, engine.config)[0])


# ---------------------------------------------------------------------------
# Which messages are read for the review words


class ReviewWordsWhereTest(LoopTestCase):
    def test_a_direct_assignment_with_the_words_is_not_read(self):
        engine = self.start(done("cat 看过了"), request="写个小工具")
        engine.send_message("@cat 请审查 app.py")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(engine.state.assignments["a1"].message, "m1")
        self.assertEqual(self.guards(), [])

    def test_a_run_started_by_a_direct_assignment_is_not_read(self):
        self.dispatcher.add(done("好的"))
        self.engine = Engine.start(self.runs_dir, "@cat 请审查一下 app.py", team(),
                                   self.adapters(), self.workdir, run_id="run-1", fsync=False,
                                   workspace=NoSnapshots(), direct=Target("cat", Level.READ))
        engine = self.engine
        self.assertEqual(engine.advance(), "waiting")  # waits for the next message
        engine.send_message("好，结束吧")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_the_message_of_a_debate_is_not_read(self):
        self.dispatcher.add({"action": "verdict", "say": "先做简单的"})
        self.engine = Engine.start(self.runs_dir, "要不要先审查现有代码再做？", team(),
                                   self.adapters(), self.workdir, run_id="run-1", fsync=False,
                                   workspace=NoSnapshots(),
                                   mode=ModeRequest("debate", ("ann", "bob")))
        engine = self.engine
        self.assertEqual(engine.advance(), "waiting")
        self.dispatcher.add(done("辩论结束"))
        engine.send_message("好，就这样结束吧")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_a_debate_sent_later_is_not_read(self):
        engine = self.start(assign("cat"), {"action": "verdict", "say": "先做简单的"},
                            done("辩论结束"), request="写个小工具")
        self.members["cat"].actions.append(lambda turn: engine.send_message(
            "要不要请人审查？", mode="debate", members=["ann", "bob"]))
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])

    def test_a_plain_message_and_the_request_are_not_guessed_by_keywords(self):
        engine = self.start(assign("ann", "edit", "write"), done(),
                            request="写个小工具", write_approval="off")
        engine.send_message("@cat 看看 app.py")
        engine.send_message("最后请审查一下")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards(), [("finish_check", "pause")])


# ---------------------------------------------------------------------------
# A split the user approved


class SplitReviewTest(LoopTestCase):
    def test_a_review_part_the_dispatcher_assigns_counts(self):
        # After the user approves the dispatcher's split, its parts are the
        # dispatcher's assignments: a part with the role review is a review
        # step, may be named in "checks" and satisfies a review the user
        # asked for. The split's own message has the words too; it is not
        # read.
        self.dispatcher.add(
            assign("cat"),                                                       # a2
            {"action": "split", "say": "分成两部分",                              # a3
             "parts": [{"to": "ann", "part": "写解析"}, {"to": "cat", "part": "审查解析"}]},
            assign("ann", "edit", "implement", "写解析", part=1),                # a5
            review("cat", brief="审查解析", part=2),                             # a7
            done("ann 写了解析，cat 审查通过", ["a7"]))
        self.engine = Engine.start(self.runs_dir, "做一个 CSV 导入，最后审查一下",
                                   team(write_approval="off"), self.adapters(), self.workdir,
                                   run_id="run-1", fsync=False, workspace=NoSnapshots(),
                                   review=True)
        engine = self.engine
        self.members["cat"].actions.append(lambda turn: engine.send_message(
            "拆开做，审查也算一块", mode="split"))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.kind, "split")
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual(self.guards(), [])
        self.assertEqual([p["done_by"] for p in engine.state.modes["m1"].parts], ["a5", "a7"])
        self.assertEqual(end_data(engine)["checks"], [
            {"step": "a7", "member": "cat", "name": "Cat", "role": "review", "status": "ok",
             "covers": ["a5"]}])
        self.assert_replays()


# ---------------------------------------------------------------------------
# Pauses, resumes and the user's choices


class PauseAndResumeTest(LoopTestCase):
    def write_and_test(self, *then, **guards):
        guards.setdefault("write_approval", "off")
        return self.start(assign("ann", "edit", "write"), assign("bob", "read", "test"),
                          *then, request="写个小工具，最后请审查一下", review=True, **guards)

    def test_ending_the_run_at_the_pause_includes_facts(self):
        engine = self.write_and_test(done(), done())
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "report_check")
        engine.reply("stop", "算了")
        self.assertEqual(engine.state.end, {"status": "stopped", "say": "算了"})
        expected = [{"step": "a4", "member": "bob", "name": "Bob", "role": "test",
                     "status": "ok", "covers": ["a2"]}]
        self.assertEqual(end_checks(engine.state), expected)
        self.assertEqual(state_json(engine.state, None, {})["end"]["checks"], expected)
        self.assertEqual(run_entry(engine.state)["checks"], expected)
        reply_rec = self.records(RecordType.USER_REPLY)[-1]
        self.assertIn("a4 test · Bob (bob) · checks a2 · finished",
                      describe_record(reply_rec, engine.state)["what"])
        self.assert_replays()

    def test_manual_stop_writes_facts_to_run_finished(self):
        engine = self.start(assign("ann", "edit", "write"), assign("bob", "read", "test"),
                            write_approval="off")
        engine.advance()  # stops on exhausted dispatcher script -> dispatcher_error pause
        self.assertEqual(engine.state.pending.kind, "dispatcher_error")
        engine.stop("stopped manually")
        expected = [{"step": "a4", "member": "bob", "name": "Bob", "role": "test",
                     "status": "ok", "covers": ["a2"]}]
        self.assertEqual(state_json(engine.state, None, {})["end"]["checks"], expected)
        # Direct Engine.stop() when pending is None writes checks into RUN_FINISHED.
        self.dispatcher.add(assign("ann", "edit", "write"), assign("bob", "read", "test"))
        engine2 = Engine.start(self.runs_dir, "x", team(write_approval="off"),
                               self.adapters(), self.workdir, run_id="run-2", fsync=False,
                               workspace=NoSnapshots())
        engine2.advance()
        self.assertEqual(engine2.state.pending.kind, "dispatcher_error")
        engine2.reply("retry")
        self.assertIsNone(engine2.state.pending)
        engine2.stop("done early")
        self.assertEqual(engine2.state.status, "stopped")
        self.assertEqual(end_data(engine2)["checks"], expected)
        self.assertEqual(state_json(engine2.state, None, {})["end"]["checks"], expected)

    def test_sent_back_once_holds_across_a_resume(self):
        engine = self.write_and_test(done("x"))
        engine.advance()  # sent back, then the script runs out
        self.assertEqual(engine.state.pending.kind, "dispatcher_error")
        engine.reply("retry")
        engine = self.resume()
        self.dispatcher.add(done("y"))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual([g for g in self.guards() if g[0] == "report_check"],
                         [("report_check", "reject"), ("report_check", "pause")])
        self.assertEqual(engine.state.pending.rule, "report_check")
        self.assert_replays()

    def test_merged_pause_holds_across_a_resume_and_approves_in_one_step(self):
        engine = self.start(assign("ann", "edit", "write"), done("x"), done("y"),
                            request="写个小工具，最后请审查一下", review=True, write_approval="off")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "report_check")
        self.assertIn("changes without a review or test by another member (a2 by ann)",
                      engine.state.pending.reason)
        engine = self.resume()
        engine.reply("approve")
        # Approving the merged pause finishes at once (no second finish_check pause).
        self.assertTrue(engine.state.report_check_approved)
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual([g for g in self.guards() if g[0] == "report_check"],
                         [("report_check", "reject"), ("report_check", "pause")])
        self.assertTrue(replay(read_log(engine.log.path).records).report_check_approved)
        self.assert_replays()

    def test_back_at_merged_pause_still_enforces_finish_check_later(self):
        engine = self.start(assign("ann", "edit", "write"), done("x"), done("y"),
                            request="写个小工具", review=True, write_approval="off")
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "report_check")
        engine.reply("back")
        self.dispatcher.add(assign("bob", "read", "test"), done("bob 测试通过，没有审查"))
        self.assertEqual(engine.advance(), "waiting")
        # Now finish_check is satisfied by bob's test; only report_check pauses.
        self.assertEqual(engine.state.pending.rule, "report_check")
        self.assertNotIn("changes without a review or test", engine.state.pending.reason)
        engine.reply("approve")
        self.assertEqual(engine.advance(), "finished")


class NoToolActivityTest(LoopTestCase):
    def test_metadata_only_review_sets_no_tool_activity(self):
        self.members["cat"].steps = ["sandbox read-only, approval never, effort medium"]
        engine = self.start(assign("ann", "edit", "write"), review("cat"),
                            done("cat 审查了", ["a4"]), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        fact = end_data(engine)["checks"][0]
        self.assertTrue(fact["no_tool_activity"])
        self.assertIn("no file-read or tool activity observed", fact_text(fact))

    def test_real_tool_step_or_attach_omits_no_tool_activity(self):
        self.members["cat"].steps = ["sandbox read-only, approval never, effort medium",
                                     "command git diff"]
        engine = self.start(assign("ann", "edit", "write"), review("cat"),
                            done("cat 审查了", ["a4"]), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        self.assertNotIn("no_tool_activity", end_data(engine)["checks"][0])

        self.members["cat"].steps = ["asked for model gpt-5"]
        self.dispatcher.add(assign("ann", "edit", "write"), review("cat", attach=["a2"]),
                            done("cat 审查了", ["a4"]))
        engine2 = Engine.start(self.runs_dir, "x", team(write_approval="off"),
                               self.adapters(), self.workdir, run_id="run-2", fsync=False,
                               workspace=NoSnapshots())
        self.assertEqual(engine2.advance(), "finished")
        self.assertNotIn("no_tool_activity", end_data(engine2)["checks"][0])

    def test_failed_review_omits_no_tool_activity(self):
        self.members["cat"].steps = ["permission mode plan"]
        self.members["cat"].fail = ErrorEvent(ErrorCategory.OTHER, "boom")
        engine = self.start(assign("ann", "edit", "write"), review("cat"),
                            done("失败了"), write_approval="off", finish_check="warn")
        self.assertEqual(engine.advance(), "finished")
        self.assertNotIn("no_tool_activity", end_data(engine)["checks"][0])


# ---------------------------------------------------------------------------
# A failure's reason in the facts


class FailureLineTest(LoopTestCase):
    def test_a_multi_line_error_becomes_one_line(self):
        self.members["cat"].fail = ErrorEvent(
            ErrorCategory.OTHER, "the tool crashed\nTraceback (most recent call last):\n"
                                 "  File \"x.py\", line 1\n\n# not a heading\r\n")
        engine = self.start(assign("ann", "edit", "write"), review("cat"), done("cat 失败了"),
                            write_approval="off", finish_check="warn")
        self.assertEqual(engine.advance(), "finished")
        fact = end_data(engine)["checks"][0]
        self.assertEqual(fact["error"], "the tool crashed Traceback (most recent call last): "
                                        "File \"x.py\", line 1 # not a heading")
        expected = ("- a4 review · Cat (cat) · checks a2 · failed (the tool crashed Traceback "
                    "(most recent call last): File \"x.py\", line 1 # not a heading)")
        self.assertEqual("- " + fact_text(fact), expected)
        line = describe_record(self.records(RecordType.RUN_FINISHED)[0], engine.state)["what"]
        self.assertEqual(line.splitlines()[-1], expected)
        # The next run of the project: the record's prompt and its Markdown
        # keep the fact on one line of the list.
        later = Engine.start(self.runs_dir, "再改一点", team(), self.adapters(), self.workdir,
                             run_id="run-2", fsync=False, workspace=NoSnapshots())
        record = later.state.project_record
        self.assertIn("\n" + expected + "\n", prompt_section(record) + "\n")
        md = markdown(record, self.runs_dir, "2026-01-01T00:00:00+00:00")
        self.assertIn("\n" + expected + "\n", md)
        self.assertNotIn("\n# not a heading", md)

    def test_it_is_cut_after_it_is_made_one_line(self):
        self.members["cat"].fail = ErrorEvent(ErrorCategory.OTHER, "x\n" * 400)
        engine = self.start(assign("ann", "edit", "write"), review("cat"), done("cat 失败了"),
                            write_approval="off", finish_check="warn")
        engine.advance()
        error = end_data(engine)["checks"][0]["error"]
        self.assertEqual(error, ("x " * 150)[:300] + "...")
        self.assertNotIn("\n", error)


# ---------------------------------------------------------------------------
# Where the facts are shown and kept


class FactsShownTest(LoopTestCase):
    def finished_run(self):
        engine = self.start(assign("ann", "edit", "write"), review("cat"),
                            done("cat 审查通过", ["a4"]), request=REVIEW_REQUEST,
                            write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        return engine

    def test_the_server_sends_the_facts(self):
        engine = self.finished_run()
        record = self.records(RecordType.RUN_FINISHED)[0]
        view = record_view(record, engine.state, {})
        self.assertEqual(view["checks"], [FACT])
        self.assertEqual(state_json(engine.state, None, {})["end"]["checks"], [FACT])

    def test_without_facts_the_views_are_as_before(self):
        engine = self.start(done())
        engine.advance()
        record = self.records(RecordType.RUN_FINISHED)[0]
        self.assertEqual(record_view(record, engine.state, {}),
                         {"who": "dispatcher", "kind": "end", "status": "finished",
                          "text": "做完了"})
        self.assertEqual(state_json(engine.state, None, {})["end"],
                         {"status": "finished", "say": "做完了"})
        self.assertEqual(describe_record(record, engine.state)["what"], "run finished: 做完了")

    def test_the_command_line_line(self):
        engine = self.finished_run()
        record = self.records(RecordType.RUN_FINISHED)[0]
        self.assertEqual(describe_record(record, engine.state)["what"],
                         "run finished: cat 审查通过\nReviews and tests recorded by the engine:\n"
                         "- a4 review · Cat (cat) · checks a2 · finished")
        decision = [r for r in self.records(RecordType.DECISION)
                    if r.data["decision"]["action"] == "finish"][0]
        self.assertEqual(describe_record(decision, engine.state)["what"],
                         "finish (the report relies on a4)")

    def test_the_project_record_keeps_the_facts(self):
        self.finished_run()
        entry = run_entry(replay(read_log(self.engine.log.path).records))
        self.assertEqual(entry["checks"], [FACT])
        self.assertEqual(entry["report"], "cat 审查通过")
        # The next run of the same project gets them with the report.
        self.dispatcher.add(done())
        later = Engine.start(self.runs_dir, "再改一点", team(), self.adapters(), self.workdir,
                             run_id="run-2", fsync=False, workspace=NoSnapshots())
        record = later.state.project_record
        self.assertEqual(record["runs"][0]["checks"], [FACT])
        text = prompt_section(record)
        self.assertIn("The dispatcher's final report:", text)
        self.assertIn("Reviews and tests recorded by the engine from the log:\n"
                      "- a4 review · Cat (cat) · checks a2 · finished", text)
        self.assertLess(text.index("final report"), text.index("Reviews and tests recorded"))
        md = markdown(record, self.runs_dir, "2026-01-01T00:00:00+00:00")
        self.assertIn("### Reviews and tests recorded by the engine\n\n"
                      "- a4 review · Cat (cat) · checks a2 · finished", md)
        later.advance()
        self.assertEqual(replay(read_log(later.log.path).records).project_record, record)

    def test_an_old_project_record_still_reads(self):
        engine = self.start(assign("ann", "read", "plan"), done())
        engine.advance()
        entry = run_entry(replay(read_log(engine.log.path).records))
        self.assertNotIn("checks", entry)
        later = Engine.start(self.runs_dir, "再改一点", team(), self.adapters(), self.workdir,
                             run_id="run-2", fsync=False, workspace=NoSnapshots())
        record = dict(later.state.project_record)
        self.assertNotIn("checks", record["runs"][0])
        validate_record_data(RecordType.PROJECT_RECORD, record)
        self.assertNotIn("Reviews and tests recorded", prompt_section(record))
        # A record with facts in an entry validates too.
        record["runs"] = [dict(record["runs"][0], checks=[FACT])]
        validate_record_data(RecordType.PROJECT_RECORD, record)
        record["runs"] = [dict(record["runs"][0], checks=[dict(FACT, status="?")])]
        with self.assertRaises(ProtocolError):
            validate_record_data(RecordType.PROJECT_RECORD, record)

    def test_check_facts_are_empty_without_checks(self):
        engine = self.start(assign("ann", "read", "plan"), done())
        engine.advance()
        self.assertEqual(check_facts(engine.state, engine.config), [])


class PageTest(unittest.TestCase):
    def test_the_texts_are_in_both_languages(self):
        keys = text_keys()
        for key in ("checkFactsTitle", "factMember", "factCovers", "factOk", "factFailed",
                    "why_report_check", "why_report_check_reject", "help_approve_report_check"):
            for lang in ("zh", "en"):
                with self.subTest(key=key, lang=lang):
                    self.assertIn(key, keys[lang])

    def test_the_texts_say_the_same_in_both_languages(self):
        from test_page import text_of
        self.assertEqual(text_of("zh", "factNothing"), "没有检查任何改动")
        self.assertEqual(text_of("en", "factNothing"), "checked none of the changes")

    def test_the_page_shows_the_facts_under_the_report(self):
        app = web_text("app.js")
        # The final box: the report, then the facts.
        final = app[app.index('box.append(el("h2", { text: t("finalTitle") })'):]
        self.assertLess(final.index("if (st.end.say) box.append(longText(st.end.say"),
                        final.index("const facts = checkFacts(st.end.checks);"))
        self.assertIn("if (facts) box.append(facts);", final[:final.index("st.workdir")])
        # The timeline's end entry: the text, then the facts, in one body.
        entry = app[app.index('case "end": {'):]
        entry = entry[:entry.index("break;")]
        self.assertIn("const facts = checkFacts(v.checks);", entry)
        self.assertIn("v.text || facts ? el(\"div\", null, v.text ? longText(v.text) : null, "
                      "facts) : null", entry)

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_check_facts_runs_in_the_page(self):
        # checkFacts of app.js with the page's own t, valueText and el, the
        # real texts and logic.js, on a small stand-in for the DOM.
        out = run_check_facts([
            dict(FACT),
            dict(FACT, step="a2", covers=[], checked_nothing=True),
            dict(FACT, step="a6", member="bob", name="Bob", role="test", status="error",
                 covers=["a2", "a5"], error="the tool crashed"),
            dict(FACT, step="a8", covers=[]),
            dict(FACT, step="a10", no_tool_activity=True),
        ])
        self.assertEqual(out["zh"]["label"], "引擎按日志记录的审查与测试")
        self.assertEqual(out["zh"]["items"], [
            "a4 Review · Cat（cat） · 检查 a2 · 完成",
            "a2 Review · Cat（cat） · 没有检查任何改动 · 完成",
            "a6 Test · Bob（bob） · 检查 a2、a5 · 失败（the tool crashed）",
            "a8 Review · Cat（cat） · 完成",
            "a10 Review · Cat（cat） · 检查 a2 · 完成 · 未观察到读文件或工具调用记录"])
        self.assertEqual(out["en"]["label"], "Reviews and tests recorded by the engine from the log")
        self.assertEqual(out["en"]["items"], [
            "a4 Review · Cat (cat) · checks a2 · finished",
            "a2 Review · Cat (cat) · checked none of the changes · finished",
            "a6 Test · Bob (bob) · checks a2, a5 · failed (the tool crashed)",
            "a8 Review · Cat (cat) · finished",
            "a10 Review · Cat (cat) · checks a2 · finished · no file-read or tool activity observed"])
        self.assertIsNone(run_check_facts([])["en"])
        self.assertIsNone(run_check_facts(None)["zh"])

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_the_rule_is_explained(self):
        out = run_logic(
            "out = data.map((g) => L.guardExplain(g))",
            [{"rule": "report_check", "outcome": "reject"},
             {"rule": "report_check", "outcome": "pause"},
             {"rule": "report_check", "outcome": "warn"},
             {"rule": "finish_check", "outcome": "reject"},
             {"rule": "finish_check", "outcome": "pause"}])
        self.assertEqual(out, [["why_report_check_reject", []], ["why_report_check", []],
                               ["why_report_check", []], ["why_finish_unseen", []],
                               ["why_finish_check", []]])
        paused = run_logic("out = L.pauseExplain(data)",
                           {"kind": "guard", "rule": "report_check", "options": ["approve"]})
        self.assertEqual(paused, ["why_report_check", []])


if __name__ == "__main__":
    unittest.main()
