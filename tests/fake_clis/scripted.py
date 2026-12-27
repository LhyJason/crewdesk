"""In-process test doubles for the dispatch loop. Test-only; not shipped.

``ScriptedDispatcher`` plays the dispatcher: each of its turns returns the next
reply from a script, so a test decides exactly which decisions (valid,
malformed, out of bounds) the engine receives. ``ScriptedMember`` plays a
member: it reports a session, usage, the files it "changed" when its level
allows changes, and a final reply.
"""

import json
import os
from typing import Callable, List, Optional, Sequence, Union

from crewdesk.adapters.base import Adapter, Capabilities, Detected
from crewdesk.protocol import (
    ErrorCategory,
    ErrorEvent,
    FileEvent,
    FinalEvent,
    Level,
    SessionEvent,
    StepEvent,
    Turn,
    UsageEvent,
)

Reply = Union[str, dict, ErrorEvent, BaseException, Callable[[str], Union[str, dict]]]


def decision_text(decision: dict, prose: str = "Next step.") -> str:
    """A reply that ends with ``decision`` in a fenced JSON block."""
    return f"{prose}\n\n```json\n{json.dumps(decision, ensure_ascii=False)}\n```\n"


class ScriptedDispatcher(Adapter):
    """Returns the scripted replies in order, one per turn.

    A dict is sent as a decision block; a str is sent as is (use it for
    malformed replies); an ``ErrorEvent`` makes the turn fail; an exception is
    raised inside the adapter; a callable gets the prompt and returns one of
    the above. ``prompts`` keeps every prompt received.
    """

    id = "scripted-dispatcher"
    kind = "api"

    def __init__(self, replies: Sequence[Reply] = (), *,
                 levels: Sequence[Level] = (Level.CHAT, Level.READ),
                 cost_usd: Optional[float] = 0.001, tokens: int = 100) -> None:
        self.replies: List[Reply] = list(replies)
        self.levels = tuple(levels)
        self.cost_usd = cost_usd
        self.tokens = tokens
        self.prompts: List[str] = []
        self.turns: List[Turn] = []

    def add(self, *replies: Reply) -> None:
        self.replies.extend(replies)

    def detect(self) -> Detected:
        return Detected(installed=True, signed_in=True, version="scripted")

    def capabilities(self, platform=None) -> Capabilities:
        return Capabilities(levels=self.levels)

    def _run(self, turn: Turn):
        self.prompts.append(turn.brief)
        self.turns.append(turn)
        if not self.replies:
            yield ErrorEvent(ErrorCategory.OTHER, "the dispatcher script is exhausted")
            return
        reply = self.replies.pop(0)
        if callable(reply) and not isinstance(reply, (ErrorEvent, BaseException)):
            reply = reply(turn.brief)
        if isinstance(reply, BaseException):
            raise reply
        yield SessionEvent(f"dispatch-{len(self.prompts)}")
        yield UsageEvent(self.tokens, self.tokens // 10, self.cost_usd)
        if isinstance(reply, ErrorEvent):
            yield reply
            return
        text = decision_text(reply) if isinstance(reply, dict) else reply
        yield FinalEvent(text)


class ScriptedMember(Adapter):
    """A member that does its assignment instantly.

    At edit/run level it reports changing ``files`` (and really writes them
    into the working folder when ``write=True``). ``cost_usd=None`` leaves the
    cost unreported, like a tool that only counts tokens. ``actions`` is a
    queue of callables, one taken per turn and called with the turn before
    the member reports, to change files on disk as a real member would.
    """

    id = "scripted-member"
    kind = "cli"

    def __init__(self, *, levels: Sequence[Level] = tuple(Level), files: Sequence[str] = ("app.py",),
                 reply: str = "done", cost_usd: Optional[float] = 0.01, tokens: int = 1000,
                 write: bool = False, fail: Optional[ErrorEvent] = None,
                 raise_exc: Optional[BaseException] = None,
                 actions: Sequence = (),
                 steps: Optional[Sequence[str]] = None) -> None:
        self.levels = tuple(levels)
        self.files = list(files)
        self.reply = reply
        self.cost_usd = cost_usd
        self.tokens = tokens
        self.write = write
        self.fail = fail
        self.raise_exc = raise_exc
        self.actions = list(actions)
        self.steps = None if steps is None else list(steps)
        self.turns: List[Turn] = []

    def detect(self) -> Detected:
        return Detected(installed=True, signed_in=True, version="scripted")

    def capabilities(self, platform=None) -> Capabilities:
        return Capabilities(levels=self.levels)

    def _run(self, turn: Turn):
        self.turns.append(turn)
        yield SessionEvent(f"{turn.member}-{len(self.turns)}")
        if self.steps is None:
            yield StepEvent(f"working at level {turn.level.value}")
        else:
            for step in self.steps:
                yield StepEvent(step)
        if self.actions:
            self.actions.pop(0)(turn)
        if self.raise_exc is not None:
            raise self.raise_exc
        yield UsageEvent(self.tokens, self.tokens // 10, self.cost_usd)
        if self.fail is not None:
            yield self.fail
            return
        if not turn.level.within(Level.READ):
            for path in self.files:
                if self.write:
                    full = os.path.join(turn.workdir, path)
                    os.makedirs(os.path.dirname(full) or turn.workdir, exist_ok=True)
                    with open(full, "a", encoding="utf-8") as f:
                        f.write(f"# change by {turn.member}\n")
                yield FileEvent(path)
        yield FinalEvent(f"{self.reply} ({turn.member}, {turn.role or 'no role'})")
