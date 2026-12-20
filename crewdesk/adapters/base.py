"""The adapter interface (DESIGN section 7).

An adapter answers three questions about one AI tool (is it installed and
signed in, what can it enforce on this platform) and runs one turn, yielding
``AgentEvent`` objects.

``late_events`` and ``report_late`` carry events an adapter's cleanup has
to tell after its event stream can no longer yield: the stream was closed
early (the user stopped the run) or an exception such as KeyboardInterrupt
went through it. The executor collects them in the thread that drives the
stream and records them with the assignment.
"""

from __future__ import annotations

import abc
import contextlib
import sys
import threading
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple

from crewdesk.protocol import AgentEvent, Level, Turn

_late = threading.local()


@contextlib.contextmanager
def late_events() -> Iterator[List[AgentEvent]]:
    """Collect, in this thread, what ``report_late`` is given while the
    block runs; the list is filled in the order the events came."""
    outer = getattr(_late, "sink", None)
    sink: List[AgentEvent] = []
    _late.sink = sink
    try:
        yield sink
    finally:
        _late.sink = outer


def report_late(event: AgentEvent) -> bool:
    """Hand ``event`` to the ``late_events`` block of this thread. False
    when there is none (an adapter driven directly, as by the smoke test):
    the event is then dropped."""
    sink = getattr(_late, "sink", None)
    if sink is None:
        return False
    sink.append(event)
    return True


class AdapterError(Exception):
    """An adapter cannot do what it was asked."""


class UnsupportedLevel(AdapterError):
    """The turn asks for a level the adapter does not declare. Adapters refuse
    such turns; they never run them at a lower level instead."""

    def __init__(self, adapter_id: str, level: Level, supported: Tuple[Level, ...],
                 platform: str) -> None:
        names = ", ".join(lv.value for lv in supported) or "none"
        super().__init__(
            f"adapter {adapter_id!r} does not support level {level.value!r} on {platform} "
            f"(supported: {names})"
        )
        self.adapter_id = adapter_id
        self.level = level
        self.supported = supported
        self.platform = platform


@dataclass(frozen=True)
class Detected:
    """What ``detect`` found. Installed and signed in are separate questions.

    ``signed_in`` is None when it could not be determined (for example because
    the tool is not installed); callers should treat None as "not usable".
    """

    installed: bool
    signed_in: Optional[bool]
    version: Optional[str] = None
    detail: str = ""


# Where a model list came from (``Capabilities.models_source``).
MODELS_LIVE = "live"  # asked the tool or its server, which answered with a list
MODELS_BUILTIN = "builtin"  # a list fixed in CrewDesk
# The tool's own offline list, shipped with it: not asked for this account
# (codex's bundled catalog, used when asking for the account's list fails).
MODELS_BUNDLED = "bundled"
MODELS_CONFIGURED = "configured"  # the list written in the settings
MODELS_NONE = "none"  # no list could be had
MODELS_UNKNOWN = "unknown"  # the adapter does not say
MODEL_SOURCES = (MODELS_LIVE, MODELS_BUILTIN, MODELS_BUNDLED, MODELS_CONFIGURED, MODELS_NONE,
                 MODELS_UNKNOWN)


@dataclass(frozen=True)
class ModelList:
    """A list of models and where it came from. ``reason`` says why it is not
    a live list (no key set, the request failed, the tool has no list
    command); it never holds a key or a request header."""

    models: Tuple[str, ...]
    source: str = MODELS_UNKNOWN
    reason: str = ""


COST_TOOL = "tool"  # the tool reports what each turn cost
COST_ESTIMATE = "estimate"  # CrewDesk estimates it from the prices in the settings
COST_NONE = "none"  # neither: no cost is known
COST_KINDS = (COST_TOOL, COST_ESTIMATE, COST_NONE)


