"""Sign-in hints: when a member's tool is not signed in, the member check
shows the tool's own sign-in command (or, for a key read from the
environment, how to set it), never runs it, and the start page checks the
members by itself once per server start.

- each adapter's ``login_hint``: the program's name only, never a command
  path from the settings; the key's variable name as the settings give it;
- ``member_checks``: one ``detect`` per adapter, one after another, the hint
  and the member's name in every row, levels per member;
- ``crewdesk check``: one more line under a member that is not signed in;
- the server: ``GET /api/check`` with ``auto`` (the kept answer), ``fresh``
  (a check that started after the request came) and ``cached`` (never
  check, never wait), one check at a time, nothing checked automatically
  while a run is working, a changed settings file drops the kept answer,
  unknown values are refused; ``GET /api/session`` says whether it runs in
  WSL;
- the page: its words in both languages, the small decisions of logic.js,
  and the member check, the start page's notice and loadChecks run with
  app.js's own functions in Node.js on a small stand-in for the DOM.
"""

import io
import json
import os
import re
import subprocess
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

from crewdesk import cli, server
from crewdesk.adapters.agy_cli import AgyCliAdapter
from crewdesk.adapters.base import Adapter, Capabilities, Detected
from crewdesk.adapters.claude_cli import ClaudeCliAdapter
from crewdesk.adapters.codex_cli import CodexCliAdapter
from crewdesk.adapters.dsh_cli import DshCliAdapter
from crewdesk.adapters.openai_compatible import ApiConfig, OpenAICompatibleAdapter
from crewdesk.protocol import Level
from crewdesk.server import RunHandle, Service
from crewdesk.settings import Settings, build_adapter, AdapterSpec
from fake_clis.scripted import ScriptedMember
from server_support import Served
from support import TempDirTestCase, fake_command
from test_page import NODE, WEB, function_of, run_logic, text_of, web_text

PRIVATE_PATH = "/home/someone/tools/bin/"

CLAUDE_HINT = {"kind": "command", "command": "claude auth login", "verified": False}
CODEX_HINT = {"kind": "command", "command": "codex login --device-auth", "verified": True,
              "alt": "codex login", "note": "codex_device_auth"}


# ---------------------------------------------------------------------------
# The adapters


class AdapterHintTest(unittest.TestCase):
    def test_each_cli_gives_its_own_command(self):
        for cls, hint in ((ClaudeCliAdapter, CLAUDE_HINT),
                          (AgyCliAdapter, {"kind": "command", "command": "agy login --no-browser",
                                           "verified": False}),
                          (CodexCliAdapter, CODEX_HINT)):
            with self.subTest(adapter=cls.__name__):
                self.assertEqual(cls().login_hint(), hint)

    def test_a_command_path_from_the_settings_never_shows(self):
        # The settings may point at a command under the user's home folder.
        for cls in (ClaudeCliAdapter, AgyCliAdapter, CodexCliAdapter, DshCliAdapter):
            with self.subTest(adapter=cls.__name__):
                command = [PRIVATE_PATH + cls.executable + "-wrapped", "--flag"]
                shown = json.dumps(cls(command).login_hint())
                self.assertNotIn(PRIVATE_PATH, shown)
                self.assertNotIn("wrapped", shown)
        spec = AdapterSpec(name="c", type="claude-cli", command=(PRIVATE_PATH + "claude",))
        self.assertEqual(build_adapter(spec).login_hint(), CLAUDE_HINT)

    def test_a_key_member_names_its_variable_as_the_settings_have_it(self):
        self.assertEqual(DshCliAdapter().login_hint(), {"kind": "env", "env": "DEEPSEEK_API_KEY"})
        spec = AdapterSpec(name="d", type="dsh-cli", key_env="MY_DEEPSEEK_KEY")
        self.assertEqual(build_adapter(spec).login_hint(), {"kind": "env", "env": "MY_DEEPSEEK_KEY"})
        api = OpenAICompatibleAdapter(ApiConfig(base_url="https://api.example/v1", model="m",
                                                key_env="OTHER_KEY"))
        self.assertEqual(api.login_hint(), {"kind": "env", "env": "OTHER_KEY"})

    def test_a_key_value_never_shows(self):
        with mock.patch.dict(os.environ, {"MY_DEEPSEEK_KEY": "sk-not-a-real-key-123456"}):
            spec = AdapterSpec(name="d", type="dsh-cli", key_env="MY_DEEPSEEK_KEY")
            self.assertNotIn("sk-not-a-real-key", json.dumps(build_adapter(spec).login_hint()))

    def test_an_adapter_that_says_nothing_gives_none(self):
        self.assertIsNone(ScriptedMember().login_hint())


# ---------------------------------------------------------------------------
# Checking the members


class Counting(Adapter):
    """A stand-in tool: says what ``detect`` returns and counts the calls."""

    kind = "cli"

    def __init__(self, signed_in=True, hint=None, gate=None, installed=True,
                 levels=(Level.CHAT, Level.READ)):
        self.signed_in = signed_in
        self.hint = hint
        self.gate = gate  # an Event detect waits for, when given
        self.installed = installed
        self.levels = tuple(levels)
        self.fails = False  # detect raises, when True
        self.calls = 0
        self.active = 0
        self.most_active = 0
        self.entered = threading.Event()
        self._lock = threading.Lock()

    def detect(self):
        with self._lock:
            self.calls += 1
            self.active += 1
            self.most_active = max(self.most_active, self.active)
            # What the tool says is what it was when detect started, as a
            # real status command would see it.
            signed_in = self.signed_in
        self.entered.set()
        try:
            if self.gate is not None:
                self.gate.wait(10)
            else:
                time.sleep(0.01)
            if self.fails:
                raise RuntimeError("the tool broke")
            return Detected(installed=self.installed, signed_in=signed_in, version="1.0")
        finally:
            with self._lock:
                self.active -= 1

    def capabilities(self, platform=None):
        return Capabilities(levels=self.levels)

    def login_hint(self):
        return self.hint

    def _run(self, turn):
        raise AssertionError("not run in these tests")


def settings_obj(members, adapters=None, dispatcher=None, names=None, ceilings=None):
    names, ceilings = names or {}, ceilings or {}

    def member(mid, adapter):
        out = {"id": mid, "adapter": adapter, "ceiling": ceilings.get(mid, "read"),
               "billing": "subscription", "vendor": "acme"}
        if mid in names:
            out["name"] = names[mid]
        return out
    return {"version": 1, "dispatcher": dispatcher,
            "members": [member(mid, adapter) for mid, adapter in members],
            "adapters": adapters or {name: {"type": "claude-cli", "command": ["unused"]}
                                     for name in sorted({a for _, a in members})}}


