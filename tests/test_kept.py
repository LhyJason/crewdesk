"""Kept replies (DESIGN section 18, step 2): a member's complete
reply kept under a name for later runs of the same project.

The dispatcher keeps one with "keep" in a decision (a ``kept`` record that
only names the step); the user keeps and removes them in ``kept.json`` in
the data folder. When a run starts, the project's kept replies are frozen
into its ``project_record``; "attach": ["kept:NAME"] gives a member the full
text, read again from the log it came from."""

import io
import json
import os
import threading
import unittest
from unittest import mock

from crewdesk import cli
from crewdesk.engine import kept as kept_mod
from crewdesk.engine.guards import check_keep
from crewdesk.engine.kept import (
    KEPT_FILE,
    KeptStore,
    Refused,
    kept_file,
    log_keeps,
    reply_problem,
)
from crewdesk.engine.log import read_log, replay_file
from crewdesk.engine.loop import Engine
from crewdesk.engine.project import (
    ProjectIdentity,
    build_record,
    identify,
    keep_reply,
    kept_full_text,
    kept_list,
    kept_section,
    markdown,
    prompt_section,
    remove_kept,
    summary,
)
from crewdesk.engine.prompts import describe_record, dispatcher_prompt
from crewdesk.engine.runlock import RunLock
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.protocol import (
    AskUserDecision,
    AssignDecision,
    ErrorCategory,
    ErrorEvent,
    FinishDecision,
    KeepEntry,
    ProtocolError,
    RecordType,
    decision_from_json,
    kept_name_problem,
    validate_record_data,
)
from crewdesk.settings import Settings
from fake_clis.scripted import ScriptedDispatcher, ScriptedMember
from loop_support import LoopTestCase, ask, assign, finish, team
from support import TempDirTestCase

SPEC = "规格：\n1. 统计字数\n2. 支持中文\n" + "细节。" * 10
LONG = "很长的设计。" * 600  # 3600 characters


def final(reply, member="cat"):
    """A scripted member's final reply (it adds who and which role)."""
    return f"{reply} ({member}, plan)"


def cut_log(path):
    """Leave only the head of a log and its kept records: it no longer
    replays (the kept steps are gone) but the run and its keeps are found."""
    with open(path, "rb") as f:
        lines = f.read().splitlines(keepends=True)
    with open(path, "wb") as f:
        f.writelines(lines[:3] + [line for line in lines[3:] if b'"type":"kept"' in line])


def keep(step, name):
    return {"step": step, "name": name}


# ---------------------------------------------------------------------------
# The decision field and the records


class ProtocolTests(unittest.TestCase):
    def test_any_of_the_three_decisions_may_carry_keep(self):
        items = [keep("a2", "规格"), keep("a4", "plan")]
        for raw, cls in ((dict(assign("ann"), keep=items), AssignDecision),
                         (dict(ask(), keep=items), AskUserDecision),
                         (dict(finish(), keep=items), FinishDecision)):
            with self.subTest(action=raw["action"]):
                decision = decision_from_json(raw)
                self.assertIsInstance(decision, cls)
                self.assertEqual(decision.keep,
                                 (KeepEntry("a2", "规格"), KeepEntry("a4", "plan")))
                self.assertEqual(decision.to_json()["keep"], items)
                self.assertEqual(decision_from_json(decision.to_json()), decision)

    def test_no_keep_or_an_empty_one_leaves_the_decision_as_before(self):
        for raw in (finish(), dict(finish(), keep=[])):
            decision = decision_from_json(raw)
            self.assertEqual(decision.keep, ())
            self.assertEqual(decision.to_json(), finish())

    def test_bad_keep_fields_make_the_decision_invalid(self):
        for bad in ("a2", {"step": "a2", "name": "x"}, [{"step": "a2"}], [{"name": "x"}],
                    [{"step": "a2", "name": "x", "why": "y"}], [{"step": 2, "name": "x"}],
                    [{"step": "a2", "name": ""}], ["a2"]):
            with self.subTest(keep=bad):
                with self.assertRaises(ProtocolError):
                    decision_from_json(dict(finish(), keep=bad))

    def test_name_rules(self):
        self.assertIsNone(kept_name_problem("规格 v2"))
        self.assertIsNone(kept_name_problem("x" * 60))
        for bad, why in (("", "empty"), ("  ", "empty"), (" a", "spaces"), ("a\nb", "one line"),
                         ("a\tb", "one line"), ("x" * 61, "at most 60"), (3, "string")):
            with self.subTest(name=bad):
                self.assertIn(why, kept_name_problem(bad))

    def test_kept_record(self):
        validate_record_data(RecordType.KEPT, {"name": "规格", "assignment_id": "a2",
                                               "member": "ann"})
        for bad in ({"name": "a\nb", "assignment_id": "a2", "member": "ann"},
                    {"name": "x", "assignment_id": "a2"},
                    {"name": "x", "assignment_id": "a2", "member": "ann", "text": "copied"}):
            with self.subTest(data=bad):
                with self.assertRaises(ProtocolError):
                    validate_record_data(RecordType.KEPT, bad)

    def test_project_record_kept_fields(self):
        base = {"project": ProjectIdentity("/p", None, "n").to_json(), "workdir": "/p",
                "full_runs": 5, "runs": [], "older": [], "skipped": []}
        ref = {"name": "spec", "run_id": "r1", "step": "a2", "at": "2026-12-10T01:02:03.000+00:00",
               "by": "dispatcher"}
        good = dict(base, kept=[dict(ref, member="ann", chars=3, sha256="0" * 64, text="abc",
                                     cut=False)],
                    kept_left_out=[dict(ref, by="user")], kept_limit=10, kept_chars=1500,
                    skipped=[{"file": "r0.jsonl", "reason": "gone", "kept": "old"}])
        validate_record_data(RecordType.PROJECT_RECORD, base)  # step 1 records stay valid
        validate_record_data(RecordType.PROJECT_RECORD, good)
        for change in ({"kept": [dict(good["kept"][0], sha256="xyz")]},
                       {"kept": [dict(good["kept"][0], by="someone")]},
                       {"kept_left_out": [dict(ref, at="yesterday")]},
                       {"kept": [dict(good["kept"][0], extra=1)]}):
            with self.subTest(change=change):
                with self.assertRaises(ProtocolError):
                    validate_record_data(RecordType.PROJECT_RECORD, dict(good, **change))


