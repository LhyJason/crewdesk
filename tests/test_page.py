"""The page's own text and small decisions: both languages have
the same keys, the split card names its boxes, every form control app.js makes
has an accessible name, and a guard that pauses the run is explained the same
way on its guard line, its pause line and the card.

The page's JavaScript (logic.js) is run with Node.js when it is installed
(the tests that need it are skipped otherwise); everything else reads the
web files as text, like the other tests of the web files."""

import json
import os
import re
import shutil
import subprocess
import unittest

from crewdesk import server
from crewdesk.protocol import Billing, Level, Member
from loop_support import LoopTestCase, assign, finish, team

WEB = os.path.join(os.path.dirname(server.__file__), "web")
NODE = shutil.which("node")


def web_text(name: str) -> str:
    with open(os.path.join(WEB, name), encoding="utf-8") as f:
        return f.read()


def text_keys():
    """The keys of each language of i18n.js, in order: {"zh": [...], "en": [...]}."""
    out = {}
    lang = None
    for line in web_text("i18n.js").splitlines():
        m = re.match(r"^  (\w+): \{$", line)
        if m:
            lang = m.group(1)
            out[lang] = []
            continue
        if line == "  },":
            lang = None
            continue
        m = re.match(r"^    (\w+):", line)
        if lang and m:
            out[lang].append(m.group(1))
    return out


def text_of(lang: str, key: str) -> str:
    """One string of i18n.js (a plain one-line string)."""
    block = web_text("i18n.js").split("\n  " + lang + ": {\n", 1)[1].split("\n  },", 1)[0]
    m = re.search(r"^    " + key + r': "((?:[^"\\]|\\.)*)",$', block, re.M)
    if m is None:
        raise AssertionError(f"no {key} in {lang}")
    return m.group(1)


def js_args(src: str, open_paren: int):
    """The arguments (as source text, stripped) of the call whose "(" is at
    ``open_paren``, split at its top-level commas, and the index after its ")".
    Strings, template literals and // comments are skipped; enough for app.js."""
    args, depth, start, i = [], 0, open_paren + 1, open_paren
    while i < len(src):
        ch = src[i]
        if ch in "\"'`":
            i += 1
            while src[i] != ch:
                i += 2 if src[i] == "\\" else 1
        elif src.startswith("//", i):
            i = src.index("\n", i)
            continue
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                args.append(src[start:i].strip())
                return [a for a in args if a], i + 1
        elif ch == "," and depth == 1:
            args.append(src[start:i].strip())
            start = i + 1
        i += 1
    raise AssertionError("unclosed call")


def js_props(text: str) -> dict:
    """The entries of an object literal (source text) as {key: value text};
    {} for null."""
    if text == "null":
        return {}
    if not text.startswith("{"):
        raise AssertionError(f"not an object literal: {text[:60]}")
    out = {}
    for entry in js_args(text, 0)[0]:
        key, _, value = entry.partition(":")
        out[key.strip()] = value.strip()
    return out


def label_calls(src: str):
    """The arguments of every el("label", ...) in ``src``."""
    return [js_args(src, m.start() + 2)[0] for m in re.finditer(r'\bel\("label"', src)]


def run_logic(script: str, data):
    """Run ``script`` with ``L`` (logic.js) and ``data`` (JSON) in Node.js;
    the script sets ``out``, which comes back as JSON."""
    code = ("const L = require(process.argv[1]); let s = '';"
            "process.stdin.on('data', (d) => { s += d; });"
            "process.stdin.on('end', () => { const data = JSON.parse(s); let out;"
            + script + "; process.stdout.write(JSON.stringify(out)); });")
    done = subprocess.run([NODE, "-e", code, os.path.join(WEB, "logic.js")],
                          input=json.dumps(data).encode("utf-8"), capture_output=True,
                          timeout=60)
    if done.returncode != 0:
        raise AssertionError(done.stderr.decode("utf-8", "replace"))
    return json.loads(done.stdout.decode("utf-8"))


class TextTest(unittest.TestCase):
    def test_both_languages_have_the_same_keys(self):
        keys = text_keys()
        self.assertEqual(set(keys), {"zh", "en"})
        self.assertGreater(len(keys["zh"]), 100)
        for lang, found in keys.items():
            with self.subTest(lang=lang):
                self.assertEqual(len(found), len(set(found)), "a key is given twice")
        self.assertEqual(sorted(keys["zh"]), sorted(keys["en"]))

    def test_every_explanation_logic_js_names_is_in_both_languages(self):
        named = set(re.findall(r'"(why_\w+[a-z])"', web_text("logic.js")))
        self.assertIn("why_budget_total_unmeasured", named)
        keys = text_keys()
        for lang in ("zh", "en"):
            with self.subTest(lang=lang):
                self.assertEqual(named - set(keys[lang]), set())

    def test_the_self_assign_pause_has_its_words(self):
        # The button of each choice, the help under "approve"
        # (this once) and "approve_run" (the rest of the run), and the
        # explanation, in both languages. The card makes one button per
        # option from "choice_" + option.
        for lang in ("zh", "en"):
            for key in ("choice_approve", "choice_approve_run", "help_approve_self_assign",
                        "help_approve_run", "why_self_assign", "why_self_assign_any"):
                with self.subTest(lang=lang, key=key):
                    self.assertTrue(text_of(lang, key).strip())
        self.assertEqual(text_of("en", "choice_approve_run"), "Approve for this run")
        self.assertEqual(text_of("zh", "choice_approve_run"), "本任务内都同意")
        app = web_text("app.js")
        self.assertIn('button(has("choice_" + opt) ? t("choice_" + opt) : opt, cls', app)
        self.assertIn('"help_approve_" + p.rule', app)

    def test_the_split_card_names_each_of_its_boxes(self):
        # A screen reader says which part a box is for, in both languages.
        app = web_text("app.js")
        card = app[app.index("function splitCard("):]
        card = card[:card.index("\n  }\n")]
        self.assertRegex(card, r'el\("select", \{[^}]*"aria-label": t\("splitCardWho", i \+ 1\)')
        self.assertRegex(card, r'el\("textarea", \{[^}]*\n?[^}]*"aria-label": t\("splitCardText", i \+ 1\)')
        self.assertEqual(text_of("zh", "splitCardText"), "第 {0} 部分的说明")
        self.assertEqual(text_of("en", "splitCardText"), "Instructions for part {0}")
        for lang in ("zh", "en"):
            self.assertIn("{0}", text_of(lang, "splitCardWho"))

    def test_every_form_control_of_app_js_has_a_name(self):
        # Every input, select and textarea that app.js makes has an accessible
        # name: an aria-label / aria-labelledby (from t(...), so in both
        # languages), an id that a <label for> of the same function points at,
        # or a <label> of the same function that has it as a child.
        app = web_text("app.js")
        self.assertEqual(app.count("createElement("), 1, "controls are made only by el()")
        self.assertIsNone(re.search(r"<(input|select|textarea)\b", app), "no controls as HTML")
        self.assertIsNone(re.search(r"<(input|select|textarea)\b", web_text("index.html")))
        starts = [m.start() for m in re.finditer(r"^  (?:async )?function \w+", app, re.M)]

        def region(pos):
            begin = max(s for s in starts if s <= pos)
            later = [s for s in starts if s > pos]
            return app[begin:later[0] if later else len(app)]

        controls = []
        for m in re.finditer(r"\bel\(", app):
            args, _ = js_args(app, m.end() - 1)
            if app[m.start() - len("function "):m.start()] == "function ":
                self.assertEqual(args[0], "tag")  # el's own definition
                continue
            tag = args[0]
            self.assertRegex(tag, r'^"[a-z0-9]+"$|^opts\.long \? "textarea" : "input"$',
                             f"a tag app.js does not say: {tag}")
            if re.search(r'"(input|select|textarea)"', tag):
                controls.append((m.start(), args))
        self.assertGreater(len(controls), 25)
        for pos, args in controls:
            line = app.count("\n", 0, pos) + 1
            with self.subTest(line=line):
                props = js_props(args[1]) if len(args) > 1 else {}
                if props.get("type") == '"hidden"':
                    continue
                named = [props[k] for k in ('"aria-label"', '"aria-labelledby"') if k in props]
                if named:
                    # opts.label: messageBox's own; its callers are checked below.
                    self.assertRegex(named[0], r'^t\(|^opts\.label$|^"[\w-]+"$')
                    continue
                here = region(pos)
                if "id" in props:
                    labels = [js_props(a[1]).get("for") for a in label_calls(here)]
                    if props["id"] in labels:
                        continue
                before = app[app.rfind("\n", 0, pos) + 1:pos]
                var = re.search(r"([\w.]+)\s*=\s*$", before)
                self.assertIsNotNone(var, "no name, no label for its id, not kept in a variable")
                wrapped = any(var.group(1) in [c.strip() for c in a[2:]] for a in label_calls(here))
                self.assertTrue(wrapped, f"{var.group(1)} has no name and no <label>")

    def test_the_message_box_is_named_on_both_pages(self):
        # The first message has the visible "What to do" label; the box during a run has no
        # visible label, so it gets an aria-label.
        app = web_text("app.js")
        calls = [js_args(app, m.end() - 2)[0] for m in re.finditer(r"\bmessageBox\(\{", app)]
        self.assertEqual(len(calls), 2)
        for args in calls:
            props = js_props(args[0])
            with self.subTest(id=props["id"]):
                has_label = any(js_props(a[1]).get("for") == props["id"] for a in label_calls(app))
                self.assertTrue(has_label or props.get("label", "").startswith("t("))
        composer = js_props([a for a in calls if js_props(a[0])["id"] == '"m-text"'][0][0])
        self.assertEqual(composer["label"], 't("composerTextLabel")')
        self.assertEqual(text_of("zh", "composerTextLabel"), "要发的消息")
        self.assertEqual(text_of("en", "composerTextLabel"), "Message to send")

    def test_the_settings_page_names_its_boxes(self):
        app = web_text("app.js")
        self.assertRegex(app, r'el\("textarea", \{ class: "json",[^}]*"aria-label": t\("settingsJsonLabel"\), '
                              r'"aria-describedby": "settings-json-hint" \}')
        self.assertIn('el("p", { id: "settings-json-hint", class: "muted small", text: t("jsonHint") })', app)
        self.assertRegex(app, r'placeholder: t\("fId"\),\s*"aria-label": t\("addMemberIdLabel"\) \}')
        self.assertIn('el("select", { "aria-label": t("addMemberAdapterLabel") }', app)
        self.assertEqual(text_of("en", "settingsJsonLabel"), "Settings file (JSON)")
        self.assertEqual(text_of("zh", "settingsJsonLabel"), "设置文件（JSON）")
        self.assertEqual(text_of("en", "addMemberIdLabel"), "New member's id")
        self.assertEqual(text_of("en", "addMemberAdapterLabel"), "New member's adapter")
        self.assertEqual(text_of("zh", "addMemberIdLabel"), "新成员的 id")

    def test_an_ended_run_never_says_it_is_working(self):
        app = web_text("app.js")
        driver = app[app.index("function renderDriver("):]
        driver = driver[:driver.index("\n  }\n")]
        # Nothing is said about who drives an ended run, before "here" is looked at.
        self.assertLess(driver.index("if (ended) return;"), driver.index('d.by === "here"'))