class MemberChecksTest(unittest.TestCase):
    def test_one_detect_per_adapter_one_at_a_time(self):
        shared = Counting(signed_in=False, hint=CLAUDE_HINT)
        other = Counting(signed_in=True, hint=CODEX_HINT)
        settings = Settings.from_json(settings_obj([("ann", "one"), ("bob", "two"),
                                                    ("cat", "one"), ("dan", "one")]))
        rows = cli.member_checks(settings, lambda s, m: {"one": shared, "two": other})
        self.assertEqual((shared.calls, other.calls), (1, 1))
        self.assertEqual(max(shared.most_active, other.most_active), 1)
        self.assertEqual([(r["member"], r["signed_in"]) for r in rows],
                         [("ann", False), ("bob", True), ("cat", False), ("dan", False)])
        self.assertEqual([r["login_hint"] for r in rows],
                         [CLAUDE_HINT, CODEX_HINT, CLAUDE_HINT, CLAUDE_HINT])
        self.assertFalse(rows[0]["usable"])

    def test_each_row_has_the_members_name(self):
        settings = Settings.from_json(settings_obj([("ann", "one"), ("bob", "one")],
                                                   names={"ann": "Ann the Reviewer"}))
        rows = cli.member_checks(settings, lambda s, m: {"one": Counting(False, CLAUDE_HINT)})
        # A member without a name is called by its id.
        self.assertEqual([(r["member"], r["name"]) for r in rows],
                         [("ann", "Ann the Reviewer"), ("bob", "bob")])
        missing = cli.member_checks(settings, lambda s, m: {})
        self.assertEqual([(r["name"], r["missing"]) for r in missing],
                         [("Ann the Reviewer", True), ("bob", True)])

    def test_one_detect_shared_by_members_with_different_ceilings(self):
        # One tool, three members with their own ceilings: one detect, and
        # each member's levels and usable from its own ceiling.
        tool = Counting(True, CLAUDE_HINT, levels=(Level.READ, Level.EDIT, Level.RUN))
        settings = Settings.from_json(settings_obj(
            [("ann", "one"), ("bob", "one"), ("cat", "one")],
            ceilings={"ann": "chat", "bob": "edit", "cat": "run"}))
        rows = cli.member_checks(settings, lambda s, m: {"one": tool})
        self.assertEqual(tool.calls, 1)
        self.assertEqual([(r["member"], r["levels"], r["usable"]) for r in rows],
                         [("ann", [], False), ("bob", ["read", "edit"], True),
                          ("cat", ["read", "edit", "run"], True)])
        self.assertEqual({r["signed_in"] for r in rows}, {True})

    def test_a_tool_that_says_nothing_has_no_hint(self):
        settings = Settings.from_json(settings_obj([("ann", "one")]))
        rows = cli.member_checks(settings, lambda s, m: {"one": ScriptedMember()})
        self.assertIsNone(rows[0]["login_hint"])


# ---------------------------------------------------------------------------
# crewdesk check


class CliCheckTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def write(self, obj):
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def check(self, factory=None):
        out = io.StringIO()
        code = cli.main(["--home", self.home, "check"], out=out, adapter_factory=factory)
        return code, out.getvalue()

    def test_a_signed_out_member_gets_the_line(self):
        tools = {"c": Counting(False, CLAUDE_HINT), "x": Counting(False, CODEX_HINT),
                 "d": Counting(False, {"kind": "env", "env": "MY_DEEPSEEK_KEY"}),
                 "u": Counting(None, CLAUDE_HINT), "s": Counting(True, CLAUDE_HINT),
                 "n": Counting(None, CLAUDE_HINT, installed=False)}
        self.write(settings_obj([("cm", "c"), ("xm", "x"), ("dm", "d"), ("um", "u"), ("sm", "s"),
                                 ("nm", "n")]))
        code, out = self.check(lambda s, m: tools)
        self.assertEqual(code, cli.EXIT_ERROR, out)
        lines = out.splitlines()

        def after(member):
            i = next(i for i, line in enumerate(lines) if line.startswith(f"- {member} "))
            return lines[i + 1] if i + 1 < len(lines) else ""

        self.assertEqual(after("cm"), "  to sign in, run in a terminal: claude auth login "
                                      "[not yet tried by CrewDesk]")
        self.assertEqual(after("xm"), "  to sign in, run in a terminal: codex login --device-auth "
                                      "(device code sign-in must first be turned on in ChatGPT's "
                                      "security settings; otherwise: codex login)")
        self.assertEqual(after("dm"), "  to fix: put `export MY_DEEPSEEK_KEY=...` in ~/.profile "
                                      "(in ~/.bash_profile or ~/.bash_login instead if you have "
                                      "one), then run `chmod 600` on the file you wrote it in "
                                      "(`chmod 600 ~/.profile` for ~/.profile) and do not commit "
                                      "that file to git or sync it elsewhere; then open a new "
                                      "terminal; a CrewDesk server already running must be "
                                      "stopped and started again")
        # Unknown, signed in or not installed: no such line.
        for member in ("um", "sm", "nm"):
            with self.subTest(member=member):
                self.assertFalse(after(member).startswith("  "), after(member))

    def test_with_the_fake_tools(self):
        # The real adapters on the fake CLIs, signed out; their command paths
        # (this interpreter and the fake script) never show in the hint.
        self.write(settings_obj(
            [("cm", "c"), ("am", "a"), ("xm", "x"), ("dm", "d")],
            adapters={"c": {"type": "claude-cli", "command": fake_command("fake_claude")},
                      "a": {"type": "agy-cli", "command": fake_command("fake_agy")},
                      "x": {"type": "codex-cli", "command": fake_command("fake_codex")},
                      "d": {"type": "dsh-cli", "command": fake_command("fake_dsh"),
                            "key_env": "CREWDESK_TEST_UNSET_KEY"}}))
        env = {"FAKE_SIGNED_OUT": "1", "FAKE_CODEX_LOGIN": "out"}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("CREWDESK_TEST_UNSET_KEY", None)
            code, out = self.check()
        self.assertEqual(code, cli.EXIT_ERROR, out)
        hints = [line for line in out.splitlines() if line.startswith("  to ")]
        self.assertEqual(len(hints), 4, out)
        self.assertIn("claude auth login", hints[0])
        self.assertIn("agy login --no-browser", hints[1])
        self.assertIn("codex login --device-auth", hints[2])
        self.assertIn("export CREWDESK_TEST_UNSET_KEY=...", hints[3])
        for line in hints:
            self.assertNotIn("fake_", line)
            self.assertNotIn(os.path.dirname(fake_command("fake_claude")[1]), line)


# ---------------------------------------------------------------------------
# The server