# ---------------------------------------------------------------------------
# The dispatcher keeps replies of its run


class DispatcherKeepTests(LoopTestCase):
    def setUp(self):
        super().setUp()
        self.members["cat"] = ScriptedMember(files=(), reply=SPEC)

    def test_a_finish_keeps_a_reply_by_reference(self):
        engine = self.start(assign("cat", brief="写规格"), dict(finish("好了"),
                                                              keep=[keep("a2", "规格")]))
        self.assertEqual(engine.advance(), "finished")
        kept = self.records(RecordType.KEPT)
        self.assertEqual([r.data for r in kept],
                         [{"name": "规格", "assignment_id": "a2", "member": "cat"}])
        self.assertEqual(kept[0].source.value, "dispatcher")
        # The decision comes first, then the kept record; no text is copied.
        types = [r.type for r in engine.records]
        self.assertEqual(types[types.index(RecordType.KEPT) - 1], RecordType.DECISION)
        self.assertNotIn(SPEC[:20], json.dumps(kept[0].data, ensure_ascii=False))
        self.assertEqual(engine.state.kept[0]["assignment_id"], "a2")
        self.assert_replays()

    def test_a_keep_stays_when_the_assign_is_refused_later(self):
        engine = self.start(assign("cat"), dict(assign("nobody"), keep=[keep("a2", "spec")]),
                            finish())
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual([r.data["name"] for r in self.records(RecordType.KEPT)], ["spec"])
        self.assertEqual([r.data["rule"] for r in self.records(RecordType.GUARD)],
                         ["unknown_member"])
        self.assert_replays()

    def test_an_ask_user_keeps_before_it_pauses(self):
        engine = self.start(assign("cat"), dict(ask(), keep=[keep("a2", "spec")]))
        self.assertEqual(engine.advance(), "waiting")
        types = [r.type for r in engine.records]
        self.assertEqual(types[-3:], [RecordType.DECISION, RecordType.KEPT, RecordType.PAUSED])
        self.assert_replays()

    def test_an_assign_keeps_and_the_same_keep_again_records_nothing(self):
        engine = self.start(assign("cat"), dict(assign("cat", brief="再看看"),
                                                keep=[keep("a2", "spec")]),
                            dict(finish(), keep=[keep("a2", "spec"), keep("a4", "second")]))
        self.assertEqual(engine.advance(), "finished")
        self.assertEqual([(r.data["name"], r.data["assignment_id"])
                          for r in self.records(RecordType.KEPT)],
                         [("spec", "a2"), ("second", "a4")])
        # The dispatcher sees what it kept, and how to attach it.
        self.assertIn('The reply of a2 by cat is kept as "spec" (attach it as "kept:spec")',
                      self.dispatcher.prompts[-1])

    def test_rejections_one_by_one(self):
        self.members["bob"] = ScriptedMember(files=(), fail=ErrorEvent(ErrorCategory.OTHER, "x"))
        self.members["ann"] = ScriptedMember(files=(), reply="  \n")
        for items, why in (
                ([keep("a2", "a\nb")], "must be one line"),
                ([keep("a2", "x" * 61)], "at most 60"),
                ([keep("a2", "Spec"), keep("a2", "spec")], "given twice"),
                ([keep("a2", f"n{i}") for i in range(11)], "at most 10 in one decision"),
                ([keep("a4", "x")], "a4 by 'bob' failed, so it has no final reply"),
                ([keep("a3", "x")], "a3 is a dispatcher turn")):
            with self.subTest(why=why):
                self.setUp()
                self.members["bob"] = ScriptedMember(
                    files=(), fail=ErrorEvent(ErrorCategory.OTHER, "x"))
                self.members["ann"] = ScriptedMember(files=(), reply="  \n")
                engine = self.start(assign("cat"), assign("bob", "read"), assign("ann"),
                                    dict(finish("x"), keep=items), finish("done"),
                                    max_rejections_in_a_row=5)
                self.assertEqual(engine.advance(), "finished")
                guards = [r for r in self.records(RecordType.GUARD) if r.data["rule"] == "keep"]
                self.assertEqual(len(guards), 1, self.guards())
                self.assertEqual(guards[0].data["outcome"], "reject")
                self.assertIn(why, guards[0].data["reason"])
                if why[1].isdigit():  # about a step
                    self.assertIn("(replies you can keep: a2, a6)", guards[0].data["reason"])
                self.assertEqual(guards[0].data["decision"]["keep"], items)
                # Nothing of the decision was recorded or kept; the dispatcher
                # was asked again and saw the rejected decision.
                self.assertEqual([r.data["decision"]["say"] for r in
                                  self.records(RecordType.DECISION)
                                  if r.data["decision"]["action"] == "finish"], ["done"])
                self.assertEqual(self.records(RecordType.KEPT), [])
                self.assertIn("Guard keep REJECTED your decision", self.dispatcher.prompts[-1])
                self.assertIn("The rejected decision (nothing of it was done)",
                              self.dispatcher.prompts[-1])
                self.assert_replays()

    def test_rejected_keeps_count_toward_the_anti_loop_pause(self):
        bad = dict(finish(), keep=[keep("a9", "x")])
        engine = self.start(assign("cat"), bad, bad, bad, max_rejections_in_a_row=3)
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(self.guards()[-1], ("anti_loop", "pause"))
        self.assert_replays()

    def test_check_keep_alone(self):
        engine = self.start(assign("cat"), finish())
        engine.advance()
        self.assertIsNone(check_keep(engine.state, decision_from_json(finish())))
        self.assertIsNone(check_keep(engine.state, decision_from_json(
            dict(finish(), keep=[keep("a2", "spec")]))))
        self.assertEqual(reply_problem(engine.state, "a1"), "a1 is a dispatcher turn, not a "
                                                            "member's work")
        engine.state.assignments["a2"].final = " \n "
        self.assertIn("a2 by 'cat' finished with an empty reply",
                      check_keep(engine.state, decision_from_json(
                          dict(finish(), keep=[keep("a2", "spec")]))).reason)
        engine.state.assignments["a2"].status = "running"
        self.assertIn("has not finished yet", reply_problem(engine.state, "a2"))

    def test_the_prompt_tells_the_dispatcher_about_keep(self):
        engine = self.start(finish())
        engine.advance()
        prompt = self.dispatcher.prompts[0]
        self.assertIn('Any of the three may also carry "keep"', prompt)
        self.assertIn('"kept:NAME"', prompt)
        self.assertIn('- "keep" may only name members\' assignments of this run', prompt)

    def test_the_prompt_says_keeping_is_the_dispatchers_own_job(self):
        # A member asked in its brief to "save it as X" answers that it cannot, and that
        # answer then becomes the kept text; the prompt says keeping is the dispatcher's.
        engine = self.start(finish())
        engine.advance()
        prompt = " ".join(self.dispatcher.prompts[0].split())
        field = prompt.index('Any of the three may also carry "keep"')
        rule = prompt.index('Keeping is your own job, done with "keep" in a decision after the '
                            'step has finished: never ask a member to keep, save or name its '
                            'reply, and do not mention keeping in its brief.')
        self.assertLess(field, rule)
        self.assertLess(rule, prompt.index("ask_user pauses the run once"))
        self.assertIn("Just ask it for the content, and say that the reply should stand on its "
                      "own, since it may be reused.", prompt)

    def test_describe_record(self):
        engine = self.start(assign("cat"), dict(finish("好了"), keep=[keep("a2", "规格")]))
        engine.advance()
        kept = self.records(RecordType.KEPT)[0]
        self.assertEqual(describe_record(kept, engine.state)["what"], 'kept a2 by cat as "规格"')
        decision = self.records(RecordType.DECISION)[-1]
        what = describe_record(decision, engine.state)["what"]
        self.assertIn('finish; keep a2 as "规格"', what)