class DispatcherMemberPageTest(unittest.TestCase):
    """"@<the dispatcher's member>" is a direct assignment, the
    dispatcher's member may race and get a part of a split, never debate;
    the words say the difference between no @ and "@name"."""

    IDS = ["lead", "ann", "bob", "cat"]

    def test_the_words_in_both_languages(self):
        for lang in ("zh", "en"):
            with self.subTest(lang=lang):
                for key in ("hintDirectDispatcher", "dispatcherMember", "splitOwnNote",
                            "plan_split_user_own"):
                    self.assertIn("{0}", text_of(lang, key))
                self.assertIn("{1}", text_of(lang, "splitOwnNote"))
                with self.assertRaises(AssertionError):
                    text_of(lang, "msgErr_dispatcher")  # "@lead" is no longer refused
                with self.assertRaises(AssertionError):
                    text_of(lang, "comparerDispatcher")  # now dispatcherMember
        self.assertEqual(text_of("zh", "dispatcherMember"), "@{0}（调度者那个成员）")
        self.assertEqual(text_of("en", "dispatcherMember"), "@{0} (the dispatcher's member)")
        # No @: the dispatcher decides; "@name": that member, the dispatcher's too.
        self.assertIn("不带 @ 就写给调度者，由它决定", text_of("zh", "composerPlaceholder"))
        self.assertIn("调度者那个成员也可以", text_of("zh", "composerPlaceholder"))
        self.assertIn("Without @ it goes to the dispatcher, which decides",
                      text_of("en", "composerPlaceholder"))
        self.assertIn("the dispatcher's member too", text_of("en", "composerPlaceholder"))
        self.assertIn("the dispatcher's member too", text_of("en", "startPlaceholder"))
        self.assertIn("调度者那个成员也可以", text_of("zh", "startPlaceholder"))
        self.assertIn("not as the dispatcher deciding", text_of("en", "hintDirectDispatcher"))
        self.assertIn("不是调度者在做决定", text_of("zh", "hintDirectDispatcher"))
        self.assertIn("may race too", text_of("en", "modeHelp_race"))
        self.assertIn("调度者那个成员也可以参加", text_of("zh", "modeHelp_race"))
        self.assertIn("so it does not debate", text_of("en", "modeHelp_debate"))
        self.assertIn("不参加辩论", text_of("zh", "modeHelp_debate"))
        self.assertEqual(text_of("en", "splitOwnNote"),
                         "Parts the dispatcher gives to itself (@{1}): part {0}. Approving the "
                         "split also lets it do these parts itself, file-changing work included "
                         "(the level is not known yet; at most its ceiling), with no separate "
                         "question later.")
        self.assertEqual(text_of("zh", "splitOwnNote"),
                         "调度者分给它自己 @{1} 的部分：第 {0} 部分。批准这个拆分，也就同意它自己"
                         "做这些部分，包括会改文件的活（用哪个权限现在还不知道，最高到它的上限），"
                         "到时不再单独问你。")

    def test_the_split_card_says_which_parts_are_the_dispatchers(self):
        app = web_text("app.js")
        card = app[app.index("function splitCard("):]
        card = card[:card.index("\n  }\n")]
        self.assertIn('L.modeCandidates(st.members || [], st.dispatcher, "split")', card)
        self.assertIn('t("splitOwnNote", nums.join(t("listSep")), st.dispatcher)', card)
        self.assertIn('who.addEventListener("change", () => showOwn());', card)
        box = app[app.index("function messageBox("):]
        self.assertIn('t("hintDirectDispatcher", p.member)', box)
        self.assertNotIn("msgErr_dispatcher", app)

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_the_page_logic(self):
        got = run_logic(
            "const ids = data.ids; out = {"
            " direct: L.parseMessage('@lead 看看', ids, 'lead'),"
            " other: L.parseMessage('@ann 看看', ids, 'lead'),"
            " plain: L.parseMessage('lead 看看', ids, 'lead'),"
            " inside: L.parseMessage('请 @lead 看看', ids, 'lead'),"
            " race: L.modeCandidates(ids, 'lead', 'race'),"
            " split: L.modeCandidates(ids, 'lead', 'split'),"
            " debate: L.modeCandidates(ids, 'lead', 'debate'),"
            " cmpRaces: L.defaultComparer(ids, 'lead', ['lead', 'ann']),"
            " cmpOthers: L.defaultComparer(ids, 'lead', ['ann', 'bob', 'cat']),"
            " cmpAll: L.defaultComparer(ids, 'lead', ids),"
            " choices: L.comparerChoices(ids, 'lead', ['lead', 'ann']),"
            " choicesOthers: L.comparerChoices(ids, 'lead', ['ann', 'bob']),"
            " planRacer: L.modePlan('race', { members: ['lead', 'ann'], level: 'read',"
            "   comparer: 'lead', ids, dispatcher: 'lead', ceilings: data.ceilings, text: 'x' }),"
            " planRace: L.modePlan('race', { members: ['lead', 'ann'], level: 'read',"
            "   comparer: '', ids, dispatcher: 'lead', ceilings: data.ceilings, text: 'x' }),"
            " planNamed: L.modePlan('race', { members: ['ann', 'bob'], level: 'read',"
            "   comparer: '', ids, dispatcher: 'lead', ceilings: data.ceilings, text: '@lead x' }),"
            " planSplit: L.modePlan('split', { split: 'user', parts: [{ member: 'lead', text: 'a' },"
            "   { member: 'bob', text: 'b' }], ids, dispatcher: 'lead', text: 'x' }),"
            " planSplitOthers: L.modePlan('split', { split: 'user', parts: [{ member: 'ann', text: 'a' },"
            "   { member: 'bob', text: 'b' }], ids, dispatcher: 'lead', text: 'x' }),"
            " own: L.ownParts([{ member: 'ann' }, { member: 'lead' }, { member: 'lead' }], 'lead'),"
            " none: L.ownParts([{ member: 'ann' }], 'lead') }",
            {"ids": self.IDS, "ceilings": {"lead": "edit", "ann": "run", "bob": "edit",
                                           "cat": "read"}})
        self.assertEqual(got["direct"], {"kind": "direct", "member": "lead", "dispatcher": True})
        self.assertEqual(got["other"], {"kind": "direct", "member": "ann", "dispatcher": False})
        self.assertEqual(got["plain"]["kind"], "plain")
        self.assertEqual((got["inside"]["kind"], got["inside"]["code"]), ("error", "mention_inside"))
        self.assertEqual(got["race"], self.IDS)
        self.assertEqual(got["split"], self.IDS)
        self.assertEqual(got["debate"], ["ann", "bob", "cat"])
        self.assertEqual(got["cmpRaces"], "bob")
        self.assertEqual(got["cmpOthers"], "lead")
        self.assertIsNone(got["cmpAll"])
        self.assertEqual(got["choices"], ["bob", "cat"])
        self.assertEqual(got["choicesOthers"], ["cat", "lead"])
        self.assertEqual(got["planRacer"], {"ok": False, "code": "comparer_racer", "args": ["lead"]})
        self.assertEqual(got["planRace"]["args"], ["lead, ann", "read", "bob", False])
        self.assertEqual(got["planNamed"]["code"], "mode_with_name")
        self.assertEqual(got["planSplit"]["args"], ["lead, bob", "lead", True])
        self.assertEqual(got["planSplitOthers"]["args"], ["ann, bob", "lead", False])
        self.assertEqual(got["own"], [2, 3])
        self.assertEqual(got["none"], [])

    # The split card's rows as the user may leave them, and the numbers the
    # note must give the dispatcher's own parts: the numbers they will have
    # once approved, after approval drops every row whose text is empty or
    # blank and numbers the rest from 1 (check_parts).
    SPLIT_ROWS = {
        "as_proposed": ([("ann", "a"), ("bob", "b"), ("lead", "c")], [3]),
        "empty_before": ([("ann", "a"), ("bob", ""), ("lead", "c")], [2]),
        "empty_after": ([("ann", "a"), ("lead", "b"), ("bob", "")], [2]),
        "own_emptied": ([("ann", "a"), ("lead", ""), ("bob", "b")], []),
        "own_blank": ([("ann", "a"), ("lead", " \n\t "), ("bob", "b")], []),
        "blank_before": ([("ann", " \n\t "), ("bob", "b"), ("lead", "c")], [2]),
        "ideographic_before": ([("ann", "\u3000"), ("bob", "b"), ("lead", "c")], [2]),
        # Python's str.strip() and JavaScript's trim() disagree on these.
        "py_space_before": ([("ann", "\x1c\x85"), ("bob", "b"), ("lead", "c")], [2]),
        "bom_before": ([("ann", "\ufeff"), ("bob", "b"), ("lead", "c")], [3]),
        "two_empty_before": ([("ann", ""), ("bob", " "), ("cat", "c"), ("lead", "d"),
                              ("ann", "e")], [2]),
        "emptied_own_row_then_another": ([("lead", ""), ("bob", "b"), ("lead", "c")], [2]),
        # Changing who does a row after a row was emptied.
        "changed_to_dispatcher": ([("ann", "a"), ("bob", ""), ("lead", "c")], [2]),
        "changed_from_dispatcher": ([("ann", "a"), ("bob", ""), ("cat", "c")], []),
        "emptied_row_changed_to_dispatcher": ([("ann", "a"), ("lead", ""), ("bob", "c")], []),
    }
    # Two own parts with an empty row between them: approval refuses it (one
    # part per member), but the note still says the numbers they would have.
    SPLIT_ROWS_TWO_OWN = ([("lead", "a"), ("bob", ""), ("ann", "b"), ("lead", "c")], [1, 3])

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_the_split_card_numbers_the_parts_as_approval_will(self):
        cases = dict(self.SPLIT_ROWS, two_own=self.SPLIT_ROWS_TWO_OWN)
        rows = {name: [{"member": m, "text": t} for m, t in r] for name, (r, _) in cases.items()}
        got = run_logic("out = {}; for (const k of Object.keys(data))"
                        " out[k] = L.ownParts(L.approvedParts(data[k]), 'lead');", rows)
        for name, (_, want) in cases.items():
            with self.subTest(name):
                self.assertEqual(got[name], want)

    def test_the_numbers_are_the_ones_approval_gives(self):
        # The expected numbers above are what the engine itself does with
        # those rows, so the page and the engine cannot drift apart.
        from crewdesk.engine.messages import MessageError, check_parts
        from crewdesk.engine.modes import own_parts
        config = team()
        levels = {m.id: tuple(Level) for m in config.members}
        for name, (r, want) in self.SPLIT_ROWS.items():
            with self.subTest(name):
                kept = check_parts([{"member": m, "text": t} for m, t in r], config, levels)
                self.assertEqual(own_parts([{"member": m} for m, _ in kept], "lead"), want)
        r, _ = self.SPLIT_ROWS_TWO_OWN
        with self.assertRaises(MessageError) as cm:
            check_parts([{"member": m, "text": t} for m, t in r], config, levels)
        self.assertEqual(cm.exception.code, "duplicate_member")

    def test_the_split_card_note_follows_the_text_of_each_row(self):
        app = web_text("app.js")
        card = app[app.index("function splitCard("):]
        card = card[:card.index("\n  }\n")]
        self.assertIn("L.ownParts(L.approvedParts(rows.map((x) => ({ member: x.who.value, "
                      "text: x.text.value }))), st.dispatcher)", card)
        self.assertIn('text.addEventListener("input", () => showOwn());', card)
        # The live note is rewritten only when its words change (not at every key).
        self.assertIn("if (own.textContent !== said) own.textContent = said;", card)
        # Approval sends the same rows the note was computed from.
        self.assertIn("parts: rows.map((x) => ({ member: x.who.value, text: x.text.value }))", card)


class SplitRemovedPageTest(unittest.TestCase):
    """A part left empty on the split card is removed and the
    dispatcher is told not to do that work; the card says so, and the
    timeline shows which parts the user removed."""

    def test_the_words_in_both_languages(self):
        zh, en = text_of("zh", "splitEditHint"), text_of("en", "splitEditHint")
        for words in ("每个成员最多一部分", "至少要两部分", "这部分就去掉了",
                      "调度者也会被告知这件事不要做", "写进别的部分", "给调度者的话"):
            self.assertIn(words, zh)
        for words in ("At most one part per member", "at least two parts", "that part is dropped",
                      "the dispatcher is told not to do that work", "move it into another part",
                      "note for the dispatcher"):
            self.assertIn(words, en)
        # The note box the hint points at has that name in both languages.
        self.assertEqual(text_of("zh", "noteLabel"), "给调度者的话（可选）")
        self.assertEqual(text_of("en", "noteLabel"), "Note for the dispatcher (optional)")
        self.assertEqual(text_of("zh", "splitRemovedLine"), "你去掉的部分（调度者已被告知这些不要做）：")
        self.assertEqual(text_of("en", "splitRemovedLine"),
                         "Parts you removed (the dispatcher was told not to do these):")

    def test_the_timeline_shows_the_removed_parts(self):
        app = web_text("app.js")
        entry = app[app.index('case "reply": {'):]
        entry = entry[:entry.index("break;")]
        self.assertIn('t("splitRemovedLine")', entry)
        self.assertIn('v.removed.map((x) => el("li", null, "@" + x.member + ": ", x.text))', entry)
        self.assertIn("v.text || parts || removed", entry)

    def test_the_card_keeps_its_names_and_its_numbers(self):
        # The hint changed; the boxes keep their names, the note of the
        # dispatcher's own parts keeps counting as approval will, and approval
        # still sends every row (so the engine can tell which part a row is).
        app = web_text("app.js")
        card = app[app.index("function splitCard("):]
        card = card[:card.index("\n  }\n")]
        self.assertIn('t("splitEditHint")', card)
        self.assertIn('"aria-label": t("splitCardWho", i + 1)', card)
        self.assertIn('"aria-label": t("splitCardText", i + 1)', card)
        self.assertIn("L.ownParts(L.approvedParts(", card)
        self.assertIn("parts: rows.map((x) => ({ member: x.who.value, text: x.text.value }))", card)
        self.assertIn("const rows = p.split.parts.map(", card)

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_the_rows_the_page_leaves_out_are_the_ones_the_engine_removes(self):
        # approvedParts (the page) keeps the rows check_parts keeps; the rows
        # it leaves out are the parts removed_parts (the engine) records.
        from crewdesk.engine.messages import removed_parts
        proposed = [{"member": "ann", "text": "a"}, {"member": "bob", "text": "b"},
                    {"member": "cat", "text": "c"}, {"member": "lead", "text": "d"}]
        rows = [{"member": "ann", "text": "a2"}, {"member": "bob", "text": " 　\n"},
                {"member": "lead", "text": "c"}, {"member": "cat", "text": ""}]
        got = run_logic("out = L.approvedParts(data)", rows)
        self.assertEqual(got, [rows[0], rows[2]])
        self.assertEqual(removed_parts(proposed, rows), [proposed[1], proposed[3]])