class WatchedLock:
    """The service's check lock, counting the requests that have reached it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reached = 0
        self._count = threading.Lock()

    def __enter__(self):
        with self._count:
            self.reached += 1
        self.lock.acquire()
        return self

    def __exit__(self, *exc):
        self.lock.release()
        return False


class ServiceCheckTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.settings_file = os.path.join(self.home, "settings.json")
        self.tool = Counting(False, CLAUDE_HINT)
        self.write(settings_obj([("ann", "one"), ("bob", "one")]))
        self.service = Service(self.home, self.settings_file, lambda s, m: {"one": self.tool})

    def write(self, obj):
        with open(self.settings_file, "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def test_auto_keeps_the_answer_and_fresh_checks_again(self):
        first = self.service.check("auto")
        self.assertEqual((first["ok"], first["cached"], self.tool.calls), (True, False, 1))
        self.assertEqual([m["login_hint"] for m in first["members"]], [CLAUDE_HINT, CLAUDE_HINT])
        self.assertRegex(first["checked_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")
        again = self.service.check("auto")
        self.assertEqual((again["cached"], self.tool.calls), (True, 1))
        self.assertEqual(again["checked_at"], first["checked_at"])
        fresh = self.service.check("fresh")
        self.assertEqual((fresh["cached"], self.tool.calls), (False, 2))
        self.assertEqual((self.service.check("auto")["cached"], self.tool.calls), (True, 2))
        self.assertEqual((self.service.check()["cached"], self.tool.calls), (False, 3))

    def test_cached_never_checks(self):
        self.assertEqual(self.service.check("cached"), {"ok": True, "skipped": "not_checked"})
        self.assertEqual(self.tool.calls, 0)
        self.service.check("fresh")
        kept = self.service.check("cached")
        self.assertEqual((kept["cached"], self.tool.calls), (True, 1))

    def test_a_changed_settings_file_drops_the_kept_answer(self):
        self.service.check("auto")
        self.write(settings_obj([("ann", "one"), ("bob", "one"), ("cat", "one")]))
        self.assertEqual(self.service.check("cached"), {"ok": True, "skipped": "not_checked"})
        answer = self.service.check("auto")
        self.assertEqual((answer["cached"], self.tool.calls), (False, 2))
        self.assertEqual([m["member"] for m in answer["members"]], ["ann", "bob", "cat"])
        with open(self.settings_file, "w", encoding="utf-8") as f:
            f.write("{broken")
        broken = self.service.check("auto")
        self.assertFalse(broken["ok"])
        self.assertEqual(self.tool.calls, 2)

    def test_nothing_is_checked_automatically_while_a_run_works(self):
        working = RunHandle("r1")
        working.busy = True
        self.service.handles["r1"] = working
        self.assertEqual(self.service.check("auto"), {"ok": True, "skipped": "busy"})
        self.assertEqual(self.tool.calls, 0)
        # The buttons are not held back; once kept, auto answers with it.
        self.assertEqual(self.service.check("fresh")["cached"], False)
        self.assertEqual(self.service.check("auto")["cached"], True)
        self.assertEqual(self.tool.calls, 1)
        # A run that waits for the user is not working.
        working.busy = False
        self.write(settings_obj([("ann", "one")]))
        self.assertEqual(self.service.check("auto")["cached"], False)

    # -- requests that come while a check runs ---------------------------------

    def gated(self):
        """Make the next detect wait for the returned Event; the service's
        lock counts the requests that reach it."""
        gate = threading.Event()
        self.tool.gate = gate
        self.tool.entered.clear()
        self.addCleanup(gate.set)
        watched = WatchedLock()
        self.service._check_lock = watched
        return gate, watched

    def ask(self, answers, name, mode):
        """``check(mode)`` in a thread of its own; the answer lands in
        ``answers[name]``."""
        thread = threading.Thread(target=lambda: answers.__setitem__(name, self.service.check(mode)))
        thread.start()
        self.addCleanup(thread.join, 10)
        return thread

    def wait_reached(self, watched, count):
        deadline = time.monotonic() + 10
        while watched.reached < count:
            self.assertLess(time.monotonic(), deadline, "the requests did not reach the lock")
            time.sleep(0.01)

    def test_a_fresh_request_during_a_check_checks_again_itself(self):
        # The user clicks "check again" while a check that started before
        # they signed in is still running: they must see signed in.
        gate, watched = self.gated()
        answers = {}
        first = self.ask(answers, "first", "fresh")
        self.assertTrue(self.tool.entered.wait(10))
        self.tool.signed_in = True  # signed in after that check started
        later = self.ask(answers, "later", "fresh")
        self.wait_reached(watched, 2)
        gate.set()
        first.join(10)
        later.join(10)
        self.assertEqual(self.tool.calls, 2)
        self.assertEqual([m["signed_in"] for m in answers["first"]["members"]], [False, False])
        self.assertEqual(answers["later"]["cached"], False)
        self.assertEqual([m["signed_in"] for m in answers["later"]["members"]], [True, True])
        self.assertEqual(self.service.check("cached")["checked_at"], answers["later"]["checked_at"])

    def test_a_fresh_request_takes_a_check_that_started_after_it_came(self):
        # Two clicks while a check runs: the first to get the lock checks,
        # the other takes that answer (it started after both came).
        gate, watched = self.gated()
        answers = {}
        first = self.ask(answers, "first", "fresh")
        self.assertTrue(self.tool.entered.wait(10))
        self.tool.signed_in = True
        later = [self.ask(answers, name, "fresh") for name in ("one", "two")]
        self.wait_reached(watched, 3)
        gate.set()
        for thread in [first] + later:
            thread.join(10)
        self.assertEqual(self.tool.calls, 2)
        self.assertEqual(answers["one"], answers["two"])
        self.assertEqual(answers["one"]["cached"], False)
        self.assertEqual([m["signed_in"] for m in answers["one"]["members"]], [True, True])

    def test_an_auto_request_during_a_check_takes_its_answer(self):
        gate, watched = self.gated()
        answers = {}
        first = self.ask(answers, "first", "fresh")
        self.assertTrue(self.tool.entered.wait(10))
        auto = self.ask(answers, "auto", "auto")
        self.wait_reached(watched, 2)
        gate.set()
        first.join(10)
        auto.join(10)
        self.assertEqual(self.tool.calls, 1)
        self.assertEqual(answers["auto"]["checked_at"], answers["first"]["checked_at"])
        self.assertEqual(answers["auto"]["members"], answers["first"]["members"])
        # Not a check that started after it came: said so.
        self.assertEqual((answers["first"]["cached"], answers["auto"]["cached"]), (False, True))

    def test_a_cached_request_never_waits_for_a_check(self):
        gate, watched = self.gated()
        answers = {}
        first = self.ask(answers, "first", "fresh")
        self.assertTrue(self.tool.entered.wait(10))
        # Nothing kept yet: answered at once, without reaching the lock.
        began = time.monotonic()
        self.assertEqual(self.service.check("cached"), {"ok": True, "skipped": "not_checked"})
        self.assertLess(time.monotonic() - began, 2)
        self.assertEqual(watched.reached, 1)
        gate.set()
        first.join(10)
        # With an answer kept and another check running: the kept answer.
        gate, watched = self.gated()
        second = self.ask(answers, "second", "fresh")
        self.assertTrue(self.tool.entered.wait(10))
        kept = self.service.check("cached")
        self.assertEqual((kept["cached"], kept["checked_at"]), (True, answers["first"]["checked_at"]))
        self.assertEqual(watched.reached, 1)
        gate.set()
        second.join(10)
        self.assertEqual(self.tool.calls, 2)

    def test_checked_at_is_when_the_check_started(self):
        gate, _ = self.gated()
        answers = {}
        before = datetime.now().astimezone().replace(microsecond=0)
        first = self.ask(answers, "first", "fresh")
        self.assertTrue(self.tool.entered.wait(10))
        entered = datetime.now().astimezone().replace(microsecond=0)
        time.sleep(1.2)  # the check ends in a later second
        gate.set()
        first.join(10)
        ended = datetime.now().astimezone().replace(microsecond=0)
        at = datetime.fromisoformat(answers["first"]["checked_at"])
        self.assertLessEqual(before, at)
        self.assertLessEqual(at, entered)
        self.assertLess(at, ended)

    # -- the settings file and a failing tool -----------------------------------

    def test_a_settings_file_changed_during_a_check(self):
        gate, _ = self.gated()
        answers = {}
        first = self.ask(answers, "first", "fresh")
        self.assertTrue(self.tool.entered.wait(10))
        self.write(settings_obj([("ann", "one"), ("bob", "one"), ("cat", "one")]))
        gate.set()
        first.join(10)
        # The answer is the one of the file as it was read...
        self.assertEqual([m["member"] for m in answers["first"]["members"]], ["ann", "bob"])
        # ...and is not taken for the file as it is now.
        self.assertEqual(self.service.check("cached"), {"ok": True, "skipped": "not_checked"})
        again = self.service.check("auto")
        self.assertEqual((again["cached"], self.tool.calls), (False, 2))
        self.assertEqual([m["member"] for m in again["members"]], ["ann", "bob", "cat"])

    def test_the_key_is_made_from_the_bytes_that_were_parsed(self):
        # The file changes right after the check has read it: the answer is
        # kept under the bytes it came from, never under the new ones.
        real = server.read_settings

        def read_then_change(path):
            got = real(path)
            self.write(settings_obj([("ann", "one"), ("bob", "one"), ("cat", "one")]))
            return got
        with mock.patch.object(server, "read_settings", side_effect=read_then_change):
            first = self.service.check("fresh")
        self.assertEqual([m["member"] for m in first["members"]], ["ann", "bob"])
        self.assertEqual(self.service.check("cached"), {"ok": True, "skipped": "not_checked"})
        again = self.service.check("auto")
        self.assertEqual((again["cached"], self.tool.calls), (False, 2))
        self.assertEqual([m["member"] for m in again["members"]], ["ann", "bob", "cat"])

    def test_a_detect_that_raises(self):
        kept = self.service.check("fresh")
        self.tool.fails = True
        with self.assertRaises(RuntimeError):
            self.service.check("fresh")
        # The lock was let go, and the earlier answer is still kept.
        self.assertTrue(self.service._check_lock.acquire(blocking=False))
        self.service._check_lock.release()
        self.assertEqual(self.service.check("cached"), dict(kept, cached=True))
        self.assertEqual(self.service.check("auto"), dict(kept, cached=True))
        self.assertEqual(self.tool.calls, 2)
        # The next request checks again.
        self.tool.fails = False
        self.tool.signed_in = True
        again = self.service.check("fresh")
        self.assertEqual((again["cached"], self.tool.calls), (False, 3))
        self.assertEqual([m["signed_in"] for m in again["members"]], [True, True])

    def test_session_says_whether_it_runs_in_wsl(self):
        with mock.patch.object(server, "_in_wsl", return_value=True), \
                mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu-24.04"}):
            s = self.service.session()
        self.assertEqual((s["wsl"], s["distro"]), (True, "Ubuntu-24.04"))
        with mock.patch.object(server, "_in_wsl", return_value=True), \
                mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": ""}):
            self.assertEqual(self.service.session()["distro"], None)
        with mock.patch.object(server, "_in_wsl", return_value=False), \
                mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu-24.04"}):
            s = self.service.session()
        self.assertEqual((s["wsl"], s["distro"]), (False, None))

    def test_over_http(self):
        served = Served(self.home, self.settings_file, lambda s, m: {"one": self.tool})
        self.addCleanup(served.close)
        c = served.client
        status, data = c.get("/api/check?cached=1")
        self.assertEqual((status, data), (200, {"ok": True, "skipped": "not_checked"}))
        status, data = c.get("/api/check?auto=1")
        self.assertEqual((status, data["cached"], data["members"][0]["login_hint"]),
                         (200, False, CLAUDE_HINT))
        status, data = c.get("/api/check?auto=1")
        self.assertEqual((status, data["cached"], self.tool.calls), (200, True, 1))
        status, data = c.get("/api/check?fresh=1")
        self.assertEqual((status, data["cached"], self.tool.calls), (200, False, 2))
        # One mode, given as "=1": anything else is refused, not checked.
        for query in ("auto=1&fresh=1", "auto=0", "auto=yes", "auto=", "fresh=true",
                      "cached=1&cached=1", "cached=0"):
            with self.subTest(query=query):
                status, data = c.get("/api/check?" + query)
                self.assertEqual((status, data["code"]), (400, "bad_mode"))
        self.assertEqual(self.tool.calls, 2)
        # No mode (other parameters are ignored, as elsewhere): fresh.
        status, data = c.get("/api/check?other=1")
        self.assertEqual((status, data["cached"], self.tool.calls), (200, False, 3))
        status, data = c.get("/api/check")
        self.assertEqual((status, data["cached"], self.tool.calls), (200, False, 4))
        # The session says whether the server runs in WSL and in which
        # distribution, as the server sees it.
        for in_wsl, env, expected in ((True, "Ubuntu-24.04", (True, "Ubuntu-24.04")),
                                      (True, "", (True, None)),
                                      (False, "Ubuntu-24.04", (False, None))):
            with self.subTest(in_wsl=in_wsl, env=env), \
                    mock.patch.object(server, "_in_wsl", return_value=in_wsl), \
                    mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": env}):
                status, data = c.get("/api/session")
                self.assertEqual((status, data["wsl"], data["distro"]), (200,) + expected)


# ---------------------------------------------------------------------------
# The page


LOGIN_KEYS = ("checkBusy", "checkedAt", "checkedAtCached", "checkAgain", "copy", "copied",
              "copyFailed", "loginUnknown", "loginRun", "loginRunWsl", "loginRunWslAny",
              "loginAlt", "loginNote_codex_device_auth", "loginNotTried", "loginShownOnly",
              "loginEnv", "loginEnvOpen", "loginEnvOpenAny", "loginEnvProfile", "loginEnvChmod",
              "loginEnvNoGit", "loginEnvRestart", "loginEnvBashProfile", "loginEnvTerminal",
              "loginNoticeText", "loginNoticeOk")


class PageWordsTest(unittest.TestCase):
    def test_the_words_in_both_languages(self):
        for lang in ("zh", "en"):
            for key in LOGIN_KEYS:
                with self.subTest(lang=lang, key=key):
                    self.assertTrue(text_of(lang, key).strip())
            for key in ("loginRunWsl", "loginEnv", "loginEnvOpen", "loginEnvRestart",
                        "loginNoticeText", "checkedAt", "checkedAtCached"):
                self.assertIn("{0}", text_of(lang, key))
        self.assertEqual(text_of("zh", "loginUnknown"), "看不出来是否已登录，可照常使用。")
        self.assertIn("没有实测过", text_of("zh", "loginNotTried"))
        self.assertIn("has not tried it", text_of("en", "loginNotTried"))
        self.assertIn("不替你运行", text_of("zh", "loginNotTried"))
        self.assertIn("never runs it", text_of("en", "loginNotTried"))

    def test_the_key_steps_say_which_file(self):
        # chmod 600 goes to the file the line was written in, which may be
        # ~/.bash_profile or ~/.bash_login; that file stays out of git.
        for lang in ("zh", "en"):
            chmod = text_of(lang, "loginEnvChmod")
            with self.subTest(lang=lang):
                self.assertIn("chmod 600", chmod)
                self.assertIn("~/.profile", chmod)
                self.assertIn("~/.bash_profile", chmod)
                self.assertIn("~/.bash_login", chmod)
                self.assertIn("git", text_of(lang, "loginEnvNoGit"))
        self.assertIn("对你写入的那个文件执行 chmod 600", text_of("zh", "loginEnvChmod"))
        self.assertIn("on the file you wrote it in", text_of("en", "loginEnvChmod"))
        self.assertEqual(text_of("zh", "loginEnvNoGit"), "不要把这个文件提交到 git，也不要同步到别处。")
        self.assertEqual(text_of("en", "loginEnvNoGit"),
                         "Do not commit this file to git or sync it anywhere else.")

    def test_the_wsl_words_name_the_powershell_command(self):
        for lang in ("zh", "en"):
            with self.subTest(lang=lang):
                for key in ("loginRunWsl", "loginEnvOpen"):
                    self.assertIn("PowerShell", text_of(lang, key))
                    self.assertIn("wsl -d {0}", text_of(lang, key))
                for key in ("loginRunWslAny", "loginEnvOpenAny"):
                    self.assertIn("PowerShell", text_of(lang, key))
                    self.assertNotIn("{0}", text_of(lang, key))
                    self.assertNotIn("wsl -d", text_of(lang, key))

    def test_the_page_only_shows_commands(self):
        app = web_text("app.js")
        # Both pages draw the check through loadChecks; the start page asks
        # with auto, the team page with cached, the buttons with fresh.
        self.assertIn('loadChecks("auto", result, check);', function_of(app, "renderHome"))
        team = function_of(app, "renderTeamInfo")
        self.assertIn('else loadChecks("cached", result, check);', team)
        self.assertNotIn('loadChecks("auto"', team)
        self.assertEqual(app.count('button(t("checkMembers"), "", () => loadChecks("fresh", result, check))'), 2)
        self.assertNotIn('api("GET", "/api/check")', app)
        for name in ("loadChecks", "loginRow", "codeCopy", "renderLoginNotice", "keptLoginNotice",
                     "keepLoginNotice"):
            body = function_of(app, name)
            self.assertNotIn("innerHTML", body)
            self.assertNotIn('"POST"', body)
        self.assertIn("navigator.clipboard.writeText(text)", function_of(app, "codeCopy"))
        # localStorage is touched only by the two functions that guard it.
        storage = [name for name in re.findall(r"^  (?:async )?function (\w+)\(", app, re.M)
                   if "localStorage" in function_of(app, name)
                   and "LOGIN_NOTICE_KEY" in function_of(app, name)]
        self.assertEqual(sorted(storage), ["keepLoginNotice", "keptLoginNotice"])
        for name in storage:
            self.assertIn("try {", function_of(app, name))


def login_key():
    m = re.search(r'const LOGIN_NOTICE_KEY = "([^"]+)";', web_text("app.js"))
    assert m is not None
    return m.group(1)


# The DOM calls app.js's functions make, enough to read the text back and
# press a button.
_FAKE_DOM = """
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.className = ""; this.own = null;
                     this.attrs = {}; this.on = {}; this.hidden = false; this.disabled = false; }
  set textContent(v) { this.own = String(v); this.children = []; }
  get textContent() { return this.own !== null ? this.own : this.children.map((c) => c.textContent).join(""); }
  // Like the DOM's, they take strings too (as text nodes).
  append(...c) { this.own = null; this.children.push(...c.map(asNode)); }
  replaceChildren(...c) { this.own = null; this.children = c.map(asNode); }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(type, fn) { this.on[type] = fn; }
  all(pred) { const out = pred(this) ? [this] : []; for (const c of this.children) out.push(...c.all(pred)); return out; }
}
const document = { createElement: (tag) => new Node(tag),
                   createTextNode: (s) => { const n = new Node("#text"); n.own = s; return n; } };
