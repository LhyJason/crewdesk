"""Where each adapter's model list came from: live from the tool
or its server, or built-in / from the settings with the reason. The API
lists are asked of a local http.server on 127.0.0.1; nothing real is asked.
No reason ever holds a key's value or the Authorization header."""

import os
import threading
import unittest
import urllib.error
from http.server import ThreadingHTTPServer
from unittest import mock

from crewdesk.adapters.agy_cli import AgyCliAdapter
from crewdesk.adapters.base import (
    MODELS_BUILTIN,
    MODELS_CONFIGURED,
    MODELS_LIVE,
    MODELS_NONE,
    MODELS_UNKNOWN,
    Capabilities,
)
from crewdesk.adapters.claude_cli import ClaudeCliAdapter
from crewdesk.adapters.cli import safe_reason
from crewdesk.adapters.dsh_cli import BUILTIN_MODELS, DshCliAdapter
from crewdesk.adapters.openai_compatible import ApiConfig, OpenAICompatibleAdapter
from crewdesk.protocol import Level
from support import fake_command
from test_agy_adapter import TestAgy
from test_openai_compatible import KEY, KEY_ENV, FakeApi


class ModelSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def api(self):
        return OpenAICompatibleAdapter(ApiConfig(base_url=self.base, model="cfg-model",
                                                 key_env=KEY_ENV, extra_models=("cfg-extra",)),
                                       "fake-api")

    def dsh(self):
        return DshCliAdapter(["dsh"], key_env=KEY_ENV, base_url=self.base)

    def caps(self, adapter, key):
        env = {KEY_ENV: key} if key else {}
        with mock.patch.dict(os.environ, env):
            if not key:
                os.environ.pop(KEY_ENV, None)
            return adapter.capabilities()

    def assertNoSecret(self, caps, key=KEY):
        text = repr(caps)
        self.assertNotIn(key, text)
        self.assertNotIn("Bearer", text)
        self.assertNotIn("Authorization", text)

    def test_the_default_is_unknown_so_older_adapters_still_work(self):
        caps = Capabilities(levels=(Level.CHAT,), models=("x",))
        self.assertEqual((caps.models_source, caps.models_reason), (MODELS_UNKNOWN, ""))

    def test_api_adapter_live_then_configured_with_the_reason(self):
        caps = self.caps(self.api(), KEY)
        self.assertEqual((caps.models, caps.models_source, caps.models_reason),
                         (("fake-flash", "fake-pro"), MODELS_LIVE, ""))
        caps = self.caps(self.api(), None)
        self.assertEqual((caps.models, caps.models_source),
                         (("cfg-model", "cfg-extra"), MODELS_CONFIGURED))
        self.assertIn(f"environment variable {KEY_ENV} is not set", caps.models_reason)
        self.assertIn("not asked", caps.models_reason)
        bad = "sk-bad-0000000000000000"
        caps = self.caps(self.api(), bad)
        self.assertEqual(caps.models_source, MODELS_CONFIGURED)
        self.assertIn("rejected the key (HTTP 401)", caps.models_reason)
        self.assertNoSecret(caps, bad)

    def test_dsh_live_then_built_in_with_the_reason(self):
        caps = self.caps(self.dsh(), KEY)
        self.assertEqual((caps.models, caps.models_source), (("fake-flash", "fake-pro"), MODELS_LIVE))
        caps = self.caps(self.dsh(), None)
        self.assertEqual((caps.models, caps.models_source), (BUILTIN_MODELS, MODELS_BUILTIN))
        self.assertIn("is not set", caps.models_reason)
        dsh = DshCliAdapter(["dsh"], key_env=KEY_ENV, base_url=self.base + "/nothing-here")
        caps = self.caps(dsh, KEY)
        self.assertEqual(caps.models_source, MODELS_BUILTIN)
        self.assertIn("refused the request (HTTP 404)", caps.models_reason)
        self.assertNoSecret(caps)

    def test_a_failed_request_never_shows_the_key_or_the_header(self):
        echo = urllib.error.URLError(f"proxy said: Authorization: Bearer {KEY} not allowed")
        plain = OSError(f"connection reset while sending {KEY}")
        for exc in (echo, plain):
            for adapter in (self.api(), self.dsh()):
                with mock.patch("urllib.request.urlopen", side_effect=exc):
                    caps = self.caps(adapter, KEY)
                self.assertIn(caps.models_source, (MODELS_CONFIGURED, MODELS_BUILTIN))
                self.assertIn("the request to the server failed", caps.models_reason)
                self.assertNoSecret(caps)
        self.assertEqual(safe_reason(f"timed out after sending {KEY}", KEY),
                         "timed out after sending [redacted]")
        self.assertNotIn("Bearer", safe_reason("header Bearer abc", None))

    def test_claude_is_a_built_in_list_and_says_the_tool_was_not_asked(self):
        caps = ClaudeCliAdapter().capabilities()
        self.assertEqual((caps.models, caps.models_source),
                         (("haiku", "sonnet", "opus", "fable"), MODELS_BUILTIN))
        self.assertIn("not asked", caps.models_reason)

    def test_agy_lists_live_or_says_why_there_is_no_list(self):
        caps = TestAgy(fake_command("fake_agy")).capabilities()
        self.assertEqual((caps.models_source, caps.models_reason), (MODELS_LIVE, ""))
        with mock.patch.dict(os.environ, {"FAKE_SIGNED_OUT": "1"}):
            caps = TestAgy(fake_command("fake_agy")).capabilities()
        self.assertEqual((caps.models, caps.models_source), ((), MODELS_NONE))
        self.assertIn("agy models", caps.models_reason)
        missing = AgyCliAdapter([os.path.join(os.path.dirname(__file__), "no-such-agy")])
        caps = missing.capabilities()
        self.assertEqual(caps.models_source, MODELS_NONE)
        self.assertIn("could not be run", caps.models_reason)


if __name__ == "__main__":
    unittest.main()