class GuardPauseTest(LoopTestCase):
    """Real runs that a guard pauses: the guard line, the pause line and the
    card are explained alike (the views come from the server, the
    explanations from logic.js as app.js uses it)."""

    def views_and_card(self, engine):
        replayer = server.Replayer()
        views = [replayer.apply(r) for r in engine.records]
        card = replayer.state_json({"by": "here", "busy": False, "stopping": False})["pending"]
        return [dict(v["view"], seq=v["seq"]) if v["view"] else None for v in views], card

    def with_cat(self, **budget):
        members = tuple(m if m.id != "cat" else Member(
            id="cat", name="Cat", adapter="cat-tool", ceiling=Level.READ, billing=Billing.API,
            vendor="core", **budget) for m in team().members)
        return team(members=members)

    def paused_runs(self):
        """(name, engine waiting on a guard pause) for each kind of budget and
        the other rules that pause. Each run gets a folder, a dispatcher and
        members of its own (setUp again; every folder is removed at the end)."""
        out = []
        three = [assign("cat", "read", "review", str(i)) for i in (1, 2, 3)]
        self.setUp()
        out.append(("steps", self.start(*three[:2], finish(), max_steps=1)))
        self.setUp()
        out.append(("total usd", self.start(three[0], finish(), max_total_usd=0.005)))
        self.setUp()
        self.members["cat"].cost_usd = None  # a tool that reports tokens only
        out.append(("total unmeasured", self.start(*three, finish(), max_total_usd=2)))
        self.setUp()
        out.append(("member usd", self.start(*three, config=self.with_cat(budget_usd=0.015))))
        self.setUp()
        self.members["cat"].cost_usd = None
        out.append(("member unmeasured", self.start(*three, finish(),
                                                    config=self.with_cat(budget_usd=5))))
        self.setUp()
        out.append(("member tokens", self.start(*three[:2],
                                                config=self.with_cat(budget_tokens=1000))))
        self.setUp()
        out.append(("dispatcher turns", self.start(*three[:2], finish(), max_dispatcher_turns=2)))
        self.setUp()
        bad = assign("bob", "run", "write")
        out.append(("rejections", self.start(bad, bad, bad, finish())))
        self.setUp()
        same = assign("cat", "read", "review", "check app.py")
        out.append(("same assignment", self.start(same, dict(same, say="again"), finish())))
        self.setUp()
        out.append(("write approval", self.start(assign("ann", "edit", "write"), finish())))
        self.setUp()
        self.dispatcher.levels = tuple(Level)  # lead's own tool may edit
        out.append(("self assign", self.start(assign("lead", "edit", "write"), finish())))
        for name, engine in out:
            self.assertEqual(engine.advance(), "waiting", name)
            self.assertEqual(engine.state.pending.kind, "guard", name)
        return out

    def cases(self):
        out = []
        for name, engine in self.paused_runs():
            views, card = self.views_and_card(engine)
            guard = [v for v in views if v and v["kind"] == "guard" and v["outcome"] == "pause"][-1]
            # The pause is the very next record (what the page relies on).
            paused = views[views.index(guard) + 1]
            self.assertEqual((paused["kind"], paused["pause_kind"], paused["rule"], paused["pause"]),
                             ("paused", "guard", guard["rule"], card["id"]), name)
            self.assertEqual(paused["limit"], card["limit"], name)
            out.append({"name": name, "guard": guard, "paused": paused, "card": card})
        return out

    @unittest.skipUnless(NODE, "Node.js is not installed")
    def test_the_guard_line_the_pause_line_and_the_card_say_the_same(self):
        cases = self.cases()
        got = run_logic(
            "out = data.map((c) => { const both = L.guardPauseFields(c.guard, c.paused);"
            " return { alone: L.guardExplain(c.guard), guard: both && L.pauseExplain(both),"
            " paused: L.pauseExplain(both || Object.assign({}, c.paused, { kind: c.paused.pause_kind })),"
            " card: L.pauseExplain(c.card) }; })", cases)
        keys = {}
        for case, why in zip(cases, got):
            name = case["name"]
            with self.subTest(name=name):
                self.assertEqual(why["guard"], why["card"])
                self.assertEqual(why["paused"], why["card"])
                keys[name] = why["card"][0]
        self.assertEqual(keys, {
            "steps": "why_budget_steps", "total usd": "why_budget_total",
            "total unmeasured": "why_budget_total_unmeasured",
            "member usd": "why_budget_member_usd",
            "member unmeasured": "why_budget_member_unmeasured",
            "member tokens": "why_budget_member_tokens", "dispatcher turns": "why_turns",
            "rejections": "why_rejections", "same assignment": "why_same_assignment",
            "write approval": "why_write_approval", "self assign": "why_self_assign"})
        self_assign = got[[c["name"] for c in cases].index("self assign")]
        self.assertEqual(self_assign["card"], ["why_self_assign", ["lead", "edit"]])
        card = [c["card"] for c in cases if c["name"] == "self assign"][0]
        self.assertEqual(card["options"], ["approve", "approve_run", "back", "stop"])
        unmeasured = got[[c["name"] for c in cases].index("total unmeasured")]
        self.assertEqual(unmeasured["card"], ["why_budget_total_unmeasured", ["$2"]])
        # The guard line alone (before its pause has come) has only the generic text.
        self.assertEqual(unmeasured["alone"], ["why_budget", []])

    def test_a_part_waiting_for_approval_carries_its_number(self):
        # The user's split; part 1 is the run's first
        # file-changing assignment, so it waits for approval. The card's held
        # decision has the part, which the page shows as on the timeline.
        from crewdesk.engine.loop import Engine
        from crewdesk.engine.messages import ModeRequest
        from crewdesk.engine.workspace import NoSnapshots
        self.dispatcher.add(assign("ann", level="edit", role="implement", brief="写解析", part=1),
                            finish())
        engine = Engine.start(self.runs_dir, "做导入", team(), self.adapters(), self.workdir,
                              run_id="run-1", fsync=False, workspace=NoSnapshots(),
                              mode=ModeRequest("split", split="user",
                                               parts=(("ann", "写解析"), ("bob", "写测试"))))
        self.assertEqual(engine.advance(), "waiting")
        self.assertEqual(engine.state.pending.rule, "write_approval")
        _, card = self.views_and_card(engine)
        self.assertEqual((card["held"]["to"], card["held"]["part"]), ("ann", 1))
        # Another held assignment has none.
        self.setUp()
        other = self.start(assign("ann", "edit", "write"), finish())
        self.assertEqual(other.advance(), "waiting")
        _, card = self.views_and_card(other)
        self.assertEqual(card["held"]["to"], "ann")
        self.assertNotIn("part", card["held"])

    @unittest.skipUnless(NODE, "Node.js is not installed")
    def test_a_guard_line_without_its_pause_keeps_its_own_text(self):
        guard = {"kind": "guard", "rule": "budget", "outcome": "pause", "text": "x"}
        paused = {"kind": "paused", "pause_kind": "guard", "rule": "budget",
                  "limit": {"name": "max_steps", "limit": 3, "spent": 3}, "options": ["raise", "stop"]}
        got = run_logic(
            "out = [L.guardPauseFields(data.g, null), L.guardPauseFields(data.g, Object.assign({}, data.p,"
            " { rule: 'anti_loop' })), L.guardPauseFields(Object.assign({}, data.g, { outcome: 'reject' }),"
            " data.p), L.guardPauseFields(data.g, Object.assign({}, data.p, { pause_kind: 'question' })),"
            " L.pauseExplain(L.guardPauseFields(data.g, data.p))]", {"g": guard, "p": paused})
        self.assertEqual(got[:4], [None, None, None, None])
        self.assertEqual(got[4], ["why_budget_steps", [3, 3]])


class CostTabTest(LoopTestCase):
    """The cost tab: a member billed by subscription is shown as
    not counted, with its tool's own estimate apart; the total compared with
    the budget is the by-use members' only. The figures come from the
    server's cost summary of a real run, the words from logic.js."""

    FMT = "(x) => '$' + x.toFixed(3)"

    def summary(self):
        # lead (the dispatcher) and ann are billed by subscription and report
        # their cost; bob is billed by use and reports it; cat is billed by
        # use, reports none and has no price.
        self.members["cat"].cost_usd = None
        engine = self.start(assign("ann", "read", "plan", "1"), assign("bob", "read", "plan", "2"),
                            assign("cat", "read", "plan", "3"), finish(), write_approval="off")
        self.assertEqual(engine.advance(), "finished")
        return server.cost_summary(engine.state)

    @unittest.skipUnless(NODE, "Node.js is not installed")
    def test_each_row_says_what_counts(self):
        c = self.summary()
        dispatch_turns = sum(1 for a in self.engine.state.assignments.values()
                             if a.purpose == "dispatch")
        got = run_logic(
            f"const fmt = {self.FMT}; out = {{ rows: data.rows.map((r) => [r.member, r.purpose,"
            " L.costCell(r, fmt)]), total: L.costCell({ usd: data.total.usd, unknown: data.total.unknown }, fmt),"
            " list: L.runCostParts(data.total, fmt), none: L.runCostParts(null, fmt),"
            " zero: L.costCell({ usd: 0, unknown: 2, counted: true }, fmt),"
            " some: L.costCell({ usd: 0.5, unknown: 1, counted: true }, fmt) }", c)
        rows = {(m, p): cell for m, p, cell in got["rows"]}
        lead_usd = f"${0.001 * dispatch_turns:.3f}"
        self.assertEqual(rows, {
            ("lead", "work"): [["costNotCounted", []]],
            ("lead", "dispatch"): [["costNotCounted", []], ["costToolEstimate", [lead_usd]]],
            ("ann", "work"): [["costNotCounted", []], ["costToolEstimate", ["$0.010"]]],
            ("bob", "work"): [["", ["$0.010"]]],
            ("cat", "work"): [["costUnknown", []]],
        })
        # Only bob's dollars are in the total; cat's turn is unknown.
        self.assertEqual(got["total"], [["", ["$0.010"]], ["plusUnknown", [1]]])
        self.assertEqual(got["list"], [["", ["$0.010"]],
                                       ["costEstimateShort", [f"${0.01 + 0.001 * dispatch_turns:.3f}"]],
                                       ["costUnknownTurns", [1]]])
        self.assertEqual(got["none"], [])
        self.assertEqual(got["zero"], [["costUnknown", []], ["unknownTurns", [2]]])
        self.assertEqual(got["some"], [["", ["$0.500"]], ["plusUnknown", [1]]])

    def test_the_summary_keeps_subscription_dollars_apart(self):
        c = self.summary()
        members = {m["member"]: m for m in c["members"]}
        self.assertEqual([(m, members[m]["counted"], members[m]["usd"]) for m in ("lead", "ann")],
                         [("lead", False, 0.0), ("ann", False, 0.0)])
        self.assertAlmostEqual(members["ann"]["tool_usd"], 0.01)
        self.assertAlmostEqual(c["total"]["usd"], 0.01)
        self.assertAlmostEqual(c["total"]["api_usd"], 0.01)
        self.assertAlmostEqual(c["total"]["subscription_usd"],
                               members["ann"]["tool_usd"] + members["lead"]["tool_usd"])
        self.assertEqual(c["total"]["unknown"], 1)
        # The timeline marks a subscription member's reported cost as not counted.
        replayer = server.Replayer()
        ends = [v["view"] for v in map(replayer.apply, self.engine.records)
                if v["view"] and v["view"]["kind"] in ("work_end", "dispatch_end")]
        self.assertEqual({(v["member"], v["cost_counted"]) for v in ends},
                         {("lead", False), ("ann", False), ("bob", True), ("cat", True)})
        self.assertIn('v.cost_counted === false ? t("costEstimateShort", usd(v.cost_usd))',
                      web_text("app.js"))

    def test_the_words(self):
        app = web_text("app.js")
        for gone in ("estimateMark", "costSplit"):
            self.assertNotIn(f'"{gone}"', app)
        self.assertIn("L.costCell(c, usd)", app)
        self.assertIn("L.runCostParts(c, usd)", app)
        self.assertIn('base.concat("price", "cached_input_per_mtok")', app)
        self.assertIn('base.concat("price", "cache_write_per_mtok")', app)
        named = set(re.findall(r'\[\["?(\w+)"', web_text("logic.js")))
        for lang in ("zh", "en"):
            with self.subTest(lang=lang):
                for key in ("costNotCounted", "costUnknown"):
                    text_of(lang, key)
                for key in ("costToolEstimate", "costSubscriptionApart", "costEstimateShort"):
                    self.assertIn("{0}", text_of(lang, key))
                for key in ("limitNotCounted", "subscriptionNotCounted", "fPriceCached",
                            "fPriceCacheWrite", "sameAsInput", "estimateNote", "costTotal"):
                    text_of(lang, key)
        self.assertIn("costNotCounted", named)
        self.assertEqual(text_of("zh", "costNotCounted"), "订阅，不计")
        self.assertEqual(text_of("en", "costNotCounted"), "subscription, not counted")


def function_of(src: str, name: str) -> str:
    """The text of ``function name(`` in app.js, up to its closing line."""
    m = re.search(r"^  (?:async )?function " + name + r"\(", src, re.M)
    if m is None:
        raise AssertionError(f"no function {name}")
    body = src[m.start():]
    return body[:body.index("\n  }\n") + 4]