function asNode(c) { return c instanceof Node ? c : document.createTextNode(String(c)); }
"""

_STORAGE = """
function makeStorage(store, fails) {
  const broken = () => { throw new Error('the browser does not allow storage here'); };
  if (fails) return { getItem: broken, setItem: broken, removeItem: broken };
  return { getItem: (k) => (k in store ? store[k] : null),
           setItem: (k, v) => { store[k] = String(v); },
           removeItem: (k) => { delete store[k]; } };
}
"""

_RUNNER = """
global.window = {}; require(process.argv[1]); const TEXT = window.CREWDESK_TEXT;
const L = require(process.argv[2]);
%(dom)s
%(storage)s
let s = ''; process.stdin.on('data', (d) => { s += d; });
process.stdin.on('end', async () => {
  const data = JSON.parse(s);
  const out = {};
  for (const lang of ['zh', 'en']) {
    const store = {};
    const localStorage = makeStorage(store, data.storageFails);
    const kept = () => (data.key in store ? store[data.key] : null);
    const copied = [];
    const navigator = { clipboard: { writeText: async (x) => {
      if (data.copyFails) throw new Error('not allowed'); copied.push(x); } } };
    const reloads = [];
    const loadChecks = (mode) => { reloads.push(mode); };
    const app = { lang, checks: data.checks, session: data.session, loginNotice: new Node('div') };
    const f = new Function('TEXT', 'L', 'app', 'document', 'Node', 'navigator', 'localStorage',
      'loadChecks', data.src + '; return { renderChecks, renderLoginNotice };')(
      TEXT, L, app, document, Node, navigator, localStorage, loadChecks);
    const box = new Node('div');
    f.renderChecks(box);
    const rows = box.all((n) => n.tag === 'tr').slice(1);
    const buttons = box.all((n) => n.tag === 'button');
    for (const b of buttons.filter((b) => b.textContent === TEXT[lang].copy)) await b.on.click();
    for (const b of buttons.filter((b) => b.textContent === TEXT[lang].checkAgain)) b.on.click();
    const res = {
      rows: rows.map((r) => ({ cls: r.className, text: r.textContent,
        cells: r.all((n) => n.tag === 'td').map((n) => n.textContent),
        code: r.all((n) => n.tag === 'code').map((n) => n.textContent),
        items: r.all((n) => n.tag === 'li').map((n) => n.textContent),
        buttons: r.all((n) => n.tag === 'button').map((n) => n.textContent),
        inputs: r.all((n) => ['input', 'textarea', 'select'].includes(n.tag)).length })),
      tail: box.children.slice(1).map((n) => n.textContent),
      copied, reloads,
      afterCopy: box.all((n) => n.tag === 'span' && n.attrs['aria-live']).map((n) => n.textContent),
    };
    // The start page's notice: shown, "got it", shown again for another list.
    const notice = app.loginNotice;
    const press = () => { const ok = notice.all((n) => n.tag === 'button')[0]; if (ok) ok.on.click(); };
    f.renderLoginNotice();
    res.notice = { hidden: notice.hidden, text: notice.textContent };
    press();
    res.afterOk = { hidden: notice.hidden, kept: kept() };
    f.renderLoginNotice();
    res.again = notice.hidden;
    app.checks = data.other;
    f.renderLoginNotice();
    res.otherList = { hidden: notice.hidden, text: notice.textContent };
    if (data.renamed) {
      press();
      app.checks = data.renamed;
      f.renderLoginNotice();
      res.renamed = { hidden: notice.hidden, kept: kept() };
    }
    app.checks = data.allIn;
    f.renderLoginNotice();
    res.allIn = { hidden: notice.hidden, kept: kept() };
    out[lang] = res;
  }
  process.stdout.write(JSON.stringify(out));
});
"""

# loadChecks itself, with api() answering as each scenario says.
_LOAD_RUNNER = """
global.window = {}; require(process.argv[1]); const TEXT = window.CREWDESK_TEXT;
const L = require(process.argv[2]);
%(dom)s
%(storage)s
let s = ''; process.stdin.on('data', (d) => { s += d; });
process.stdin.on('end', async () => {
  const data = JSON.parse(s);
  const out = {};
  for (const sc of data.scenarios) {
    const store = {};
    const localStorage = makeStorage(store, sc.storageFails);
    const navigator = { clipboard: { writeText: async () => {} } };
    const box = new Node('div');
    const btn = new Node('button');
    const calls = [];
    const api = async (method, path) => {
      calls.push({ method, path, disabled: btn.disabled, during: box.textContent,
                   tags: box.children.map((n) => n.tag) });
      if (sc.error) throw new Error(sc.error);
      return JSON.parse(JSON.stringify(sc.answer));
    };
    const app = { lang: 'zh', checks: sc.before, session: { wsl: false, distro: null },
                  loginNotice: new Node('div') };
    const f = new Function('TEXT', 'L', 'app', 'document', 'Node', 'navigator', 'localStorage', 'api',
      data.src + '; return { loadChecks };')(TEXT, L, app, document, Node, navigator, localStorage, api);
    let threw = null;
    try { await f.loadChecks(sc.mode, box, btn); } catch (e) { threw = String(e); }
    const res = { calls, threw, disabledAfter: btn.disabled,
      children: box.children.map((n) => ({ tag: n.tag, cls: n.className, text: n.textContent })),
      rows: box.all((n) => n.tag === 'tr').map((n) => n.className),
      checks: app.checks,
      notice: { hidden: app.loginNotice.hidden, text: app.loginNotice.textContent } };
    // "got it" on the notice, whatever the browser allows.
    const ok = app.loginNotice.all((n) => n.tag === 'button')[0];
    res.okThrew = null;
    if (ok) { try { ok.on.click(); } catch (e) { res.okThrew = String(e); } }
    res.afterOk = app.loginNotice.hidden;
    out[sc.name] = res;
  }
  process.stdout.write(JSON.stringify(out));
});
"""

PAGE_FUNCTIONS = ("t", "has", "valueText", "el", "button", "pre", "renderChecks", "loginRow",
                  "codeCopy", "renderLoginNotice", "keptLoginNotice", "keepLoginNotice")


def page_src(*more):
    app = web_text("app.js")
    return "const LOGIN_NOTICE_KEY = %s;\n" % json.dumps(login_key()) + "\n".join(
        function_of(app, name) for name in PAGE_FUNCTIONS + more)


def run_node(runner, data):
    done = subprocess.run([NODE, "-e", runner % {"dom": _FAKE_DOM, "storage": _STORAGE},
                           os.path.join(WEB, "i18n.js"), os.path.join(WEB, "logic.js")],
                          input=json.dumps(data).encode("utf-8"), capture_output=True, timeout=60)
    if done.returncode != 0:
        raise AssertionError(done.stderr.decode("utf-8", "replace"))
    return json.loads(done.stdout.decode("utf-8"))


def run_checks_page(checks, session, other=None, all_in=None, copy_fails=False, renamed=None,
                    storage_fails=False):
    """renderChecks and renderLoginNotice of app.js in Node.js, in both
    languages, with the page's own t, el and button and the real logic.js."""
    return run_node(_RUNNER, {"src": page_src(), "checks": checks, "session": session,
                              "key": login_key(), "other": other, "allIn": all_in,
                              "renamed": renamed, "copyFails": copy_fails,
                              "storageFails": storage_fails})


