import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from crewdesk.engine.log import (
    REDACTED,
    EventLog,
    LogCorruptError,
    LogError,
    ReplayError,
    RunState,
    log_path,
    new_run_id,
    read_log,
    replay,
    replay_file,
    scrub,
)
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    FileEvent,
    FinalEvent,
    Level,
    ProtocolError,
    RecordType,
    SessionEvent,
    Source,
    StepEvent,
    TextEvent,
    Turn,
    UsageEvent,
)
from support import TempDirTestCase


class FixedClock:
    def __init__(self):
        self.now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)

    def __call__(self):
        self.now += timedelta(milliseconds=5)
        return self.now


def write_sample_run(log: EventLog, workdir: str, state: RunState) -> None:
    """Append one full assignment, applying each stored record to ``state``."""
    turn = Turn(member="ds", brief="写测试", level=Level.EDIT, workdir=workdir)

    def rec(record_type, source, data):
        state.apply(log.append(record_type, source, data))

    rec(RecordType.ASSIGNMENT_STARTED, Source.DISPATCHER,
        {"assignment_id": "a1", "member": "ds", "adapter": "fake-cli", "turn": turn.to_json()})
    for event in [SessionEvent("s-1"), StepEvent("正在读 a.py"), TextEvent("第一段，"),
                  TextEvent("第二段"), FileEvent("a.py"), FileEvent("a.py"),
                  UsageEvent(100, 10, 0.5), UsageEvent(50, 5, 0.25),
                  ErrorEvent(ErrorCategory.OTHER, "warning-ish"), FinalEvent("完成")]:
        rec(RecordType.AGENT_EVENT, Source.ENGINE, {"assignment_id": "a1", "event": event.to_json()})
    rec(RecordType.ASSIGNMENT_FINISHED, Source.ENGINE,
        {"assignment_id": "a1", "status": "ok", "error": None})


