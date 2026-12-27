"""Tests for per-turn timeouts, step limits, streaming budget circuit breakers,
dsh final diagnostic summaries, and server upgrade boundary detection."""

import http.server
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

from crewdesk import __version__, server
from crewdesk.adapters.base import Adapter, Capabilities, Detected
from crewdesk.adapters.cli import CliAdapter, Launch, Translator
from crewdesk.adapters.dsh_cli import DshTranslator
from crewdesk.adapters.openai_compatible import ApiConfig, OpenAICompatibleAdapter
from crewdesk.engine.executor import Executor
from crewdesk.engine.log import EventLog
from crewdesk.engine.loop import Engine
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.protocol import (
    DEFAULT_DISPATCHER_TIMEOUT_SECONDS,
    DEFAULT_MAX_DISPATCHER_TURN_STEPS,
    DEFAULT_MAX_WORK_TURN_STEPS,
    DEFAULT_WORK_TIMEOUT_SECONDS,
    Billing,
    ErrorCategory,
    ErrorEvent,
    FinalEvent,
    GuardSettings,
    Level,
    Member,
    ProtocolError,
    Role,
    RunConfig,
    Source,
    StepEvent,
    Turn,
    UsageEvent,
)
from crewdesk.settings import Settings
from support import TempDirTestCase, make_member, make_turn


class _FakeStreamAdapter(Adapter):
    id = "fake-stream"
    kind = "cli"

    def __init__(self, events, on_close=None, record_turn=None):
        self._events = events
        self._on_close = on_close
        self._record_turn = record_turn

    def detect(self):
        return Detected(installed=True, signed_in=True)

    def capabilities(self, platform=None):
        return Capabilities(levels=(Level.CHAT, Level.READ, Level.EDIT, Level.RUN))

    def _run(self, turn):
        if self._record_turn is not None:
            self._record_turn.append(turn)
        try:
            for item in self._events:
                yield item
        finally:
            if self._on_close is not None:
                self._on_close()


class _EchoTranslator(Translator):
    def feed(self, line):
        return ()


class _SlowCliAdapter(CliAdapter):
    id = "slow-cli"
    executable = "python"
    VERIFIED_LEVELS = {"linux": (Level.READ,), "win32": (Level.READ,), "darwin": (Level.READ,)}

    def __init__(self, *, idle_timeout=60.0, total_timeout=120.0):
        super().__init__(command=[sys.executable, "-c",
                                  "import time\nfor _ in range(50):\n"
                                  " print('tick', flush=True)\n time.sleep(0.1)"],
                         idle_timeout=idle_timeout, total_timeout=total_timeout)

    def detect(self):
        return Detected(installed=True, signed_in=True)

    def launch(self, turn, command):
        return Launch(argv=list(command), env=self.child_env())

    def translator(self, turn):
        return _EchoTranslator(turn)


class _SilentCliAdapter(CliAdapter):
    id = "silent-cli"
    executable = "python"
    VERIFIED_LEVELS = {"linux": (Level.READ,), "win32": (Level.READ,), "darwin": (Level.READ,)}

    def __init__(self, *, idle_timeout=60.0, total_timeout=120.0):
        super().__init__(command=[sys.executable, "-c", "import time; time.sleep(10)"],
                         idle_timeout=idle_timeout, total_timeout=total_timeout)

    def detect(self):
        return Detected(installed=True, signed_in=True)

    def launch(self, turn, command):
        return Launch(argv=list(command), env=self.child_env())

    def translator(self, turn):
        return _EchoTranslator(turn)