class LaunchPageTest(unittest.TestCase):
    """0.1.0: the page's small faults, starting a run
    without a review page, stopping the server, the tools' limits and the
    "network" kind of error."""

    def test_the_english_page(self):
        # Not "approved by you" before it is approved.
        self.assertNotIn("approved by you", text_of("en", "summary_split_dispatcher"))
        # The connection line has English words of its own.
        self.assertIsNone(re.search(r"[　-鿿]", text_of("en", "connLive")))
        self.assertNotEqual(text_of("en", "connLive"), text_of("zh", "connLive"))
        # A mode in the middle of a sentence is lower case.
        for mode in ("race", "split", "debate"):
            self.assertEqual(text_of("en", "modeWord_" + mode), mode)
            self.assertEqual(text_of("zh", "modeWord_" + mode), text_of("zh", "mode_" + mode))
        app = web_text("app.js")
        for key in ("queue_mode", "sentMode", "pendingModeAbout", "requestMode", "messageMode"):
            with self.subTest(key=key):
                calls = [js_args(app, m.start() + 1)[0] for m in re.finditer(r'\bt\("' + key + '"', app)]
                self.assertTrue(calls)
                for args in calls:
                    self.assertTrue(any(a.startswith("modeWord(") for a in args), args)
                    self.assertFalse(any(a.startswith('t("mode_"') for a in args), args)
        # Where the mode's word starts the English sentence it stays capitalised.
        for key in ("modeEvent_started", "modeEvent_verdict", "modeEvent_ended", "modeEnded_done"):
            self.assertTrue(text_of("en", key).startswith("{0} {1}"), key)
        css = web_text("style.css")
        # The message box is tall enough for its placeholder.
        self.assertRegex(css, r"textarea\.message-text \{[^}]*min-height: 7\.5em")
        # A run's short API cost sits on the status row; id lives on dataset and
        # in the internal debug channel instead of visible UI or tooltip.
        row_fn = function_of(app, "runRow")
        self.assertIn('shortCost ? el("span", { class: "run-cost", text: shortCost }) : null', row_fn)
        self.assertIn("runCostShort(r.cost)", row_fn)
        self.assertIn("item.btn.dataset.runId = id;", row_fn)
        self.assertNotIn('class: "run-id"', row_fn)
        self.assertIn("[name && r.request ? r.request : null, cost || null]", row_fn)
        rule = re.search(r"\.run-cost \{([^}]*)\}", css).group(1)
        self.assertNotIn("nowrap", rule)
        self.assertNotIn("ellipsis", rule)

    def test_switching_the_language_says_the_connection_again(self):
        app = web_text("app.js")
        self.assertIn("app.conn = state;", function_of(app, "setConn"))
        self.assertIn("setConn(app.conn);", function_of(app, "renderStatic"))
        # renderStatic runs when the language is switched.
        main = function_of(app, "main")
        self.assertLess(main.index('app.lang = app.lang === "zh" ? "en" : "zh";'),
                        main.index("renderStatic();", main.index('app.lang = app.lang')))

    def test_long_text_opened_shows_its_first_line_once(self):
        app = web_text("app.js")
        self.assertIn('el("span", { class: "less", text: t("showLess") })', function_of(app, "longText"))
        css = web_text("style.css")
        self.assertRegex(css, r"details\.long\[open\] > summary \.preview,\s*details\.long\[open\] > summary "
                              r"\.more \{ display: none; \}")
        self.assertIn("details.long:not([open]) > summary .less", css)
        self.assertEqual(text_of("zh", "showLess"), "收起")
        self.assertEqual(text_of("en", "showLess"), "Show less")

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_a_step_that_changed_nothing_has_no_diff_and_no_undo(self):
        same = {"undoes": ["a3"], "restores": []}
        later = {"undoes": ["a3", "a5"], "restores": []}
        got = run_logic(
            "out = data.map((e) => [L.undoButtons(e, true), L.diffOffered(e, {}),"
            " L.diffOffered(e, { snapshots_removed: true })])",
            [{"kind": "step", "id": "a3", "not_a_change": True, "alone": same, "and_later": later},
             {"kind": "step", "id": "a3", "not_a_change": False, "alone": same, "and_later": later},
             {"kind": "undo", "id": "u1", "alone": same, "and_later": same}])
        self.assertEqual(got[0], [{"alone": False, "goBack": False}, False, False])
        self.assertEqual(got[1], [{"alone": True, "goBack": True}, True, False])
        self.assertEqual(got[2], [{"alone": True, "goBack": False}, True, False])
        entry = function_of(web_text("app.js"), "renderEntry")
        self.assertIn("if (L.diffOffered(e, data)) {", entry)
        self.assertIn("const which = L.undoButtons(e, can);", entry)

    def test_the_timeline_says_which_part_of_a_split(self):
        app = web_text("app.js")
        start = app[app.index('case "work_start": {'):]
        self.assertIn("partTag(v.part)", start[:start.index("break;")])
        decision = app[app.index('case "decision": {'):]
        self.assertIn("partTag(dec.part)", decision[:decision.index("break;")])
        # The card of an assignment waiting for approval (the held decision)
        # says it the same way.
        pending = function_of(app, "renderPending")
        held = pending[pending.index("if (p.held) {"):pending.index("let limitInput")]
        self.assertIn('h.action === "assign" ? partTag(h.part) : null', held)
        self.assertIn('tag(t("splitPartTag", part), "by-you")', function_of(app, "partTag"))
        self.assertEqual(text_of("zh", "splitPartTag"), "拆分的第 {0} 部分")
        self.assertEqual(text_of("en", "splitPartTag"), "part {0} of the split")

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_no_note_box_while_waiting_for_the_next_message(self):
        got = run_logic("out = data.map((p) => L.pauseHasNote(p))",
                        [{"kind": "message"}, {"kind": "guard"}, {"kind": "split"}, None])
        self.assertEqual(got, [False, True, True, False])
        pending = function_of(web_text("app.js"), "renderPending")
        self.assertIn("if (L.pauseHasNote(p)) box.append(noteLabel);", pending)
        self.assertNotIn("\n    box.append(noteLabel);", pending)

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_the_plan_says_how_many_steps(self):
        ids = ["lead", "ann", "bob", "cat"]
        ceilings = {"lead": "edit", "ann": "edit", "bob": "edit", "cat": "read"}
        got = run_logic(
            "const o = (x) => Object.assign({ ids: data.ids, dispatcher: 'lead', ceilings: data.ceilings,"
            " text: 'x' }, x); out = {"
            " debate: L.modePlan('debate', o({ members: ['ann', 'bob', 'cat'] })).steps,"
            " race: L.modePlan('race', o({ members: ['ann', 'bob'], level: 'edit', comparer: '' })).steps,"
            " raceNobody: L.modePlan('race', o({ members: ['ann', 'bob'], level: 'edit', comparer: null })).steps,"
            " splitUser: L.modePlan('split', o({ split: 'user', parts: [{ member: 'ann', text: 'a' },"
            "   { member: 'bob', text: ' ' }, { member: 'cat', text: 'c' }] })).steps,"
            " splitDispatcher: L.modePlan('split', o({ split: 'dispatcher' })).steps,"
            " refused: L.modePlan('race', o({ members: ['ann'], level: 'edit' })).steps === undefined }",
            {"ids": ids, "ceilings": ceilings})
        self.assertEqual(got["debate"], ["planSteps_debate", [6, 3]])
        self.assertEqual(got["race"], ["planSteps_race_compare", [3, 2]])
        self.assertEqual(got["raceNobody"], ["planSteps_race", [2]])
        self.assertEqual(got["splitUser"], ["planSteps_split_user", [2]])
        self.assertEqual(got["splitDispatcher"], ["planSteps_split_dispatcher", []])
        self.assertTrue(got["refused"])
        for lang in ("zh", "en"):
            for key in ("planSteps_debate", "planSteps_race", "planSteps_race_compare", "planSteps_split_user"):
                self.assertIn("{0}", text_of(lang, key))
            self.assertIn("{1}", text_of(lang, "planSteps_race_compare"))
            text_of(lang, "planSteps_split_dispatcher")
        self.assertIn("步数上限", text_of("zh", "planSteps_race"))
        self.assertIn("step limit", text_of("en", "planSteps_race"))
        app = web_text("app.js")
        self.assertIn("return plan.steps ? what + \" \" + t(plan.steps[0], ...plan.steps[1]) : what;", app)

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_the_split_card_numbers_rows_as_approval_will(self):
        # Every row approval keeps gets the next number; an emptied row gets
        # none (it is marked "removed"); the note's numbers of the
        # dispatcher's own parts are the numbers of those rows.
        cases = dict(DispatcherMemberPageTest.SPLIT_ROWS, two_own=DispatcherMemberPageTest.SPLIT_ROWS_TWO_OWN)
        rows = {name: [{"member": m, "text": t} for m, t in r] for name, (r, _) in cases.items()}
        got = run_logic("out = {}; for (const k of Object.keys(data)) out[k] = { nums: L.partNumbers(data[k]),"
                        " own: L.ownParts(L.approvedParts(data[k]), 'lead') };", rows)
        from crewdesk.engine.messages import check_parts
        config = team()
        levels = {m.id: tuple(Level) for m in config.members}
        for name, (r, want) in cases.items():
            with self.subTest(name):
                nums = got[name]["nums"]
                kept = [n for n in nums if n is not None]
                self.assertEqual(kept, list(range(1, len(kept) + 1)))
                self.assertEqual([n for n, (m, _) in zip(nums, r) if n is not None and m == "lead"], want)
                self.assertEqual(got[name]["own"], want)
                if name != "two_own":  # approval refuses that one (two parts for lead)
                    approved = check_parts([{"member": m, "text": t} for m, t in r], config, levels)
                    self.assertEqual(len(approved), len(kept))
        card = function_of(web_text("app.js"), "splitCard")
        self.assertIn("const nums = L.partNumbers(rows.map((x) => ({ member: x.who.value, text: x.text.value })));",
                      card)
        self.assertIn('const mark = n === null ? t("splitRowRemoved") : t("splitRowNumber", n);', card)
        self.assertIn('n === null ? t("splitCardWhoRemoved") : t("splitCardWho", n)', card)
        self.assertIn('n === null ? t("splitCardTextRemoved") : t("splitCardText", n)', card)
        self.assertIn('x.node.classList.toggle("removed", n === null);', card)
        # Renumbered with the note, at every change of a row.
        self.assertLess(card.index("const showOwn = () => {\n      renumber();"), card.index("showOwn();\n    box.append"))
        self.assertEqual(text_of("zh", "splitRowRemoved"), "已去掉")
        self.assertEqual(text_of("en", "splitRowRemoved"), "removed")

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_a_run_starts_without_a_review_page(self):
        got = run_logic("out = [L.needsGitInit(409, { code: 'not_a_git_repo' }), L.needsGitInit(409, { code: 'x' }),"
                        " L.needsGitInit(400, { code: 'not_a_git_repo' }), L.needsGitInit(409, null)]", None)
        self.assertEqual(got, [True, False, False, False])
        app = web_text("app.js")
        self.assertNotIn("/api/preview", app)
        self.assertNotIn("renderConfirm", app)
        self.assertNotIn("p.confirm", app)  # no preview fingerprint is sent with a run
        self.assertNotIn("git_init", app)
        start = function_of(app, "startRun")
        self.assertIn('return await api("POST", "/api/runs", body);', start)
        self.assertIn("if (!L.needsGitInit(e.status, e.body)) throw e;", start)
        self.assertIn("if (!ok) return null;", start)
        self.assertIn('return api("POST", "/api/runs", Object.assign({}, body, { init_git: true }));', start)
        self.assertIn("res = await startRun(body);", function_of(app, "renderNew"))
        self.assertIn('again(t("gitInitDeclined"));', function_of(app, "renderNew"))
        for lang in ("zh", "en"):
            for key in ("gitInitTitle", "gitInitText", "gitInitConfirm", "gitInitDeclined", "gitNotRepo"):
                text_of(lang, key)
        self.assertIn("Enter 开始任务", text_of("zh", "startPlaceholder"))
        self.assertIn("Enter starts the run", text_of("en", "startPlaceholder"))

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_stopping_the_server(self):
        got = run_logic("out = [L.stopResult({ stopping: true, interrupted: ['r1', 'r2'] }), L.stopResult(null),"
                        " L.stopResult({ stopping: true, interrupted: [] })]", None)
        self.assertEqual(got, [{"interrupted": ["r1", "r2"]}, {"interrupted": None}, {"interrupted": []}])
        html = web_text("index.html")
        self.assertIn('<button id="stop-server" type="button" class="danger small-btn" data-i18n="stopServer">',
                      html)
        app = web_text("app.js")
        stop = function_of(app, "stopServer")
        self.assertIn('askConfirm({ title: t("stopServerTitle")', stop)  # its focus starts on "Cancel"
        self.assertIn('res = await api("POST", "/api/server/stop", {});', stop)
        self.assertIn("serverStopped(L.stopResult(res));", stop)
        self.assertIn("cancel.focus();", function_of(app, "askConfirm"))
        stopped = function_of(app, "serverStopped")
        self.assertIn("for (const id of app.timers) clearInterval(id);", stopped)
        self.assertIn('setConn("stopped");', stopped)
        # Nothing reconnects or asks the server once it is stopped.
        self.assertIn("if (run.closed || app.stopped) return;", function_of(app, "retryLater"))
        self.assertIn("if (run.closed || app.stopped) return;", function_of(app, "startStream"))
        self.assertIn("if (app.stopped) throw", function_of(app, "api"))
        self.assertNotIn("setInterval(loadRuns, 5000);\n", app)  # kept in app.timers
        self.assertIn(
            "app.timers.push(setInterval(loadRuns, 5000), setInterval(tick, 1000), setInterval(loadSession, 30000));",
            app)
        self.assertIn("恢复任务", text_of("zh", "stopServerText"))
        self.assertIn("安全", text_of("zh", "stopServerText"))
        self.assertIn("resumed", text_of("en", "stopServerText"))
        self.assertIn("safely", text_of("en", "stopServerText"))
        for lang in ("zh", "en"):
            self.assertIn("{0}", text_of(lang, "serverStoppedText"))
            for key in ("serverStoppedNone", "serverStoppedUnconfirmed", "serverStoppedHint", "connStopped",
                        "stopServerConfirm", "stopServerOpen", "stopServerNoneOpen", "stopServerFailed"):
                text_of(lang, key)

    def test_dom_calls_never_get_a_null_child(self):
        # Integration: el() skips a null child, but the DOM's own
        # replaceChildren / append write it as the text "null" (the stopped
        # page said "null" when no run was interrupted).
        app = web_text("app.js")
        found = []
        for m in re.finditer(r"\.(replaceChildren|append|prepend|before|after)\(", app):
            depth, j, top = 1, m.end(), ""
            while depth and j < len(app):
                c = app[j]
                if c in "([{":
                    depth += 1
                elif c in ")]}":
                    depth -= 1
                elif depth == 1:
                    top += c
                j += 1
            if re.search(r"\bnull\b", top):
                found.append(app.count("\n", 0, m.start()) + 1)
        self.assertEqual(found, [], "lines of app.js that pass null to a DOM method")

    def test_the_tools_table_scrolls_in_its_own_box(self):
        # Nine columns since the limits: on a narrow window the
        # table scrolls, not the whole page.
        app = web_text("app.js")
        self.assertIn('const modelsBox = el("div", { class: "table-scroll" });', app)
        self.assertIn(".table-scroll { overflow-x: auto; max-width: 100%; }", web_text("style.css"))

    def test_the_notes_column_of_the_tools_table_has_room(self):
        # The notes were squeezed into a narrow, very tall column.
        # Each cell has its column's class; the long columns have a width of
        # their own and wrap (a long word too), the short ones stay on one line.
        app = web_text("app.js")
        info = function_of(app, "renderTeamInfo")
        self.assertIn('const col = "col-" + kind;', info)  # col-models, col-efforts
        for cls in ("col-adapter", "col-source small", "col-notes muted small", '"col-limit small limit-"'):
            self.assertIn(cls, info)
        css = web_text("style.css")
        self.assertIn("table.tools .col-adapter { white-space: nowrap; }", css)
        widths = dict(re.findall(r"table\.tools \.(col-\w+) \{ min-width: ([\d.]+)em; \}", css))
        self.assertEqual(sorted(widths), ["col-efforts", "col-limit", "col-models", "col-notes",
                                          "col-source"])
        self.assertGreaterEqual(float(widths["col-notes"]), 16)
        self.assertGreaterEqual(float(widths["col-efforts"]), 5)
        self.assertNotIn("col-efforts { overflow-wrap: anywhere; }", css)
        self.assertIn("table.tools .col-notes, table.tools .col-models { overflow-wrap: anywhere; }", css)
        self.assertNotRegex(css, r"\.col-source[^{]*\{[^}]*overflow-wrap:\s*anywhere")

    def test_the_limit_columns_of_the_tools_table_come_before_the_notes(self):
        # The four limit columns are moved before the notes, so a
        # 1024-pixel window shows them without scrolling (measured in a
        # browser: in English and in Chinese they end inside the box). The
        # headings and the cells of each row are in the same order.
        info = function_of(web_text("app.js"), "renderTeamInfo")
        self.assertIn('["colAdapter", "colModels", "colListSource", "colEfforts"]\n'
                      '          .concat(L.LIMITS.map((k) => "colLimit_" + k), ["colListNotes"])', info)
        cells = [info.index(c) for c in ('el("th", { class: "col-adapter"', 'listCell(name, st, "models")',
                                         '"col-source small"', 'listCell(name, st, "efforts")',
                                         '"col-limit small limit-"', '"col-notes muted small"')]
        self.assertEqual(cells, sorted(cells))
        # Narrow enough before the notes: what is left of a 1024-pixel window
        # (about 47em of 14-pixel text) holds the adapter's name, the lists,
        # their source and the four limits.
        css = web_text("style.css")
        widths = {k: float(v) for k, v in
                  re.findall(r"table\.tools \.(col-\w+) \{ min-width: ([\d.]+)em; \}", css)}
        before_notes = (widths["col-models"] + widths["col-source"] + widths["col-efforts"]
                        + 4 * widths["col-limit"])
        self.assertLessEqual(before_notes, 40)
        self.assertNotIn("table.tools .col-limit { white-space: nowrap; }", css)

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_the_tools_table_shows_the_limits(self):
        full = {"levels": ["chat", "read", "edit", "run"],
                "limits": {"run_network": False, "run_writes_git": True, "approval_ends_turn": None,
                           "cost": "tool"}}
        no_run = {"levels": ["read", "edit"],
                  "limits": {"run_network": None, "run_writes_git": False, "approval_ends_turn": True,
                             "cost": "estimate"}}
        old = {"levels": ["read"], "models": []}
        odd = {"limits": {"run_network": "maybe", "cost": None}}
        # An adapter that declares no level (an adapter not yet verified on a
        # real model, or codex on native Windows): all four are
        # "unverified", whatever its limits say and even without them; not
        # "na".
        no_level = {"levels": [], "limits": {"run_network": None, "run_writes_git": None,
                                             "approval_ends_turn": False, "cost": "estimate"}}
        no_level_old = {"levels": []}
        got = run_logic("out = { keys: L.LIMITS, cells: data.map((e) => L.limitCells(e)) }",
                        [full, no_run, old, odd, None, no_level, no_level_old])
        self.assertEqual(got["keys"], ["run_network", "run_writes_git", "approval_ends_turn", "cost"])
        self.assertEqual(got["cells"], [
            {"run_network": "no", "run_writes_git": "yes", "approval_ends_turn": "unverified",
             "cost": "cost_tool"},
            {"run_network": "na", "run_writes_git": "na", "approval_ends_turn": "yes",
             "cost": "cost_estimate"},
            {k: "unknown" for k in got["keys"]},
            {"run_network": "unknown", "run_writes_git": "unknown", "approval_ends_turn": "unknown",
             "cost": "unverified"},
            {k: "unknown" for k in got["keys"]},
            {k: "unverified" for k in got["keys"]},
            {k: "unverified" for k in got["keys"]}])
        for lang in ("zh", "en"):
            for key in got["keys"]:
                text_of(lang, "colLimit_" + key)
                text_of(lang, "colLimit_" + key + "Help")
            for v in ("yes", "no", "unverified", "na", "unknown", "cost_tool", "cost_estimate", "cost_none"):
                text_of(lang, "limit_" + v)
        self.assertEqual([text_of("zh", "limit_" + v) for v in ("unverified", "na", "unknown")],
                         ["未验证", "不适用", "未知"])
        self.assertEqual(text_of("en", "limit_unverified"), "not verified")
        app = web_text("app.js")
        self.assertIn('.concat(L.LIMITS.map((k) => "colLimit_" + k), ["colListNotes"])', app)
        self.assertIn('text: lim ? t("limit_" + lim[k]) : ""', app)

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_a_member_that_cannot_reach_its_model(self):
        got = run_logic("out = data.map((c) => L.errorCategoryKey(c))",
                        ["network", "auth", "quota", "denied", "other", None])
        self.assertEqual(got, ["errCat_network", "errCat_auth", "errCat_quota", "errCat_denied", None, None])
        for lang in ("zh", "en"):
            with self.subTest(lang=lang):
                for key in got[:4]:
                    text_of(lang, key)
                self.assertIn("wsl-vpnkit", text_of(lang, "errCat_network"))
                self.assertIn("systemctl is-active wsl-vpnkit", text_of(lang, "errCat_network"))
        self.assertIn("连不上模型", text_of("zh", "errCat_network"))
        self.assertIn("could not reach its model", text_of("en", "errCat_network"))
        app = web_text("app.js")
        error = app[app.index('case "agent_error":'):]
        self.assertIn("categoryNote(v.category)", error[:error.index("break;")])
        self.assertEqual(app.count("categoryNote(v.error_category)"), 2)  # work_end and dispatch_end
        self.assertIn('el("div", { class: "category-note small", text: t(key) })', function_of(app, "categoryNote"))