class InRunAttachTests(LoopTestCase):
    """A reply kept earlier in a run can be attached by name later in it."""

    def setUp(self):
        super().setUp()
        self.members["cat"] = ScriptedMember(files=(), reply=SPEC)

    def test_attach_by_name_in_the_same_run(self):
        engine = self.start(assign("cat"), dict(assign("ann", "read", attach=["kept:规格"]),
                                                keep=[keep("a2", "规格")]),
                            finish(), max_rejections_in_a_row=5)
        engine.advance()
        brief = self.members["ann"].turns[0].brief
        self.assertIn("----- start of kept:规格 -----\n" + final(SPEC) + "\n----- end", brief)
        self.assertIn('the reply of a2 by Cat (cat) in this run, kept as "规格"', brief)
        self.assert_replays()

    def test_names_compare_without_case_and_once(self):
        engine = self.start(assign("cat"), dict(assign("ann", "read", attach=["kept:SPEC"]),
                                                keep=[keep("a2", "spec")]),
                            assign("ann", "read", attach=["kept:spec", "kept:Spec"]),
                            assign("ann", "read", attach=["kept:nothing"]),
                            assign("ann", "read", attach=["a9"]),
                            finish(), max_rejections_in_a_row=5)
        engine.advance()
        reasons = [r.data["reason"] for r in self.records(RecordType.GUARD)
                   if r.data["rule"] == "attach"]
        self.assertEqual(len(reasons), 3, self.guards())
        self.assertIn("'kept:Spec' is listed more than once", reasons[0])
        self.assertIn("there is no kept reply named 'nothing' (kept replies you can attach: "
                      "kept:spec)", reasons[1])
        self.assertIn("kept replies: kept:spec", reasons[2])
        self.assertIn(SPEC, self.members["ann"].turns[0].brief)

    def test_kept_text_counts_toward_the_attach_limit(self):
        self.members["cat"].reply = LONG
        engine = self.start(assign("cat"), dict(assign("ann", "read", attach=["kept:d"]),
                                                keep=[keep("a2", "d")]),
                            finish(), max_attach_chars=1000, max_rejections_in_a_row=5)
        engine.advance()
        reason = [r.data["reason"] for r in self.records(RecordType.GUARD)][0]
        self.assertIn("kept:d: 3612", reason)
        self.assertEqual(self.members["ann"].turns, [])