def run_load_checks(scenarios):
    """loadChecks of app.js in Node.js (Chinese), once per scenario: {name,
    mode, before (app.checks), answer or error (what api() gives),
    storageFails}."""
    return run_node(_LOAD_RUNNER, {"src": page_src("loadChecks"), "scenarios": scenarios})


def row(member, adapter, signed_in, hint, installed=True, name=None):
    out = {"member": member, "adapter": adapter, "missing": False, "installed": installed,
           "signed_in": signed_in, "version": "1.0", "levels": ["read"], "detail": "",
           "login_hint": hint, "usable": installed and signed_in is not False}
    if name is not None:
        out["name"] = name
    return out


CHECKS = {"ok": True, "cached": True, "checked_at": "2030-01-02T03:04:05+00:00", "members": [
    row("xm", "codex-cli", False, CODEX_HINT, name="Codex"),
    row("um", "agy-cli", None, {"kind": "command", "command": "agy login --no-browser"},
        name="Antigravity"),
    row("dm", "dsh-cli", False, {"kind": "env", "env": "MY_DEEPSEEK_KEY"}, name="DeepSeek"),
    row("sm", "claude-cli", True, CLAUDE_HINT, name="Claude"),
    row("nm", "claude-cli", None, CLAUDE_HINT, installed=False, name="Claude Two"),
    row("cm", "claude-cli", False, CLAUDE_HINT, name="Claude Reviewer")]}