class GuardAndTurnProtocolTest(unittest.TestCase):
    def test_defaults_and_old_json_compat(self):
        g = GuardSettings()
        self.assertEqual(g.dispatcher_timeout_seconds, DEFAULT_DISPATCHER_TIMEOUT_SECONDS)
        self.assertEqual(g.work_timeout_seconds, DEFAULT_WORK_TIMEOUT_SECONDS)
        self.assertEqual(g.max_dispatcher_turn_steps, DEFAULT_MAX_DISPATCHER_TURN_STEPS)
        self.assertEqual(g.max_work_turn_steps, DEFAULT_MAX_WORK_TURN_STEPS)
        # Old JSON without the four new keys gets the defaults.
        old = GuardSettings.from_json({"write_approval": "first", "max_steps": 12})
        self.assertEqual(old.dispatcher_timeout_seconds, 300)
        self.assertEqual(old.work_timeout_seconds, 3600)
        self.assertEqual(old.max_dispatcher_turn_steps, 30)
        self.assertEqual(old.max_work_turn_steps, 150)

    def test_explicit_null_disables_each_new_limit(self):
        raw = {
            "dispatcher_timeout_seconds": None,
            "work_timeout_seconds": None,
            "max_dispatcher_turn_steps": None,
            "max_work_turn_steps": None,
        }
        g = GuardSettings.from_json(raw)
        self.assertIsNone(g.dispatcher_timeout_seconds)
        self.assertIsNone(g.work_timeout_seconds)
        self.assertIsNone(g.max_dispatcher_turn_steps)
        self.assertIsNone(g.max_work_turn_steps)
        # Round-trip preserves None.
        self.assertEqual(GuardSettings.from_json(g.to_json()), g)

    def test_custom_and_invalid_guard_values(self):
        g = GuardSettings.from_json({
            "dispatcher_timeout_seconds": 90.5,
            "work_timeout_seconds": 1200,
            "max_dispatcher_turn_steps": 10,
            "max_work_turn_steps": 50,
        })
        self.assertEqual(g.dispatcher_timeout_seconds, 90.5)
        self.assertEqual(g.work_timeout_seconds, 1200)
        self.assertEqual(g.max_dispatcher_turn_steps, 10)
        self.assertEqual(g.max_work_turn_steps, 50)
        for bad in (
            {"dispatcher_timeout_seconds": 0},
            {"dispatcher_timeout_seconds": -1},
            {"work_timeout_seconds": 0},
            {"work_timeout_seconds": True},
            {"max_dispatcher_turn_steps": 0},
            {"max_dispatcher_turn_steps": 1.5},
            {"max_work_turn_steps": -2},
            {"max_work_turn_steps": False},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ProtocolError):
                    GuardSettings.from_json(bad)

    def test_turn_timeout_roundtrip_and_validation(self):
        t = Turn(member="a", brief="hi", level=Level.READ,
                 workdir=os.path.abspath("."), timeout_seconds=None)
        self.assertNotIn("timeout_seconds", t.to_json())
        self.assertIsNone(Turn.from_json(t.to_json()).timeout_seconds)
        t2 = Turn(member="a", brief="hi", level=Level.READ,
                  workdir=os.path.abspath("."), timeout_seconds=45.5)
        self.assertEqual(t2.to_json()["timeout_seconds"], 45.5)
        self.assertEqual(Turn.from_json(t2.to_json()).timeout_seconds, 45.5)
        for bad in (0, -5, True, "10"):
            with self.subTest(bad=bad):
                with self.assertRaises(ProtocolError):
                    Turn(member="a", brief="hi", level=Level.READ,
                         workdir=os.path.abspath("."), timeout_seconds=bad)


