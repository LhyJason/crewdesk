"""Members that cannot reach their model report a "network"
error with a hint to check the network or WSL's VPN; adapters list what a
member cannot do (``Limits``) and the server shows it in GET /api/models.
Everything runs on fake CLIs and a local closed port; nothing real starts."""

import json
import os
import socket
import unittest
from unittest import mock

from crewdesk.adapters.agy_cli import AgyCliAdapter
from crewdesk.adapters.base import COST_ESTIMATE, COST_NONE, COST_TOOL, Capabilities, Limits
from crewdesk.adapters.claude_cli import ClaudeCliAdapter, ClaudeTranslator
from crewdesk.adapters.cli import classify_error
from crewdesk.adapters.dsh_cli import DshCliAdapter, DshTranslator
from crewdesk.adapters.openai_compatible import ApiConfig, OpenAICompatibleAdapter
from crewdesk.adapters.proc import NETWORK_HINT, looks_like_network_error, with_network_hint
from crewdesk.engine.log import replay_file
from crewdesk.protocol import AgentEvent, ErrorCategory, ErrorEvent, Level
from fake_clis.scripted import ScriptedMember
from loop_support import LoopTestCase, assign, finish
from support import TempDirTestCase, all_levels_here, fake_command, make_turn
from test_server import ServerTestCase

NO_KEY = "CREWDESK_TEST_NO_SUCH_KEY_VAR"


# ---------------------------------------------------------------------------
# Telling network trouble apart


class NetworkTextTest(unittest.TestCase):
    NETWORK = [
        "DeepSeek Messages transport failed (TRANSPORT)",  # dsh 0.2.2-rc.5, measured
        "API Error: Connection error.",
        "API Error: Request timed out.",
        "Unable to connect to API (ECONNREFUSED)",
        "TypeError: fetch failed",
        "connect ECONNREFUSED 127.0.0.1:443",
        "getaddrinfo ENOTFOUND api.deepseek.com",
        "getaddrinfo EAI_AGAIN api.anthropic.com",
        "read ECONNRESET",
        "connect ETIMEDOUT 1.2.3.4:443",
        "socket hang up",
        "UND_ERR_CONNECT_TIMEOUT",
        "dial tcp: lookup generativelanguage.googleapis.com: no such host",
        "dial tcp 1.2.3.4:443: i/o timeout",
        "<urlopen error [Errno -3] Temporary failure in name resolution>",
        "[Errno -2] Name or service not known",
        "[Errno 101] Network is unreachable",
        "[Errno 113] No route to host",
        "[Errno 111] Connection refused",
        "Connection reset by peer",
        "curl: (6) Could not resolve host: api.example.com",
    ]
    NOT_NETWORK = [
        "",
        "Not logged in. Please run /login.",
        "You've hit your limit.",
        "HTTP 429: rate limit",
        "Insufficient Balance",
        "The model is overloaded",
        "503 Service Unavailable",
        "There's an issue with the selected model.",
        "claude was stopped: idle timeout of 900s exceeded",
        "unknown option '--bogus'",
        "permission denied",
    ]

    def test_network_texts(self):
        for text in self.NETWORK:
            with self.subTest(text=text):
                self.assertTrue(looks_like_network_error(text))
                self.assertIs(classify_error(text), ErrorCategory.NETWORK)

    def test_other_texts(self):
        for text in self.NOT_NETWORK:
            with self.subTest(text=text):
                self.assertFalse(looks_like_network_error(text))
                self.assertIsNot(classify_error(text), ErrorCategory.NETWORK)
        self.assertIs(classify_error("Not logged in"), ErrorCategory.AUTH)
        self.assertIs(classify_error("rate limit reached"), ErrorCategory.QUOTA)

    def test_hint_is_added_once(self):
        once = with_network_hint("x failed")
        self.assertIn("wsl-vpnkit", once)
        self.assertIn("network", once)
        self.assertTrue(once.startswith("x failed"))
        self.assertEqual(with_network_hint(once), once)


