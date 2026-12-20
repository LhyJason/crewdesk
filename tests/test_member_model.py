"""The model each assignment ran on, as the tool reported it (offline).

The model that was asked for (``turn.model``) and the model the tool said it
used (a ``model`` event) are two facts; both are kept and shown. A tool that
names no model is shown as "not reported by the tool", never as a guess, and
logs from before model events existed still replay.
"""

import io
import json
import os
from unittest import mock

from crewdesk import cli
from crewdesk.adapters.agy_cli import AgyCliAdapter
from crewdesk.adapters.claude_cli import ClaudeCliAdapter
from crewdesk.adapters.dsh_cli import DshCliAdapter
from crewdesk.engine.executor import Executor
from crewdesk.engine.log import EventLog, read_log, replay, replay_file
from crewdesk.engine.loop import Engine
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.engine.prompts import describe_record, model_note
from crewdesk.protocol import (
    AgentEvent,
    LogRecord,
    ModelEvent,
    ProtocolError,
    Source,
    StepEvent,
)
from loop_support import LoopTestCase, assign, finish, team
from support import TempDirTestCase, all_levels_here, fake_command, make_member, make_turn

TestClaude = all_levels_here(ClaudeCliAdapter)
TestAgy = all_levels_here(AgyCliAdapter)
TestDsh = all_levels_here(DshCliAdapter)


class ModelEventProtocolTests(TempDirTestCase):
    def test_round_trip(self):
        for event in (ModelEvent("claude-haiku-5-5"), ModelEvent(None)):
            self.assertEqual(AgentEvent.from_json(event.to_json()), event)
        self.assertEqual(ModelEvent(None).to_json(), {"kind": "model", "model": None})

    def test_bad_values_are_rejected(self):
        for bad in ({"kind": "model", "model": ""}, {"kind": "model", "model": 3},
                    {"kind": "model", "model": "x", "extra": 1}):
            with self.assertRaises(ProtocolError):
                AgentEvent.from_json(bad)


class AdapterModelTests(TempDirTestCase):
    """What each adapter reports, from the fake CLIs that copy the real output."""

    def events(self, adapter, env, **turn):
        with mock.patch.dict(os.environ, env):
            return list(adapter.run(make_turn(self.workdir, **turn)))

    def models(self, events):
        return [e for e in events if isinstance(e, ModelEvent)]

    def test_claude_reports_the_full_model_id(self):
        adapter = TestClaude(fake_command("fake_claude"), exit_timeout=10)
        env = {"FAKE_CLAUDE_SCENARIO": "ok"}
        self.assertEqual(self.models(self.events(adapter, env, model="haiku")),
                         [ModelEvent("claude-haiku-fake-1")])
        self.assertEqual(self.models(self.events(adapter, env)),
                         [ModelEvent("claude-fake-default-1")])

    def test_agy_names_a_model_only_when_one_was_asked_for(self):
        adapter = TestAgy(fake_command("fake_agy"), exit_timeout=10)
        env = {"FAKE_AGY_SCENARIO": "ok"}
        self.assertEqual(self.models(self.events(adapter, env, model="gemini-fake-low")),
                         [ModelEvent("gemini-fake-low")])
        events = self.events(adapter, env)
        self.assertEqual(self.models(events), [ModelEvent(None)])
        steps = [e.text for e in events if isinstance(e, StepEvent)]
        self.assertFalse(any("model ?" in s for s in steps), steps)

    def test_dsh_reports_no_model(self):
        home = os.path.join(self.tmp, "dsh-home")
        adapter = TestDsh(fake_command("fake_dsh"), key_env="CREWDESK_TEST_KEY_THAT_IS_NOT_SET",
                          wrapper=lambda argv, spec: argv, exit_timeout=10)
        env = {"FAKE_DSH_SCENARIO": "ok", "DSH_HOME": home}
        events = self.events(adapter, env)
        self.assertEqual(self.models(events), [ModelEvent(None)])
        steps = [e.text for e in events if isinstance(e, StepEvent)]
        self.assertFalse(any("profile default" in s for s in steps), steps)
        # With only an effort the adapter puts deepseek-flash in the patch; the
        # step says so, but it is still not a model the tool reported.
        events = self.events(adapter, env, effort="low")
        self.assertEqual(self.models(events), [ModelEvent(None)])
        self.assertTrue(any("model in the patch: deepseek-flash" in e.text
                            for e in events if isinstance(e, StepEvent)))


class ReplayTests(TempDirTestCase):
    def run_one(self, adapter, env, **turn):
        log = EventLog.create(self.runs_dir, "run-m", "模型")
        executor = Executor(log, {adapter.id: adapter})
        member = make_member(adapter=adapter.id)
        with mock.patch.dict(os.environ, env):
            result = executor.run_assignment(member, make_turn(self.workdir, **turn))
        self.assertEqual(replay_file(log.path), executor.state)
        return log, result

    def test_both_facts_are_kept(self):
        adapter = TestClaude(fake_command("fake_claude"), exit_timeout=10)
        _, result = self.run_one(adapter, {"FAKE_CLAUDE_SCENARIO": "ok"}, model="haiku")
        self.assertEqual(result.turn["model"], "haiku")
        self.assertEqual(result.reported_model, "claude-haiku-fake-1")
        self.assertIs(result.model_reported, True)
        self.assertEqual(model_note(result),
                         "model claude-haiku-fake-1, reported by the tool; asked for: haiku")

    def test_not_reported_is_said_plainly(self):
        adapter = TestAgy(fake_command("fake_agy"), exit_timeout=10)
        log, result = self.run_one(adapter, {"FAKE_AGY_SCENARIO": "ok"})
        self.assertIsNone(result.reported_model)
        self.assertIs(result.model_reported, False)
        state = replay_file(log.path)
        finished = read_log(log.path).records[-1]
        line = describe_record(finished, state)["what"]
        self.assertIn("a1 done (model not reported by the tool; asked for: tool default)", line)

    def test_a_named_model_is_not_undone_by_a_later_empty_report(self):
        log, _ = self.run_one(_Yields([ModelEvent("m-1"), ModelEvent(None)]), {})
        a = replay_file(log.path).assignments["a1"]
        self.assertEqual((a.reported_model, a.model_reported), ("m-1", True))