@dataclass(frozen=True)
class Limits:
    """What a member cannot do even at the levels it offers, so the user can
    see it before choosing who does what. None means "not
    verified"; the run-level fields are None too for an adapter that offers
    no run level. The page reads ``levels``: an adapter that declares no
    level at all shows "not verified" in all four columns; one that declares
    levels but not run shows "not applicable" in the two run-level columns.

    - ``run_network``: at the run level, can the member's commands reach
      the network?
    - ``run_writes_git``: at the run level, can its commands write the
      project's ``.git`` (so ``git add`` / ``git commit`` work)?
    - ``approval_ends_turn``: does an action that needs approval end the
      headless turn at once (True), or is only that one action refused
      (False)?
    - ``cost``: where a turn's cost comes from, one of ``COST_KINDS``.
    """

    run_network: Optional[bool] = None
    run_writes_git: Optional[bool] = None
    approval_ends_turn: Optional[bool] = None
    cost: Optional[str] = None

    def __post_init__(self) -> None:
        if self.cost is not None and self.cost not in COST_KINDS:
            raise ValueError(f"Limits.cost must be one of {COST_KINDS} or None, "
                             f"not {self.cost!r}")

    def to_json(self) -> dict:
        return {"run_network": self.run_network, "run_writes_git": self.run_writes_git,
                "approval_ends_turn": self.approval_ends_turn, "cost": self.cost}


@dataclass(frozen=True)
class Capabilities:
    """What an adapter can really enforce on one platform.

    ``levels`` lists only levels the adapter has verified it can enforce.
    ``models`` is best effort and may be empty. The web page's settings form
    offers only these (and the value already in the file); the settings file
    itself, the JSON editor and the command line take any name.
    ``models_source`` says where ``models`` came from (one of
    ``MODEL_SOURCES``; adapters that do not say are "unknown") and
    ``models_reason`` why it is not live, when it is not. ``limits`` lists
    what the member cannot do at those levels (``Limits``; all unknown by
    default).
    """

    levels: Tuple[Level, ...]
    efforts: Tuple[str, ...] = ()
    models: Tuple[str, ...] = ()
    notes: Tuple[str, ...] = ()
    models_source: str = MODELS_UNKNOWN
    models_reason: str = ""
    limits: Limits = Limits()


class Adapter(abc.ABC):
    id: str = ""
    kind: str = ""  # "cli" | "api"

    @abc.abstractmethod
    def detect(self) -> Detected:
        """Report installed, signed in and version, without side effects."""

    @abc.abstractmethod
    def capabilities(self, platform: Optional[str] = None) -> Capabilities:
        """Capabilities on ``platform`` (a ``sys.platform`` value; default: this one)."""

    def supported_levels(self, platform: Optional[str] = None) -> Tuple[Level, ...]:
        """The levels ``run`` accepts; the same as ``capabilities(platform).levels``.
        Adapters override it when computing full capabilities is expensive."""
        return tuple(self.capabilities(platform).levels)

    def login_hint(self) -> Optional[Dict[str, Any]]:
        """What the user can do to sign in, shown by ``crewdesk check`` and
        the page when ``detect`` says the tool is not signed in. CrewDesk
        only shows it; it never runs a sign-in itself.

        - ``{"kind": "command", "command": ..., "verified": False}``: a
          command to run in a terminal, made of the program's name only
          (never a command path from the settings). Optional ``"alt"``, a
          second command, and ``"note"``, a code the page translates.
          ``verified`` says whether the command was tried on the real tool.
        - ``{"kind": "env", "env": NAME}``: the environment variable that
          must hold the key (the name only, never a value).

        None (the default): nothing to show."""
        return None

    def run(self, turn: Turn) -> Iterator[AgentEvent]:
        """Run one turn.

        Raises ``UnsupportedLevel`` immediately, before anything is started, if
        the turn's level is not declared for this platform. Otherwise returns an
        iterator of events. A successful turn yields one ``FinalEvent``, which
        may still be followed by ``StepEvent``s that only report what the
        adapter did afterwards (such as a cleanup note); failures the adapter
        understands are reported as ``ErrorEvent``. Closing
        the iterator early must stop whatever the adapter started; what its
        cleanup then has to say goes to ``report_late``.
        """
        platform = sys.platform
        supported = self.supported_levels(platform)
        if turn.level not in supported:
            raise UnsupportedLevel(self.id, turn.level, tuple(supported), platform)
        return self._run(turn)

    @abc.abstractmethod
    def _run(self, turn: Turn) -> Iterator[AgentEvent]:
        """Run a turn whose level has already been checked."""