class TranslatorTest(unittest.TestCase):
    def feed(self, translator, *objs):
        out = []
        for obj in objs:
            out += list(translator.feed(json.dumps(obj)))
        return [e for e in out if isinstance(e, ErrorEvent)]

    def test_claude_connection_error_without_a_status(self):
        t = ClaudeTranslator(make_turn("/tmp", level=Level.CHAT))
        errors = self.feed(t, {"type": "result", "subtype": "success", "is_error": True,
                               "api_error_status": None, "result": "API Error: Connection error."})
        self.assertEqual(errors[0].category, ErrorCategory.NETWORK)

    def test_claude_status_wins_over_the_text(self):
        t = ClaudeTranslator(make_turn("/tmp", level=Level.CHAT))
        errors = self.feed(t, {"type": "result", "subtype": "success", "is_error": True,
                               "api_error_status": 401, "result": "Connection error."})
        self.assertEqual(errors[0].category, ErrorCategory.AUTH)

    def test_dsh_transport_failure_and_an_http_status(self):
        t = DshTranslator(make_turn("/tmp"))
        errors = self.feed(t, {"type": "final", "reason": {"kind": "error", "error": {
            "message": "DeepSeek Messages transport failed", "code": "TRANSPORT"}}})
        self.assertEqual(errors[0].category, ErrorCategory.NETWORK)
        t = DshTranslator(make_turn("/tmp"))
        errors = self.feed(t, {"type": "final", "reason": {"kind": "error", "error": {
            "message": "upstream connect error", "status": 503}}})
        self.assertEqual(errors[0].category, ErrorCategory.OTHER)  # the server answered


# ---------------------------------------------------------------------------
# The adapters, end to end on fake CLIs


class CliAdapterNetworkTest(TempDirTestCase):
    def run_turn(self, adapter, env, **kwargs):
        with mock.patch.dict(os.environ, env):
            return list(adapter.run(make_turn(self.workdir, **kwargs)))

    def assert_network(self, events):
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(len(errors), 1, events)
        self.assertEqual(errors[0].category, ErrorCategory.NETWORK, errors[0].message)
        self.assertIn(NETWORK_HINT, errors[0].message)
        self.assertEqual(errors[0].message.count(NETWORK_HINT), 1)
        return errors[0]

    def claude(self):
        return all_levels_here(ClaudeCliAdapter)(fake_command("fake_claude"), exit_timeout=10)

    def test_claude(self):
        error = self.assert_network(self.run_turn(
            self.claude(), {"FAKE_CLAUDE_SCENARIO": "offline"}, level=Level.READ))
        self.assertIn("Connection error", error.message)

    def test_claude_failing_with_a_network_error_on_stderr(self):
        error = self.assert_network(self.run_turn(
            self.claude(), {"FAKE_CLAUDE_SCENARIO": "offline-stderr"}, level=Level.READ))
        self.assertIn("exited with code 1", error.message)
        self.assertIn("ECONNREFUSED", error.message)

    def test_a_network_word_in_an_unrecognised_stdout_line_is_not_enough(self):
        events = self.run_turn(self.claude(), {"FAKE_CLAUDE_SCENARIO": "stdout-mentions-network"},
                               level=Level.READ)
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(errors[0].category, ErrorCategory.OTHER, errors[0].message)
        self.assertNotIn(NETWORK_HINT, errors[0].message)

    def test_agy(self):
        adapter = all_levels_here(AgyCliAdapter)(fake_command("fake_agy"), exit_timeout=10)
        error = self.assert_network(self.run_turn(adapter, {"FAKE_AGY_SCENARIO": "offline"}))
        self.assertIn("no such host", error.message)

    def test_dsh(self):
        adapter = all_levels_here(DshCliAdapter)(fake_command("fake_dsh"), key_env=NO_KEY,
                                                 wrapper=lambda argv, spec: argv,
                                                 exit_timeout=10)
        home = os.path.join(self.tmp, "dsh-home")
        os.makedirs(home)
        error = self.assert_network(self.run_turn(
            adapter, {"FAKE_DSH_SCENARIO": "offline", "DSH_HOME": home}))
        self.assertIn("transport failed", error.message)

    def test_auth_and_quota_are_unchanged(self):
        for scenario, category in (("auth-error", ErrorCategory.AUTH),
                                   ("quota", ErrorCategory.QUOTA)):
            with self.subTest(scenario=scenario):
                events = self.run_turn(self.claude(), {"FAKE_CLAUDE_SCENARIO": scenario},
                                       level=Level.READ)
                errors = [e for e in events if isinstance(e, ErrorEvent)]
                self.assertEqual(errors[0].category, category)
                self.assertNotIn(NETWORK_HINT, errors[0].message)