class AdapterTimeoutTest(TempDirTestCase):
    def test_cli_adapter_uses_turn_total_timeout(self):
        adapter = _SlowCliAdapter(idle_timeout=60.0, total_timeout=120.0)
        events = list(adapter.run(make_turn(self.workdir, timeout_seconds=0.4)))
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(len(errors), 1)
        self.assertIn("total timeout of 0s exceeded", errors[0].message)
        self.assertEqual(adapter.last_process.timed_out, "total")

    def test_cli_adapter_caps_idle_timeout_to_turn_timeout(self):
        adapter = _SilentCliAdapter(idle_timeout=60.0, total_timeout=120.0)
        events = list(adapter.run(make_turn(self.workdir, timeout_seconds=0.4)))
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(len(errors), 1)
        self.assertIn("timeout of 0s exceeded", errors[0].message)
        self.assertEqual(adapter.last_process.idle_timeout, 0.4)
        self.assertEqual(adapter.last_process.total_timeout, 0.4)

    def test_openai_compatible_honors_turn_timeout(self):
        class SlowHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for _ in range(20):
                    try:
                        self.wfile.write(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n')
                        self.wfile.flush()
                    except OSError:
                        return
                    time.sleep(0.08)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        cfg = ApiConfig(base_url=f"http://127.0.0.1:{port}", model="m",
                        key_env="CREWDESK_TEST_TIMEOUT_KEY",
                        idle_timeout=30.0, total_timeout=60.0)
        adapter = OpenAICompatibleAdapter(cfg)
        with mock.patch.dict(os.environ, {"CREWDESK_TEST_TIMEOUT_KEY": "sk-test-dummy"}):
            events = list(adapter.run(make_turn(self.workdir, level=Level.CHAT,
                                                timeout_seconds=0.25)))
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(len(errors), 1)
        self.assertIn("timeout", errors[0].message.lower())
        self.assertIn("0s", errors[0].message)


class EngineTimeoutRoutingTest(TempDirTestCase):
    def test_dispatcher_and_work_turns_receive_separate_timeouts(self):
        seen = []
        boss = Member(id="boss", name="Boss", adapter="fake-stream",
                      ceiling=Level.READ, billing=Billing.API)
        worker = Member(id="worker", name="Worker", adapter="fake-stream",
                        ceiling=Level.EDIT, billing=Billing.API)
        guards = GuardSettings(dispatcher_timeout_seconds=12, work_timeout_seconds=999,
                               write_approval="off")

        class RoutingAdapter(Adapter):
            id = "fake-stream"
            kind = "cli"

            def detect(self):
                return Detected(installed=True, signed_in=True)

            def capabilities(self, platform=None):
                return Capabilities(levels=(Level.CHAT, Level.READ, Level.EDIT, Level.RUN))

            def _run(self, turn):
                seen.append((turn.member, turn.role, turn.timeout_seconds))
                if turn.role == "dispatcher":
                    if len([x for x in seen if x[1] == "dispatcher"]) == 1:
                        text = json.dumps({"action": "assign", "to": "worker",
                                           "brief": "do it", "level": "read"})
                    else:
                        text = json.dumps({"action": "finish", "say": "done"})
                    yield FinalEvent(text)
                else:
                    yield FinalEvent("worked")

        config = RunConfig(dispatcher="boss", members=(boss, worker),
                           roles=(Role("dev", "dev"),), guards=guards)
        engine = Engine.start(self.runs_dir, "test task", config,
                              {"fake-stream": RoutingAdapter()}, self.workdir,
                              workspace=NoSnapshots())
        status = engine.advance()
        self.assertEqual(status, "finished")
        dispatch_turns = [t for t in seen if t[1] == "dispatcher"]
        work_turns = [t for t in seen if t[1] != "dispatcher"]
        self.assertTrue(dispatch_turns)
        self.assertTrue(work_turns)
        self.assertTrue(all(t[2] == 12 for t in dispatch_turns))
        self.assertTrue(all(t[2] == 999 for t in work_turns))

    def test_mode_judge_uses_dispatcher_timeout(self):
        seen = []
        boss = Member(id="boss", name="Boss", adapter="fake-stream",
                      ceiling=Level.READ, billing=Billing.API)
        a = Member(id="a", name="A", adapter="fake-stream",
                   ceiling=Level.READ, billing=Billing.API)
        b = Member(id="b", name="B", adapter="fake-stream",
                   ceiling=Level.READ, billing=Billing.API)
        guards = GuardSettings(dispatcher_timeout_seconds=17, work_timeout_seconds=888)

        class ModeAdapter(Adapter):
            id = "fake-stream"
            kind = "cli"

            def detect(self):
                return Detected(installed=True, signed_in=True)

            def capabilities(self, platform=None):
                return Capabilities(levels=(Level.CHAT, Level.READ, Level.EDIT, Level.RUN))

            def _run(self, turn):
                seen.append((turn.member, turn.role, turn.timeout_seconds))
                if turn.role == "dispatcher":
                    yield FinalEvent(json.dumps({"action": "verdict", "say": "verdict"}))
                else:
                    yield FinalEvent("arg")

        from crewdesk.engine.messages import ModeRequest
        config = RunConfig(dispatcher="boss", members=(boss, a, b),
                           roles=(Role("dev", "dev"),), guards=guards)
        mode = ModeRequest(mode="debate", members=("a", "b"))
        engine = Engine.start(self.runs_dir, "debate topic", config,
                              {"fake-stream": ModeAdapter()}, self.workdir,
                              mode=mode, workspace=NoSnapshots())
        engine.advance()
        judge_turns = [t for t in seen if t[1] == "dispatcher"]
        debater_turns = [t for t in seen if t[1] != "dispatcher"]
        self.assertEqual(len(judge_turns), 1)
        self.assertEqual(judge_turns[0][2], 17)
        self.assertEqual(len(debater_turns), 4)
        self.assertTrue(all(t[2] == 888 for t in debater_turns))


class ExecutorCircuitBreakerTest(TempDirTestCase):
    _seq = 0

    def _run_executor(self, member, config, events, purpose="work"):
        ExecutorCircuitBreakerTest._seq += 1
        closed = []
        adapter = _FakeStreamAdapter(events, on_close=lambda: closed.append(True))
        log = EventLog.create(self.runs_dir, f"r{self._seq}", "req", source=Source.USER)
        ex = Executor(log, {member.adapter: adapter}, config=config)
        res = ex.run_assignment(member, make_turn(self.workdir, member.id, Level.READ),
                                purpose=purpose)
        return res, closed

    def test_step_limit_trips_for_dispatch_and_work_and_closes_stream(self):
        m = make_member("w", Level.READ, "fake-stream")
        cfg = RunConfig(dispatcher="w", members=(m,),
                        guards=GuardSettings(max_dispatcher_turn_steps=2,
                                             max_work_turn_steps=3))
        events = [StepEvent("s1"), StepEvent("s2"), StepEvent("s3"), StepEvent("s4"),
                  FinalEvent("ok")]
        d_res, d_closed = self._run_executor(m, cfg, events, purpose="dispatch")
        self.assertEqual(d_res.status, "error")
        self.assertIn("dispatcher turn exceeded", d_res.error["message"])
        self.assertIn("2 step(s)", d_res.error["message"])
        self.assertEqual(d_closed, [True])

        w_res, w_closed = self._run_executor(m, cfg, events, purpose="work")
        self.assertEqual(w_res.status, "error")
        self.assertIn("work turn exceeded", w_res.error["message"])
        self.assertIn("3 step(s)", w_res.error["message"])
        self.assertEqual(w_closed, [True])

    def test_step_limit_none_disables_breaker(self):
        m = make_member("w", Level.READ, "fake-stream")
        cfg = RunConfig(dispatcher="w", members=(m,),
                        guards=GuardSettings(max_dispatcher_turn_steps=None,
                                             max_work_turn_steps=None))
        events = [StepEvent(f"s{i}") for i in range(40)] + [FinalEvent("ok")]
        res, _ = self._run_executor(m, cfg, events, purpose="dispatch")
        self.assertEqual(res.status, "ok")

    def test_streaming_budget_trips_on_total_usd(self):
        m = Member(id="w", name="W", adapter="fake-stream", ceiling=Level.READ,
                   billing=Billing.API)
        cfg = RunConfig(dispatcher="w", members=(m,),
                        guards=GuardSettings(max_total_usd=0.05))
        events = [UsageEvent(100, 50, cost_usd=0.03),
                  UsageEvent(100, 50, cost_usd=0.03),
                  FinalEvent("should not reach")]
        res, closed = self._run_executor(m, cfg, events)
        self.assertEqual(res.status, "error")
        self.assertIn("run dollar budget", res.error["message"])
        self.assertEqual(closed, [True])

    def test_streaming_budget_trips_on_member_usd_and_tokens(self):
        m_usd = Member(id="w", name="W", adapter="fake-stream", ceiling=Level.READ,
                       billing=Billing.API, budget_usd=0.02)
        cfg_usd = RunConfig(dispatcher="w", members=(m_usd,))
        res, closed = self._run_executor(
            m_usd, cfg_usd, [UsageEvent(100, 50, cost_usd=0.025), FinalEvent("no")])
        self.assertEqual(res.status, "error")
        self.assertIn("dollar budget", res.error["message"])
        self.assertEqual(closed, [True])

        m_tok = Member(id="w", name="W", adapter="fake-stream", ceiling=Level.READ,
                       billing=Billing.SUBSCRIPTION, budget_tokens=200)
        cfg_tok = RunConfig(dispatcher="w", members=(m_tok,),
                            guards=GuardSettings(max_total_usd=0.01))
        # Subscription ignores dollar budget ($100 reported still counts $0),
        # but still trips on member_tokens.
        res2, closed2 = self._run_executor(
            m_tok, cfg_tok,
            [UsageEvent(100, 50, cost_usd=100.0),
             UsageEvent(100, 10, cost_usd=50.0),
             FinalEvent("no")])
        self.assertEqual(res2.status, "error")
        self.assertIn("token budget", res2.error["message"])
        self.assertEqual(closed2, [True])


class DshFinalDiagnosticTest(TempDirTestCase):
    def test_final_without_reason_is_error_with_diagnostic_and_scrubbed(self):
        secret = "sk-ant-api03-1234567890abcdefghijklmnop"
        tr = DshTranslator(make_turn(self.workdir, level=Level.RUN))
        list(tr.feed(json.dumps({"type": "tool_call", "callId": "1", "tool": "bash",
                                 "input": {"command": "echo hi"}})))
        list(tr.feed(json.dumps({"type": "status", "phase": "step_start"})))
        list(tr.feed(json.dumps({"type": "error", "message": f"oops {secret}"})))
        list(tr.feed(json.dumps({"type": "text", "text": "partial reply"})))
        events = list(tr.feed(json.dumps({
            "type": "final",
            "text": "non-empty text must not become success",
            "extra_code": "WEIRD",
            "reason": {"detail": f"bad {secret}"},
        })))
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], ErrorEvent)
        self.assertEqual(events[0].category, ErrorCategory.OTHER)
        msg = events[0].message
        self.assertIn("no reason", msg)
        self.assertIn("tool_calls=1", msg)
        self.assertIn("last_tool=bash echo hi", msg)
        self.assertIn("last_status=step_start", msg)
        self.assertIn("extra_code=WEIRD", msg)
        self.assertIn("text_len=", msg)
        self.assertNotIn(secret, msg)