class BundledListPageTest(unittest.TestCase):
    """A list that is the tool's own offline catalog (codex's bundled one,
    when asking for the account's list failed) is shown as such."""

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_the_source_kind(self):
        got = run_logic("out = data.map((e) => L.listSource(e).kind)",
                        [{"models_source": "bundled"}, {"models_source": "live"},
                         {"models_source": "what"}, None])
        self.assertEqual(got, ["bundled", "live", "unknown", "unknown"])

    def test_the_words(self):
        self.assertIn('if (src.kind === "bundled") return t("srcBundled", src.reason);',
                      function_of(web_text("app.js"), "sourceText"))
        self.assertIn("没按这个账号核对", text_of("zh", "srcBundled"))
        self.assertIn("not checked against this account", text_of("en", "srcBundled"))
        for lang in ("zh", "en"):
            self.assertIn("{0}", text_of(lang, "srcBundled"))
            self.assertIn("codex debug models", text_of(lang, "askModelsHint"))


class MemberCardPageTest(unittest.TestCase):
    """The members' cards in the settings form: the title is the name (the
    id when the name is empty) and follows the name box; the id is shown,
    not edited; there is no vendor box, and a line says which vendor the
    member is used with and where that comes from; a new member's billing
    comes from the server's defaults for its adapter type."""

    DEFAULTS = {"claude-cli": {"billing": "subscription", "vendor": "anthropic"},
                "codex-cli": {"billing": "subscription", "vendor": "openai"},
                "dsh-cli": {"billing": "api", "vendor": "deepseek"},
                "openai-compatible": {"billing": "api", "vendor": None}}

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_the_card_logic(self):
        got = run_logic(
            "const b = ['claude-cli', 'codex-cli', 'dsh-cli']; const ad = data.adapters; out = {"
            " titles: [L.memberTitle({ id: 'agy', name: 'Antigravity' }), L.memberTitle({ id: 'agy', name: '  ' }),"
            "   L.memberTitle({ id: 'agy' })],"
            " types: [L.adapterType('codex-cli', ad, b), L.adapterType('my-codex', ad, b),"
            "   L.adapterType('ds-api', ad, b), L.adapterType('nowhere', ad, b), L.adapterType('codex-cli', null, b)],"
            " vendors: [L.memberVendor({ adapter: 'codex-cli' }, 'codex-cli', data.d),"
            "   L.memberVendor({ vendor: 'someone' }, 'codex-cli', data.d),"
            "   L.memberVendor({}, 'openai-compatible', data.d), L.memberVendor({}, null, data.d),"
            "   L.memberVendor({ vendor: 'acme' }, 'openai-compatible', data.d)],"
            " billing: ['codex-cli', 'claude-cli', 'dsh-cli', 'openai-compatible', null].map((x) =>"
            "   L.newMemberBilling(x, data.d)).concat([L.newMemberBilling('codex-cli', undefined)]) }",
            {"d": self.DEFAULTS, "adapters": {"my-codex": {"type": "codex-cli"},
                                              "ds-api": {"type": "openai-compatible"}}})
        self.assertEqual(got["titles"], ["Antigravity", "agy", "agy"])
        self.assertEqual(got["types"], ["codex-cli", "codex-cli", "openai-compatible", None, "codex-cli"])
        self.assertEqual(got["vendors"], [
            {"vendor": "openai", "source": "adapter", "adapterVendor": "openai"},
            {"vendor": "someone", "source": "settings", "adapterVendor": "openai"},
            {"vendor": None, "source": "none", "adapterVendor": None},
            {"vendor": None, "source": "none", "adapterVendor": None},
            {"vendor": "acme", "source": "settings", "adapterVendor": None}])
        self.assertEqual(got["billing"], ["subscription", "subscription", "api", "api", "api", "api"])

    def test_the_page_logic_matches_the_server(self):
        # The defaults the page gets are the server's; the vendor rule is the
        # same as Settings.vendor_of (own vendor, else the adapter type's).
        from crewdesk.settings import ADAPTER_TYPES, adapter_defaults
        for name, want in self.DEFAULTS.items():
            self.assertEqual(adapter_defaults(name), want)
        self.assertIn("openai-compatible", ADAPTER_TYPES)

    def test_the_card(self):
        app = web_text("app.js")
        form = function_of(app, "renderSettingsForm")
        self.assertIn('const title = el("strong", { text: L.memberTitle(m) });', form)
        self.assertIn('el("legend", null, title)', form)
        self.assertIn("oninput: () => { title.textContent = L.memberTitle(m); } }", form)
        self.assertNotIn('el("strong", { text: m.id })', form)
        # The id where the vendor box was, shown, not edited.
        self.assertLess(form.index('field(t("fBilling")'), form.index('readonlyField(t("fId"), base.concat("id"), m.id, t("idReadonlyNote"))'))
        self.assertLess(form.index('readonlyField(t("fId")'), form.index('choiceField(t("fModel")'))
        self.assertNotIn('"vendor"', form)
        self.assertNotIn("fVendor", app)
        self.assertIn("vendorLine(m, d.adapters, s),", form)
        # No adapter names in the page: the billing comes from the server.
        self.assertNotIn("claude|agy", app)
        self.assertIn("billing: L.newMemberBilling(type, s.adapter_defaults) });", form)
        # The name box tells the title at every key; no redraw of the form.
        field = function_of(app, "field")
        self.assertIn('input.addEventListener("input", () => {', field)
        self.assertNotIn("rerender", field)
        readonly = function_of(app, "readonlyField")
        self.assertIn('el("code", { class: "readonly-value", text: value })', readonly)
        self.assertNotIn('"input"', readonly)
        line = function_of(app, "vendorLine")
        self.assertIn("L.memberVendor(m, type, s.adapter_defaults)", line)
        css = web_text("style.css")
        self.assertIn(".readonly-value {", css)
        self.assertIn("border: 1px dashed var(--line)", css)

    def test_the_words(self):
        for lang in ("zh", "en"):
            with self.subTest(lang=lang):
                text_of(lang, "fId")
                self.assertIn("@", text_of(lang, "idReadonlyNote"))
                for key in ("vendorLine_settings", "vendorLine_adapter", "vendorLine_none"):
                    self.assertIn("{0}", text_of(lang, key))
                self.assertIn("{2}", text_of(lang, "vendorLine_differs"))
                self.assertIn("JSON", text_of(lang, "vendorHint"))
                with self.assertRaises(AssertionError):
                    text_of(lang, "fVendor")
        self.assertIn("保存后不能改", text_of("zh", "idReadonlyNote"))
        self.assertIn("删掉这个成员再重新添加", text_of("zh", "idReadonlyNote"))
        self.assertIn("cannot be changed after saving", text_of("en", "idReadonlyNote"))
        self.assertIn("remove the member and add it again", text_of("en", "idReadonlyNote"))
        self.assertIn("按适配器 {1} 的默认", text_of("zh", "vendorLine_adapter"))
        self.assertIn("the default of adapter {1}", text_of("en", "vendorLine_adapter"))