class EventLogTests(TempDirTestCase):
    def new_log(self, run_id="run-1"):
        log = EventLog.create(self.runs_dir, run_id, "做一个统计行数的小工具", clock=FixedClock())
        state = replay_file(log.path)
        return log, state

    def test_create_writes_run_started(self):
        log, state = self.new_log()
        self.assertEqual(log.path, os.path.join(self.runs_dir, "run-1.jsonl"))
        records = read_log(log.path).records
        self.assertEqual(len(records), 1)
        first = records[0]
        self.assertEqual((first.seq, first.type, first.source), (1, "run_started", Source.USER))
        self.assertEqual(first.ts, "2026-12-06T10:00:00.005+00:00")
        self.assertEqual(state.run_id, "run-1")
        self.assertEqual(state.request, "做一个统计行数的小工具")

    def test_create_refuses_existing_run(self):
        self.new_log()
        with self.assertRaises(LogError):
            EventLog.create(self.runs_dir, "run-1", "again")

    def test_run_id_cannot_escape_runs_dir(self):
        for bad in ("../x", "a/b", "a\\b", "", ".hidden", "a..b"):
            with self.subTest(bad), self.assertRaises(ProtocolError):
                log_path(self.runs_dir, bad)
        self.assertRegex(new_run_id(), r"^\d{8}-\d{6}-[0-9a-f]{6}$")

    def test_file_format(self):
        log, state = self.new_log()
        write_sample_run(log, self.workdir, state)
        with open(log.path, "rb") as f:
            blob = f.read()
        self.assertNotIn(b"\r", blob)
        self.assertTrue(blob.endswith(b"\n"))
        lines = blob.decode("utf-8").splitlines()
        self.assertEqual(len(lines), state.last_seq)
        self.assertIn("第一段", lines[4])  # stored as UTF-8 text, not \u escapes
        for i, line in enumerate(lines, start=1):
            obj = json.loads(line)
            self.assertEqual(set(obj), {"seq", "ts", "type", "source", "data"})
            self.assertEqual(obj["seq"], i)

    def test_replay_equals_live_state(self):
        log, state = self.new_log()
        write_sample_run(log, self.workdir, state)
        self.assertEqual(replay_file(log.path), state)
        a1 = state.assignments["a1"]
        self.assertEqual(a1.text, "第一段，第二段")
        self.assertEqual(a1.files, ["a.py"])
        self.assertEqual((a1.input_tokens, a1.output_tokens, a1.cost_usd), (150, 15, 0.75))
        # No usage event reported cache parts, so none are made up.
        self.assertEqual((a1.cache_write_tokens, a1.cache_read_tokens), (None, None))
        self.assertEqual(a1.final, "完成")
        self.assertEqual(a1.source, "dispatcher")
        self.assertEqual(len(a1.errors), 1)
        self.assertEqual(state.sessions, {"ds": "s-1"})
        self.assertTrue(a1.ok)

    def usage_run(self, events, run_id="run-1"):
        log, state = self.new_log(run_id)
        turn = Turn(member="ds", brief="b", level=Level.READ, workdir=self.workdir)
        log.append(RecordType.ASSIGNMENT_STARTED, Source.DISPATCHER,
                   {"assignment_id": "a1", "member": "ds", "adapter": "fake-cli",
                    "turn": turn.to_json()})
        for event in events:
            log.append(RecordType.AGENT_EVENT, Source.ENGINE,
                       {"assignment_id": "a1", "event": event})
        log.append(RecordType.ASSIGNMENT_FINISHED, Source.ENGINE,
                   {"assignment_id": "a1", "status": "ok", "error": None})
        return replay_file(log.path).assignments["a1"]

    def test_cache_usage_is_added_up_when_reported(self):
        a1 = self.usage_run([
            UsageEvent(1000, 10, 0.5, cache_write_tokens=300, cache_read_tokens=600).to_json(),
            UsageEvent(500, 5, cache_read_tokens=450).to_json(),
        ])
        self.assertEqual((a1.input_tokens, a1.output_tokens, a1.cost_usd), (1500, 15, 0.5))
        self.assertEqual((a1.cache_write_tokens, a1.cache_read_tokens), (300, 1050))
        # A reported 0 is a number, not "not reported".
        a1 = self.usage_run([UsageEvent(10, 1, cache_write_tokens=0).to_json()], "run-2")
        self.assertEqual((a1.cache_write_tokens, a1.cache_read_tokens), (0, None))

    def test_old_usage_records_replay_without_cache_parts(self):
        # Usage events as logs before the cache fields stored them.
        a1 = self.usage_run([{"kind": "usage", "input_tokens": 160, "output_tokens": 20,
                              "cost_usd": 0.0012},
                             {"kind": "usage", "input_tokens": 40, "output_tokens": 2}])
        self.assertEqual((a1.input_tokens, a1.output_tokens), (200, 22))
        self.assertEqual((a1.cache_write_tokens, a1.cache_read_tokens), (None, None))

    def test_usage_with_bad_cache_parts_is_refused_on_write(self):
        log, _ = self.new_log()
        turn = Turn(member="ds", brief="b", level=Level.READ, workdir=self.workdir)
        log.append(RecordType.ASSIGNMENT_STARTED, Source.DISPATCHER,
                   {"assignment_id": "a1", "member": "ds", "adapter": "fake-cli",
                    "turn": turn.to_json()})
        with self.assertRaises(ProtocolError):
            log.append(RecordType.AGENT_EVENT, Source.ENGINE,
                       {"assignment_id": "a1", "event": {"kind": "usage", "input_tokens": 5,
                                                         "output_tokens": 0,
                                                         "cache_read_tokens": 6}})

    def test_truncated_last_line_is_ignored(self):
        log, state = self.new_log()
        write_sample_run(log, self.workdir, state)
        size_before = os.path.getsize(log.path)
        partial = '{"seq":%d,"ts":"2026-12-06T10:00:01.000+00:00","type":"agent_ev' % (
            state.last_seq + 1)
        with open(log.path, "ab") as f:
            f.write(partial.encode("utf-8"))

        result = read_log(log.path)
        self.assertEqual(result.tail, partial.encode("utf-8"))
        self.assertEqual(result.complete_size, size_before)
        self.assertEqual(replay(result.records), state)

    def test_complete_json_without_newline_counts_as_unwritten(self):
        log, state = self.new_log()
        records = read_log(log.path).records
        line = json.dumps(dict(records[0].to_json(), seq=2))
        with open(log.path, "ab") as f:
            f.write(line.encode("utf-8"))
        self.assertEqual(replay_file(log.path), state)

    def test_reopen_after_crash_recovers_and_continues(self):
        log, state = self.new_log()
        write_sample_run(log, self.workdir, state)
        with open(log.path, "ab") as f:
            f.write('{"seq":99,"data":"中文被截'.encode("utf-8")[:-2])

        reopened = EventLog.open(log.path)
        self.assertEqual(reopened.run_id, "run-1")
        records = read_log(log.path).records
        self.assertEqual(records[-1].type, RecordType.LOG_RECOVERED)
        self.assertEqual(records[-1].source, Source.ENGINE)
        self.assertGreater(records[-1].data["dropped_bytes"], 0)

        recovered = replay(records)
        self.assertEqual(recovered.recoveries, 1)
        self.assertEqual(recovered.assignments, state.assignments)

        reopened.append(RecordType.ASSIGNMENT_STARTED, Source.USER, {
            "assignment_id": "a2", "member": "ds", "adapter": "fake-cli",
            "turn": Turn(member="ds", brief="再来", level=Level.READ,
                         workdir=self.workdir).to_json()})
        result = read_log(log.path)
        self.assertEqual(result.tail, b"")
        self.assertEqual([r.seq for r in result.records], list(range(1, len(result.records) + 1)))
        self.assertEqual(replay(result.records).assignments["a2"].status, "running")

    def test_reopen_clean_log_adds_nothing(self):
        log, state = self.new_log()
        reopened = EventLog.open(log.path)
        self.assertEqual(reopened.last_seq, 1)
        self.assertEqual(len(read_log(log.path).records), 1)

    def test_corrupt_middle_line_is_an_error(self):
        log, state = self.new_log()
        write_sample_run(log, self.workdir, state)
        with open(log.path, "rb") as f:
            lines = f.read().split(b"\n")
        lines[3] = b"{broken"
        with open(log.path, "wb") as f:
            f.write(b"\n".join(lines))
        with self.assertRaisesRegex(LogCorruptError, r"run-1\.jsonl:4: not a JSON line"):
            read_log(log.path)

    def test_sequence_gap_is_an_error(self):
        log, state = self.new_log()
        write_sample_run(log, self.workdir, state)
        with open(log.path, "rb") as f:
            lines = f.read().split(b"\n")
        del lines[2]
        with open(log.path, "wb") as f:
            f.write(b"\n".join(lines))
        with self.assertRaisesRegex(LogCorruptError, "expected seq 3, got 4"):
            read_log(log.path)

    def test_invalid_record_is_rejected_on_write(self):
        log, _ = self.new_log()
        with self.assertRaises(ProtocolError):
            log.append(RecordType.AGENT_EVENT, Source.ENGINE, {"assignment_id": "a1"})
        with self.assertRaises(ProtocolError):
            log.append("whatever", Source.ENGINE, {})
        self.assertEqual(log.last_seq, 1)
        self.assertEqual(len(read_log(log.path).records), 1)

    def test_inconsistent_records_fail_replay(self):
        log, _ = self.new_log()
        log.append(RecordType.AGENT_EVENT, Source.ENGINE,
                   {"assignment_id": "a9", "event": TextEvent("x").to_json()})
        with self.assertRaisesRegex(ReplayError, "unknown assignment 'a9'"):
            replay_file(log.path)