class UpgradeBoundaryAndSettingsDiffTest(TempDirTestCase):
    def test_session_reports_assets_disk_version_and_stale(self):
        svc = server.Service(self.tmp, os.path.join(self.tmp, "settings.json"))
        info = svc.session()
        self.assertTrue(info["assets_ok"])
        self.assertEqual(info["disk_version"], __version__)
        self.assertFalse(info["stale"])

        missing = os.path.join(self.tmp, "no-such-web")
        with mock.patch.object(server, "WEB_DIR", missing):
            info_missing = svc.session()
            self.assertFalse(info_missing["assets_ok"])
            self.assertTrue(info_missing["stale"])

        fake_init = os.path.join(self.tmp, "fake_init.py")
        with open(fake_init, "w", encoding="utf-8") as f:
            f.write('__version__ = "9.9.9"\n')
        with mock.patch.object(server, "PACKAGE_INIT", fake_init):
            info_ver = svc.session()
            self.assertTrue(info_ver["assets_ok"])
            self.assertEqual(info_ver["disk_version"], "9.9.9")
            self.assertTrue(info_ver["stale"])

    def test_static_returns_503_bilingual_page_when_web_dir_missing(self):
        import urllib.error
        import urllib.request

        svc = server.Service(self.tmp, os.path.join(self.tmp, "settings.json"))
        httpd = server.make_server(svc, 0, "t" * 40)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.port

        missing = os.path.join(self.tmp, "gone-web")
        with mock.patch.object(server, "WEB_DIR", missing):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10)
            self.assertEqual(caught.exception.code, 503)
            body = caught.exception.read().decode("utf-8")
            self.assertIn("<title>CrewDesk</title>", body)
            self.assertIn("Stop CrewDesk", body)
            self.assertIn("升级或重装", body)

            with self.assertRaises(urllib.error.HTTPError) as caught_js:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/app.js", timeout=10)
            self.assertEqual(caught_js.exception.code, 503)
            self.assertIn("Stop CrewDesk", caught_js.exception.read().decode("utf-8"))

    def test_settings_changes_diffs_and_marks_loosening_for_new_guards(self):
        old = Settings(guards=GuardSettings())
        new = Settings(guards=GuardSettings(
            dispatcher_timeout_seconds=600,
            work_timeout_seconds=1800,
            max_dispatcher_turn_steps=None,
            max_work_turn_steps=100,
        ))
        changes = {c["path"]: c for c in server.settings_changes(old, new)}
        self.assertTrue(changes["guards.dispatcher_timeout_seconds"]["loosens"])
        self.assertFalse(changes["guards.work_timeout_seconds"]["loosens"])
        self.assertTrue(changes["guards.max_dispatcher_turn_steps"]["loosens"])
        self.assertFalse(changes["guards.max_work_turn_steps"]["loosens"])


if __name__ == "__main__":
    unittest.main()
