"""Real smoke test of the dispatcher: does a real model, given the real
dispatcher prompt, end its replies with valid decisions?

Only the dispatcher is real; the members are the scripted test doubles from
tests/fake_clis/scripted.py, and a scripted user answers every pause (first
option for questions, approve for approvals). Each dispatcher turn is one real
run of the tool, so this costs subscription quota or API balance: it refuses
to start unless CREWDESK_REAL_SMOKE=1 is set, and stops after --turns
dispatcher turns (default 3).

    CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_dispatch.py --tool claude
    CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_dispatch.py --tool dsh --turns 2

With --scenario attach the first dispatcher turn is scripted: it hands the
planning to a scripted planner whose spec is longer than the dispatcher sees
of one result. From then on the real model decides, and the check reports
whether it used "attach" to hand the spec on. In this scenario --turns caps
every real run of the tool, including read-only work the dispatcher assigns
to itself.

A throwaway git project is created under ~/projects/crewdesk-dispatch-smoke
(change with --root) and removed afterwards unless --keep is given. The event
log goes to the same throwaway folder.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
from typing import Dict, Iterator, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]

from crewdesk.defaults import DEFAULT_PLAYBOOK, DEFAULT_ROLES  # noqa: E402
from crewdesk.engine.loop import Engine  # noqa: E402
from crewdesk.adapters.base import Adapter, Capabilities, Detected  # noqa: E402
from crewdesk.engine.prompts import describe_record  # noqa: E402
from crewdesk.protocol import (  # noqa: E402
    AgentEvent,
    Billing,
    ErrorCategory,
    ErrorEvent,
    GuardSettings,
    Level,
    LogRecord,
    Member,
    RunConfig,
    Turn,
)
from crewdesk.settings import AdapterSpec, build_adapter  # noqa: E402
from fake_clis.scripted import ScriptedDispatcher, ScriptedMember  # noqa: E402

TOOLS: Dict[str, tuple] = {
    # name: (adapter spec, cheap model, vendor)
    "claude": (AdapterSpec("claude-cli", "claude-cli"), "haiku", "anthropic"),
    "agy": (AdapterSpec("agy-cli", "agy-cli"), "gemini-4-hydrogen-low", "google"),
    "dsh": (AdapterSpec("dsh-cli", "dsh-cli"), "deepseek-flash", "deepseek"),
    "api": (AdapterSpec("deepseek-api", "openai-compatible", base_url="https://api.deepseek.com/v1",
                        model="deepseek-flash", key_env="DEEPSEEK_API_KEY"),
            "deepseek-flash", "deepseek"),
}

TASK = ("在这个项目里写一个 wordcount.py：统计一个文本文件的行数、词数和字符数，并带上测试。"
        "命令行参数和输出格式还没定。")


# The attach scenario: the user's decisions are already made, so the next
# step after the plan is to implement it.
TASK_ATTACH = ("在这个项目里写一个 wordcount.py：统计一个文本文件的行数、词数和字符数，并带上测试。"
               "我已经定了：命令行是 python wordcount.py FILE，输出一行 \"行数 词数 字符数\"，"
               "报错信息用英文。先让 planner 出一份详细规格，再按规格实现、测试和审查。")


def long_spec() -> str:
    """A concrete spec well above the 6000 characters the dispatcher sees of a
    result: rules, then a table of test cases with their expected output."""
    lines = [
        "# wordcount.py specification",
        "",
        "## Command line",
        "- Usage: python wordcount.py FILE. Exactly one argument; otherwise print",
        "  'usage: python wordcount.py FILE' to stderr and exit with code 2.",
        "- FILE is read as UTF-8. A missing file prints 'error: cannot open FILE: <reason>'",
        "  to stderr and exits with code 1. Invalid UTF-8 prints 'error: FILE is not UTF-8'",
        "  and exits with code 1.",
        "",
        "## Counting",
        "- Lines: the number of newline characters, plus one if the file does not end with a",
        "  newline and is not empty (so 'a' has 1 line, 'a\\n' has 1 line, '' has 0 lines).",
        "- Words: maximal runs of non-whitespace characters (str.split() with no argument).",
        "- Characters: Unicode code points, newlines included (len of the decoded text).",
        "",
        "## Output",
        "- One line on stdout: '<lines> <words> <chars>' separated by single spaces, then a",
        "  newline. Exit code 0.",
        "",
        "## Code layout",
        "- count(text: str) -> tuple[int, int, int] does the counting and is what the tests",
        "  call; main(argv) handles arguments, reading and printing.",
        "- tests in test_wordcount.py with unittest; one test per row of the table below,",
        "  plus tests for the three error cases above.",
        "",
        "## Test cases (input text -> expected output)",
    ]
    words = ["alpha", "beta", "gamma", "delta", "e", "zeta", "中文", "x", "eta",
             "theta", "iota", "kappa"]
    texts = ["", "\n\n", "alpha", "alpha\n"]
    for size in range(2, len(words) + 1):
        for sep in (" ", "  ", "\t", "\n", " \n"):
            for trailing in ("", "\n"):
                texts.append(sep.join(words[:size]) + trailing)
    for n, text in enumerate(texts, start=1):
        count = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
        lines.append(f"T{n}. {text!r} -> '{count} {len(text.split())} {len(text)}'")
    lines += ["", "END OF SPEC"]
    return "\n".join(lines)


class SeededDispatcher(Adapter):
    """The scripted ``seed`` replies first, then the real tool, which runs at
    most ``max_real`` times; later turns fail without starting it."""

    kind = "cli"

    def __init__(self, real: Adapter, seed: List[dict], max_real: int) -> None:
        self.real = real
        self.id = real.id
        self.scripted = ScriptedDispatcher(seed, cost_usd=0.0, tokens=0)
        self.seed_left = len(seed)
        self.max_real = max_real
        self.real_runs = 0

    def detect(self) -> Detected:
        return self.real.detect()

    def capabilities(self, platform=None) -> Capabilities:
        return self.real.capabilities(platform)

    def supported_levels(self, platform=None):
        return self.real.supported_levels(platform)

    def _run(self, turn: Turn) -> Iterator[AgentEvent]:
        if self.seed_left:
            self.seed_left -= 1
            return self.scripted._run(turn)
        if self.real_runs >= self.max_real:
            return iter([ErrorEvent(ErrorCategory.OTHER,
                                    f"smoke check: limit of {self.max_real} real runs reached")])
        self.real_runs += 1
        return self.real.run(turn)


def team(tool: str, level: Level, turns: int, scenario: str = "plain") -> RunConfig:
    spec, model, vendor = TOOLS[tool]
    members = (
        Member(id="boss", name="Boss", adapter=spec.name, ceiling=Level.READ,
               billing=Billing.API if tool in ("dsh", "api") else Billing.SUBSCRIPTION,
               vendor=vendor, model=model, strengths="planning and review"),
        Member(id="writer", name="Writer", adapter="scripted-writer", ceiling=Level.RUN,
               billing=Billing.API, vendor="fakeco", strengths="writes code quickly"),
        Member(id="checker", name="Checker", adapter="scripted-checker", ceiling=Level.EDIT,
               billing=Billing.API, vendor="otherco", strengths="finds edge cases, tests"),
    )
    if scenario == "attach":
        members += (Member(id="planner", name="Planner", adapter="scripted-planner",
                           ceiling=Level.READ, billing=Billing.API, vendor="planco",
                           strengths="writes detailed specs"),)
        turns += 1  # the scripted first turn
    return RunConfig(dispatcher="boss", members=members, roles=DEFAULT_ROLES,
                     playbook=DEFAULT_PLAYBOOK, dispatcher_level=level,
                     guards=GuardSettings(max_dispatcher_turns=turns))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tool", choices=sorted(TOOLS), required=True)
    parser.add_argument("--turns", type=int, default=3, help="dispatcher turns (real runs)")
    parser.add_argument("--level", choices=("chat", "read"), default="chat",
                        help="the dispatcher's level (default chat: cheapest)")
    parser.add_argument("--root", default=os.path.join(os.path.expanduser("~"), "projects",
                                                       "crewdesk-dispatch-smoke"))
    parser.add_argument("--scenario", choices=("plain", "attach"), default="plain",
                        help="attach: start from a long spec and see if it is attached")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)
    if os.environ.get("CREWDESK_REAL_SMOKE") != "1":
        print("Refusing to run: this uses real subscriptions and API balance. "
              "Set CREWDESK_REAL_SMOKE=1 to run it.", file=sys.stderr)
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    spec = TOOLS[args.tool][0]
    dispatcher = build_adapter(spec)
    found = dispatcher.detect()
    print(f"{args.tool}: installed={found.installed} signed_in={found.signed_in} "
          f"version={found.version} {found.detail}")
    if not found.installed or found.signed_in is False:
        print("not usable; stopping", file=sys.stderr)
        return 1

    base = os.path.join(os.path.abspath(args.root), f"{args.tool}-{secrets.token_hex(3)}")
    project = os.path.join(base, "project")
    os.makedirs(project)
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    seeded = None
    if args.scenario == "attach":
        seed = [{"action": "assign", "say": "先由 planner 出规格。", "to": "planner",
                 "role": "plan", "level": "read",
                 "brief": "Write a detailed specification for wordcount.py as the user asked."}]
        seeded = dispatcher = SeededDispatcher(dispatcher, seed, max_real=args.turns)
    adapters = {spec.name: dispatcher,
                "scripted-writer": ScriptedMember(files=("wordcount.py", "test_wordcount.py"),
                                                  reply="Implemented wordcount.py with tests."),
                "scripted-checker": ScriptedMember(files=("test_edge.py",),
                                                   reply="Checked: 12 tests pass, no problems."),
                "scripted-planner": ScriptedMember(files=(), reply=long_spec())}

    def show(record: LogRecord) -> None:
        line = describe_record(record, engine.state if engine else None)
        if line:
            print(f"  #{record.seq:<3} {line['who']:<10} {line['what'][:300]}")

    engine = None
    try:
        engine = Engine.start(os.path.join(base, "runs"),
                              TASK_ATTACH if args.scenario == "attach" else TASK,
                              team(args.tool, Level(args.level), args.turns, args.scenario),
                              adapters, project, on_record=show)
        while True:
            status = engine.advance()
            if status != "waiting":
                break
            pause = engine.state.pending
            if pause.rule == "anti_loop" and pause.limit is not None:
                break  # the turn limit of this smoke test
            if pause.kind == "dispatcher_error" or pause.rule == "decision_format":
                break
            if pause.kind == "question" or pause.rule == "unanswered_question":
                for q in engine.state.open_questions():
                    engine.answer(q.id, q.options[0] if q.options else "你来定一个合理的默认值")
                engine.reply("continue")
            elif "approve" in pause.options:
                engine.reply("approve")
            else:
                break
        state = engine.state
        turns = [a for a in state.assignments.values() if a.purpose == "dispatch"]
        if seeded is not None:
            turns = turns[1:]  # the first one was scripted
        decisions = [r for r in engine.records if r.type == "decision"]
        malformed = [g for g in state.guard_events if g["rule"] == "decision_format"]
        failed = [a for a in turns if not a.ok]
        cost = sum(a.cost_usd or 0 for a in turns)
        tokens = sum(a.input_tokens + a.output_tokens for a in turns)
        print(f"\n{args.tool}: {len(turns)} real dispatcher run(s); valid decisions: "
              f"{len(decisions)}; malformed: {len(malformed)}; failed turns: {len(failed)}; "
              f"tokens: {tokens}; reported cost: {cost:.4f} USD; status: {state.status}")
        for g in malformed:
            print(f"  malformed: {g['reason'][:300]}")
        for a in failed:
            print(f"  failed: {a.error}")
        if seeded is not None:
            print(f"real runs of the tool: {seeded.real_runs} (limit {args.turns})")
            for r in decisions[1:]:  # the first one was scripted
                d = r.data["decision"]
                target = f" to {d['to']} ({d.get('role')}, {d['level']})" if "to" in d else ""
                print(f"  real decision: {d['action']}{target}; attach: {d.get('attach')}")
            for g in state.guard_events:
                if g["rule"] == "attach":
                    print(f"  attach rejected: {g['reason'][:300]}")
        # One malformed reply is retried by design; more than that, or a failed
        # turn, counts as a failure of this check.
        return 0 if decisions and not failed and len(malformed) <= 1 else 1
    finally:
        if not args.keep:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