class DisplayValueTest(unittest.TestCase):
    """Values of a closed set are shown capitalized, with the page's own
    words after them where it has them; option values and what is saved
    stay lowercase. Field labels are words, with the settings key in small
    type and as the tooltip."""

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_display_value(self):
        got = run_logic(
            "out = { plain: data.plain.map((v) => L.displayValue(v)),"
            " glossed: [L.displayValue('read', '只读', 'zh'), L.displayValue('edit', 'may edit files', 'en'),"
            "   L.displayValue('subscription', 'subscription', 'en'), L.displayValue('subscription', '订阅', 'zh'),"
            "   L.displayValue('api', 'API', 'zh'), L.displayValue('run', '  ', 'zh'), L.displayValue('run', null, 'zh')],"
            " keys: [L.valueGlossKey('level', 'read'), L.valueGlossKey('billing', 'subscription'),"
            "   L.valueGlossKey('billing', 'api'), L.valueGlossKey('billing', 'other'), L.valueGlossKey('effort', 'high'),"
            "   L.valueGlossKey('role', 'test'), L.valueGlossKey('level', '')],"
            " fieldKeys: data.paths.map((p) => L.fieldKey(p)) }",
            {"plain": ["chat", "read", "edit", "run", "low", "medium", "high", "xhigh", "max", "ultra",
                       "subscription", "api", "first", "every", "off", "ask", "warn", "test", "review",
                       "split-part", "XHigh", "Read", "", None, "规划"],
             "paths": [["dispatcher_level"], ["members", 3, "ceiling"], ["members", 0, "budget", "usd"],
                       ["members", 1, "price", "input_per_mtok"], ["guards", "max_steps"],
                       ["max_result_chars"], ["members"], []]})
        self.assertEqual(got["plain"], [
            "Chat", "Read", "Edit", "Run", "Low", "Medium", "High", "XHigh", "Max", "Ultra",
            "Subscription", "API", "First", "Every", "Off", "Ask", "Warn", "Test", "Review",
            "Split-part", "XHigh", "Read", "", "", "规划"])
        self.assertEqual(got["glossed"], ["Read（只读）", "Edit (may edit files)", "Subscription",
                                          "Subscription（订阅）", "API", "Run", "Run"])
        self.assertEqual(got["keys"], ["level_read", "billingSubscription", "billingApi", None, None, None, None])
        self.assertEqual(got["fieldKeys"], ["dispatcher_level", "ceiling", "budget.usd",
                                            "price.input_per_mtok", "max_steps", "max_result_chars",
                                            "members", ""])

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_a_label_that_only_repeats_its_key(self):
        # The small key is left out when the label is the key's last segment
        # in other letter case (spaces and brackets aside); the Chinese labels
        # never are.
        fields = {"fDispatcher": ["dispatcher"], "fDispatcherLevel": ["dispatcher_level"],
                  "fDispatcherModel": ["dispatcher_model"], "fDispatcherEffort": ["dispatcher_effort"],
                  "fName": ["members", 0, "name"], "fAdapter": ["members", 0, "adapter"],
                  "fCeiling": ["members", 0, "ceiling"], "fBilling": ["members", 0, "billing"],
                  "fId": ["members", 0, "id"], "fModel": ["members", 0, "model"],
                  "fEffort": ["members", 0, "effort"], "fBudgetUsd": ["members", 0, "budget", "usd"],
                  "fBudgetTokens": ["members", 0, "budget", "tokens"],
                  "fPriceIn": ["members", 0, "price", "input_per_mtok"],
                  "fStrengths": ["members", 0, "strengths"], "fWriteApproval": ["guards", "write_approval"],
                  "fFinishCheck": ["guards", "finish_check"], "fMaxSteps": ["guards", "max_steps"],
                  "fMaxResultChars": ["max_result_chars"]}
        pairs = [[text_of(lang, name), path] for lang in ("en", "zh") for name, path in fields.items()]
        got = run_logic(
            "out = { fields: data.pairs.map(([label, path]) => L.labelRepeatsKey(label, L.fieldKey(path))),"
            " odd: data.odd.map(([label, key]) => L.labelRepeatsKey(label, key)) }",
            {"pairs": pairs,
             "odd": [["Name (shown)", "name"], ["Name（名字）", "name"], [" N a m e ", "name"],
                     ["Budget (USD)", "budget.usd"], ["Usd", "budget.usd"], ["Max steps", "max_steps"],
                     ["", ""], ["Name", ""], ["", "name"], [None, None], ["名字", "name"]]})
        hidden = [name for (name, _), shown in zip(fields.items(), got["fields"][:len(fields)]) if shown]
        self.assertEqual(hidden, ["fDispatcher", "fName", "fAdapter", "fCeiling", "fBilling", "fId",
                                  "fModel", "fEffort", "fStrengths"])
        self.assertEqual(got["fields"][len(fields):], [False] * len(fields))  # Chinese
        self.assertEqual(got["odd"], [True, True, True, False, True, False, False, False, False, False,
                                      False])

    def test_the_glosses_are_the_pages_own_words(self):
        # No new words for values: the glosses are the existing level and
        # billing texts.
        self.assertEqual(text_of("zh", "level_read"), "只读")
        self.assertEqual(text_of("zh", "billingSubscription"), "订阅")
        for lang in ("zh", "en"):
            for lv in ("chat", "read", "edit", "run"):
                text_of(lang, "level_" + lv)

    def test_where_values_are_shown(self):
        app = web_text("app.js")
        value_text = function_of(app, "valueText")
        self.assertIn("L.valueGlossKey(kind, value)", value_text)
        self.assertIn("L.displayValue(value, key && has(key) ? t(key) : null, app.lang)", value_text)
        # Timeline and card tags: "档位 Run", "角色 Test", "强度 High".
        for raw in ('t("level", v.level)', 't("level", dec.level)', 't("level", h.level)', 't("level", e.level)',
                    't("role", v.role)', 't("role", dec.role)', 't("role", h.role)', 't("role", e.role)',
                    't("effort", v.effort)', 't("effort", dec.effort)'):
            # (not as the end of "valueText(...)", which is what replaced it)
            self.assertIsNone(re.search(r"(?<![A-Za-z])" + re.escape(raw), app), raw)
        self.assertEqual(app.count('t("level", valueText("level", '), 6)
        self.assertEqual(app.count('t("role", valueText("role", '), 7)
        self.assertEqual(app.count('t("effort", valueText("effort", '), 2)
        self.assertIn('valueText("effort", v.dispatcher_effort)', app)
        # Team table, checks, cost, roles line, tools table, level pickers.
        self.assertIn('el("td", { text: valueText("level", m.ceiling) })', app)
        self.assertIn('valueText("effort", m.effort)', app)
        self.assertIn('m.levels.map((lv) => valueText("level", lv))', app)
        self.assertIn('L.costBillingText(r.billing, t("billingSubscription"), t("billingApi"), app.lang)', app)
        self.assertIn('roles.map((r) => valueText("role", r))', app)
        self.assertIn('items.map((x) => valueText("effort", x))', app)
        self.assertEqual(app.count('text: valueText("level", lv, true)'), 2)
        self.assertNotIn('text: t("level_" + lv)', app)
        # The form: options keep their values, their text is capitalized.
        field = function_of(app, "field")
        self.assertIn("el(\"option\", { value: o, text: shown(o, true) })", field)
        self.assertIn('t("notSetDefault", shown(opts.def, false))', field)
        form = function_of(app, "renderSettingsForm")
        for kind, n in (('kind: "level"', 2), ('kind: "billing"', 1), ('kind: "mode"', 2)):
            self.assertEqual(form.count(kind), n, kind)
        choice = function_of(app, "choiceField")
        self.assertIn('opts.kind === "efforts" ? L.displayValue(v) : String(v)', choice)
        self.assertIn('o.kind === "listed" ? show(o.value)', choice)
        # Model names are never capitalized.
        self.assertNotIn("displayValue(m.model", app)
        self.assertNotIn('valueText("model"', app)

    def test_field_labels(self):
        app = web_text("app.js")
        label = function_of(app, "fieldLabel")
        self.assertIn("L.fieldKey(path)", label)
        self.assertIn('"data-field-key": key', label)
        self.assertNotIn('class: "field-key"', label)
        self.assertIn("fieldLabel(label, path)", function_of(app, "field"))
        self.assertIn("fieldLabel(label, path)", function_of(app, "choiceField"))
        self.assertIn("fieldLabel(label, path)", function_of(app, "readonlyField"))
        form = function_of(app, "renderSettingsForm")
        # Every field has a label in words: no bare key as a label.
        self.assertIsNone(re.search(r'field\("[a-z_]+"', form))
        self.assertIn(".field-key {", web_text("style.css"))
        labels = ["fDispatcher", "fDispatcherLevel", "fDispatcherModel", "fDispatcherEffort", "fName",
                  "fAdapter", "fCeiling", "fBilling", "fId", "fModel", "fEffort", "fBudgetUsd",
                  "fBudgetTokens", "fPriceIn", "fPriceOut", "fPriceCached", "fPriceCacheWrite", "fStrengths",
                  "fWriteApproval", "fFinishCheck", "fDifferentVendorReview", "fMaxSteps", "fMaxTotalUsd",
                  "fMaxDispatcherTurns", "fMaxRejections", "fIdenticalAssignments", "fMaxAttachChars",
                  "fMaxResultChars", "fProjectRecordRuns", "fProjectRecordKept", "fProjectRecordKeptChars"]
        for key in labels:
            self.assertIn(f'"{key}"', form)
            zh, en = text_of("zh", key), text_of("en", key)
            # The key is not in the words any more (it is shown apart).
            self.assertIsNone(re.search(r"[a-z]+_[a-z]+|\.[a-z]", zh + en), key)
            self.assertTrue(en[0].isupper(), key)
        self.assertIn("{0}", text_of("zh", "fieldKeyTitle"))
        self.assertIn("{0}", text_of("en", "fieldKeyTitle"))
        self.assertEqual((text_of("en", "yes"), text_of("en", "no")), ("Yes", "No"))
        # The vendor lines name the guard as its label does.
        self.assertIn(text_of("zh", "fDifferentVendorReview"), text_of("zh", "vendorLine_none"))
        self.assertIn(text_of("en", "fDifferentVendorReview").lower(), text_of("en", "vendorLine_none").lower())


class LaunchPolishTest(unittest.TestCase):
    """0.1.0 pre-launch polish: token hash reload after stop, member usable
    levels, composer select width, stopped-server sidebar state, capitalized
    English run statuses, per-run tab memory, Chinese resume wording."""

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_token_hash_and_reload_after_server_stop(self):
        good = "a" * 32
        got = run_logic(
            "out = [L.tokenFromHash('#token=' + data), L.tokenFromHash('#token=short'),"
            " L.tokenFromHash('#token=bad!char' + data), L.tokenFromHash('#other'), L.tokenFromHash('')]",
            good)
        self.assertEqual(got, [good, None, None, None, None])
        app = web_text("app.js")
        self.assertIn("L.tokenFromHash(location.hash)", function_of(app, "readToken"))
        self.assertIn("return !!tok;", function_of(app, "readToken"))
        main = function_of(app, "main")
        self.assertIn("const got = readToken();", main)
        self.assertIn("if (app.stopped) {\n        if (got) location.reload();\n        return;\n      }", main)

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_usable_levels_limit_direct_and_race_pickers(self):
        out = run_logic(
            "out = {"
            " fallback: L.levelChoices('edit'),"
            " codex: L.levelChoices('run', ['read', 'run']),"
            " codexRead: L.levelChoices('read', ['read', 'run']),"
            " empty: L.levelChoices('run', []),"
            " raceWithCodex: L.raceLevels(['claude', 'codex'], { claude: 'run', codex: 'run' },"
            "   { claude: ['chat', 'read', 'edit', 'run'], codex: ['read', 'run'] }),"
            " raceDefault: L.defaultRaceLevel(L.raceLevels(['claude', 'codex'], { claude: 'run', codex: 'run' },"
            "   { claude: ['chat', 'read', 'edit', 'run'], codex: ['read', 'run'] })),"
            " racePlanEdit: L.modePlan('race', { members: ['claude', 'codex'], level: 'edit', comparer: null,"
            "   ids: ['claude', 'codex'], dispatcher: 'claude', ceilings: { claude: 'run', codex: 'run' },"
            "   levels: { claude: ['chat', 'read', 'edit', 'run'], codex: ['read', 'run'] }, text: 'hi' }),"
            " racePlanRun: L.modePlan('race', { members: ['claude', 'codex'], level: 'run', comparer: null,"
            "   ids: ['claude', 'codex'], dispatcher: 'claude', ceilings: { claude: 'run', codex: 'run' },"
            "   levels: { claude: ['chat', 'read', 'edit', 'run'], codex: ['read', 'run'] }, text: 'hi' })"
            "}", None)
        self.assertEqual(out["fallback"], ["chat", "read", "edit"])
        self.assertEqual(out["codex"], ["read", "run"])
        self.assertEqual(out["codexRead"], ["read"])
        self.assertEqual(out["empty"], [])
        self.assertEqual(out["raceWithCodex"], ["read", "run"])
        self.assertEqual(out["raceDefault"], "run")
        self.assertEqual((out["racePlanEdit"]["ok"], out["racePlanEdit"]["code"]), (False, "level_ceiling"))
        self.assertTrue(out["racePlanRun"]["ok"])
        app = web_text("app.js")
        self.assertIn("L.levelChoices((info.ceilings || {})[p.member], (info.levels || {})[p.member])", app)
        self.assertIn("L.raceLevels(mb.ticks, info.ceilings, info.levels)", app)

    def test_composer_select_width_auto(self):
        self.assertIn(".composer-row select { width: auto; }", web_text("style.css"))

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_runs_after_server_stop_clears_here_driver(self):
        runs = [
            {"run_id": "r1", "status": "running", "driver": {"by": "here", "busy": True}},
            {"run_id": "r2", "status": "waiting", "driver": {"by": "here", "busy": False}},
            {"run_id": "r3", "status": "running", "driver": {"by": "elsewhere", "pid": 99}},
            {"run_id": "r4", "status": "finished", "ended": True, "driver": {"by": "nobody"}},
        ]
        got = run_logic("out = L.runsAfterStop(data)", runs)
        self.assertEqual([r["driver"] for r in got], [
            {"by": "nobody"}, {"by": "nobody"}, {"by": "elsewhere", "pid": 99}, {"by": "nobody"}])
        stopped = function_of(web_text("app.js"), "serverStopped")
        self.assertIn("app.runs = L.runsAfterStop(app.runs);", stopped)
        self.assertIn("renderRuns();", stopped)
        self.assertIn("updateTitle();", stopped)

    def test_english_run_statuses_are_capitalized(self):
        keys = ("statusRunning", "statusWaiting", "statusWaitingAway", "statusWaitingMessage",
                "statusFinished", "statusStopped", "statusInterrupted", "statusElsewhere",
                "statusUnreadable")
        for key in keys:
            with self.subTest(key=key):
                text = text_of("en", key)
                self.assertTrue(text[0].isupper(), f"{key} = {text!r}")

    def test_tab_is_restored_only_for_the_same_run(self):
        fn = function_of(web_text("app.js"), "openRun")
        self.assertIn("const prevRun = sessionStorage.getItem(RUN_KEY);", fn)
        self.assertLess(fn.index("const prevRun = sessionStorage.getItem(RUN_KEY);"),
                        fn.index("sessionStorage.setItem(RUN_KEY, id);"))
        self.assertIn("const tab = prevRun === id ? sessionStorage.getItem(TAB_KEY) : null;", fn)
        self.assertIn("if (prevRun !== id) sessionStorage.removeItem(TAB_KEY);", fn)

    def test_chinese_resume_wording_is_unified(self):
        zh_block = web_text("i18n.js").split("\n  zh: {\n", 1)[1].split("\n  },", 1)[0]
        self.assertNotIn("续跑", zh_block)
        self.assertEqual(text_of("zh", "resume"), "恢复任务")
        self.assertEqual(text_of("zh", "resumedLine"), "恢复了这个任务")
        self.assertIn("恢复任务", text_of("zh", "composerNotHere"))
        self.assertNotIn("「继续」", text_of("zh", "composerNotHere"))

    def test_home_team_table_shows_member_name_with_id_fallback(self):
        fn = function_of(web_text("app.js"), "renderHome")
        self.assertIn('(typeof m.name === "string" && m.name.trim()) ? m.name.trim() : m.id', fn)
        self.assertNotIn('el("td", { text: m.id })', fn)
        if NODE is not None:
            script = (
                "const fn = (m) => (typeof m.name === 'string' && m.name.trim()) ? m.name.trim() : m.id;"
                "console.log(JSON.stringify([{id:'a',name:'Alice'},{id:'b',name:'  '},{id:'c'}].map(fn)));"
            )
            done = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(done.stdout), ["Alice", "b", "c"])