# ---------------------------------------------------------------------------
# Later runs see the project's kept replies


class RecordCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.engines = {}

    def task(self, run_id, *replies, reply=SPEC, kept_limit=10, kept_chars=1500,
             member_reply=None):
        self.dispatcher = ScriptedDispatcher(list(replies))
        self.cat = ScriptedMember(files=(), reply=reply)
        self.ann = ScriptedMember(files=(), reply=member_reply or "ann's reply")
        adapters = {"lead-tool": self.dispatcher, "ann-tool": self.ann,
                    "bob-tool": ScriptedMember(files=()), "cat-tool": self.cat}
        engine = Engine.start(self.runs_dir, "做点什么", team(max_rejections_in_a_row=5),
                              adapters, self.workdir, run_id=run_id, fsync=False,
                              kept_limit=kept_limit, kept_chars=kept_chars,
                              workspace=NoSnapshots())
        self.engines[run_id] = engine
        return engine

    def keeping_run(self, run_id, name, reply=SPEC):
        engine = self.task(run_id, assign("cat"), dict(finish("ok"), keep=[keep("a2", name)]),
                           reply=reply)
        self.assertEqual(engine.advance(), "finished")
        return engine

    def record(self, **kwargs):
        return build_record(self.runs_dir, identify(self.workdir, create=False), **kwargs)

    def log_bytes(self):
        out = {}
        for name in sorted(os.listdir(self.runs_dir)):
            with open(os.path.join(self.runs_dir, name), "rb") as f:
                out[name] = f.read()
        return out