@unittest.skipIf(NODE is None, "Node.js is not installed")
class PageLogicTest(unittest.TestCase):
    def test_the_states_and_the_list_of_tools(self):
        out = run_logic(
            "out = { states: data.members.map((m) => L.loginState(m)),"
            " help: data.members.map((m) => L.loginHelp(m)),"
            " tools: L.signedOutTools(data), none: L.signedOutTools({ ok: false }),"
            " names: L.signedOutNames(data), noNames: L.signedOutNames({ ok: false }),"
            " missing: L.loginState({ missing: true }),"
            " key: L.loginNoticeKey(L.signedOutTools(data)),"
            " show: [L.showLoginNotice(['a'], null), L.showLoginNotice(['a'], 'a'),"
            "        L.showLoginNotice(['a', 'b'], 'a'), L.showLoginNotice([], null)] }",
            CHECKS)
        self.assertEqual(out["states"], ["signed_out", "unknown", "signed_out", "signed_in",
                                         "not_installed", "signed_out"])
        self.assertEqual(out["help"], [
            {"kind": "command", "command": "codex login --device-auth", "alt": "codex login",
             "note": "codex_device_auth", "verified": True},
            None, {"kind": "env", "env": "MY_DEEPSEEK_KEY"}, None, None,
            {"kind": "command", "command": "claude auth login", "alt": None, "note": None,
             "verified": False}])
        self.assertEqual(out["tools"], ["claude-cli", "codex-cli", "dsh-cli"])
        self.assertEqual(out["none"], [])
        # The notice names members, in the check's order.
        self.assertEqual(out["names"], ["Codex", "DeepSeek", "Claude Reviewer"])
        self.assertEqual(out["noNames"], [])
        self.assertEqual(out["missing"], "missing")
        self.assertEqual(out["key"], "claude-cli\ncodex-cli\ndsh-cli")
        self.assertEqual(out["show"], [True, False, True, False])

    def test_the_names_of_members_that_share_a_tool(self):
        checks = {"ok": True, "members": [
            row("ann", "claude-cli", False, CLAUDE_HINT, name="Claude"),
            row("bob", "claude-cli", False, CLAUDE_HINT),              # no name: its id
            row("cat", "claude-cli", False, CLAUDE_HINT, name="  "),   # blank: its id
            row("dan", "claude-cli", False, CLAUDE_HINT, name="Claude"),  # the same name once
            row("eve", "claude-cli", True, CLAUDE_HINT, name="Eve")]}
        out = run_logic("out = { names: L.signedOutNames(data), tools: L.signedOutTools(data) }",
                        checks)
        self.assertEqual(out, {"names": ["Claude", "bob", "cat"], "tools": ["claude-cli"]})

    def test_a_hint_of_another_shape_is_not_shown(self):
        out = run_logic("out = data.map((h) => L.loginHelp({ installed: true, signed_in: false,"
                        " login_hint: h }))",
                        [None, "claude auth login", {"kind": "command"}, {"kind": "env", "env": 3},
                         {"kind": "other", "command": "x"}])
        self.assertEqual(out, [None] * 5)