class ApiNetworkTest(TempDirTestCase):
    KEY_ENV = "CREWDESK_TEST_API_KEY_NET"

    def closed_port(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()  # nothing listens there now
        return port

    def test_a_refused_connection_is_a_network_error(self):
        adapter = OpenAICompatibleAdapter(ApiConfig(
            base_url=f"http://127.0.0.1:{self.closed_port()}/v1", model="m",
            key_env=self.KEY_ENV, idle_timeout=5))
        with mock.patch.dict(os.environ, {self.KEY_ENV: "sk-test-net-0123456789"}):
            events = list(adapter.run(make_turn(self.workdir, level=Level.CHAT)))
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        self.assertEqual(errors[0].category, ErrorCategory.NETWORK, errors[0].message)
        self.assertIn(NETWORK_HINT, errors[0].message)
        self.assertNotIn("sk-test-net-0123456789", errors[0].message)

    def test_exception_types(self):
        import urllib.error

        from crewdesk.adapters.openai_compatible import _network_error
        self.assertTrue(_network_error(urllib.error.URLError(socket.gaierror(-3, "x"))))
        self.assertTrue(_network_error(urllib.error.URLError(ConnectionRefusedError())))
        self.assertTrue(_network_error(urllib.error.URLError(TimeoutError())))
        self.assertTrue(_network_error(ConnectionResetError()))
        self.assertFalse(_network_error(urllib.error.HTTPError("u", 503, "down", {}, None)))
        self.assertFalse(_network_error(urllib.error.URLError("unknown url type: ftp")))


# ---------------------------------------------------------------------------
# Logs written before "network" existed, and logs that have it


class ErrorCategoryLogTest(LoopTestCase):
    """Logs written before "network" existed hold only the old categories
    and replay as before; logs with "network" replay too, and the
    dispatcher sees the category and the hint."""

    def test_every_category_parses(self):
        for value in ("auth", "quota", "denied", "other", "network"):
            event = AgentEvent.from_json({"kind": "error", "category": value, "message": "m"})
            self.assertEqual(event.category.value, value)

    def run_with_failure(self, error):
        self.members["cat"] = ScriptedMember(files=(), fail=error)
        engine = self.start(assign("cat", "read", "review"), finish("ok"))
        self.assertEqual(engine.advance(), "finished")
        self.assert_replays()
        state = replay_file(engine.log.path)
        failed = [a for a in state.work() if a.status == "error"]
        self.assertEqual(failed[0].error["category"], error.category.value)
        return self.dispatcher.prompts[-1]

    def test_an_old_category_replays_as_before(self):
        prompt = self.run_with_failure(ErrorEvent(ErrorCategory.OTHER, "boom"))
        self.assertIn("FAILED (other): boom", prompt)
        self.assertNotIn("wsl-vpnkit", prompt)

    def test_the_timeline_gives_the_error_category(self):
        # work_end (and dispatch_end) carry "error_category" so
        # the page can explain network trouble; null when nothing failed.
        from crewdesk.server import record_view
        message = with_network_hint("connection error")
        self.members["cat"] = ScriptedMember(
            files=(), fail=ErrorEvent(ErrorCategory.NETWORK, message))
        engine = self.start(assign("cat", "read", "review"), finish("ok"))
        self.assertEqual(engine.advance(), "finished")
        views = [record_view(r, engine.state, {}) for r in engine.records]
        ends = {v["kind"]: v for v in views if v and v["kind"] in ("work_end", "dispatch_end")}
        self.assertEqual((ends["work_end"]["status"], ends["work_end"]["error_category"]),
                         ("error", "network"))
        self.assertEqual(ends["work_end"]["error"], message)
        self.assertIsNone(ends["dispatch_end"]["error_category"])
        agent = [v for v in views if v and v["kind"] == "agent_error"]
        self.assertEqual(agent[0]["category"], "network")

    def test_a_failed_dispatcher_turn_gives_its_category_too(self):
        from crewdesk.server import record_view
        engine = self.start(ErrorEvent(ErrorCategory.AUTH, "not signed in"))
        engine.advance()
        views = [record_view(r, engine.state, {}) for r in engine.records]
        ends = [v for v in views if v and v["kind"] == "dispatch_end"]
        self.assertEqual((ends[0]["status"], ends[0]["error_category"]), ("error", "auth"))

    def test_a_network_failure_is_logged_replayed_and_shown(self):
        message = with_network_hint("dsh turn ended: DeepSeek Messages transport failed "
                                    "(TRANSPORT)")
        prompt = self.run_with_failure(ErrorEvent(ErrorCategory.NETWORK, message))
        self.assertIn("FAILED (network): dsh turn ended", prompt)
        self.assertIn("wsl-vpnkit", prompt)


# ---------------------------------------------------------------------------
# Limits


class LimitsTest(unittest.TestCase):
    def test_json_and_defaults(self):
        self.assertEqual(Limits().to_json(), {"run_network": None, "run_writes_git": None,
                                              "approval_ends_turn": None, "cost": None})
        self.assertEqual(Capabilities(levels=()).limits, Limits())
        with self.assertRaises(ValueError):
            Limits(cost="free")

    def test_each_adapter_as_docs_cli_notes_say(self):
        # docs/CLI-NOTES-zh.md: run-level network (claude, agy blocked; dsh
        # open), run-level .git writes (claude yes; agy, dsh no), approval
        # (agy ends the turn), cost (claude reports it; agy none; dsh and the
        # API estimated from the prices in the settings).
        self.assertEqual(ClaudeCliAdapter.LIMITS, Limits(False, True, False, COST_TOOL))
        self.assertEqual(AgyCliAdapter.LIMITS, Limits(False, False, True, COST_NONE))
        self.assertEqual(DshCliAdapter.LIMITS, Limits(True, False, False, COST_ESTIMATE))
        api = OpenAICompatibleAdapter(ApiConfig(base_url="http://127.0.0.1:9/v1", model="m",
                                                key_env=NO_KEY))
        with mock.patch.dict(os.environ, {}):
            os.environ.pop(NO_KEY, None)
            caps = api.capabilities()  # no key: the server is not asked
        self.assertEqual(caps.limits, Limits(None, None, None, COST_ESTIMATE))

    def test_capabilities_carry_them_on_every_platform(self):
        adapter = ClaudeCliAdapter(fake_command("fake_claude"))
        for platform in ("linux", "win32"):
            self.assertEqual(adapter.capabilities(platform).limits, ClaudeCliAdapter.LIMITS)


class LimitedMember(ScriptedMember):
    def __init__(self, limits=None, **kw):
        super().__init__(**kw)
        self.limits = limits

    def capabilities(self, platform=None):
        extra = {} if self.limits is None else {"limits": self.limits}
        return Capabilities(levels=self.levels, **extra)


class OldCapabilities:
    """An adapter's answer from before 2026-12-14: no ``limits`` at all."""

    levels = (Level.CHAT,)
    efforts = ()
    models = ()
    notes = ()


class OldMember(ScriptedMember):
    def capabilities(self, platform=None):
        return OldCapabilities()


class ModelsLimitsTest(ServerTestCase):
    def test_get_models_shows_each_adapters_limits(self):
        self.members["ann-tool"] = LimitedMember(Limits(True, False, True, COST_ESTIMATE))
        self.members["cat-tool"] = OldMember()
        self.dispatcher.capabilities = lambda platform=None: \
            ClaudeCliAdapter(fake_command("fake_claude")).capabilities()
        status, data = self.c.get("/api/models")
        self.assertEqual(status, 200, data)
        adapters = data["adapters"]
        self.assertEqual(adapters["ann-tool"]["limits"], {
            "run_network": True, "run_writes_git": False, "approval_ends_turn": True,
            "cost": "estimate"})
        # Not verified (or an older adapter that does not say): all null.
        self.assertEqual(adapters["cat-tool"]["limits"], {
            "run_network": None, "run_writes_git": None, "approval_ends_turn": None,
            "cost": None})
        self.assertEqual(adapters["lead-tool"]["limits"], ClaudeCliAdapter.LIMITS.to_json())
        # Kept with the rest of the answer.
        status, again = self.c.get("/api/models?adapter=ann-tool")
        self.assertTrue(again["adapters"]["ann-tool"]["cached"])
        self.assertEqual(again["adapters"]["ann-tool"]["limits"], adapters["ann-tool"]["limits"])

    def test_codex_limits_levels_and_models(self):
        # Read and run are verified on a real model on Linux; the
        # four limits are filled in and the models come from fake_codex's
        # account catalog (`codex debug models`).
        from crewdesk.adapters.cli import platform_key
        from crewdesk.adapters.codex_cli import CodexCliAdapter
        self.members["cat-tool"] = CodexCliAdapter(fake_command("fake_codex"),
                                                   wrapper=lambda argv, spec: argv)
        with mock.patch.dict(os.environ, {"FAKE_CODEX_MODELS": "ok", "FAKE_CODEX_LIVE": "ok"}):
            status, data = self.c.get("/api/models?adapter=cat-tool")
        self.assertEqual(status, 200, data)
        entry = data["adapters"]["cat-tool"]
        self.assertEqual(entry["limits"], {
            "run_network": False, "run_writes_git": False, "approval_ends_turn": False,
            "cost": "none"})
        self.assertEqual(entry["models"], ["fake-a", "fake-live"])
        self.assertEqual((entry["models_source"], entry["models_reason"]), ("live", ""))
        self.assertEqual(entry["efforts"], list(CodexCliAdapter.EFFORTS))
        self.assertEqual(entry["levels"],
                         ["read", "run"] if platform_key() in ("linux", "darwin") else [])
        # The account's list fails: the bundled catalog, marked as such.
        # (A fresh adapter, as the real server builds one per ask; the old one
        # keeps its list for an hour.)
        self.members["cat-tool"] = CodexCliAdapter(fake_command("fake_codex"),
                                                   wrapper=lambda argv, spec: argv)
        with mock.patch.dict(os.environ, {"FAKE_CODEX_MODELS": "ok", "FAKE_CODEX_LIVE": "exit"}):
            status, data = self.c.post("/api/models/refresh", {"adapter": "cat-tool"})
        self.assertEqual(status, 200, data)
        entry = data["adapters"]["cat-tool"]
        self.assertEqual((entry["models"], entry["models_source"]),
                         (["fake-b", "fake-a", "fake-c"], "bundled"))
        self.assertIn("not checked against this account", entry["models_reason"])
        self.assertNotIn("sk-", entry["models_reason"])
        # Both fail: no list, the kind of failure, never codex's output.
        self.members["cat-tool"] = CodexCliAdapter(fake_command("fake_codex"),
                                                   wrapper=lambda argv, spec: argv)
        with mock.patch.dict(os.environ, {"FAKE_CODEX_MODELS": "bad-json",
                                          "FAKE_CODEX_LIVE": "bad-json"}):
            status, data = self.c.post("/api/models/refresh", {"adapter": "cat-tool"})
        self.assertEqual(status, 200, data)
        entry = data["adapters"]["cat-tool"]
        self.assertEqual((entry["models"], entry["models_source"]), ([], "none"))
        self.assertIn("is not JSON", entry["models_reason"])
        self.assertNotIn("sk-", entry["models_reason"])


if __name__ == "__main__":
    unittest.main()
