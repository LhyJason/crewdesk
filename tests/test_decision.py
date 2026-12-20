"""Reading the decision at the end of the dispatcher's reply."""

import json
import unittest

from crewdesk.engine.decision import DecisionError, extract_decision
from crewdesk.engine.modes import parse_split, parse_verdict
from crewdesk.protocol import AskUserDecision, AssignDecision, FinishDecision, Level
from loop_support import team


class ExtractDecisionTests(unittest.TestCase):
    def test_fenced_block_at_the_end(self):
        reply = ('Ann should plan first.\n\n```json\n{"action": "assign", "to": "ann", '
                 '"brief": "plan it", "level": "read", "role": "plan"}\n```\n')
        decision = extract_decision(reply)
        self.assertIsInstance(decision, AssignDecision)
        self.assertEqual((decision.to, decision.level, decision.role),
                         ("ann", Level.READ, "plan"))

    def test_fence_without_language_tag(self):
        decision = extract_decision('ok\n```\n{"action": "finish", "say": "done"}\n```')
        self.assertIsInstance(decision, FinishDecision)

    def test_bare_object_at_the_end_with_nested_values(self):
        reply = ('Thinking about {braces} in prose.\n{"action": "ask_user", "question": '
                 '"英文还是中文？", "options": ["英文", "中文"], "why": "user decides"}')
        decision = extract_decision(reply)
        self.assertIsInstance(decision, AskUserDecision)
        self.assertEqual(decision.questions[0].options, ("英文", "中文"))

    def test_only_the_last_block_counts(self):
        reply = ('Earlier: ```json\n{"action": "finish", "say": "x"}\n```\nActually:\n'
                 '```json\n{"action": "assign", "to": "bob", "brief": "b", "level": "chat"}\n```')
        self.assertIsInstance(extract_decision(reply), AssignDecision)

    def test_malformed_replies(self):
        cases = {
            "empty": ("", "the reply is empty"),
            "prose only": ("I will ask Ann.", "does not end with a JSON object"),
            "text after json": ('{"action": "finish", "say": "x"}\nDone!',
                                "does not end with a JSON object"),
            "broken json": ('```json\n{"action": "finish", "say": }\n```', "not valid JSON"),
            "array": ("```json\n[1, 2]\n```", "must be a JSON object"),
            "unknown action": ('{"action": "delegate", "say": "x"}', "expected one of assign"),
            "unknown field": ('{"action": "finish", "say": "x", "mood": "happy"}',
                              "unknown field(s): mood"),
            "missing brief": ('{"action": "assign", "to": "ann", "level": "read"}',
                              "decision.brief: required"),
            "bad level": ('{"action": "assign", "to": "ann", "brief": "b", "level": "root"}',
                          "expected one of chat, read, edit, run"),
            "finish without report": ('{"action": "finish"}', "decision.say: required"),
            "unbalanced": ("text }", "no complete JSON object"),
            "unclosed fence": ("just ```", "no code block was opened"),
        }
        for name, (reply, message) in cases.items():
            with self.subTest(name):
                with self.assertRaises(DecisionError) as ctx:
                    extract_decision(reply)
                self.assertIn(message, str(ctx.exception))


# A brief like one seen in a real run (2026-12-08): it talks about a
# code block in README.md, so it has three backticks inside a JSON string.
README_BRIEF = ("In README.md there is a ```text code block. Add one example:\n\n"
                "$ printf 'x\\n' | python3 wc.py\n1 x\n\nthen close it with ``` as before.")


def fenced(obj, tag="json", indent=None) -> str:
    return f"```{tag}\n{json.dumps(obj, ensure_ascii=False, indent=indent)}\n```"