class RecordTests(RecordCase):
    def test_a_later_run_is_given_the_kept_reply(self):
        self.keeping_run("r1", "规格")
        engine = self.task("r2", finish())
        engine.advance()
        record = engine.state.project_record
        k = record["kept"][0]
        self.assertEqual({key: k[key] for key in ("name", "run_id", "step", "member", "by", "cut",
                                                   "text", "chars")},
                         {"name": "规格", "run_id": "r1", "step": "a2", "member": "cat",
                          "by": "dispatcher", "cut": False, "text": final(SPEC),
                          "chars": len(final(SPEC))})
        self.assertEqual((record["kept_limit"], record["kept_chars"]), (10, 1500))
        prompt = self.dispatcher.prompts[0]
        self.assertIn("### Kept replies", prompt)
        self.assertIn("where a kept reply and the code disagree, trust the code", prompt)
        self.assertIn('"规格": a2 by cat in run r1, kept by a dispatcher on ', prompt)
        self.assertIn(SPEC, prompt)
        self.assertIn("1 kept reply(ies) given to the dispatcher", summary(record))

    def test_runs_without_kept_replies_keep_the_step_one_record(self):
        e = self.task("r1", assign("cat"), finish())
        e.advance()
        record = self.record()
        self.assertFalse({"kept", "kept_left_out", "kept_limit", "kept_chars"} & set(record))
        self.assertIsNone(kept_section(record))
        self.assertNotIn("Kept replies", prompt_section(record))
        self.assertNotIn("kept", summary(record))
        self.assertNotIn("Kept replies", markdown(record, self.runs_dir, "2026-12-10T00:00:00"))

    def test_the_same_name_later_wins(self):
        self.keeping_run("r1", "spec", reply="first")
        self.keeping_run("r2", "SPEC", reply="second")
        record = self.record()
        self.assertEqual([(k["name"], k["run_id"], k["text"]) for k in record["kept"]],
                         [("SPEC", "r2", final("second"))])

    def test_at_most_the_limit_newest_first_and_the_rest_left_out(self):
        for i in range(1, 5):
            self.keeping_run(f"r{i}", f"n{i}", reply=f"reply {i}")
        record = self.record(kept_limit=2)
        self.assertEqual([k["name"] for k in record["kept"]], ["n4", "n3"])
        self.assertEqual([k["name"] for k in record["kept_left_out"]], ["n2", "n1"])
        text = prompt_section(record)
        self.assertIn("Older kept replies left out (at most 2 are given to you; these cannot be "
                      'attached in this run): "n2"', text)
        self.assertNotIn("reply 1", text)
        # A limit of 0 gives none and names all of them.
        record = self.record(kept_limit=0)
        self.assertEqual(record["kept"], [])
        self.assertEqual(len(record["kept_left_out"]), 4)

    def test_long_replies_are_shortened_with_a_note(self):
        self.keeping_run("r1", "design", reply=LONG)
        record = self.record(kept_chars=1500)
        k = record["kept"][0]
        self.assertTrue(k["cut"])
        self.assertEqual((len(k["text"]), k["chars"]), (1500, 3612))
        text = prompt_section(record)
        self.assertIn('(3612 characters; only the first 1500 are shown to you; attach '
                      '"kept:design" to give a member the full text)', text)
        self.assertIn("[... shortened ...]", text)
        # The Markdown export and --all show it in full.
        full = self.record(all_full=True)
        self.assertTrue(full["kept"][0]["text"] == final(LONG) and not full["kept"][0]["cut"])
        self.assertTrue(LONG[:3000] in markdown(full, self.runs_dir, "2026-12-10T00:00:00"))

    def test_a_kept_reply_whose_log_is_gone_or_unreadable_is_skipped(self):
        self.keeping_run("r1", "gone")
        self.keeping_run("r2", "broken", reply="r2 reply")
        self.keeping_run("r3", "fine", reply="r3 reply")
        # The user kept a step of r1 too; then r1's log is removed and r2's
        # log is cut so it no longer replays.
        keep_reply(self.runs_dir, "r1", "a2", "mine")
        os.remove(os.path.join(self.runs_dir, "r1.jsonl"))
        cut_log(os.path.join(self.runs_dir, "r2.jsonl"))
        record = self.record()
        self.assertEqual([k["name"] for k in record["kept"]], ["fine"])
        skipped = {s.get("kept"): s for s in record["skipped"] if s.get("kept")}
        # The dispatcher's keep in r1 went with r1's log; the user's keep of
        # r1 and the keep in the cut log r2 are named.
        self.assertEqual(set(skipped), {"mine", "broken"})
        self.assertIn("the log of run r1 is gone", skipped["mine"]["reason"])
        self.assertIn("the log of run r2 cannot be read", skipped["broken"]["reason"])
        self.assertIn("Kept replies that could not be read (skipped)", prompt_section(record))

    def test_a_kept_reply_whose_log_cannot_be_replayed_is_skipped(self):
        self.keeping_run("r1", "spec")
        self.keeping_run("r2", "other", reply="r2 reply")
        cut_log(os.path.join(self.runs_dir, "r1.jsonl"))
        record = self.record()
        self.assertEqual([k["name"] for k in record["kept"]], ["other"])
        skipped = [s for s in record["skipped"] if s.get("kept") == "spec"]
        self.assertEqual(len(skipped), 1, record["skipped"])
        self.assertEqual(skipped[0]["file"], "r1.jsonl")
        self.assertIn("the log of run r1 cannot be read", skipped[0]["reason"])

    def test_resume_gives_the_same_record(self):
        self.keeping_run("r1", "spec")
        engine = self.task("r2", ask())
        self.assertEqual(engine.advance(), "waiting")
        first = dict(engine.state.project_record)
        # Things change between the start and the resume.
        remove_kept(self.runs_dir, identify(self.workdir, create=False), "spec")
        self.keeping_run("r3", "new", reply="later")
        resumed = Engine.resume(engine.log.path, {"lead-tool": self.dispatcher,
                                                  "ann-tool": self.ann, "cat-tool": self.cat,
                                                  "bob-tool": ScriptedMember(files=())},
                                fsync=False, workspace=NoSnapshots())
        self.assertEqual(resumed.state.project_record, first)
        prompt = dispatcher_prompt(resumed.config, resumed.state, resumed.records,
                                   resumed.ctx.levels)
        self.assertIn('"spec": a2 by cat in run r1', prompt)
        self.assertNotIn('"new"', prompt)

    def test_attach_a_kept_reply_of_an_earlier_run_gives_the_full_text(self):
        self.keeping_run("r1", "design", reply=LONG)
        engine = self.task("r2", assign("ann", "read", attach=["kept:Design"]), finish(),
                           kept_chars=200)
        self.assertEqual(engine.advance(), "finished")
        self.assertTrue(engine.state.project_record["kept"][0]["cut"])
        brief = self.ann.turns[0].brief
        self.assertTrue("----- start of kept:Design -----\n" + final(LONG) + "\n----- end"
                        in brief)
        self.assertIn('the reply of a2 by Cat (cat) in an earlier run (r1), kept as "design" '
                      "on 20", brief)
        self.assertIn("it may be out of date, the code in the project is what counts", brief)
        # The project record itself is never given to a member.
        self.assertNotIn("Kept replies", brief)
        self.assertNotIn("Project record", brief)

    def test_attach_refused_when_left_out_gone_or_changed(self):
        self.keeping_run("r1", "old", reply="old reply")
        self.keeping_run("r2", "new", reply="new reply")
        engine = self.task("r3", assign("ann", "read", attach=["kept:old"]),
                           assign("ann", "read", attach=["kept:new"]), finish(), kept_limit=1)
        # r2's log changes after r3 started: the text is not what r3 was given.
        path = os.path.join(self.runs_dir, "r2.jsonl")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text.replace("new reply", "NEW REPLY"))
        engine.advance()
        reasons = [r.data["reason"] for r in engine.records if r.type == RecordType.GUARD
                   and r.data["rule"] == "attach"]
        self.assertIn("was over the limit of kept replies given to this run", reasons[0])
        self.assertIn("is not the text this run was given", reasons[1])
        os.remove(path)
        # With r2's log gone, the next run is given the older one instead.
        engine2 = self.task("r4", finish(), kept_limit=1)
        engine2.advance()
        self.assertEqual([k["name"] for k in engine2.state.project_record["kept"]], ["old"])

    def test_attach_refused_when_the_log_is_gone_after_the_start(self):
        self.keeping_run("r1", "spec")
        engine = self.task("r2", assign("ann", "read", attach=["kept:spec"]), finish())
        os.remove(os.path.join(self.runs_dir, "r1.jsonl"))
        engine.advance()
        reasons = [r.data["reason"] for r in engine.records if r.type == RecordType.GUARD]
        self.assertIn("the kept reply 'spec' (run r1, a2) cannot be read now: the log of run r1 "
                      "is gone", reasons[0])

    def test_other_projects_do_not_see_it(self):
        self.keeping_run("r1", "spec")
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        record = build_record(self.runs_dir, identify(other, create=False))
        self.assertNotIn("kept", record)

    def test_secrets_in_a_kept_reply_are_filtered(self):
        with mock.patch.dict(os.environ, {"DEMO_API_KEY": "abcd1234efgh5678"}):
            self.keeping_run("r1", "spec", reply="the key is abcd1234efgh5678")
            record = self.record()
        self.assertIn("[redacted]", record["kept"][0]["text"])
        self.assertNotIn("abcd1234efgh5678", json.dumps(record))

    def test_the_log_is_scanned_cheaply_and_cached(self):
        self.keeping_run("r1", "spec")
        path = os.path.join(self.runs_dir, "r1.jsonl")
        found = log_keeps(path, "r1")
        self.assertEqual([(k.name, k.step, k.member) for k in found], [("spec", "a2", "cat")])
        with mock.patch("builtins.open", side_effect=AssertionError("read again")):
            self.assertEqual(len(log_keeps(path, "r1")), 1)
        self.assertEqual(log_keeps(os.path.join(self.runs_dir, "none.jsonl"), "none"), [])


