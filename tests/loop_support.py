"""Helpers for the dispatch-loop tests: a small team and decision builders."""

from typing import Dict, Optional

from crewdesk.engine.log import read_log, replay_file
from crewdesk.engine.loop import Engine
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.protocol import Billing, GuardSettings, Level, Member, RunConfig
from crewdesk.defaults import DEFAULT_PLAYBOOK, DEFAULT_ROLES
from fake_clis.scripted import ScriptedDispatcher, ScriptedMember
from support import TempDirTestCase


def team(dispatcher: str = "lead", members=None, **guards) -> RunConfig:
    """lead dispatches (vendor acme); ann (acme, up to run), bob (bolt, up to
    edit) and cat (core, read only) do the work."""
    if members is None:
        members = (
            Member(id="lead", name="Lead", adapter="lead-tool", ceiling=Level.RUN,
                   billing=Billing.SUBSCRIPTION, vendor="acme", strengths="planning"),
            Member(id="ann", name="Ann", adapter="ann-tool", ceiling=Level.RUN,
                   billing=Billing.SUBSCRIPTION, vendor="acme", strengths="writing code"),
            Member(id="bob", name="Bob", adapter="bob-tool", ceiling=Level.EDIT,
                   billing=Billing.API, vendor="bolt", strengths="testing"),
            Member(id="cat", name="Cat", adapter="cat-tool", ceiling=Level.READ,
                   billing=Billing.API, vendor="core", strengths="review"),
        )
    return RunConfig(dispatcher=dispatcher, members=tuple(members), roles=DEFAULT_ROLES,
                     playbook=DEFAULT_PLAYBOOK, guards=GuardSettings(**guards))


def assign(to: str, level: str = "read", role: Optional[str] = "plan",
           brief: str = "look at the project", **extra) -> dict:
    out = {"action": "assign", "say": f"{to} next", "to": to, "role": role, "brief": brief,
           "level": level}
    if role is None:
        del out["role"]
    out.update(extra)
    return out


def ask(question: str = "中文还是英文？", options=("中文", "英文")) -> dict:
    return {"action": "ask_user", "question": question, "options": list(options),
            "why": "the user decides the language"}


def finish(say: str = "all done") -> dict:
    return {"action": "finish", "say": say}


class LoopTestCase(TempDirTestCase):
    """Gives each test a scripted dispatcher and one scripted member per worker.

    The loop runs without workspace snapshots here (the folder is not a git
    repository); the snapshot tests (test_snapshots_loop.py, test_undo.py)
    use real repositories."""

    def setUp(self) -> None:
        super().setUp()
        self.dispatcher = ScriptedDispatcher()
        self.members: Dict[str, ScriptedMember] = {
            "ann": ScriptedMember(files=("app.py",)),
            "bob": ScriptedMember(files=("test_app.py",)),
            "cat": ScriptedMember(files=()),
        }
        self.seen = []

    def adapters(self):
        out = {"lead-tool": self.dispatcher}
        out.update({f"{mid}-tool": m for mid, m in self.members.items()})
        return out

    def start(self, *replies, config: Optional[RunConfig] = None,
              request: str = "写一个统计字数的小工具", review=None, **guards) -> Engine:
        self.dispatcher.add(*replies)
        self.engine = Engine.start(self.runs_dir, request, config or team(**guards),
                                   self.adapters(), self.workdir, run_id="run-1", fsync=False,
                                   on_record=self.seen.append, workspace=NoSnapshots(),
                                   review=review)
        return self.engine

    def resume(self) -> Engine:
        self.engine = Engine.resume(self.engine.log.path, self.adapters(), fsync=False,
                                    on_record=self.seen.append, workspace=NoSnapshots())
        return self.engine

    # -- assertions ------------------------------------------------------------

    def assert_replays(self, engine: Optional[Engine] = None) -> None:
        engine = engine or self.engine
        self.assertEqual(replay_file(engine.log.path), engine.state)
        self.assertEqual([r.seq for r in read_log(engine.log.path).records],
                         [r.seq for r in engine.records])

    def guards(self, engine: Optional[Engine] = None):
        engine = engine or self.engine
        return [(r.data["rule"], r.data["outcome"]) for r in engine.records if r.type == "guard"]

    def records(self, record_type: str, engine: Optional[Engine] = None):
        engine = engine or self.engine
        return [r for r in engine.records if r.type == record_type]
