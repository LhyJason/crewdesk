"""The OpenAI-compatible chat adapter against a local http.server on 127.0.0.1."""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from crewdesk.adapters.base import UnsupportedLevel
from crewdesk.adapters.openai_compatible import ApiConfig, OpenAICompatibleAdapter
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    FinalEvent,
    Level,
    SessionEvent,
    TextEvent,
    UsageEvent,
)
from support import TempDirTestCase, make_turn

KEY_ENV = "CREWDESK_TEST_API_KEY"
KEY = "sk-test-0123456789abcdef"


class FakeApi(BaseHTTPRequestHandler):
    requests = []
    mode = "ok"

    def log_message(self, *args):
        pass

    def _auth_ok(self):
        return self.headers.get("Authorization") == "Bearer " + KEY

    def do_GET(self):
        if self.path != "/v1/models":
            self.send_error(404)
            return
        if not self._auth_ok():
            self._json(401, {"error": {"message": "invalid key"}})
            return
        self._json(200, {"object": "list", "data": [{"id": "fake-flash"}, {"id": "fake-pro"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeApi.requests.append({"body": body, "auth": self.headers.get("Authorization")})
        if not self._auth_ok():
            self._json(401, {"error": {"message": "Authentication Fails, key " +
                                       self.headers.get("Authorization", "")}})
            return
        if FakeApi.mode == "quota":
            self._json(402, {"error": {"message": "Insufficient Balance"}})
            return
        if FakeApi.mode == "bad-model":
            self._json(400, {"error": {"message": f"unknown model {body['model']}"}})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        turns = sum(1 for m in body["messages"] if m["role"] == "user")
        pieces = ["你好", f"，第 {turns} 轮"]
        # Real APIs name the answering model in every chunk; "no-model" leaves it out.
        named = {} if FakeApi.mode == "no-model" else {"model": body["model"] + "-0601"}
        self._event({**named, "choices": [{"delta": {"role": "assistant",
                                                       "reasoning_content": "hmm"}}]})
        for piece in pieces:
            self._event({**named, "choices": [{"index": 0, "delta": {"content": piece}}]})
        self._event({"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 5}})
        self.wfile.write(b": keep-alive\n\ndata: [DONE]\n\n")

    def _event(self, obj):
        self.wfile.write(b"data: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n\n")
        self.wfile.flush()

    def _json(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class OpenAICompatibleTests(TempDirTestCase):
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

    def setUp(self):
        super().setUp()
        FakeApi.requests = []
        FakeApi.mode = "ok"
        self.adapter = OpenAICompatibleAdapter(ApiConfig(
            base_url=self.base, model="fake-flash", key_env=KEY_ENV, efforts=("low", "high")),
            "fake-api")

    def run_turn(self, key=KEY, **kwargs):
        env = {KEY_ENV: key} if key else {}
        with mock.patch.dict(os.environ, env):
            if not key:
                os.environ.pop(KEY_ENV, None)
            return list(self.adapter.run(make_turn(self.workdir, level=Level.CHAT, **kwargs)))

    def test_streams_text_usage_and_final(self):
        events = self.run_turn(brief="你好", effort="low")
        self.assertIsInstance(events[0], SessionEvent)
        self.assertEqual([e.text for e in events if isinstance(e, TextEvent)], ["你好", "，第 1 轮"])
        self.assertIn(UsageEvent(12, 5), events)
        self.assertEqual(events[-1], FinalEvent("你好，第 1 轮"))
        body = FakeApi.requests[0]["body"]
        self.assertEqual(body["model"], "fake-flash")
        self.assertTrue(body["stream"])
        self.assertEqual(body["reasoning_effort"], "low")

    def test_reports_the_model_named_in_the_stream(self):
        from crewdesk.protocol import ModelEvent
        events = self.run_turn(brief="你好")
        self.assertEqual([e for e in events if isinstance(e, ModelEvent)],
                         [ModelEvent("fake-flash-0601")])
        FakeApi.mode = "no-model"
        events = self.run_turn(brief="你好")
        self.assertEqual([e for e in events if isinstance(e, ModelEvent)], [ModelEvent(None)])
        self.assertEqual(events[-1], FinalEvent("你好，第 1 轮"))

    def test_resume_sends_the_history(self):
        first = self.run_turn(brief="one")
        sid = first[0].session_id
        second = self.run_turn(brief="two", resume_session=sid, model="fake-pro")
        self.assertEqual(second[-1], FinalEvent("你好，第 2 轮"))
        messages = FakeApi.requests[1]["body"]["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user"])
        self.assertEqual(FakeApi.requests[1]["body"]["model"], "fake-pro")

    def test_unknown_session(self):
        events = self.run_turn(resume_session="api-nope")
        self.assertEqual(len(events), 1)
        self.assertIn("unknown session", events[0].message)

    def test_missing_key_is_an_auth_error_without_a_request(self):
        events = self.run_turn(key=None)
        self.assertEqual(events, [ErrorEvent(ErrorCategory.AUTH,
                                             f"environment variable {KEY_ENV} is not set")])
        self.assertEqual(FakeApi.requests, [])

    def test_wrong_key_never_appears_in_events(self):
        wrong = "sk-wrong-key-abcdef123456"
        events = self.run_turn(key=wrong)
        self.assertEqual(events[-1].category, ErrorCategory.AUTH)
        self.assertNotIn(wrong, json.dumps([e.to_json() for e in events]))
        self.assertIn("[redacted]", events[-1].message)

    def test_key_is_read_at_run_time(self):
        self.assertEqual(self.run_turn(key=None)[-1].category, ErrorCategory.AUTH)
        self.assertIsInstance(self.run_turn()[-1], FinalEvent)
        self.assertNotIn(KEY, json.dumps(vars(self.adapter), default=str))

    def test_quota_and_bad_model(self):
        FakeApi.mode = "quota"
        self.assertEqual(self.run_turn()[-1].category, ErrorCategory.QUOTA)
        FakeApi.mode = "bad-model"
        events = self.run_turn(model="nope")
        self.assertEqual(events[-1].category, ErrorCategory.OTHER)
        self.assertIn("HTTP 400", events[-1].message)

    def test_unknown_effort(self):
        events = self.run_turn(effort="max")
        self.assertEqual(len(events), 1)
        self.assertEqual(FakeApi.requests, [])

    def test_only_chat(self):
        for level in (Level.READ, Level.EDIT, Level.RUN):
            with self.assertRaises(UnsupportedLevel):
                self.adapter.run(make_turn(self.workdir, level=level))
        for platform in ("linux", "win32", "darwin"):
            self.assertEqual(self.adapter.supported_levels(platform), (Level.CHAT,))

    def test_detect_and_models(self):
        with mock.patch.dict(os.environ, {KEY_ENV: KEY}):
            found = self.adapter.detect()
            caps = self.adapter.capabilities()
        self.assertEqual((found.installed, found.signed_in), (True, True))
        self.assertEqual(caps.models, ("fake-flash", "fake-pro"))
        with mock.patch.dict(os.environ, {KEY_ENV: "sk-bad-0000000000"}):
            self.assertIs(self.adapter.detect().signed_in, False)
        with mock.patch.dict(os.environ, {}):
            os.environ.pop(KEY_ENV, None)
            self.assertIs(self.adapter.detect().signed_in, False)


if __name__ == "__main__":
    unittest.main()