# ---------------------------------------------------------------------------
# The user keeps and removes (kept.json)


class StoreTests(RecordCase):
    def setUp(self):
        super().setUp()
        self.identity = identify(self.workdir, create=False)
        e = self.task("r1", assign("cat"), assign("ann"), finish())
        self.assertEqual(e.advance(), "finished")

    @property
    def path(self):
        return kept_file(self.runs_dir)

    def file_json(self):
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def test_keeping_an_ended_runs_reply_writes_only_the_file(self):
        self.assertEqual(self.path, os.path.join(self.tmp, KEPT_FILE))
        logs = self.log_bytes()
        result = keep_reply(self.runs_dir, "r1", "a2", "  规格 ")
        self.assertEqual(result["kept"], {"name": "规格", "run_id": "r1", "step": "a2",
                                          "member": "cat"})
        self.assertEqual(self.log_bytes(), logs)
        data = self.file_json()
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["removed"], [])
        entry = data["kept"][0]
        self.assertEqual({k: entry[k] for k in ("name", "run_id", "step", "project_id")},
                         {"name": "规格", "run_id": "r1", "step": "a2", "project_id": None})
        self.assertEqual(entry["workdir"], os.path.realpath(self.workdir))
        listing = kept_list(self.runs_dir, self.identity)
        self.assertEqual([(k["name"], k["by"], k["member"], k["over_limit"]) for k in
                          listing["kept"]], [("规格", "user", "cat", False)])
        self.assertTrue(listing["kept"][0]["preview"].startswith("规格：\n1."))
        full = kept_full_text(self.runs_dir, self.identity, "r1", "a2")
        self.assertEqual(full["text"], final(SPEC))
        # A later run is given it, labelled as kept by the user.
        e = self.task("r2", finish())
        e.advance()
        self.assertEqual(e.state.project_record["kept"][0]["by"], "user")
        self.assertIn("kept by the user", self.dispatcher.prompts[0])
        self.assertEqual([n for n in os.listdir(self.tmp) if n.endswith(".tmp")], [])

    def test_keep_refusals(self):
        for args, code in ((("r1", "a1", "x"), "not_keepable"), (("r1", "a9", "x"), "not_keepable"),
                           (("r1", "a2", ""), "bad_name"), (("r1", "a2", "a\nb"), "bad_name"),
                           (("r1", "a2", 5), "bad_request"), (("nope", "a2", "x"), "no_run"),
                           (("../x", "a2", "x"), "no_run")):
            with self.subTest(args=args):
                with self.assertRaises(Refused) as cm:
                    keep_reply(self.runs_dir, *args)
                self.assertEqual(cm.exception.code, code)
        self.assertFalse(os.path.exists(self.path))

    def test_a_name_in_use_needs_replace(self):
        keep_reply(self.runs_dir, "r1", "a2", "spec")
        self.assertTrue(keep_reply(self.runs_dir, "r1", "a2", "spec")["unchanged"])
        with self.assertRaises(Refused) as cm:
            keep_reply(self.runs_dir, "r1", "a4", "SPEC")
        self.assertEqual(cm.exception.code, "name_used")
        self.assertEqual(cm.exception.extra["kept"]["step"], "a2")
        result = keep_reply(self.runs_dir, "r1", "a4", "SPEC", replace=True)
        self.assertEqual(result["replaced"]["step"], "a2")
        self.assertEqual([(k["name"], k["step"]) for k in
                          kept_list(self.runs_dir, self.identity)["kept"]], [("SPEC", "a4")])
        # The same step under another case of its name is a rename, not a clash.
        keep_reply(self.runs_dir, "r1", "a4", "spec")
        self.assertEqual([k["name"] for k in kept_list(self.runs_dir, self.identity)["kept"]],
                         ["spec"])

    def test_a_removal_hides_a_dispatchers_keep_until_a_later_keep(self):
        self.keeping_run("r2", "spec")
        self.assertEqual(len(kept_list(self.runs_dir, self.identity)["kept"]), 1)
        logs = self.log_bytes()
        with self.assertRaises(Refused) as cm:
            remove_kept(self.runs_dir, self.identity, "spec", expect=("r1", "a2"))
        self.assertEqual(cm.exception.code, "changed")
        removed = remove_kept(self.runs_dir, self.identity, "Spec", expect=("r2", "a2"))
        self.assertEqual(removed["removed"]["run_id"], "r2")
        self.assertEqual(self.log_bytes(), logs)  # no run log is written
        self.assertEqual(kept_list(self.runs_dir, self.identity)["kept"], [])
        self.assertNotIn("kept", self.record())
        with self.assertRaises(Refused) as cm:
            remove_kept(self.runs_dir, self.identity, "spec")
        self.assertEqual(cm.exception.code, "no_kept")
        # A later dispatcher keep under the name shows again.
        self.keeping_run("r3", "spec", reply="again")
        self.assertEqual([k["run_id"] for k in kept_list(self.runs_dir, self.identity)["kept"]],
                         ["r3"])
        # And a later user keep too, after another removal.
        remove_kept(self.runs_dir, self.identity, "spec")
        keep_reply(self.runs_dir, "r1", "a2", "spec")
        self.assertEqual([(k["run_id"], k["by"]) for k in
                          kept_list(self.runs_dir, self.identity)["kept"]], [("r1", "user")])

    def test_the_list_marks_what_is_over_the_limit_and_what_cannot_be_read(self):
        for i in range(2, 5):
            self.keeping_run(f"r{i}", f"n{i}", reply=f"reply {i}")
        cut_log(os.path.join(self.runs_dir, "r3.jsonl"))
        listing = kept_list(self.runs_dir, self.identity, limit=1)
        rows = [(k["name"], k["over_limit"], bool(k.get("problem"))) for k in listing["kept"]]
        self.assertEqual(rows, [("n4", False, False), ("n3", False, True), ("n2", True, False)])

    def test_entries_of_runs_whose_log_is_gone_stay_with_their_project(self):
        keep_reply(self.runs_dir, "r1", "a2", "spec")
        os.remove(os.path.join(self.runs_dir, "r1.jsonl"))
        record = self.record()
        self.assertEqual(record["kept"], [])
        self.assertEqual([s["kept"] for s in record["skipped"] if s.get("kept")], ["spec"])
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.assertNotIn("kept", build_record(self.runs_dir, identify(other, create=False)))
        # It can still be removed (it is named in the list, unreadable).
        self.assertTrue(kept_list(self.runs_dir, self.identity)["kept"][0]["problem"])
        remove_kept(self.runs_dir, self.identity, "spec")
        self.assertNotIn("kept", self.record())

    def test_a_broken_file_is_reported_and_never_written_over(self):
        keep_reply(self.runs_dir, "r1", "a2", "spec")
        good = self.file_json()
        broken = [b"{not json", b"[]", json.dumps({"version": 2, "kept": []}).encode(),
                  json.dumps(dict(good, extra=1)).encode(),
                  json.dumps(dict(good, kept=[dict(good["kept"][0], name="a\nb")])).encode(),
                  json.dumps(dict(good, kept=[dict(good["kept"][0], at="soon")])).encode(),
                  json.dumps(dict(good, kept=[dict(good["kept"][0], workdir="rel")])).encode(),
                  b"\xff\xfe"]
        for raw in broken:
            with self.subTest(raw=raw[:40]):
                with open(self.path, "wb") as f:
                    f.write(raw)
                listing = kept_list(self.runs_dir, self.identity)
                self.assertFalse(listing["ok"])
                self.assertTrue(listing["error"])
                for change in (lambda: keep_reply(self.runs_dir, "r1", "a4", "x"),
                               lambda: remove_kept(self.runs_dir, self.identity, "spec")):
                    with self.assertRaises(Refused) as cm:
                        change()
                    self.assertEqual(cm.exception.code, "kept_unreadable")
                    self.assertIn("It was left as it is", str(cm.exception))
                with open(self.path, "rb") as f:
                    self.assertEqual(f.read(), raw)
                record = self.record()
                self.assertNotIn("kept", record)
                self.assertEqual([s["file"] for s in record["skipped"]], [KEPT_FILE])
        os.remove(self.path)
        keep_reply(self.runs_dir, "r1", "a4", "x")

    def test_another_process_changing_the_file_is_waited_for(self):
        lock = RunLock(self.runs_dir, kept_mod.LOCK_NAME)
        self.assertTrue(lock.acquire())
        if lock.unsupported:
            lock.release()
            self.skipTest(f"no file locks here: {lock.unsupported}")
        try:
            with mock.patch.object(kept_mod, "LOCK_WAIT", 0.3):
                with self.assertRaises(Refused) as cm:
                    keep_reply(self.runs_dir, "r1", "a2", "spec")
                self.assertEqual(cm.exception.code, "busy")
            self.assertFalse(os.path.exists(self.path))
        finally:
            lock.release()
        keep_reply(self.runs_dir, "r1", "a2", "spec")

    def test_changes_from_several_threads_are_all_kept(self):
        errors = []

        def work(i):
            try:
                keep_reply(self.runs_dir, "r1", "a2" if i % 2 else "a4", f"name {i}")
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(e["name"] for e in self.file_json()["kept"]),
                         [f"name {i}" for i in range(8)])

    def test_store_read_and_unknown_file(self):
        data, problem = KeptStore(self.runs_dir).read()
        self.assertEqual((data.kept, data.removed, problem), ([], [], None))
        os.makedirs(self.path)
        data, problem = KeptStore(self.runs_dir).read()
        self.assertIsNone(data)
        self.assertIn("cannot read it", problem)