@unittest.skipIf(NODE is None, "Node.js is not installed")
class PageDrawTest(unittest.TestCase):
    def test_the_member_check_in_wsl(self):
        other = dict(CHECKS, members=[row("cm", "claude-cli", False, CLAUDE_HINT, name="Claude Reviewer"),
                                      row("c2", "claude-cli", False, CLAUDE_HINT)])
        renamed = dict(CHECKS, members=[row("cm", "claude-cli", False, CLAUDE_HINT, name="Claude Main"),
                                        row("c2", "claude-cli", False, CLAUDE_HINT)])
        all_in = dict(CHECKS, members=[row("cm", "claude-cli", True, CLAUDE_HINT)])
        out = run_checks_page(CHECKS, {"wsl": True, "distro": "Ubuntu-24.04"}, other, all_in,
                              renamed=renamed)
        zh, en = out["zh"], out["en"]
        # Member rows, each signed-out or unknown one followed by its own row.
        self.assertEqual([r["cls"] for r in zh["rows"]],
                         ["bad", "login", "", "login", "bad", "login", "", "bad", "bad", "login"])
        codex, unknown, key, claude = (zh["rows"][i] for i in (1, 3, 5, 9))
        self.assertTrue(codex["text"].startswith(
            "未登录。从开始菜单打开 Ubuntu-24.04，或在 PowerShell 里运行 wsl -d Ubuntu-24.04，"
            "在它的终端里运行："), codex["text"])
        self.assertEqual(codex["code"], ["codex login --device-auth", "codex login"])
        self.assertIn("需先在 ChatGPT 的安全设置里开启设备码登录；否则用：", codex["text"])
        self.assertNotIn("CrewDesk 没有实测过", codex["text"])
        self.assertIn("页面只显示命令，不替你运行。", codex["text"])
        self.assertIn("CrewDesk 没有实测过", claude["text"])
        self.assertEqual(codex["buttons"], ["复制", "重新检查", "复制"])
        self.assertEqual(unknown["text"], "看不出来是否已登录，可照常使用。")
        self.assertEqual(unknown["buttons"], [])
        self.assertIn("MY_DEEPSEEK_KEY", key["text"])
        self.assertEqual(key["items"], [
            "从开始菜单打开 Ubuntu-24.04，或在 PowerShell 里运行 wsl -d Ubuntu-24.04。",
            "把这一行写进 ~/.profile（… 换成你的 key）： export MY_DEEPSEEK_KEY=…",
            "对你写入的那个文件执行 chmod 600，只让自己能读（写进 ~/.profile 时就是下面这条；"
            "写进的是 ~/.bash_profile 或 ~/.bash_login 时，把文件名换成那个文件）： "
            "chmod 600 ~/.profile 复制 已复制",
            "在页面左边点“停止服务”，再重新打开 CrewDesk（服务启动时才读取 key）。"])
        self.assertIn("不要把这个文件提交到 git，也不要同步到别处。", key["text"])
        self.assertIn("~/.bash_profile 或 ~/.bash_login", key["text"])
        self.assertIn("开一个新终端", key["text"])
        self.assertEqual(claude["code"], ["claude auth login"])
        self.assertNotIn("或者", claude["text"])
        # No box to type into anywhere; no key is asked for.
        self.assertEqual(sum(r["inputs"] for r in zh["rows"]), 0)
        self.assertEqual(zh["tail"], ["检查时间：2030-01-02 03:04:05（本次服务启动后检查过的结果）"])
        self.assertEqual(en["tail"], ["Checked at 2030-01-02 03:04:05 (kept since the server started)"])
        # The copy buttons copy the command they stand next to; "check again" checks afresh.
        self.assertEqual(zh["copied"], ["codex login --device-auth", "codex login",
                                        "chmod 600 ~/.profile", "claude auth login"])
        self.assertEqual(zh["afterCopy"], ["已复制"] * 4)
        self.assertEqual(zh["reloads"], ["fresh"] * 3)
        self.assertTrue(en["rows"][1]["text"].startswith(
            "Not signed in. Open Ubuntu-24.04 from the Start menu, or run wsl -d Ubuntu-24.04 in "
            "PowerShell, and run in its terminal:"))
        self.assertEqual(en["rows"][3]["text"],
                         "Whether it is signed in cannot be told; it can be used as usual.")
        self.assertIn("Do not commit this file to git or sync it anywhere else.", en["rows"][5]["text"])
        # The notice names the members by their names; "got it" is kept per
        # list of tools.
        self.assertEqual(zh["notice"], {"hidden": False,
                                        "text": "有成员未登录：Codex、DeepSeek、Claude Reviewer。"
                                                "登录方法在下面的成员检查表里。 知道了"})
        self.assertEqual(en["notice"]["text"],
                         "Some members are not signed in: Codex, DeepSeek, Claude Reviewer. How to "
                         "sign in is in the member check below. Got it")
        self.assertEqual(zh["afterOk"], {"hidden": True,
                                         "kept": "claude-cli\ncodex-cli\ndsh-cli"})
        self.assertTrue(zh["again"])
        # Another list of tools: shown again, naming every signed-out member
        # of the tool (one without a name by its id).
        self.assertEqual(zh["otherList"], {"hidden": False,
                                           "text": "有成员未登录：Claude Reviewer、c2。"
                                                   "登录方法在下面的成员检查表里。 知道了"})
        # A renamed member of a tool already announced brings nothing back.
        self.assertEqual(zh["renamed"], {"hidden": True, "kept": "claude-cli"})
        self.assertEqual(zh["allIn"], {"hidden": True, "kept": None})

    def test_outside_wsl_and_when_copying_fails(self):
        checks = dict(CHECKS, cached=False)
        out = run_checks_page(checks, {"wsl": False, "distro": None}, copy_fails=True)
        zh, en = out["zh"], out["en"]
        self.assertTrue(zh["rows"][1]["text"].startswith("未登录。在终端里运行："))
        self.assertTrue(en["rows"][1]["text"].startswith("Not signed in. Run in a terminal:"))
        self.assertNotIn("PowerShell", zh["rows"][1]["text"])
        self.assertEqual(zh["rows"][5]["items"][0],
                         "把这一行写进 ~/.profile（… 换成你的 key）： export MY_DEEPSEEK_KEY=…")
        self.assertEqual(zh["copied"], [])
        self.assertEqual(zh["afterCopy"], ["没能复制：请手动选中命令再复制。"] * 4)
        self.assertEqual(en["afterCopy"], ["Could not copy: select the command and copy it by hand."] * 4)
        self.assertEqual(zh["tail"], ["检查时间：2030-01-02 03:04:05"])

    def test_wsl_without_a_distribution_name(self):
        out = run_checks_page(CHECKS, {"wsl": True, "distro": None})
        zh, en = out["zh"], out["en"]
        self.assertTrue(zh["rows"][1]["text"].startswith(
            "未登录。从开始菜单打开 Ubuntu（或你装的 WSL 发行版），或在 PowerShell 里运行 wsl，"
            "在它的终端里运行："), zh["rows"][1]["text"])
        self.assertEqual(zh["rows"][5]["items"][0],
                         "从开始菜单打开 Ubuntu（或你装的 WSL 发行版），或在 PowerShell 里运行 wsl。")
        self.assertTrue(en["rows"][1]["text"].startswith(
            "Not signed in. Open Ubuntu (or the WSL distribution you installed) from the Start "
            "menu, or run wsl in PowerShell, and run in its terminal:"))
        self.assertNotIn("wsl -d", zh["rows"][1]["text"] + zh["rows"][5]["text"])

    def test_without_local_storage(self):
        # A browser that throws on every localStorage call: the notice still
        # shows, "got it" hides it for this page, another list shows it again.
        other = dict(CHECKS, members=[row("cm", "claude-cli", False, CLAUDE_HINT, name="Claude Reviewer")])
        all_in = dict(CHECKS, members=[row("cm", "claude-cli", True, CLAUDE_HINT)])
        out = run_checks_page(CHECKS, {"wsl": False, "distro": None}, other, all_in,
                              storage_fails=True)
        for lang in ("zh", "en"):
            res = out[lang]
            with self.subTest(lang=lang):
                self.assertFalse(res["notice"]["hidden"])
                self.assertEqual(res["afterOk"], {"hidden": True, "kept": None})
                self.assertTrue(res["again"])
                self.assertFalse(res["otherList"]["hidden"])
                self.assertEqual(res["allIn"], {"hidden": True, "kept": None})