class DirectionBPageTest(unittest.TestCase):
    """UI Direction B ('对话群') tokens, theme toggle, vendor-neutral avatars,
    merged dispatcher bubbles, sticky pending bar, quick @ chips, and
    pre-release #11 (no dispatcher note box on direct @name pauses)."""

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_direct_pause_hides_dispatcher_note_box(self):
        cases = [
            {"kind": "message"},
            {"kind": "guard", "rule": "write_approval"},
            {"kind": "guard", "rule": "write_approval", "message": "m2"},
            {"kind": "snapshot", "message": "m2"},
            {"kind": "guard", "rule": "write_approval", "message": "m2", "mode": "race"},
            {"kind": "split", "message": "m3", "mode": "split"},
            None,
        ]
        got = run_logic("out = data.map((p) => L.pauseHasNote(p))", cases)
        self.assertEqual(got, [False, True, False, False, True, True, False])

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_theme_avatar_and_merge_helpers(self):
        got = run_logic(
            "out = {"
            " themes: [L.normalizeTheme('dark'), L.normalizeTheme('light'),"
            "   L.normalizeTheme('system'), L.normalizeTheme('other'), L.normalizeTheme(null)],"
            " next: [L.nextTheme('system'), L.nextTheme('dark'), L.nextTheme('light')],"
            " initials: [L.memberInitials('claude', 'Claude'), L.memberInitials('dsh', ''),"
            "   L.memberInitials('x', '小明'), L.memberInitials('a', 'A'), L.memberInitials('', '')],"
            " tones: ['claude', 'agy', 'dsh', 'codex'].map((id) => L.memberTone(id)),"
            " toneSame: L.memberTone('claude') === L.memberTone('claude'),"
            " differs: [L.modelDiffers('sonnet', 'opus'), L.modelDiffers('Sonnet', 'sonnet'),"
            "   L.modelDiffers('', 'opus'), L.modelDiffers(null, 'opus')],"
            " merge: [L.canMergeDecision({ hasDecision: false }, { kind: 'decision' }),"
            "   L.canMergeDecision({ hasDecision: true }, { kind: 'decision' }),"
            "   L.canMergeDecision(null, { kind: 'decision' }),"
            "   L.canMergeDecision({ hasDecision: false }, { kind: 'work_start' })]"
            "}", None)
        self.assertEqual(got["themes"], ["dark", "light", "system", "system", "system"])
        self.assertEqual(got["next"], ["dark", "light", "system"])
        self.assertEqual(got["initials"], ["Cl", "Ds", "小", "A", "?"])
        self.assertTrue(all(isinstance(t, int) and 0 <= t <= 5 for t in got["tones"]))
        self.assertTrue(got["toneSame"])
        self.assertEqual(got["differs"], [True, False, False, False])
        self.assertEqual(got["merge"], [True, False, False, False])

    def test_direction_b_palette_guard_color_and_csp(self):
        css = web_text("style.css")
        html = web_text("index.html")
        app = web_text("app.js")
        # Dark 0.7 baseline under both prefers-color-scheme and explicit data-theme="dark".
        for tok in ("--bg: #12141a", "--surface: #1c1f28", "--side: #0e1015",
                    "--accent: #98a3ff", "--disp: #cfa8f5", "--wait: #f3bf66"):
            with self.subTest(tok=tok):
                self.assertEqual(css.count(tok), 2)
        self.assertIn(':root:not([data-theme="light"])', css)
        self.assertIn(':root[data-theme="dark"]', css)
        # Guard color is amber, not red.
        self.assertIn("--guard: var(--wait);", css)
        self.assertNotIn("--guard: var(--bad)", css)
        # UI font on prose/controls.
        self.assertIn("font: 14.5px/1.55 var(--ui);", css)
        self.assertRegex(css, r"pre\.text \{[^}]*font-family: var\(--ui\);")
        # Strict CSP: no inline style attrs or data: URLs.
        self.assertNotRegex(html, r'\sstyle\s*=')
        self.assertNotRegex(app, r'\bstyle\s*:')
        self.assertNotIn("data:image", html + css + app)
        # Key UI hooks exist.
        self.assertIn('id="theme"', html)
        self.assertIn("pending-bar", app)
        self.assertIn("quick-at", app)
        self.assertIn("meta-details", app)
        self.assertIn("L.canMergeDecision(", app)
        self.assertIn("L.memberInitials(", app)
        self.assertIn("L.modelDiffers(", app)
        # No vendor brand names in executable JS (ignoring comments).
        code_only = "\n".join(line for line in app.splitlines() if not line.lstrip().startswith("//"))
        self.assertNotRegex(code_only, r"(?i)claude|codex|deepseek|anthropic|openai")