# ---------------------------------------------------------------------------
# Settings and the command line


class SettingsTests(unittest.TestCase):
    def base(self, **extra):
        out = {"version": 1, "dispatcher": "lead", "members": [
            {"id": "lead", "adapter": "claude-cli", "ceiling": "read", "billing": "subscription"}]}
        out.update(extra)
        return out

    def test_defaults_and_checks(self):
        s = Settings.from_json(self.base())
        self.assertEqual((s.project_record_kept, s.project_record_kept_chars), (10, 1500))
        self.assertEqual(s.to_json()["project_record_kept"], 10)
        s = Settings.from_json(self.base(project_record_kept=0, project_record_kept_chars=200))
        self.assertEqual((s.project_record_kept, s.project_record_kept_chars), (0, 200))
        for bad in ({"project_record_kept": -1}, {"project_record_kept_chars": 199},
                    {"project_record_kept": "10"}):
            with self.subTest(bad=bad):
                with self.assertRaises(ProtocolError):
                    Settings.from_json(self.base(**bad))


class CliTests(RecordCase):
    def setUp(self):
        super().setUp()
        self.home = self.tmp  # runs_dir(home) is tmp/runs
        e = self.task("r1", assign("cat"), dict(finish(), keep=[keep("a2", "规格")]))
        e.advance()

    def cli(self, *argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"CREWDESK_HOME": self.home}):
            code = cli.main(["--home", self.home, *argv], out=out)
        return code, out.getvalue()

    def test_list_show_keep_and_remove(self):
        code, text = self.cli("record", "--project", self.workdir, "--kept")
        self.assertEqual(code, 0, text)
        self.assertIn("- 规格: a2 by cat in run r1, kept by a dispatcher on ", text)
        self.assertIn("规格：", text)
        code, text = self.cli("record", "--project", self.workdir, "--show-kept", "规格")
        self.assertEqual(code, 0, text)
        self.assertIn(SPEC, text)
        code, text = self.cli("record", "--keep", "r1", "a2", "copy")
        self.assertEqual(code, 0, text)
        self.assertIn("Kept a2 of run r1 (by cat) as 'copy'", text)
        code, text = self.cli("record", "--keep", "r1", "a1", "x")
        self.assertEqual(code, 2, text)
        self.assertIn("a dispatcher turn", text)
        code, text = self.cli("record", "--project", self.workdir, "--remove-kept", "规格")
        self.assertEqual(code, 0, text)
        self.assertIn("No longer keeping '规格'", text)
        code, text = self.cli("record", "--project", self.workdir, "--kept")
        self.assertNotIn("规格:", text)
        self.assertIn("- copy:", text)
        code, text = self.cli("record", "--project", self.workdir)
        self.assertIn("### Kept replies", text)
        code, text = self.cli("record", "--project", self.workdir, "--show-kept", "nothing")
        self.assertEqual(code, 2)

    def test_options_that_do_not_go_together(self):
        for argv in (("--kept", "--all"), ("--kept", "--remove-kept", "x"),
                     ("--replace",), ("--keep", "r1", "a2", "x", "--project", self.workdir),
                     ("--kept", "--markdown")):
            with self.subTest(argv=argv):
                code, _ = self.cli("record", *argv)
                self.assertEqual(code, 2)

    def test_a_broken_file_is_named(self):
        with open(kept_file(self.runs_dir), "w", encoding="utf-8") as f:
            f.write("{")
        code, text = self.cli("record", "--project", self.workdir, "--kept")
        self.assertEqual(code, 2)
        self.assertIn("cannot be used", text)
        code, text = self.cli("record", "--keep", "r1", "a2", "x")
        self.assertEqual(code, 2)
        self.assertIn("It was left as it is", text)


if __name__ == "__main__":
    unittest.main()