class BackticksInsideTheDecisionTests(unittest.TestCase):
    """Three backticks inside a JSON string do not end the code block."""

    def test_brief_with_a_code_block_and_a_lone_fence(self):
        reply = ('The decision is plain text at the end of the reply, not a tool call.\n\n'
                 '```json\n{"action": "assign", "say": "step 2", "to": "dsh", "role": "write", '
                 '"level": "edit", "brief": "In README.md there is a ```text code block. Add '
                 "one example:\\n\\n$ printf 'x\\\\n' | python3 wc.py\\n1 x\\n\\nthen close it "
                 'with ``` as before."}\n```\n')
        decision = extract_decision(reply)
        self.assertIsInstance(decision, AssignDecision)
        self.assertEqual((decision.to, decision.level), ("dsh", Level.EDIT))
        self.assertEqual(decision.brief, README_BRIEF)

    def test_fence_shapes(self):
        def obj(brief=README_BRIEF):
            return {"action": "assign", "say": "s", "to": "ann", "level": "edit",
                    "brief": brief}

        cases = {
            "json tag": (fenced(obj()), README_BRIEF),
            "no tag": (fenced(obj(), tag=""), README_BRIEF),
            "jsonc tag": (fenced(obj(), tag="JSONC"), README_BRIEF),
            "pretty printed": (fenced(obj(), indent=2), README_BRIEF),
            "trailing whitespace": ("ok\n" + fenced(obj()) + "\n\n  ", README_BRIEF),
            "one line": ("ok ```" + json.dumps(obj()) + "```", README_BRIEF),
            "brief ends with a fence": (fenced(obj("close it with ```")), "close it with ```"),
            "brief starts with a fence": (fenced(obj("```text\nx\n```")), "```text\nx\n```"),
            "brief holds a json block": (fenced(obj('```json\n{"a": 1}\n```')),
                                         '```json\n{"a": 1}\n```'),
        }
        for name, (reply, brief) in cases.items():
            with self.subTest(name):
                decision = extract_decision(reply)
                self.assertIsInstance(decision, AssignDecision)
                self.assertEqual(decision.brief, brief)

    def test_earlier_blocks_in_the_reply(self):
        reply = ("I looked at the change:\n\n```diff\n- old line\n+ new line\n```\n\n"
                 "and the test:\n\n```python\nassert wc('x') == 1\n```\n\n"
                 "Earlier I thought of this, but no:\n"
                 + fenced({"action": "finish", "say": "done ```"})
                 + "\n\nSo:\n\n" + fenced({"action": "assign", "say": "s", "to": "bob",
                                          "level": "edit", "brief": README_BRIEF}))
        decision = extract_decision(reply)
        self.assertIsInstance(decision, AssignDecision)
        self.assertEqual((decision.to, decision.brief), ("bob", README_BRIEF))

    def test_a_long_decision_without_backticks_still_reads(self):
        # The nearest fence is always tried, however long the block is.
        brief = "x" * 30000
        decision = extract_decision(fenced({"action": "assign", "say": "s", "to": "ann",
                                            "level": "read", "brief": brief}))
        self.assertEqual(decision.brief, brief)

    def test_verdict_with_backticks(self):
        say = "Both sides agree the ```text block in README.md stays; close it with ```."
        reply = ("Pro said:\n```diff\n+ x\n```\nMy verdict:\n\n"
                 + fenced({"action": "verdict", "say": say, "questions": [
                     {"question": "Keep the ```text tag?", "options": ["yes", "no"]}]}))
        verdict, questions = parse_verdict(reply)
        self.assertEqual(verdict, say)
        self.assertEqual(questions[0]["question"], "Keep the ```text tag?")

    def test_split_with_backticks(self):
        config = team()
        levels = {m.id: tuple(Level) for m in config.members}
        reply = "Two parts:\n\n" + fenced({
            "action": "split", "say": "README ```text block, then tests",
            "parts": [{"to": "ann", "part": README_BRIEF},
                      {"to": "bob", "part": "test the example; it ends with ```"}]}, indent=2)
        kind, parts, say = parse_split(reply, config, levels)
        self.assertEqual((kind, say), ("split", "README ```text block, then tests"))
        self.assertEqual([p["member"] for p in parts], ["ann", "bob"])
        self.assertEqual(parts[0]["text"], README_BRIEF)

    def test_malformed_replies_with_backticks(self):
        cases = {
            "broken json": ('```json\n{"action": "finish", "say": "see the ```text block", }\n```',
                            "not valid JSON: Expecting property name"),
            "text after the object in the block": (
                '```json\n{"action": "finish", "say": "a ``` b"}\nDone.\n```',
                "not valid JSON: Extra data"),
            "no opening fence": ('Here: {"action": "finish", "say": "a ```text b"}\n```',
                                 "not valid JSON"),
            "text after the block": (fenced({"action": "finish", "say": "a ``` b"}) + "\nDone.",
                                     "does not end with a JSON object"),
            "an array": ('```json\n["```", 1]\n```', "must be a JSON object"),
            "a stray fence after a good block": (
                fenced({"action": "finish", "say": "x ```"}) + "\nmore text\n```",
                "not valid JSON"),
            "only backticks": ("``````", "not valid JSON"),
            "unknown field": (fenced({"action": "finish", "say": "```", "mood": "```"}),
                              "unknown field(s): mood"),
        }
        for name, (reply, message) in cases.items():
            with self.subTest(name):
                with self.assertRaises(DecisionError) as ctx:
                    extract_decision(reply)
                self.assertIn(message, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