class CopyPolishBatch4Test(unittest.TestCase):
    """0.1.2 batch 4 (C1-C8): localized note explanations, concise Cost tab
    billing text, hiding duplicate mode step roles, and interrupted direct/mode
    resume hint."""

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_note_explain_and_i18n_keys(self):
        cases = [
            {"kind": "note", "note_kind": "snapshot", "of": "a2", "error": False, "changes": 3},
            {"kind": "note", "note_kind": "snapshot", "of": "a2", "error": False, "changes": 0},
            {"kind": "note", "note_kind": "snapshot", "of": "a2", "error": True, "changes": 0},
            {"kind": "note", "note_kind": "undo", "undo_id": "u1", "target": "a2", "mode": "alone", "error": False},
            {"kind": "note", "note_kind": "undo", "undo_id": "u2", "target": "a2", "mode": "and_later", "error": False},
            {"kind": "note", "note_kind": "undo", "undo_id": "u3", "target": "a3", "mode": "alone",
             "purpose": "race_restore", "message": "m2", "error": False},
            {"kind": "note", "note_kind": "undo", "undo_id": "u4", "target": "a3", "mode": "alone",
             "purpose": "race_pick", "message": "m2", "error": False},
            {"kind": "note", "note_kind": "undo", "undo_id": "u5", "target": "a2", "mode": "alone", "error": True},
            {"kind": "note", "note_kind": "snapshots_removed", "count": 4},
            {"kind": "note", "text": "plain"},
            {"kind": "other"},
        ]
        got = run_logic("out = data.map((v) => L.noteExplain(v))", cases)
        self.assertEqual(got, [
            ["note_snapshot_changes", ["a2", 3]],
            ["note_snapshot_clean", ["a2"]],
            ["note_snapshot_failed", ["a2"]],
            ["note_undo_alone", ["u1", "a2"]],
            ["note_undo_and_later", ["u2", "a2"]],
            ["note_undo_race_restore", ["a3", "m2"]],
            ["note_undo_race_pick", ["a3", "m2"]],
            ["note_undo_failed", ["u5", "a2"]],
            ["note_snapshots_removed", [4]],
            None,
            None,
        ])
        for item in got:
            if item:
                for lang in ("zh", "en"):
                    self.assertTrue(text_of(lang, item[0]).strip())

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_cost_billing_text_and_settings_kept(self):
        got = run_logic(
            "out = [L.costBillingText('subscription', '订阅', 'API', 'zh'),"
            " L.costBillingText('api', '订阅', 'API', 'zh'),"
            " L.costBillingText('subscription', 'subscription', 'API', 'en'),"
            " L.costBillingText('api', 'subscription', 'API', 'en')]", None)
        self.assertEqual(got, ["订阅", "API", "Subscription", "API"])
        app = web_text("app.js")
        self.assertIn('field(t("fBilling"), d, base.concat("billing"), { options: s.billing, kind: "billing"', app)

    def test_app_hooks_for_c2_c4_c8(self):
        app = web_text("app.js")
        self.assertIn('explained(L.noteExplain(v), v.text, "small")', app)
        self.assertIn('partTag(v.part), !v.step && v.role ? tag(t("role", valueText("role", v.role))) : null,', app)
        self.assertIn("if (p.last_interrupted) {", app)
        self.assertIn('t("pendingWaitInterrupted")', app)
        for lang in ("zh", "en"):
            self.assertTrue(text_of(lang, "pendingWaitInterrupted").strip())

    def test_server_note_metadata_and_last_interrupted_context(self):
        from crewdesk.protocol import LogRecord, PauseKind, RecordType, Source
        from crewdesk.engine.log import RunState
        # SNAPSHOT, UNDO, SNAPSHOTS_REMOVED metadata in record_view.
        tree = "0" * 40
        refs_hash = "a" * 64
        git_state = {"head": tree, "branch": "main", "refs": refs_hash}
        replayer = server.Replayer()
        cfg = team().to_json()
        replayer.apply(LogRecord(
            seq=1, ts="2026-12-27T00:00:01+00:00", type=RecordType.RUN_STARTED, source=Source.USER,
            data={"run_id": "r0", "request": "@cat edit", "to": "cat", "level": "edit"}))
        replayer.apply(LogRecord(
            seq=2, ts="2026-12-27T00:00:01+00:00", type=RecordType.RUN_CONFIG, source=Source.ENGINE,
            data={"config": cfg, "workdir": "/tmp/p"}))
        replayer.apply(LogRecord(
            seq=3, ts="2026-12-27T00:00:02+00:00", type=RecordType.SNAPSHOT, source=Source.ENGINE,
            data={"snapshot_id": "s1", "kind": "before", "of": "a1", "tree": tree,
                  "ref": "refs/crewdesk/r0/s1", "files": 2, "bytes": 10, "not_covered": [], "git": git_state}))
        replayer.apply(LogRecord(
            seq=4, ts="2026-12-27T00:00:03+00:00", type=RecordType.ASSIGNMENT_STARTED, source=Source.ENGINE,
            data={"assignment_id": "a1", "member": "cat", "adapter": "cat-tool", "purpose": "work",
                  "message": "m1", "snapshot": "s1",
                  "turn": {"member": "cat", "level": "edit", "brief": "edit", "workdir": "/tmp/p"}}))
        replayer.apply(LogRecord(
            seq=5, ts="2026-12-27T00:00:04+00:00", type=RecordType.ASSIGNMENT_FINISHED, source=Source.ENGINE,
            data={"assignment_id": "a1", "status": "ok"}))
        snap_after = LogRecord(
            seq=6, ts="2026-12-27T00:00:05+00:00", type=RecordType.SNAPSHOT, source=Source.ENGINE,
            data={"snapshot_id": "s2", "kind": "after", "of": "a1", "tree": tree,
                  "ref": "refs/crewdesk/r0/s2", "files": 2, "bytes": 12, "not_covered": [], "git": git_state,
                  "changes": [{"path": "a.py", "change": "modified"}, {"path": "b.py", "change": "added"}],
                  "git_changes": []})
        v_snap = replayer.apply(snap_after)["view"]
        self.assertEqual((v_snap["kind"], v_snap["note_kind"], v_snap["of"], v_snap["error"], v_snap["changes"]),
                         ("note", "snapshot", "a1", False, 2))
        replayer.apply(LogRecord(
            seq=7, ts="2026-12-27T00:00:05+00:00", type=RecordType.SNAPSHOT, source=Source.ENGINE,
            data={"snapshot_id": "s3", "kind": "before", "of": "u1", "tree": tree,
                  "ref": "refs/crewdesk/r0/s3", "files": 2, "bytes": 12, "not_covered": [], "git": git_state}))
        replayer.apply(LogRecord(
            seq=8, ts="2026-12-27T00:00:06+00:00", type=RecordType.SNAPSHOT, source=Source.ENGINE,
            data={"snapshot_id": "s4", "kind": "after", "of": "u1", "tree": tree,
                  "ref": "refs/crewdesk/r0/s4", "files": 2, "bytes": 10, "not_covered": [], "git": git_state,
                  "changes": [], "git_changes": []}))
        undo_rec = LogRecord(
            seq=9, ts="2026-12-27T00:00:06+00:00", type=RecordType.UNDO, source=Source.USER,
            data={"undo_id": "u1", "target": "a1", "mode": "alone", "undoes": ["a1"], "restores": [], "overwrote": []})
        v_undo = replayer.apply(undo_rec)["view"]
        self.assertEqual((v_undo["kind"], v_undo["note_kind"], v_undo["undo_id"], v_undo["target"], v_undo["mode"],
                          v_undo["error"]),
                         ("note", "undo", "u1", "a1", "alone", False))
        replayer.apply(LogRecord(
            seq=10, ts="2026-12-27T00:00:07+00:00", type=RecordType.RUN_FINISHED, source=Source.USER,
            data={"status": "stopped"}))
        rem_rec = LogRecord(
            seq=11, ts="2026-12-27T00:00:07+00:00", type=RecordType.SNAPSHOTS_REMOVED, source=Source.USER,
            data={"refs": ["refs/crewdesk/r0/s1", "refs/crewdesk/r0/s2"]})
        v_rem = replayer.apply(rem_rec)["view"]
        self.assertEqual((v_rem["kind"], v_rem["note_kind"], v_rem["count"]),
                         ("note", "snapshots_removed", 2))

        # pause_context marks last_interrupted only when the latest direct/mode step was interrupted.
        st_int = RunState()
        st_int.apply(LogRecord(
            seq=1, ts="2026-12-27T00:00:01+00:00", type=RecordType.RUN_STARTED, source=Source.USER,
            data={"run_id": "r1", "request": "@cat hi", "to": "cat", "level": "read"}))
        st_int.apply(LogRecord(
            seq=2, ts="2026-12-27T00:00:01+00:00", type=RecordType.RUN_CONFIG, source=Source.ENGINE,
            data={"config": cfg, "workdir": "/tmp/p"}))
        st_int.apply(LogRecord(
            seq=3, ts="2026-12-27T00:00:02+00:00", type=RecordType.ASSIGNMENT_STARTED, source=Source.ENGINE,
            data={"assignment_id": "a1", "member": "cat", "adapter": "cat-tool", "purpose": "work",
                  "message": "m1",
                  "turn": {"member": "cat", "level": "read", "brief": "hi", "workdir": "/tmp/p"}}))
        st_int.apply(LogRecord(
            seq=4, ts="2026-12-27T00:00:03+00:00", type=RecordType.ASSIGNMENT_FINISHED, source=Source.ENGINE,
            data={"assignment_id": "a1", "status": "error",
                  "error": {"category": "other", "message": "interrupted: engine stopped"}}))
        self.assertTrue(server.pause_context(st_int, PauseKind.MESSAGE, None).get("last_interrupted"))

        st_ok = RunState()
        st_ok.apply(LogRecord(
            seq=1, ts="2026-12-27T00:00:01+00:00", type=RecordType.RUN_STARTED, source=Source.USER,
            data={"run_id": "r2", "request": "@cat hi", "to": "cat", "level": "read"}))
        st_ok.apply(LogRecord(
            seq=2, ts="2026-12-27T00:00:01+00:00", type=RecordType.RUN_CONFIG, source=Source.ENGINE,
            data={"config": cfg, "workdir": "/tmp/p"}))
        st_ok.apply(LogRecord(
            seq=3, ts="2026-12-27T00:00:02+00:00", type=RecordType.ASSIGNMENT_STARTED, source=Source.ENGINE,
            data={"assignment_id": "a1", "member": "cat", "adapter": "cat-tool", "purpose": "work",
                  "message": "m1",
                  "turn": {"member": "cat", "level": "read", "brief": "hi", "workdir": "/tmp/p"}}))
        st_ok.apply(LogRecord(
            seq=4, ts="2026-12-27T00:00:03+00:00", type=RecordType.ASSIGNMENT_FINISHED, source=Source.ENGINE,
            data={"assignment_id": "a1", "status": "ok"}))
        self.assertNotIn("last_interrupted", server.pause_context(st_ok, PauseKind.MESSAGE, None))

    def test_app_never_shadows_logic_helper_L(self):
        app = web_text("app.js")
        decls = re.findall(r"\b(?:const|let|var)\s+L\s*=", app)
        self.assertEqual(len(decls), 1, f"expected only outer const L declaration, got: {decls}")

    @unittest.skipIf(NODE is None, "Node.js is not installed")
    def test_render_cost_runs_in_node_both_languages(self):
        app = web_text("app.js")
        fns = ("t", "has", "el", "num", "usd", "partsText", "usdCell", "tokenCell", "valueText", "renderCost")
        src = "\n".join(function_of(app, name) for name in fns)
        script = r"""
const fs = require('fs');
const vm = require('vm');
const i18nSrc = fs.readFileSync(process.argv[1], 'utf8');
const logicSrc = fs.readFileSync(process.argv[2], 'utf8');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
class FakeNode {
  constructor(tag) {
    this.tag = tag;
    this.props = {};
    this.children = [];
    this.textContent = '';
  }
  append(...xs) { this.children.push(...xs); }
  replaceChildren(...xs) { this.children = [...xs]; this.textContent = ''; }
  setAttribute(k, v) { this.props[k] = v; }
  addEventListener() {}
}
const sandbox = {
  window: {},
  Node: FakeNode,
  document: { createElement: (tag) => new FakeNode(tag), createTextNode: (s) => String(s) },
  app: { lang: 'zh' },
};
vm.createContext(sandbox);
vm.runInContext(i18nSrc, sandbox);
vm.runInContext(logicSrc, sandbox);
sandbox.TEXT = sandbox.window.CREWDESK_TEXT;
sandbox.L = sandbox.window.CREWDESK_LOGIC;
vm.runInContext(payload.src, sandbox);
function collectText(node) {
  if (typeof node === 'string') return [node];
  if (!node) return [];
  const out = [];
  if (node.textContent) out.push(node.textContent);
  for (const c of node.children || []) out.push(...collectText(c));
  return out;
}
const res = {};
for (const lang of ['zh', 'en']) {
  sandbox.app.lang = lang;
  const box = new FakeNode('section');
  sandbox.renderCost(box, payload.summary);
  res[lang] = collectText(box);
}
process.stdout.write(JSON.stringify(res));
"""
        summary = {
            "total": {"usd": 0.05, "subscription_usd": 0.02, "unknown": 0, "tokens": 1200},
            "rows": [
                {"member": "lead", "purpose": "dispatch", "billing": "subscription", "counted": False,
                 "turns": 1, "input_tokens": 500, "output_tokens": 100,
                 "cache_read_tokens": None, "cache_write_tokens": None, "usd": 0.02, "tool_usd": 0.02, "unknown": 0},
                {"member": "ann", "purpose": "work", "billing": "api", "counted": True,
                 "turns": 1, "input_tokens": 500, "output_tokens": 100,
                 "cache_read_tokens": 0, "cache_write_tokens": 0, "usd": 0.05, "tool_usd": 0.05, "unknown": 0},
            ],
            "members": [
                {"member": "lead", "unknown": 0, "price_set": False, "budget": {}},
                {"member": "ann", "unknown": 0, "price_set": False, "budget": {}},
            ],
            "limits": {
                "max_steps": {"used": 1, "limit": 10, "raised": False},
                "max_dispatcher_turns": {"used": 1, "limit": 10, "raised": False},
                "max_total_usd": {"used": 0.05, "limit": 1.0, "raised": False, "unknown": 0},
            },
        }
        done = subprocess.run(
            [NODE, "-e", script, os.path.join(WEB, "i18n.js"), os.path.join(WEB, "logic.js")],
            input=json.dumps({"src": src, "summary": summary}).encode("utf-8"),
            capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace"))
        out = json.loads(done.stdout.decode("utf-8"))
        self.assertIn("订阅", out["zh"])
        self.assertIn("API", out["zh"])
        self.assertNotIn("Subscription（订阅）", out["zh"])
        self.assertIn("Subscription", out["en"])
        self.assertIn("API", out["en"])

    def test_chrome_r1_css_fixes(self):
        css = web_text("style.css")
        self.assertIn("color-scheme: light;", css)
        self.assertEqual(css.count("color-scheme: dark;"), 2)
        self.assertRegex(css, r"\.form-grid \{[^}]*align-items: end;")
        self.assertIn("scroll-margin-top: 290px;", css)
        self.assertIn("@media (max-height: 760px)", css)

    def test_macos_trial_ui_fixes(self):
        app = web_text("app.js")
        css = web_text("style.css")
        # 1. Composer scoped to timelinePane; un-stuck while a pending card is shown; jump-latest clears sticky composer.
        self.assertIn('el("section", { class: "timeline-view", role: "tabpanel" }, dom.timeline, dom.pending, dom.composer.box)', app)
        self.assertIn('dom.timelinePane, dom.changes, dom.cost, dom.kept, dom.jump', app)
        self.assertIn('classList.toggle("has-pending", !!p)', app)
        self.assertIn('getComputedStyle(run.dom.composer.box).position === "sticky"', app)
        self.assertIn(".timeline-view.has-pending .composer", css)
        self.assertIn("position: static;", css)
        # 2. Adjacent guard + paused notice folds into one card.
        self.assertIn('head: notice.querySelector(".sys-head")', app)
        self.assertIn("if (both && g && g.head)", app)
        self.assertIn("run.lastGuard = null;", app)
        # 3. Empty dispatcher bubble on decision_format retry shows a no-decision note.
        for lang in ("zh", "en"):
            for key in ("dispatchEndedNoDecision", "dispatchNoDecision"):
                with self.subTest(lang=lang, key=key):
                    self.assertTrue(text_of(lang, key).strip())
        self.assertIn('t("dispatchEndedNoDecision", memberName(ld.member))', app)
        self.assertIn('t("dispatchNoDecision")', app)

    def test_ui_layer1_de_clutter(self):
        html = web_text("index.html")
        app = web_text("app.js")
        css = web_text("style.css")
        # 1. Notifications moved from sidebar into top-bar dropdown; stop-server stays in sidebar.
        header = html.split("<header class=\"top\">", 1)[1].split("</header>", 1)[0]
        side = html.split("<nav class=\"side\">", 1)[1].split("</nav>", 1)[0]
        self.assertIn('id="notify-menu"', header)
        self.assertIn('id="notify"', header)
        self.assertNotIn('id="notify"', side)
        self.assertIn('id="stop-server"', side)
        # 2. New i18n keys exist in both languages.
        for lang in ("zh", "en"):
            for key in ("notifyShort", "toolsHelpToggle"):
                with self.subTest(lang=lang, key=key):
                    self.assertTrue(text_of(lang, key).strip())
        # 3. Redundant permanent intros/notes removed or folded.
        self.assertNotIn('t("homeIntro")', function_of(app, "renderHome"))
        self.assertNotIn('t("changesIntro")', function_of(app, "renderChanges"))
        cost_fn = function_of(app, "renderCost")
        self.assertNotIn('t("costIntro")', cost_fn)
        self.assertNotIn('t("limitsNote")', cost_fn)
        self.assertNotIn('t("dispatcherListNote")', function_of(app, "renderSettingsForm"))
        team_info = function_of(app, "renderTeamInfo")
        self.assertIn('class: "inline-help"', team_info)
        self.assertIn('t("askModelsHint")', team_info)
        # 4. Tags reserved for exceptions; routine meta uses plain metaItem.
        end_tags = function_of(app, "endTags")
        self.assertIn('if (v.status !== "ok")', end_tags)
        self.assertIn("metaItem(", end_tags)
        self.assertNotIn('t("dispatcherBadge")', app[app.index('case "dispatch_start":'):app.index('case "work_start":')])
        # 5. Drop non-overlay shadows and flatten nested borders.
        for sel in (r"\.final \{[^}]*\}", r"\.pending-bar \{[^}]*\}", r"\.pending, \.pending\.ask \{[^}]*\}"):
            m = re.search(sel, css)
            self.assertIsNotNone(m, sel)
            self.assertNotIn("box-shadow", m.group(0), sel)
        self.assertRegex(css, r"\.brief-box \{[^}]*border: none;")
        self.assertRegex(css, r"\.meta-details\[open\] \{[^}]*border: none;")
        # 6. Ended runs hide duplicate bottom composer; jump-latest clears sticky composer;
        #    question fieldsets keep 16px side alignment inside .pending.
        composer_fn = function_of(app, "renderComposer")
        self.assertIn("c.box.hidden = !st.dispatch_run || ended;", composer_fn)
        self.assertIn("updateJump(run);", composer_fn)
        self.assertIn("window.innerHeight - rect.top", function_of(app, "updateJump"))
        self.assertRegex(css, r"\.pending fieldset\.question \{[^}]*margin: 12px 16px 6px;")
        # 7. Compact 2-row sticky run header (Option B); no visible run_id anywhere.
        view_fn = function_of(app, "renderRunView")
        self.assertNotIn("dom.runId", view_fn)
        self.assertNotIn("dom.request", view_fn)
        self.assertNotIn("dom.meta", view_fn)
        self.assertIn("run-head-actions", view_fn)
        self.assertIn("headBar.dataset.runId = run.id;", view_fn)
        title_fn = function_of(app, "renderRunTitle")
        self.assertIn('dom.title.dataset.runId = run.id;', title_fn)
        self.assertNotIn('t("runTitle", run.id)', title_fn)
        self.assertIn("dom.title.title = tip.join", title_fn)
        self.assertIn("box.hidden = !box.childNodes.length;", function_of(app, "renderDriver"))
        # 8. Scheme C: quiet system notices without "engine" label; 1-line team brief;
        #    project_record debug text hidden; internal window.crewdeskDebug() without token.
        for lang in ("zh", "en"):
            for key in ("runFallbackTitle", "teamBrief", "teamBriefSolo", "keptContextLine"):
                with self.subTest(lang=lang, key=key):
                    self.assertTrue(text_of(lang, key).strip())
        sys_fn = function_of(app, "sysNotice")
        self.assertIn('const hideWho = kind === "engine" || kind === "end";', sys_fn)
        self.assertIn("sys-inline", sys_fn)
        cfg_block = app[app.index('case "config":'):app.index('case "project_record":')]
        rec_block = app[app.index('case "project_record":'):app.index('case "dispatch_start":')]
        self.assertIn("run.debugConfig = v;", cfg_block)
        self.assertIn('t("teamBrief"', cfg_block)
        self.assertIn("run.debugProjectRecord = v;", rec_block)
        self.assertIn('t("keptContextLine"', rec_block)
        self.assertNotIn("v.text", rec_block)
        dbg_block = app[app.index("window.crewdeskDebug ="):app.index("readToken();")]
        self.assertNotIn("app.token", dbg_block)
        for field in ("settingsFile:", "kept:", "snapshotRefs:"):
            self.assertIn(field, dbg_block)
        # 9. Option A settings header & site-wide removal of raw run_id/refs/var names.
        settings_fn = function_of(app, "renderSettings")
        self.assertIn("settings-head", settings_fn)
        self.assertIn("head.dataset.settingsFile = s.settings_file", settings_fn)
        self.assertIn("if (s.exists && s.ok) head.append(modeBtn);", settings_fn)
        self.assertIn("if (!s.ok) box.append(", settings_fn)
        self.assertNotIn('t("refsCount", r.count, run.id)', app)
        self.assertNotIn("refs/crewdesk/", text_of("zh", "refsCount") + text_of("en", "refsCount"))
        self.assertNotIn('t("keptFrom", k.run_id', function_of(app, "keptItem"))
        self.assertIn("item.dataset.runId = k.run_id;", function_of(app, "keptItem"))
        self.assertNotIn("checks=true", text_of("zh", "reviewNoRoleHint") + text_of("en", "reviewNoRoleHint"))
        self.assertNotIn("extra_models", text_of("zh", "srcConfigured") + text_of("en", "srcConfigured"))
        for lang in ("zh", "en"):
            for key in ("keptFromShort", "keptFromMemberOnly", "settingsUnchanged"):
                with self.subTest(lang=lang, key=key):
                    self.assertTrue(text_of(lang, key).strip())
        # 10. Windows Chrome UI polish: compact cost tab label with full tooltip;
        #     localized unchanged-settings preview error.
        badges_fn = function_of(app, "updateTabBadges")
        self.assertIn("runCostShort(row.cost)", badges_fn)
        self.assertIn("dom.tabBtns.cost.title = fullCost;", badges_fn)
        self.assertIn('e.body && e.body.code === "unchanged" ? t("settingsUnchanged") : e.message', app)


if __name__ == "__main__":
    unittest.main()