class OldLogTests(TempDirTestCase):
    """A log written before model events existed: same records, no model event."""

    OLD = [
        {"seq": 1, "ts": "2026-12-06T12:52:22.000+00:00", "type": "run_started",
         "source": "user", "data": {"run_id": "old-run", "request": "写个小工具"}},
        {"seq": 2, "ts": "2026-12-06T12:52:23.000+00:00", "type": "assignment_started",
         "source": "dispatcher", "data": {
             "assignment_id": "a1", "member": "agy", "adapter": "agy-cli",
             "turn": {"member": "agy", "brief": "plan it", "level": "read",
                      "workdir": "/home/u/p", "role": "plan"}}},
        {"seq": 3, "ts": "2026-12-06T12:52:24.000+00:00", "type": "agent_event",
         "source": "engine", "data": {"assignment_id": "a1", "event": {
             "kind": "step", "text": "model ?, permission mode request-review"}}},
        {"seq": 4, "ts": "2026-12-06T12:52:30.000+00:00", "type": "agent_event",
         "source": "engine", "data": {"assignment_id": "a1", "event": {
             "kind": "final", "text": "a plan"}}},
        {"seq": 5, "ts": "2026-12-06T12:52:31.000+00:00", "type": "assignment_finished",
         "source": "engine", "data": {"assignment_id": "a1", "status": "ok", "error": None}},
    ]

    def write_old_log(self, home):
        runs = os.path.join(home, "runs")
        os.makedirs(runs)
        with open(os.path.join(runs, "old-run.jsonl"), "w", encoding="utf-8",
                  newline="\n") as f:
            for record in self.OLD:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def test_old_log_replays_and_says_the_model_was_not_recorded(self):
        state = replay(LogRecord.from_json(r) for r in self.OLD)
        a = state.assignments["a1"]
        self.assertEqual((a.reported_model, a.model_reported), (None, None))
        self.assertEqual(model_note(a), "model not recorded in this log; asked for: tool default")

    def test_show_prints_an_old_log(self):
        home = os.path.join(self.tmp, "home")
        self.write_old_log(home)
        out = io.StringIO()
        code = cli.main(["--home", home, "show", "old-run"], out=out)
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("a1 done (model not recorded in this log; asked for: tool default)",
                      out.getvalue())


class RunOutputTests(LoopTestCase):
    """Live run output and `show` name the reported model of each assignment."""

    def adapters(self):
        out = super().adapters()
        out["ann-tool"] = TestClaude(fake_command("fake_claude"), exit_timeout=10)
        out["cat-tool"] = TestAgy(fake_command("fake_agy"), exit_timeout=10)
        return out

    def test_live_lines_and_show(self):
        console_out = io.StringIO()
        console = cli.Console(console_out, input, verbose=True)
        env = {"FAKE_CLAUDE_SCENARIO": "ok", "FAKE_AGY_SCENARIO": "ok"}
        with mock.patch.dict(os.environ, env):
            self.dispatcher.add(assign("cat", "read"), assign("ann", "read", model="haiku"),
                                finish())
            engine = Engine.start(self.runs_dir, "看一看", team(),
                                  self.adapters(), self.workdir, run_id="run-1", fsync=False,
                                  on_record=console.show, workspace=NoSnapshots())
            console.state = engine.state
            self.assertEqual(engine.advance(), "finished")
        live = console_out.getvalue()
        self.assertIn("a2 done (model not reported by the tool; asked for: tool default)", live)
        self.assertIn("a4 done (model claude-haiku-fake-1, reported by the tool; "
                      "asked for: haiku)", live)
        self.assertIn("· model not reported by the tool", live)
        self.assertIn("· model claude-haiku-fake-1, reported by the tool", live)
        # The scripted dispatcher sends no model event at all.
        self.assertIn("a1 done (model not recorded in this log; asked for: tool default)", live)
        self.assertEqual(replay_file(engine.log.path), engine.state)

        out = io.StringIO()
        home = self.tmp  # runs_dir is <tmp>/runs
        self.assertEqual(cli.main(["--home", home, "show", "run-1"], out=out), cli.EXIT_OK)
        shown = out.getvalue()
        self.assertIn("a2 done (model not reported by the tool; asked for: tool default)", shown)
        self.assertIn("a4 done (model claude-haiku-fake-1, reported by the tool; "
                      "asked for: haiku)", shown)


class _Yields:
    """In-process adapter that yields the given events and then a final reply."""

    id = "yields"
    kind = "api"

    def __init__(self, events):
        self.items = list(events)

    def supported_levels(self, platform=None):
        from crewdesk.protocol import Level
        return tuple(Level)

    def run(self, turn):
        from crewdesk.protocol import FinalEvent
        return iter(self.items + [FinalEvent("ok")])