class SecretTests(TempDirTestCase):
    SECRET = "s3cr3t-value-0123456789"

    def test_env_secret_values_are_redacted(self):
        env = {"CREWDESK_TEST_API_KEY": self.SECRET, "CREWDESK_TEST_AUTHOR_NAME": "Plain Name Here"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(scrub(f"key is {self.SECRET}."), f"key is {REDACTED}.")
            self.assertEqual(scrub("by Plain Name Here"), "by Plain Name Here")
            self.assertEqual(scrub({"a": [self.SECRET, 3, None, True]}),
                             {"a": [REDACTED, 3, None, True]})

    def test_token_shapes_and_field_names_are_redacted(self):
        text = "use sk-abcdefghijklmnopqrstuvwx and Bearer abcdefghijklmnopqrstuvwxyz"
        self.assertEqual(scrub(text), f"use {REDACTED} and {REDACTED}")
        self.assertEqual(scrub({"api_key": "short", "input_tokens": 5}),
                         {"api_key": REDACTED, "input_tokens": 5})

    def test_log_never_stores_env_secret(self):
        with mock.patch.dict(os.environ, {"CREWDESK_TEST_TOKEN": self.SECRET}):
            log = EventLog.create(self.runs_dir, "run-s", f"please use {self.SECRET}")
            stored = log.append(RecordType.AGENT_EVENT, Source.ENGINE, {
                "assignment_id": "a1", "event": TextEvent(f"echo {self.SECRET}").to_json()})
        self.assertEqual(stored.data["event"]["text"], f"echo {REDACTED}")
        with open(log.path, "rb") as f:
            self.assertNotIn(self.SECRET.encode(), f.read())


if __name__ == "__main__":
    unittest.main()