@unittest.skipIf(NODE is None, "Node.js is not installed")
class LoadChecksTest(unittest.TestCase):
    """loadChecks itself: what it shows while asking and after, the button,
    and the notice drawn at the end."""

    @classmethod
    def setUpClass(cls):
        fresh = dict(CHECKS, cached=False)
        cls.out = run_load_checks([
            {"name": "busy", "mode": "auto", "before": None,
             "answer": {"ok": True, "skipped": "busy"}},
            {"name": "busy_after_earlier", "mode": "auto", "before": CHECKS,
             "answer": {"ok": True, "skipped": "busy"}},
            {"name": "not_checked", "mode": "cached", "before": None,
             "answer": {"ok": True, "skipped": "not_checked"}},
            {"name": "not_checked_after_earlier", "mode": "cached", "before": CHECKS,
             "answer": {"ok": True, "skipped": "not_checked"}},
            {"name": "error", "mode": "fresh", "before": None, "error": "HTTP 500: the tool broke"},
            {"name": "fresh", "mode": "fresh", "before": None, "answer": fresh},
            {"name": "auto_after_earlier", "mode": "auto", "before": CHECKS, "answer": CHECKS},
            {"name": "no_storage", "mode": "fresh", "before": None, "answer": fresh,
             "storageFails": True},
        ])

    def test_the_button_is_off_while_asking(self):
        for name, res in self.out.items():
            with self.subTest(name=name):
                self.assertIsNone(res["threw"])
                self.assertEqual(len(res["calls"]), 1)
                self.assertTrue(res["calls"][0]["disabled"])
                self.assertFalse(res["disabledAfter"])
        self.assertEqual(self.out["busy"]["calls"][0]["path"], "/api/check?auto=1")
        self.assertEqual(self.out["not_checked"]["calls"][0]["path"], "/api/check?cached=1")
        self.assertEqual(self.out["fresh"]["calls"][0]["path"], "/api/check?fresh=1")
        self.assertEqual({res["calls"][0]["method"] for res in self.out.values()}, {"GET"})

    def test_what_shows_while_asking(self):
        # Checking anew (or the first automatic check): "checking"; an
        # earlier answer stays on screen while the kept one is fetched.
        for name in ("busy", "error", "fresh"):
            self.assertEqual(self.out[name]["calls"][0]["during"], text_of("zh", "checking"), name)
        for name in ("busy_after_earlier", "auto_after_earlier", "not_checked_after_earlier"):
            self.assertEqual(self.out[name]["calls"][0]["tags"][0], "table", name)
        self.assertEqual(self.out["not_checked"]["calls"][0]["during"], "")

    def test_busy_without_an_earlier_answer(self):
        res = self.out["busy"]
        self.assertEqual(res["children"], [{"tag": "p", "cls": "muted", "text": text_of("zh", "checkBusy")}])
        self.assertIsNone(res["checks"])
        self.assertTrue(res["notice"]["hidden"])

    def test_busy_after_an_earlier_answer(self):
        # The earlier table stays, with the note under it; so does the notice.
        res = self.out["busy_after_earlier"]
        self.assertEqual([c["tag"] for c in res["children"]], ["table", "p", "p"])
        self.assertEqual(res["children"][-1], {"tag": "p", "cls": "muted", "text": text_of("zh", "checkBusy")})
        self.assertEqual(res["children"][1]["text"], "检查时间：2030-01-02 03:04:05（本次服务启动后检查过的结果）")
        self.assertEqual(res["rows"].count("login"), 4)
        self.assertEqual(res["checks"], CHECKS)
        self.assertFalse(res["notice"]["hidden"])
        self.assertIn("Codex、DeepSeek、Claude Reviewer", res["notice"]["text"])

    def test_not_checked(self):
        self.assertEqual(self.out["not_checked"]["children"], [])
        self.assertTrue(self.out["not_checked"]["notice"]["hidden"])
        # With an earlier answer of this page, it stays.
        res = self.out["not_checked_after_earlier"]
        self.assertEqual([c["tag"] for c in res["children"]], ["table", "p"])
        self.assertEqual(res["checks"], CHECKS)

    def test_an_error(self):
        res = self.out["error"]
        self.assertEqual(res["children"], [{"tag": "p", "cls": "error", "text": "HTTP 500: the tool broke"}])
        self.assertIsNone(res["checks"])
        self.assertTrue(res["notice"]["hidden"])

    def test_an_answer_is_drawn_and_the_notice_after_it(self):
        res = self.out["fresh"]
        self.assertEqual(res["checks"], dict(CHECKS, cached=False))
        self.assertEqual([c["tag"] for c in res["children"]], ["table", "p"])
        self.assertEqual(res["children"][1]["text"], "检查时间：2030-01-02 03:04:05")
        self.assertEqual(res["rows"], ["", "bad", "login", "", "login", "bad", "login", "",
                                       "bad", "bad", "login"])
        self.assertEqual(res["notice"], {"hidden": False,
                                         "text": "有成员未登录：Codex、DeepSeek、Claude Reviewer。"
                                                 "登录方法在下面的成员检查表里。 知道了"})
        self.assertIsNone(res["okThrew"])
        self.assertTrue(res["afterOk"])
        self.assertEqual(self.out["auto_after_earlier"]["checks"], CHECKS)

    def test_without_local_storage(self):
        # The page draws as usual and "got it" works for this page.
        res = self.out["no_storage"]
        self.assertEqual([c["tag"] for c in res["children"]], ["table", "p"])
        self.assertFalse(res["notice"]["hidden"])
        self.assertIsNone(res["okThrew"])
        self.assertTrue(res["afterOk"])


class ApiMemberKindTest(TempDirTestCase):
    def test_member_checks_include_adapter_kind(self):
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        cfg = Settings.from_json(settings_obj(
            [("cli_m", "c"), ("api_m", "a")],
            adapters={
                "c": {"type": "claude-cli", "command": fake_command("fake_claude")},
                "a": {"type": "openai-compatible", "base_url": "https://api.example/v1",
                      "model": "m", "key_env": "CREWDESK_TEST_UNSET_API_KEY"},
            }))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CREWDESK_TEST_UNSET_API_KEY", None)
            rows = cli.member_checks(cfg)
        by_id = {r["member"]: r for r in rows}
        self.assertEqual(by_id["cli_m"]["kind"], "cli")
        self.assertEqual(by_id["api_m"]["kind"], "api")

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_api_member_shows_dash_for_installed_and_version(self):
        api_row = dict(row("api_m", "openai", True, {"kind": "env", "env": "K"}, installed=True),
                       kind="api", version=None)
        cli_row = dict(row("cli_m", "claude-cli", True, CLAUDE_HINT, installed=True),
                       kind="cli", version="1.2.3")
        checks = {"ok": True, "cached": False, "checked_at": "2030-01-02T03:04:05+00:00",
                  "members": [api_row, cli_row]}
        out = run_checks_page(checks, {"wsl": False, "distro": None})
        for lang, yes in (("zh", "是"), ("en", "Yes")):
            api_cells = out[lang]["rows"][0]["cells"]
            cli_cells = out[lang]["rows"][1]["cells"]
            self.assertEqual(api_cells[1], "—")
            self.assertEqual(api_cells[3], "—")
            self.assertEqual(cli_cells[1], yes)
            self.assertEqual(cli_cells[3], "1.2.3")


if __name__ == "__main__":
    unittest.main()
