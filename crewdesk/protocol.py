"""Definitions shared by the engine and any front end.

Everything here converts to and from plain JSON values. ``from_json`` functions
reject bad input with ``ProtocolError`` naming the offending field; unknown
fields are rejected too, so a typo never silently becomes a default.
"""

from __future__ import annotations

import enum
import functools
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Dict, List, Optional, Tuple, Type, Union

JsonDict = Dict[str, Any]


class ProtocolError(ValueError):
    """Input does not match the protocol."""


# Member ids and run ids. Run ids become file names, so this also rules out
# path separators and "..".
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def check_id(value: Any, where: str) -> str:
    if not isinstance(value, str) or not ID_PATTERN.match(value) or ".." in value:
        raise ProtocolError(
            f"{where}: expected an id of 1-64 letters, digits, '_', '.' or '-' "
            f"starting with a letter or digit, got {value!r}"
        )
    return value


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _check_str(value: Any, where: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str):
        raise ProtocolError(f"{where}: expected a string, got {_type_name(value)}")
    if nonempty and not value.strip():
        raise ProtocolError(f"{where}: must not be empty")
    return value


def _check_opt_str(value: Any, where: str) -> Optional[str]:
    return None if value is None else _check_str(value, where)


def _check_int(value: Any, where: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError(f"{where}: expected an integer, got {_type_name(value)}")
    if value < minimum:
        raise ProtocolError(f"{where}: must be >= {minimum}, got {value}")
    return value


def _check_number(value: Any, where: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProtocolError(f"{where}: expected a number, got {_type_name(value)}")
    if not math.isfinite(value):
        raise ProtocolError(f"{where}: must be finite")
    if value < 0 or (positive and value == 0):
        raise ProtocolError(f"{where}: must be {'> 0' if positive else '>= 0'}, got {value}")
    return value


def _check_enum(value: Any, enum_cls: Type[enum.Enum], where: str) -> Any:
    if isinstance(value, enum_cls):
        return value
    allowed = ", ".join(m.value for m in enum_cls)
    if isinstance(value, str):
        for member in enum_cls:
            if member.value == value:
                return member
    raise ProtocolError(f"{where}: expected one of {allowed}, got {value!r}")


def _check_is(value: Any, enum_cls: Type[enum.Enum], where: str) -> Any:
    """Constructors take enum members, not their string values."""
    if not isinstance(value, enum_cls):
        raise ProtocolError(f"{where}: expected a {enum_cls.__name__}, got {value!r}")
    return value


def _check_str_list(value: Any, where: str) -> Tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ProtocolError(f"{where}: expected an array of strings, got {_type_name(value)}")
    return tuple(_check_str(item, f"{where}[{i}]") for i, item in enumerate(value))


class _Fields:
    """Reads fields from one JSON object and reports unknown ones."""

    def __init__(self, obj: Any, where: str) -> None:
        if not isinstance(obj, dict):
            raise ProtocolError(f"{where}: expected a JSON object, got {_type_name(obj)}")
        self.obj = obj
        self.where = where
        self._seen = set()

    def raw(self, key: str, *, required: bool = True) -> Any:
        self._seen.add(key)
        value = self.obj.get(key)
        if value is None and required:
            raise ProtocolError(f"{self.where}.{key}: required")
        return value

    def path(self, key: str) -> str:
        return f"{self.where}.{key}"

    def str(self, key: str, *, required: bool = True, nonempty: bool = True) -> Optional[str]:
        value = self.raw(key, required=required)
        if value is None:
            return None
        return _check_str(value, self.path(key), nonempty=nonempty)

    def done(self) -> None:
        unknown = sorted(k for k in self.obj if k not in self._seen)
        if unknown:
            raise ProtocolError(f"{self.where}: unknown field(s): {', '.join(map(str, unknown))}")


# ---------------------------------------------------------------------------
# Permission levels


@functools.total_ordering
class Level(enum.Enum):
    """The four permission levels, in increasing order of power."""

    CHAT = "chat"  # no tools at all
    READ = "read"  # read and search files, no changes
    EDIT = "edit"  # edit files inside the project folder, no commands
    RUN = "run"  # edit files and run commands inside a sandbox

    @property
    def rank(self) -> int:
        return _LEVEL_ORDER.index(self)

    def within(self, ceiling: "Level") -> bool:
        """True if this level does not exceed ``ceiling``."""
        return self.rank <= ceiling.rank

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Level):
            return NotImplemented
        return self.rank < other.rank


_LEVEL_ORDER = (Level.CHAT, Level.READ, Level.EDIT, Level.RUN)


class Billing(enum.Enum):
    SUBSCRIPTION = "subscription"
    API = "api"


class Source(enum.Enum):
    """Who triggered a logged event."""

    USER = "user"
    DISPATCHER = "dispatcher"
    GUARD = "guard"
    ENGINE = "engine"


class ErrorCategory(enum.Enum):
    AUTH = "auth"
    QUOTA = "quota"
    DENIED = "denied"
    # The tool or API could not reach the model's servers (no network, DNS,
    # a VPN that cuts WSL off, a connection that timed out). Added
    # 2026-12-14; logs written before it simply never contain it.
    NETWORK = "network"
    OTHER = "other"


# ---------------------------------------------------------------------------
# Member and assignment turn


@dataclass(frozen=True)
class Member:
    """An AI that can be given work.

    ``vendor`` names who makes the model (used by the "review by a different
    vendor" guard). ``budget_usd`` / ``budget_tokens`` limit what the member may
    spend in one run. ``price_in`` / ``price_out`` are USD per million input /
    output tokens, used to estimate cost when the tool reports none;
    ``price_cached`` / ``price_cache_write`` (optional, only with both of
    them) are USD per million input tokens read from / written to the
    provider's cache, and default to ``price_in``. A member billed by
    subscription is not priced at all: it counts $0
    toward every dollar budget, whatever its prices or its tool reports.
    """

    id: str
    name: str
    adapter: str
    ceiling: Level
    billing: Billing
    model: Optional[str] = None
    effort: Optional[str] = None
    budget_usd: Optional[float] = None
    strengths: str = ""
    vendor: Optional[str] = None
    budget_tokens: Optional[int] = None
    price_in: Optional[float] = None
    price_out: Optional[float] = None
    price_cached: Optional[float] = None
    price_cache_write: Optional[float] = None

    def __post_init__(self) -> None:
        check_id(self.id, "member.id")
        _check_str(self.name, "member.name")
        _check_str(self.adapter, "member.adapter")
        _check_is(self.ceiling, Level, "member.ceiling")
        _check_is(self.billing, Billing, "member.billing")
        _check_opt_str(self.model, "member.model")
        _check_opt_str(self.effort, "member.effort")
        if self.budget_usd is not None:
            _check_number(self.budget_usd, "member.budget.usd", positive=True)
        _check_str(self.strengths, "member.strengths", nonempty=False)
        _check_opt_str(self.vendor, "member.vendor")
        if self.budget_tokens is not None:
            _check_int(self.budget_tokens, "member.budget.tokens", minimum=1)
        if (self.price_in is None) != (self.price_out is None):
            raise ProtocolError("member.price: give both input_per_mtok and output_per_mtok")
        if self.price_in is not None:
            _check_number(self.price_in, "member.price.input_per_mtok")
            _check_number(self.price_out, "member.price.output_per_mtok")
        for value, key in ((self.price_cached, "cached_input_per_mtok"),
                           (self.price_cache_write, "cache_write_per_mtok")):
            if value is None:
                continue
            if self.price_in is None:
                raise ProtocolError(f"member.price: {key} needs input_per_mtok and "
                                    "output_per_mtok too")
            _check_number(value, f"member.price.{key}")

    def to_json(self) -> JsonDict:
        out: JsonDict = {
            "id": self.id,
            "name": self.name,
            "adapter": self.adapter,
            "ceiling": self.ceiling.value,
            "billing": self.billing.value,
        }
        if self.vendor is not None:
            out["vendor"] = self.vendor
        if self.model is not None:
            out["model"] = self.model
        if self.effort is not None:
            out["effort"] = self.effort
        budget: JsonDict = {}
        if self.budget_usd is not None:
            budget["usd"] = self.budget_usd
        if self.budget_tokens is not None:
            budget["tokens"] = self.budget_tokens
        if budget:
            out["budget"] = budget
        if self.price_in is not None:
            price: JsonDict = {"input_per_mtok": self.price_in, "output_per_mtok": self.price_out}
            if self.price_cached is not None:
                price["cached_input_per_mtok"] = self.price_cached
            if self.price_cache_write is not None:
                price["cache_write_per_mtok"] = self.price_cache_write
            out["price"] = price
        if self.strengths:
            out["strengths"] = self.strengths
        return out

    @classmethod
    def from_json(cls, obj: Any, where: str = "member") -> "Member":
        f = _Fields(obj, where)
        member_id = check_id(f.raw("id"), f.path("id"))
        name = f.str("name", required=False) or member_id
        budget_usd = budget_tokens = None
        budget = f.raw("budget", required=False)
        if budget is not None:
            b = _Fields(budget, f.path("budget"))
            usd = b.raw("usd", required=False)
            tokens = b.raw("tokens", required=False)
            if usd is None and tokens is None:
                raise ProtocolError(f"{b.where}: give usd, tokens or both")
            if usd is not None:
                budget_usd = _check_number(usd, b.path("usd"), positive=True)
            if tokens is not None:
                budget_tokens = _check_int(tokens, b.path("tokens"), minimum=1)
            b.done()
        price_in = price_out = price_cached = price_cache_write = None
        price = f.raw("price", required=False)
        if price is not None:
            p = _Fields(price, f.path("price"))
            price_in = _check_number(p.raw("input_per_mtok"), p.path("input_per_mtok"))
            price_out = _check_number(p.raw("output_per_mtok"), p.path("output_per_mtok"))
            cached = p.raw("cached_input_per_mtok", required=False)
            if cached is not None:
                price_cached = _check_number(cached, p.path("cached_input_per_mtok"))
            write = p.raw("cache_write_per_mtok", required=False)
            if write is not None:
                price_cache_write = _check_number(write, p.path("cache_write_per_mtok"))
            p.done()
        member = cls(
            id=member_id,
            name=name,
            adapter=f.str("adapter"),
            ceiling=_check_enum(f.raw("ceiling"), Level, f.path("ceiling")),
            billing=_check_enum(f.raw("billing"), Billing, f.path("billing")),
            model=f.str("model", required=False),
            effort=f.str("effort", required=False),
            budget_usd=budget_usd,
            strengths=f.str("strengths", required=False, nonempty=False) or "",
            vendor=f.str("vendor", required=False),
            budget_tokens=budget_tokens,
            price_in=price_in,
            price_out=price_out,
            price_cached=price_cached,
            price_cache_write=price_cache_write,
        )
        f.done()
        return member


@dataclass(frozen=True)
class Turn:
    """The input of one assignment turn handed to an adapter."""

    member: str
    brief: str
    level: Level
    workdir: str
    role: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    resume_session: Optional[str] = None
    timeout_seconds: Optional[float] = None

    def __post_init__(self) -> None:
        check_id(self.member, "turn.member")
        _check_str(self.brief, "turn.brief")
        _check_is(self.level, Level, "turn.level")
        _check_str(self.workdir, "turn.workdir")
        if not os.path.isabs(self.workdir):
            raise ProtocolError(f"turn.workdir: must be an absolute path, got {self.workdir!r}")
        _check_opt_str(self.role, "turn.role")
        _check_opt_str(self.model, "turn.model")
        _check_opt_str(self.effort, "turn.effort")
        _check_opt_str(self.resume_session, "turn.resume_session")
        if self.timeout_seconds is not None:
            _check_number(self.timeout_seconds, "turn.timeout_seconds", positive=True)

    def to_json(self) -> JsonDict:
        out: JsonDict = {
            "member": self.member,
            "brief": self.brief,
            "level": self.level.value,
            "workdir": self.workdir,
        }
        for key in ("role", "model", "effort", "resume_session"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        if self.timeout_seconds is not None:
            out["timeout_seconds"] = self.timeout_seconds
        return out

    @classmethod
    def from_json(cls, obj: Any, where: str = "turn") -> "Turn":
        f = _Fields(obj, where)
        timeout = f.raw("timeout_seconds", required=False)
        turn = cls(
            member=check_id(f.raw("member"), f.path("member")),
            brief=f.str("brief"),
            level=_check_enum(f.raw("level"), Level, f.path("level")),
            workdir=f.str("workdir"),
            role=f.str("role", required=False),
            model=f.str("model", required=False),
            effort=f.str("effort", required=False),
            resume_session=f.str("resume_session", required=False),
            timeout_seconds=(None if timeout is None
                             else _check_number(timeout, f.path("timeout_seconds"),
                                                positive=True)),
        )
        f.done()
        return turn


# ---------------------------------------------------------------------------
# Adapter events


class AgentEvent:
    """Base class of everything an adapter's ``run`` yields."""

    kind: ClassVar[str] = ""

    def payload(self) -> JsonDict:
        raise NotImplementedError

    def to_json(self) -> JsonDict:
        out: JsonDict = {"kind": self.kind}
        out.update(self.payload())
        return out

    @staticmethod
    def from_json(obj: Any, where: str = "event") -> "AgentEvent":
        f = _Fields(obj, where)
        kind = f.str("kind")
        cls = _EVENT_KINDS.get(kind)
        if cls is None:
            allowed = ", ".join(_EVENT_KINDS)
            raise ProtocolError(f"{where}.kind: expected one of {allowed}, got {kind!r}")
        event = cls._parse(f)
        f.done()
        return event

    @classmethod
    def _parse(cls, f: _Fields) -> "AgentEvent":
        raise NotImplementedError


@dataclass(frozen=True)
class SessionEvent(AgentEvent):
    """The CLI's session id, used to resume later."""

    kind: ClassVar[str] = "session"
    session_id: str

    def __post_init__(self) -> None:
        _check_str(self.session_id, "session.session_id")

    def payload(self) -> JsonDict:
        return {"session_id": self.session_id}

    @classmethod
    def _parse(cls, f: _Fields) -> "SessionEvent":
        return cls(session_id=f.str("session_id"))


@dataclass(frozen=True)
class TextEvent(AgentEvent):
    """An increment of reply text."""

    kind: ClassVar[str] = "text"
    text: str

    def __post_init__(self) -> None:
        _check_str(self.text, "text.text", nonempty=False)

    def payload(self) -> JsonDict:
        return {"text": self.text}

    @classmethod
    def _parse(cls, f: _Fields) -> "TextEvent":
        return cls(text=f.str("text", nonempty=False))


@dataclass(frozen=True)
class StepEvent(AgentEvent):
    """One line of live progress, such as "reading a.py"."""

    kind: ClassVar[str] = "step"
    text: str

    def __post_init__(self) -> None:
        _check_str(self.text, "step.text", nonempty=False)

    def payload(self) -> JsonDict:
        return {"text": self.text}

    @classmethod
    def _parse(cls, f: _Fields) -> "StepEvent":
        return cls(text=f.str("text", nonempty=False))


@dataclass(frozen=True)
class FileEvent(AgentEvent):
    """A file the member changed, relative to the working folder when possible."""

    kind: ClassVar[str] = "file"
    path: str

    def __post_init__(self) -> None:
        _check_str(self.path, "file.path")

    def payload(self) -> JsonDict:
        return {"path": self.path}

    @classmethod
    def _parse(cls, f: _Fields) -> "FileEvent":
        return cls(path=f.str("path"))


@dataclass(frozen=True)
class UsageEvent(AgentEvent):
    """Token usage (and cost when known) for the part of the turn since the
    previous usage event. Adapters whose CLI reports running totals convert
    them to increments, so consumers can simply add usage events up.

    ``input_tokens`` is all input, cached or not. ``cache_write_tokens`` (input
    written to the tool's prompt cache) and ``cache_read_tokens`` (input read
    from it) are the parts of it the tool reported as such; None when the tool
    does not report them, never guessed."""

    kind: ClassVar[str] = "usage"
    input_tokens: int
    output_tokens: int
    cost_usd: Optional[float] = None
    cache_write_tokens: Optional[int] = None
    cache_read_tokens: Optional[int] = None

    def __post_init__(self) -> None:
        _check_int(self.input_tokens, "usage.input_tokens")
        _check_int(self.output_tokens, "usage.output_tokens")
        if self.cost_usd is not None:
            _check_number(self.cost_usd, "usage.cost_usd")
        cached = 0
        for key in ("cache_write_tokens", "cache_read_tokens"):
            value = getattr(self, key)
            if value is not None:
                cached += _check_int(value, f"usage.{key}")
        if cached > self.input_tokens:
            raise ProtocolError(f"usage: cache_write_tokens + cache_read_tokens ({cached}) is "
                                f"more than input_tokens ({self.input_tokens}), which "
                                "includes them")

    def payload(self) -> JsonDict:
        out: JsonDict = {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens}
        if self.cost_usd is not None:
            out["cost_usd"] = self.cost_usd
        for key in ("cache_write_tokens", "cache_read_tokens"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        return out

    @classmethod
    def _parse(cls, f: _Fields) -> "UsageEvent":
        cost = f.raw("cost_usd", required=False)
        cache = {}
        for key in ("cache_write_tokens", "cache_read_tokens"):
            value = f.raw(key, required=False)
            cache[key] = None if value is None else _check_int(value, f.path(key))
        return cls(
            input_tokens=_check_int(f.raw("input_tokens"), f.path("input_tokens")),
            output_tokens=_check_int(f.raw("output_tokens"), f.path("output_tokens")),
            cost_usd=None if cost is None else _check_number(cost, f.path("cost_usd")),
            **cache,
        )


@dataclass(frozen=True)
class ErrorEvent(AgentEvent):
    kind: ClassVar[str] = "error"
    category: ErrorCategory
    message: str

    def __post_init__(self) -> None:
        _check_is(self.category, ErrorCategory, "error.category")
        _check_str(self.message, "error.message")

    def payload(self) -> JsonDict:
        return {"category": self.category.value, "message": self.message}

    @classmethod
    def _parse(cls, f: _Fields) -> "ErrorEvent":
        return cls(
            category=_check_enum(f.raw("category"), ErrorCategory, f.path("category")),
            message=f.str("message"),
        )


@dataclass(frozen=True)
class FinalEvent(AgentEvent):
    """The final reply. A successful turn ends with exactly one."""

    kind: ClassVar[str] = "final"
    text: str

    def __post_init__(self) -> None:
        _check_str(self.text, "final.text", nonempty=False)

    def payload(self) -> JsonDict:
        return {"text": self.text}

    @classmethod
    def _parse(cls, f: _Fields) -> "FinalEvent":
        return cls(text=f.str("text", nonempty=False))


@dataclass(frozen=True)
class ModelEvent(AgentEvent):
    """The model the tool itself says this turn runs on.

    ``model`` is None when the adapter knows its tool does not report one in
    its output; the adapter never fills in a guess. The model that was asked
    for is a different fact and stays in the turn (``Turn.model``).
    """

    kind: ClassVar[str] = "model"
    model: Optional[str] = None

    def __post_init__(self) -> None:
        _check_opt_str(self.model, "model.model")

    def payload(self) -> JsonDict:
        return {"model": self.model}

    @classmethod
    def _parse(cls, f: _Fields) -> "ModelEvent":
        return cls(model=f.str("model", required=False))


_EVENT_KINDS: Dict[str, Type[AgentEvent]] = {
    cls.kind: cls
    for cls in (SessionEvent, TextEvent, StepEvent, FileEvent, UsageEvent, ErrorEvent, FinalEvent,
                ModelEvent)
}
EVENT_KINDS: Tuple[str, ...] = tuple(_EVENT_KINDS)


def error_to_json(error: ErrorEvent) -> JsonDict:
    """An error without its ``kind``, as stored in an assignment result."""
    return error.payload()


def error_from_json(obj: Any, where: str) -> ErrorEvent:
    f = _Fields(obj, where)
    error = ErrorEvent._parse(f)
    f.done()
    return error


# ---------------------------------------------------------------------------
# Dispatcher decisions (DESIGN section 5)

# Kept replies (DESIGN section 18, step 2): a member's complete
# reply kept under a name for later runs of the same project. A name is one
# line, without spaces at either end, 1 to 60 characters (the rules of a
# folder name in the runs list). Names are compared without regard to case.
KEPT_NAME_MAX = 60
KEEPS_PER_DECISION = 10
# The form "attach" uses for a kept reply: "kept:NAME". Step ids never hold
# a colon, so the two cannot be mixed up.
KEPT_PREFIX = "kept:"
_KEPT_NAME_BAD = re.compile("[\x00-\x1f\x7f-\x9f  ]")


def kept_name_problem(value: Any) -> Optional[str]:
    """Why ``value`` cannot be the name of a kept reply, or None."""
    if not isinstance(value, str):
        return f"a name must be a string, got {_type_name(value)}"
    if not value.strip():
        return "the name must not be empty"
    if value != value.strip():
        return "the name must not start or end with spaces"
    if _KEPT_NAME_BAD.search(value):
        return "the name must be one line, without control characters"
    if len(value) > KEPT_NAME_MAX:
        return f"the name is {len(value)} characters long; at most {KEPT_NAME_MAX} are allowed"
    return None


def kept_name_key(name: str) -> str:
    """How kept names are compared: "Spec" and "spec" are the same name."""
    return name.casefold()


@dataclass(frozen=True)
class KeepEntry:
    """One item of a decision's "keep": keep the complete final reply of the
    member step ``step`` (such as "a3") of this run under ``name``. Whether
    the step and the name are usable is a guard check (rule ``keep``)."""

    step: str
    name: str

    def __post_init__(self) -> None:
        _check_str(self.step, "keep.step")
        _check_str(self.name, "keep.name")

    def to_json(self) -> JsonDict:
        return {"step": self.step, "name": self.name}


def _check_keep(value: Any, where: str) -> Tuple[KeepEntry, ...]:
    if not isinstance(value, (list, tuple)):
        raise ProtocolError(f"{where}: expected a list of KeepEntry")
    for i, item in enumerate(value):
        if not isinstance(item, KeepEntry):
            raise ProtocolError(f"{where}[{i}]: expected a KeepEntry")
    return tuple(value)


def _parse_keep(value: Any, where: str) -> Tuple[KeepEntry, ...]:
    """A decision's "keep": a list of {"step", "name"} objects (absent or
    empty: nothing is kept)."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ProtocolError(f"{where}: expected an array of {{\"step\": ..., \"name\": ...}} "
                            f"objects, got {_type_name(value)}")
    out = []
    for i, item in enumerate(value):
        f = _Fields(item, f"{where}[{i}]")
        out.append(KeepEntry(step=f.str("step"), name=f.str("name")))
        f.done()
    return tuple(out)


@dataclass(frozen=True)
class AssignDecision:
    """``attach`` names earlier work assignments of the run (such as "a2")
    whose complete final replies the engine adds to the member's brief, in
    the order given. Whether the ids are usable is a guard check, not part of
    the format; an empty list means the same as leaving the field out.

    ``covers`` names the earlier file-changing work steps a
    review or test checks (such as ["a7", "a14"]): the member must then be
    independent only of the members who made those steps, and the check
    counts only for them. Without it a check covers every change made before
    it by a member it is independent of, as it always did. Like ``attach``,
    whether the ids are usable (and whether the role is a checking one) is a
    guard check; an empty list means the same as leaving the field out."""

    action: ClassVar[str] = "assign"
    to: str
    brief: str
    level: Level
    say: str = ""
    role: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    plan: Tuple[str, ...] = ()
    attach: Tuple[str, ...] = ()
    covers: Tuple[str, ...] = ()
    # The part of an approved split this assignment carries out (1, 2, ...;
    # DESIGN section 19); None for any other assignment.
    part: Optional[int] = None
    # Replies of this run to keep for later runs (any decision may carry it).
    keep: Tuple[KeepEntry, ...] = ()

    def __post_init__(self) -> None:
        check_id(self.to, "decision.to")
        _check_str(self.brief, "decision.brief")
        _check_is(self.level, Level, "decision.level")
        _check_str(self.say, "decision.say", nonempty=False)
        _check_opt_str(self.role, "decision.role")
        _check_opt_str(self.model, "decision.model")
        _check_opt_str(self.effort, "decision.effort")
        object.__setattr__(self, "plan", _check_str_list(self.plan, "decision.plan"))
        object.__setattr__(self, "attach", _check_str_list(self.attach, "decision.attach"))
        object.__setattr__(self, "covers", _check_str_list(self.covers, "decision.covers"))
        if self.part is not None:
            _check_int(self.part, "decision.part", minimum=1)
        object.__setattr__(self, "keep", _check_keep(self.keep, "decision.keep"))

    def to_json(self) -> JsonDict:
        out: JsonDict = {"action": self.action}
        if self.say:
            out["say"] = self.say
        out.update({"to": self.to, "brief": self.brief, "level": self.level.value})
        for key in ("role", "model", "effort"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        if self.attach:
            out["attach"] = list(self.attach)
        if self.covers:
            out["covers"] = list(self.covers)
        if self.plan:
            out["plan"] = list(self.plan)
        if self.part is not None:
            out["part"] = self.part
        if self.keep:
            out["keep"] = [k.to_json() for k in self.keep]
        return out


# The most questions one ask_user decision may carry. More is a format error
# (the dispatcher is told and retries); questions are never dropped.
MAX_QUESTIONS_PER_ASK = 10


@dataclass(frozen=True)
class UserQuestion:
    """One question of an ``ask_user`` decision: what to decide, the choices
    (may be empty: the user answers in their own words) and why it is the
    user's decision."""

    question: str
    options: Tuple[str, ...] = ()
    why: Optional[str] = None

    def __post_init__(self) -> None:
        _check_str(self.question, "question.question")
        object.__setattr__(self, "options", _check_str_list(self.options, "question.options"))
        _check_opt_str(self.why, "question.why")

    def to_json(self) -> JsonDict:
        out: JsonDict = {"question": self.question}
        if self.options:
            out["options"] = list(self.options)
        if self.why is not None:
            out["why"] = self.why
        return out


def _parse_question(f: _Fields) -> UserQuestion:
    options = f.raw("options", required=False)
    return UserQuestion(
        question=f.str("question"),
        options=() if options is None else _check_str_list(options, f.path("options")),
        why=f.str("why", required=False),
    )


@dataclass(frozen=True)
class AskUserDecision:
    """One or more questions for the user; the run pauses once for all of them.

    In JSON a single question is written at the top level ("question",
    "options", "why", the original form); several go into "questions", a list
    of such objects. ``to_json`` writes one question in the first form and
    several in the second, so a one-question decision looks the same in every
    log, old or new.
    """

    action: ClassVar[str] = "ask_user"
    questions: Tuple[UserQuestion, ...]
    say: str = ""
    keep: Tuple[KeepEntry, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "keep", _check_keep(self.keep, "decision.keep"))
        if not isinstance(self.questions, (list, tuple)):
            raise ProtocolError("decision.questions: expected a list of questions")
        object.__setattr__(self, "questions", tuple(self.questions))
        if not self.questions:
            raise ProtocolError("decision.questions: give at least one question")
        if len(self.questions) > MAX_QUESTIONS_PER_ASK:
            raise ProtocolError(f"decision.questions: at most {MAX_QUESTIONS_PER_ASK} questions "
                                f"in one ask_user, got {len(self.questions)}; ask the most "
                                "important ones now and the rest later")
        seen = set()
        for i, q in enumerate(self.questions):
            if not isinstance(q, UserQuestion):
                raise ProtocolError(f"decision.questions[{i}]: expected a UserQuestion")
            key = " ".join(q.question.split()).lower()
            if key in seen:
                raise ProtocolError(f"decision.questions[{i}]: the same question is asked twice "
                                    f"({q.question!r})")
            seen.add(key)
        _check_str(self.say, "decision.say", nonempty=False)

    @classmethod
    def single(cls, question: str, options: Tuple[str, ...] = (), why: Optional[str] = None,
               say: str = "") -> "AskUserDecision":
        return cls(questions=(UserQuestion(question, tuple(options), why),), say=say)

    def to_json(self) -> JsonDict:
        out: JsonDict = {"action": self.action}
        if self.say:
            out["say"] = self.say
        if len(self.questions) == 1:
            out.update(self.questions[0].to_json())
        else:
            out["questions"] = [q.to_json() for q in self.questions]
        if self.keep:
            out["keep"] = [k.to_json() for k in self.keep]
        return out


@dataclass(frozen=True)
class FinishDecision:
    """``say`` is the report shown to the user, so it is required.

    ``checks`` names the review and test steps the report relies on (such
    as ["a9"]). Whether each one is a successful review or test the
    dispatcher assigned is a guard check (rule ``report_check``); an empty
    list means the same as leaving the field out. Only a finish carries it."""

    action: ClassVar[str] = "finish"
    say: str
    keep: Tuple[KeepEntry, ...] = ()
    checks: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_str(self.say, "decision.say")
        object.__setattr__(self, "keep", _check_keep(self.keep, "decision.keep"))
        object.__setattr__(self, "checks", _check_str_list(self.checks, "decision.checks"))

    def to_json(self) -> JsonDict:
        out: JsonDict = {"action": self.action, "say": self.say}
        if self.checks:
            out["checks"] = list(self.checks)
        if self.keep:
            out["keep"] = [k.to_json() for k in self.keep]
        return out


Decision = Union[AssignDecision, AskUserDecision, FinishDecision]
DECISION_ACTIONS: Tuple[str, ...] = ("assign", "ask_user", "finish")


def _ask_questions(f: _Fields) -> Tuple[UserQuestion, ...]:
    """The questions of an ask_user decision: either one at the top level or
    a list under "questions", never both (that would be ambiguous)."""
    listed = f.raw("questions", required=False)
    if listed is None:
        if f.obj.get("question") is None:
            raise ProtocolError(f"{f.path('question')}: required (or give \"questions\", a "
                                "list of {\"question\", \"options\", \"why\"} objects)")
        return (_parse_question(f),)
    stray = [key for key in ("question", "options", "why") if f.obj.get(key) is not None]
    f.raw("question", required=False)
    f.raw("options", required=False)
    f.raw("why", required=False)
    if stray:
        raise ProtocolError(f"{f.where}: give either one question at the top level or a "
                            f"\"questions\" list, not both (found {', '.join(stray)} next to "
                            "\"questions\"; put \"options\" and \"why\" inside each question)")
    where = f.path("questions")
    if not isinstance(listed, list):
        raise ProtocolError(f"{where}: expected an array of questions, got {_type_name(listed)}")
    if not listed:
        raise ProtocolError(f"{where}: must not be empty")
    if len(listed) > MAX_QUESTIONS_PER_ASK:
        raise ProtocolError(f"{where}: at most {MAX_QUESTIONS_PER_ASK} questions in one "
                            f"ask_user, got {len(listed)}; ask the most important ones now and "
                            "the rest later")
    out = []
    for i, item in enumerate(listed):
        q = _Fields(item, f"{where}[{i}]")
        out.append(_parse_question(q))
        q.done()
    return tuple(out)


def decision_from_json(obj: Any, where: str = "decision") -> Decision:
    f = _Fields(obj, where)
    action = f.str("action")
    say = f.str("say", required=action == "finish", nonempty=action == "finish") or ""
    keep = _parse_keep(f.raw("keep", required=False), f.path("keep"))
    checks = f.raw("checks", required=False)
    if checks is not None and action != "finish":
        raise ProtocolError(f"{f.path('checks')}: only a finish decision lists the review and "
                            "test steps its report relies on; leave \"checks\" out here (an "
                            "assignment names the changes a review or test checks in \"covers\")")
    decision: Decision
    if action == "assign":
        plan = f.raw("plan", required=False)
        attach = f.raw("attach", required=False)
        covers = f.raw("covers", required=False)
        decision = AssignDecision(
            to=check_id(f.raw("to"), f.path("to")),
            brief=f.str("brief"),
            level=_check_enum(f.raw("level"), Level, f.path("level")),
            say=say,
            role=f.str("role", required=False),
            model=f.str("model", required=False),
            effort=f.str("effort", required=False),
            plan=() if plan is None else _check_str_list(plan, f.path("plan")),
            attach=() if attach is None else _check_str_list(attach, f.path("attach")),
            covers=() if covers is None else _check_str_list(covers, f.path("covers")),
            part=(None if f.raw("part", required=False) is None
                  else _check_int(f.raw("part"), f.path("part"), minimum=1)),
            keep=keep,
        )
    elif action == "ask_user":
        decision = AskUserDecision(questions=_ask_questions(f), say=say, keep=keep)
    elif action == "finish":
        decision = FinishDecision(
            say=say, keep=keep,
            checks=() if checks is None else _check_str_list(checks, f.path("checks")))
    else:
        raise ProtocolError(
            f"{where}.action: expected one of {', '.join(DECISION_ACTIONS)}, got {action!r}"
        )
    f.done()
    return decision


# ---------------------------------------------------------------------------
# Run configuration: roles, guard settings, the team (DESIGN sections 4 and 6)


@dataclass(frozen=True)
class Role:
    """One entry of the editable role library.

    ``checks`` marks roles that review or test changes: an assignment with such
    a role counts as a check for the writer/reviewer and finish guards.
    ``aliases`` are other names the dispatcher may use for the role.
    """

    id: str
    prompt: str
    checks: bool = False
    aliases: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        check_id(self.id, "role.id")
        _check_str(self.prompt, "role.prompt")
        if not isinstance(self.checks, bool):
            raise ProtocolError(f"role.checks: expected a boolean, got {_type_name(self.checks)}")
        object.__setattr__(self, "aliases", _check_str_list(self.aliases, "role.aliases"))

    def names(self) -> Tuple[str, ...]:
        return (self.id,) + self.aliases

    def to_json(self) -> JsonDict:
        out: JsonDict = {"id": self.id, "prompt": self.prompt, "checks": self.checks}
        if self.aliases:
            out["aliases"] = list(self.aliases)
        return out

    @classmethod
    def from_json(cls, obj: Any, where: str = "role") -> "Role":
        f = _Fields(obj, where)
        checks = f.raw("checks", required=False)
        aliases = f.raw("aliases", required=False)
        role = cls(
            id=check_id(f.raw("id"), f.path("id")),
            prompt=f.str("prompt"),
            checks=False if checks is None else _check_bool(checks, f.path("checks")),
            aliases=() if aliases is None else _check_str_list(aliases, f.path("aliases")),
        )
        f.done()
        return role


def _check_bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ProtocolError(f"{where}: expected a boolean, got {_type_name(value)}")
    return value


WRITE_APPROVAL_MODES = ("first", "every", "off")
FINISH_CHECK_MODES = ("ask", "warn")
# About ten times what the dispatcher sees of one result (max_result_chars).
DEFAULT_MAX_ATTACH_CHARS = 60000
DEFAULT_DISPATCHER_TIMEOUT_SECONDS = 300
DEFAULT_WORK_TIMEOUT_SECONDS = 3600
DEFAULT_MAX_DISPATCHER_TURN_STEPS = 30
DEFAULT_MAX_WORK_TURN_STEPS = 150


@dataclass(frozen=True)
class GuardSettings:
    """Settings of the guard rules (DESIGN section 6). The rules themselves
    cannot be switched off, only these knobs changed."""

    write_approval: str = "first"  # first | every | off
    different_vendor_review: bool = False
    max_steps: int = 20  # work assignments per run
    max_total_usd: Optional[float] = None
    max_dispatcher_turns: int = 40
    max_rejections_in_a_row: int = 3
    identical_assignments: int = 2  # this many identical assignments in a row pause
    finish_check: str = "ask"  # ask | warn
    # Attached replies (decision "attach") larger than this in all are
    # rejected back to the dispatcher, never cut.
    max_attach_chars: int = DEFAULT_MAX_ATTACH_CHARS
    # Per-turn total timeouts (seconds; None disables the cap). Dispatcher
    # turns (normal dispatch, debate judge, split proposal) use
    # dispatcher_timeout_seconds; member work turns use work_timeout_seconds.
    dispatcher_timeout_seconds: Optional[float] = DEFAULT_DISPATCHER_TIMEOUT_SECONDS
    work_timeout_seconds: Optional[float] = DEFAULT_WORK_TIMEOUT_SECONDS
    # Per-turn internal StepEvent circuit breakers (None disables the cap).
    max_dispatcher_turn_steps: Optional[int] = DEFAULT_MAX_DISPATCHER_TURN_STEPS
    max_work_turn_steps: Optional[int] = DEFAULT_MAX_WORK_TURN_STEPS

    def __post_init__(self) -> None:
        where = "guards"
        if self.write_approval not in WRITE_APPROVAL_MODES:
            raise ProtocolError(f"{where}.write_approval: expected one of "
                                f"{', '.join(WRITE_APPROVAL_MODES)}, got {self.write_approval!r}")
        _check_bool(self.different_vendor_review, f"{where}.different_vendor_review")
        _check_int(self.max_steps, f"{where}.max_steps", minimum=1)
        if self.max_total_usd is not None:
            _check_number(self.max_total_usd, f"{where}.max_total_usd", positive=True)
        _check_int(self.max_dispatcher_turns, f"{where}.max_dispatcher_turns", minimum=1)
        _check_int(self.max_rejections_in_a_row, f"{where}.max_rejections_in_a_row", minimum=1)
        _check_int(self.identical_assignments, f"{where}.identical_assignments", minimum=2)
        if self.finish_check not in FINISH_CHECK_MODES:
            raise ProtocolError(f"{where}.finish_check: expected one of "
                                f"{', '.join(FINISH_CHECK_MODES)}, got {self.finish_check!r}")
        _check_int(self.max_attach_chars, f"{where}.max_attach_chars", minimum=200)
        for key in ("dispatcher_timeout_seconds", "work_timeout_seconds"):
            value = getattr(self, key)
            if value is not None:
                _check_number(value, f"{where}.{key}", positive=True)
        for key in ("max_dispatcher_turn_steps", "max_work_turn_steps"):
            value = getattr(self, key)
            if value is not None:
                _check_int(value, f"{where}.{key}", minimum=1)

    def to_json(self) -> JsonDict:
        return {
            "write_approval": self.write_approval,
            "different_vendor_review": self.different_vendor_review,
            "max_steps": self.max_steps,
            "max_total_usd": self.max_total_usd,
            "max_dispatcher_turns": self.max_dispatcher_turns,
            "max_rejections_in_a_row": self.max_rejections_in_a_row,
            "identical_assignments": self.identical_assignments,
            "finish_check": self.finish_check,
            "max_attach_chars": self.max_attach_chars,
            "dispatcher_timeout_seconds": self.dispatcher_timeout_seconds,
            "work_timeout_seconds": self.work_timeout_seconds,
            "max_dispatcher_turn_steps": self.max_dispatcher_turn_steps,
            "max_work_turn_steps": self.max_work_turn_steps,
        }

    @classmethod
    def from_json(cls, obj: Any, where: str = "guards") -> "GuardSettings":
        f = _Fields(obj, where)
        defaults = cls()
        values: JsonDict = {}
        for key in ("write_approval", "different_vendor_review", "max_steps", "max_total_usd",
                    "max_dispatcher_turns", "max_rejections_in_a_row", "identical_assignments",
                    "finish_check", "max_attach_chars"):
            value = f.raw(key, required=False)
            if value is not None:
                values[key] = value
            elif key != "max_total_usd":
                values[key] = getattr(defaults, key)
        if "max_total_usd" in values:
            values["max_total_usd"] = _check_number(values["max_total_usd"],
                                                    f.path("max_total_usd"), positive=True)
        for key in ("dispatcher_timeout_seconds", "work_timeout_seconds"):
            value = f.raw(key, required=False)
            if key in f.obj:
                values[key] = (None if value is None
                               else _check_number(value, f.path(key), positive=True))
            else:
                values[key] = getattr(defaults, key)
        for key in ("max_dispatcher_turn_steps", "max_work_turn_steps"):
            value = f.raw(key, required=False)
            if key in f.obj:
                values[key] = (None if value is None
                               else _check_int(value, f.path(key), minimum=1))
            else:
                values[key] = getattr(defaults, key)
        f.done()
        return cls(**values)


DEFAULT_MAX_RESULT_CHARS = 6000


@dataclass(frozen=True)
class RunConfig:
    """Everything a run needs to know about the team and its rules. It is
    written into the run's log at the start, so a resumed run keeps the limits
    it started with even if the settings file changed meanwhile.

    ``dispatcher_model`` / ``dispatcher_effort`` are for the dispatcher's own
    turns only; unset, those turns use the dispatcher member's model and
    effort. Work assigned to that member keeps using the member's settings.
    """

    dispatcher: str
    members: Tuple[Member, ...]
    roles: Tuple[Role, ...] = ()
    playbook: str = ""
    guards: GuardSettings = field(default_factory=GuardSettings)
    dispatcher_level: Level = Level.READ
    max_result_chars: int = DEFAULT_MAX_RESULT_CHARS
    dispatcher_model: Optional[str] = None
    dispatcher_effort: Optional[str] = None

    def __post_init__(self) -> None:
        check_id(self.dispatcher, "config.dispatcher")
        object.__setattr__(self, "members", tuple(self.members))
        object.__setattr__(self, "roles", tuple(self.roles))
        if not self.members:
            raise ProtocolError("config.members: at least one member is needed")
        ids = [m.id for m in self.members]
        for i, member in enumerate(self.members):
            if not isinstance(member, Member):
                raise ProtocolError(f"config.members[{i}]: expected a Member")
            if ids.count(member.id) > 1:
                raise ProtocolError(f"config.members: duplicate member id {member.id!r}")
        if self.dispatcher not in ids:
            raise ProtocolError(f"config.dispatcher: {self.dispatcher!r} is not a member "
                                f"(members: {', '.join(ids)})")
        seen: Dict[str, str] = {}
        for role in self.roles:
            if not isinstance(role, Role):
                raise ProtocolError("config.roles: expected Role entries")
            for name in role.names():
                key = name.strip().lower()
                if key in seen:
                    raise ProtocolError(f"config.roles: the name {name!r} is used by both "
                                        f"{seen[key]!r} and {role.id!r}")
                seen[key] = role.id
        _check_str(self.playbook, "config.playbook", nonempty=False)
        _check_is(self.guards, GuardSettings, "config.guards")
        _check_is(self.dispatcher_level, Level, "config.dispatcher_level")
        if not self.dispatcher_level.within(Level.READ):
            raise ProtocolError("config.dispatcher_level: the dispatcher's own turns are "
                                "read-only; expected chat or read, got "
                                f"{self.dispatcher_level.value!r}")
        _check_int(self.max_result_chars, "config.max_result_chars", minimum=200)
        _check_opt_str(self.dispatcher_model, "config.dispatcher_model")
        _check_opt_str(self.dispatcher_effort, "config.dispatcher_effort")

    def dispatcher_turn_model(self) -> Tuple[Optional[str], Optional[str]]:
        """(model, effort) of the dispatcher's own turns; None means the tool's
        default."""
        me = self.member(self.dispatcher)
        model = self.dispatcher_model or (me.model if me else None)
        effort = self.dispatcher_effort or (me.effort if me else None)
        return model, effort

    def member(self, member_id: str) -> Optional[Member]:
        for member in self.members:
            if member.id == member_id:
                return member
        return None

    def role(self, name: Optional[str]) -> Optional[Role]:
        """The library role called ``name`` (id or alias, case-insensitive)."""
        if not name:
            return None
        key = name.strip().lower()
        for role in self.roles:
            if key in (n.strip().lower() for n in role.names()):
                return role
        return None

    def to_json(self) -> JsonDict:
        out: JsonDict = {
            "dispatcher": self.dispatcher,
            "dispatcher_level": self.dispatcher_level.value,
        }
        # Left out when unset, so configs of runs that do not use them read
        # exactly as before.
        if self.dispatcher_model is not None:
            out["dispatcher_model"] = self.dispatcher_model
        if self.dispatcher_effort is not None:
            out["dispatcher_effort"] = self.dispatcher_effort
        out.update({
            "members": [m.to_json() for m in self.members],
            "roles": [r.to_json() for r in self.roles],
            "playbook": self.playbook,
            "guards": self.guards.to_json(),
            "max_result_chars": self.max_result_chars,
        })
        return out

    @classmethod
    def from_json(cls, obj: Any, where: str = "config") -> "RunConfig":
        f = _Fields(obj, where)
        members = f.raw("members")
        if not isinstance(members, list):
            raise ProtocolError(f"{f.path('members')}: expected an array")
        roles = f.raw("roles", required=False) or []
        if not isinstance(roles, list):
            raise ProtocolError(f"{f.path('roles')}: expected an array")
        guards = f.raw("guards", required=False)
        level = f.raw("dispatcher_level", required=False)
        max_chars = f.raw("max_result_chars", required=False)
        config = cls(
            dispatcher=check_id(f.raw("dispatcher"), f.path("dispatcher")),
            members=tuple(Member.from_json(m, f"{f.path('members')}[{i}]")
                          for i, m in enumerate(members)),
            roles=tuple(Role.from_json(r, f"{f.path('roles')}[{i}]") for i, r in enumerate(roles)),
            playbook=f.str("playbook", required=False, nonempty=False) or "",
            guards=GuardSettings() if guards is None else GuardSettings.from_json(
                guards, f.path("guards")),
            dispatcher_level=Level.READ if level is None else _check_enum(
                level, Level, f.path("dispatcher_level")),
            max_result_chars=DEFAULT_MAX_RESULT_CHARS if max_chars is None else _check_int(
                max_chars, f.path("max_result_chars"), minimum=200),
            dispatcher_model=f.str("dispatcher_model", required=False),
            dispatcher_effort=f.str("dispatcher_effort", required=False),
        )
        f.done()
        return config


# ---------------------------------------------------------------------------
# Pauses and the user's replies


class Rule:
    """Names of the guard rules, as written in the log (DESIGN section 6)."""

    DECISION_FORMAT = "decision_format"
    UNKNOWN_MEMBER = "unknown_member"
    LEVEL_CEILING = "level_ceiling"
    WRITE_APPROVAL = "write_approval"
    UNANSWERED_QUESTION = "unanswered_question"
    WRITER_REVIEWER = "writer_reviewer"
    ONE_WRITER = "one_writer"
    BUDGET = "budget"
    ANTI_LOOP = "anti_loop"
    FINISH_CHECK = "finish_check"
    ATTACH = "attach"
    # An assignment that names a part of the approved split (DESIGN section 19)
    SPLIT = "split"
    # A decision's "keep" (DESIGN section 18, step 2): the steps and names
    # are checked before the decision is recorded; a bad one rejects it.
    KEEP = "keep"
    # The dispatcher assigns file-changing work (edit or run) to its own
    # member: only the user may let it through.
    SELF_ASSIGN = "self_assign"
    # The reviews and tests a finish says its report relies on ("checks")
    # must be successful review or test steps the dispatcher assigned; a
    # review the user asked for must have been done by a member.
    REPORT_CHECK = "report_check"


RULES: Tuple[str, ...] = tuple(v for k, v in vars(Rule).items() if k.isupper())
GUARD_OUTCOMES = ("reject", "retry", "pause", "warn")


class PauseKind:
    QUESTION = "question"  # the dispatcher asked the user something
    GUARD = "guard"  # a guard rule needs the user
    DISPATCHER_ERROR = "dispatcher_error"  # the dispatcher's own turn failed
    SNAPSHOT = "snapshot"  # no snapshot could be taken before a file-changing assignment
    # A run that the user started with "@name" waits for the user's next
    # message instead of calling the dispatcher (DESIGN section 19).
    MESSAGE = "message"
    # The modes of the message box (DESIGN section 19, second part): the user
    # picks one copy of a race (or none), approves a split, or a step of a
    # debate, race or split went wrong and the user decides what next.
    RACE = "race"
    SPLIT = "split"
    MODE = "mode"


PAUSE_KINDS = (PauseKind.QUESTION, PauseKind.GUARD, PauseKind.DISPATCHER_ERROR,
               PauseKind.SNAPSHOT, PauseKind.MESSAGE, PauseKind.RACE, PauseKind.SPLIT,
               PauseKind.MODE)
# Pauses that may belong to a message of the user (its direct assignment
# waits on a guard, or no snapshot could be taken before it; a step of its
# debate, race or split needs the user; the questions of a debate's verdict).
MESSAGE_PAUSE_KINDS = (PauseKind.GUARD, PauseKind.SNAPSHOT, PauseKind.QUESTION,
                       PauseKind.RACE, PauseKind.SPLIT, PauseKind.MODE)
# Pauses that always belong to a message.
MODE_PAUSE_KINDS = (PauseKind.RACE, PauseKind.SPLIT, PauseKind.MODE)


class Choice:
    """What the user can answer to a pause."""

    APPROVE = "approve"  # let the held decision go ahead
    BACK = "back"  # drop the held decision; the dispatcher decides again
    CONTINUE = "continue"  # after answering (or deferring) questions
    RAISE = "raise"  # raise the limit that was hit to ``value``
    RETRY = "retry"  # ask the dispatcher again
    STOP = "stop"  # end the run
    # A race's choice (DESIGN section 19): one copy ("pick" with the racer's
    # assignment id in "pick") or none of them.
    PICK = "pick"
    NONE = "none"
    # Only at a self_assign pause: let the held decision go ahead, and let
    # the dispatcher give itself file-changing work for the rest of this run.
    # "approve" there allows this one decision only.
    APPROVE_RUN = "approve_run"


CHOICES = (Choice.APPROVE, Choice.BACK, Choice.CONTINUE, Choice.RAISE, Choice.RETRY,
           Choice.STOP, Choice.PICK, Choice.NONE, Choice.APPROVE_RUN)
LIMIT_NAMES = ("max_steps", "max_total_usd", "max_dispatcher_turns", "member_usd",
               "member_tokens")
RUN_END_STATUSES = ("finished", "stopped")
PURPOSES = ("work", "dispatch")
# The modes of the message box (DESIGN section 19).
MESSAGE_MODES = ("normal", "race", "split", "debate")
MESSAGE_ID_PATTERN = re.compile(r"^m[1-9][0-9]*$")
SPLIT_BY = ("dispatcher", "user")  # who writes the parts of a split
# What a step of a mode is (assignment_started "step"): a debater's
# statement in round 1 or 2, the dispatcher's verdict as judge, a racer's
# copy, the comparison of the copies, the dispatcher's proposed split.
MODE_STEPS = ("debate1", "debate2", "judge", "racer", "compare", "split_plan")
MODE_DISPATCH_STEPS = ("judge", "split_plan")
# What happens to a mode, as "mode" records say (event).
MODE_EVENTS = ("started", "verdict", "split_plan", "pick_refused", "restore_failed", "ended")
MODE_OUTCOMES = ("done", "stopped", "failed")
# Why the engine made an undo (undo "purpose"): a race puts the project back
# to its start after each racer, and puts the chosen copy back at the end.
UNDO_PURPOSES = ("race_restore", "race_pick")


# ---------------------------------------------------------------------------
# Run-log records


class RecordType:
    RUN_STARTED = "run_started"
    ASSIGNMENT_STARTED = "assignment_started"
    AGENT_EVENT = "agent_event"
    ASSIGNMENT_FINISHED = "assignment_finished"
    LOG_RECOVERED = "log_recovered"
    # The dispatch loop
    RUN_CONFIG = "run_config"
    DECISION = "decision"
    GUARD = "guard"
    PAUSED = "paused"
    ANSWER = "answer"
    USER_REPLY = "user_reply"
    RUN_RESUMED = "run_resumed"
    RUN_FINISHED = "run_finished"
    # The project record (DESIGN section 18): earlier runs of the project
    PROJECT_RECORD = "project_record"
    # Workspace snapshots and undo
    SNAPSHOT = "snapshot"
    UNDO = "undo"
    SNAPSHOTS_REMOVED = "snapshots_removed"
    # The message box (DESIGN section 19): a message the user sent during the run
    USER_MESSAGE = "user_message"
    # A debate, race or split (DESIGN section 19, second part)
    MODE = "mode"
    # A member's reply of this run kept under a name by the dispatcher's
    # "keep" (DESIGN section 18, step 2): a reference only; the text stays
    # in the step's own records.
    KEPT = "kept"


ASSIGNMENT_STATUSES = ("ok", "error")


def _validate_direct(f: _Fields) -> None:
    """``to`` and ``level`` of a message that is a direct assignment: both
    or neither."""
    to = f.raw("to", required=False)
    level = f.raw("level", required=False)
    role = f.raw("role", required=False)
    if to is None and level is None and role is None:
        return
    if to is None or level is None:
        raise ProtocolError(f"{f.where}: give \"to\" and \"level\" together")
    check_id(to, f.path("to"))
    _check_enum(level, Level, f.path("level"))
    if role is not None:
        _check_str(role, f.path("role"))


def _validate_part(f: _Fields) -> None:
    check_id(f.raw("member"), f.path("member"))
    f.str("text")


def _validate_parts(value: Any, where: str) -> None:
    """The parts of a split: two or more, each to a different member."""
    _check_list_of(value, where, _validate_part)
    if len(value) < 2:
        raise ProtocolError(f"{where}: a split has at least two parts")
    members = [p["member"] for p in value]
    if len(set(members)) != len(members):
        raise ProtocolError(f"{where}: one part per member")


def _check_members(value: Any, where: str) -> Tuple[str, ...]:
    members = _check_str_list(value, where)
    for i, m in enumerate(members):
        check_id(m, f"{where}[{i}]")
    if len(members) < 2:
        raise ProtocolError(f"{where}: at least two members")
    if len(set(members)) != len(members):
        raise ProtocolError(f"{where}: a member is listed twice")
    return members


def _validate_mode_fields(f: _Fields, mode: str) -> None:
    """The fields of a debate, race or split message (DESIGN section 19):
    ``members`` (debate, race: in the order ticked), ``level`` (race),
    ``comparer`` (race, optional: none compares), ``split`` and ``parts``
    (split: the parts when the user wrote them)."""
    members = f.raw("members", required=False)
    level = f.raw("level", required=False)
    comparer = f.raw("comparer", required=False)
    split = f.raw("split", required=False)
    parts = f.raw("parts", required=False)
    if f.raw("to", required=False) is not None:
        raise ProtocolError(f"{f.path('to')}: a {mode} names its members in \"members\"")
    if mode == "normal":
        for key, value in (("members", members), ("comparer", comparer), ("split", split),
                           ("parts", parts)):
            if value is not None:
                raise ProtocolError(f"{f.path(key)}: only for a debate, race or split")
        return
    if mode in ("debate", "race"):
        _check_members(members, f.path("members"))
    elif members is not None:
        raise ProtocolError(f"{f.path('members')}: a split names its members in its parts")
    if mode == "race":
        _check_enum(level, Level, f.path("level"))
        if comparer is not None:
            check_id(comparer, f.path("comparer"))
            if comparer in members:
                raise ProtocolError(f"{f.path('comparer')}: the comparer did not race")
    elif level is not None or comparer is not None:
        raise ProtocolError(f"{f.where}: \"level\" and \"comparer\" are only for a race")
    if mode == "split":
        _check_choice_of(split, SPLIT_BY, f.path("split"))
        if split == "user":
            _validate_parts(parts, f.path("parts"))
        elif parts is not None:
            raise ProtocolError(f"{f.path('parts')}: the dispatcher proposes the parts")
    elif split is not None or parts is not None:
        raise ProtocolError(f"{f.where}: \"split\" and \"parts\" are only for a split")


def _validate_message_fields(f: _Fields) -> str:
    """``to``/``level`` (and optional ``role``) of a direct assignment, or
    the mode and its fields."""
    mode = f.raw("mode", required=False)
    if mode is None or mode == "normal":
        if (f.raw("to", required=False) is not None
                or f.raw("level", required=False) is not None
                or f.raw("role", required=False) is not None):
            _validate_direct(f)
        for key in ("members", "comparer", "split", "parts"):
            if f.raw(key, required=False) is not None:
                raise ProtocolError(f"{f.path(key)}: only for a debate, race or split")
        return "normal"
    if f.raw("role", required=False) is not None:
        raise ProtocolError(f"{f.path('role')}: only for a direct assignment")
    _check_choice_of(mode, MESSAGE_MODES, f.path("mode"))
    _validate_mode_fields(f, mode)
    return mode


def _validate_run_started(f: _Fields) -> None:
    check_id(f.raw("run_id"), f.path("run_id"))
    request = f.str("request", nonempty=False)
    # A run the user started with "@name" (the request is a direct
    # assignment) or with a debate, race or split.
    mode = _validate_message_fields(f)
    if (f.raw("to", required=False) is not None or mode != "normal") and not request.strip():
        raise ProtocolError(f"{f.path('request')}: a direct assignment or a {mode} needs a text")
    # Structured review requirement: true (any independent member) or a member id.
    review = f.raw("review", required=False)
    if review is not None:
        if isinstance(review, bool):
            pass
        elif isinstance(review, str):
            check_id(review, f.path("review"))
        else:
            raise ProtocolError(f"{f.path('review')}: expected true, false or a member id, "
                                f"got {_type_name(review)}")


def _validate_user_message(f: _Fields) -> None:
    _check_pattern(f.raw("message_id"), MESSAGE_ID_PATTERN, f.path("message_id"),
                   "a message id like m1")
    f.str("text")
    _check_choice_of(f.raw("mode"), MESSAGE_MODES, f.path("mode"))
    _validate_message_fields(f)


def _validate_assignment_started(f: _Fields) -> None:
    f.str("assignment_id")
    check_id(f.raw("member"), f.path("member"))
    f.str("adapter")
    Turn.from_json(f.raw("turn"), f.path("turn"))
    purpose = f.raw("purpose", required=False)
    if purpose is not None and purpose not in PURPOSES:
        raise ProtocolError(f"{f.path('purpose')}: expected one of {', '.join(PURPOSES)}, "
                            f"got {purpose!r}")
    checks = f.raw("checks", required=False)
    if checks is not None:
        _check_bool(checks, f.path("checks"))
    decision = f.raw("decision", required=False)
    if decision is not None:
        decision_from_json(decision, f.path("decision"))
    snapshot = f.raw("snapshot", required=False)
    if snapshot is not None:
        _check_pattern(snapshot, SNAPSHOT_ID_PATTERN, f.path("snapshot"), "a snapshot id like s1")
    # The user's message this assignment carries out (a direct assignment).
    _check_opt_pattern(f.raw("message", required=False), MESSAGE_ID_PATTERN, f.path("message"),
                       "a message id like m1")
    # A step of a debate, race or split (DESIGN section 19): which one.
    step = f.raw("step", required=False)
    if step is not None:
        _check_choice_of(step, MODE_STEPS, f.path("step"))
        if f.raw("message", required=False) is None:
            raise ProtocolError(f"{f.path('step')}: a step of a mode names its message")
        if (step in MODE_DISPATCH_STEPS) != (purpose == "dispatch"):
            raise ProtocolError(f"{f.path('step')}: {step} is "
                                + ("a dispatcher turn" if step in MODE_DISPATCH_STEPS
                                   else "a member's work"))
    if (f.raw("message", required=False) is not None and purpose not in (None, "work")
            and step is None):
        raise ProtocolError(f"{f.path('message')}: only a work assignment carries a message")


def _validate_agent_event(f: _Fields) -> None:
    f.str("assignment_id")
    AgentEvent.from_json(f.raw("event"), f.path("event"))


def _validate_assignment_finished(f: _Fields) -> None:
    f.str("assignment_id")
    status = f.str("status")
    if status not in ASSIGNMENT_STATUSES:
        raise ProtocolError(
            f"{f.path('status')}: expected one of {', '.join(ASSIGNMENT_STATUSES)}, got {status!r}"
        )
    error = f.raw("error", required=False)
    if status == "error" and error is None:
        raise ProtocolError(f"{f.path('error')}: required when status is 'error'")
    if status == "ok" and error is not None:
        raise ProtocolError(f"{f.path('error')}: must be null when status is 'ok'")
    if error is not None:
        error_from_json(error, f.path("error"))


def _validate_log_recovered(f: _Fields) -> None:
    _check_int(f.raw("dropped_bytes"), f.path("dropped_bytes"), minimum=1)


def _validate_run_config(f: _Fields) -> None:
    RunConfig.from_json(f.raw("config"), f.path("config"))
    workdir = f.str("workdir")
    if not os.path.isabs(workdir):
        raise ProtocolError(f"{f.path('workdir')}: must be an absolute path, got {workdir!r}")


def _validate_decision(f: _Fields) -> None:
    f.str("assignment_id")
    decision_from_json(f.raw("decision"), f.path("decision"))


def _check_choice_of(value: Any, allowed: Tuple[str, ...], where: str) -> str:
    _check_str(value, where)
    if value not in allowed:
        raise ProtocolError(f"{where}: expected one of {', '.join(allowed)}, got {value!r}")
    return value


def _validate_guard(f: _Fields) -> None:
    _check_choice_of(f.raw("rule"), RULES, f.path("rule"))
    _check_choice_of(f.raw("outcome"), GUARD_OUTCOMES, f.path("outcome"))
    f.str("reason")
    decision = f.raw("decision", required=False)
    if decision is not None:
        decision_from_json(decision, f.path("decision"))
    f.str("assignment_id", required=False)
    # The guard checked the user's direct assignment, not a dispatcher decision.
    _check_opt_pattern(f.raw("message_id", required=False), MESSAGE_ID_PATTERN,
                       f.path("message_id"), "a message id like m1")
    # ... or a step of the user's debate, race or split.
    step = f.raw("step", required=False)
    if step is not None:
        _check_choice_of(step, MODE_STEPS, f.path("step"))
        if f.raw("message_id", required=False) is None:
            raise ProtocolError(f"{f.path('step')}: a step of a mode names its message")


def _validate_limit(obj: Any, where: str) -> None:
    f = _Fields(obj, where)
    _check_choice_of(f.raw("name"), LIMIT_NAMES, f.path("name"))
    member = f.raw("member", required=False)
    if member is not None:
        check_id(member, f.path("member"))
    _check_number(f.raw("limit"), f.path("limit"))
    _check_number(f.raw("spent"), f.path("spent"))
    unmeasured = f.raw("unmeasured", required=False)
    if unmeasured is not None:
        _check_bool(unmeasured, f.path("unmeasured"))
    f.done()


def _validate_paused(f: _Fields) -> None:
    f.str("pause_id")
    kind = _check_choice_of(f.raw("kind"), PAUSE_KINDS, f.path("kind"))
    f.str("reason")
    options = _check_str_list(f.raw("options"), f.path("options"))
    if not options:
        raise ProtocolError(f"{f.path('options')}: must not be empty")
    for i, option in enumerate(options):
        _check_choice_of(option, CHOICES, f"{f.path('options')}[{i}]")
    rule = f.raw("rule", required=False)
    if rule is not None:
        _check_choice_of(rule, RULES, f.path("rule"))
    if kind == PauseKind.GUARD and rule is None:
        raise ProtocolError(f"{f.path('rule')}: required for a guard pause")
    if Choice.APPROVE_RUN in options and (kind != PauseKind.GUARD or rule != Rule.SELF_ASSIGN):
        raise ProtocolError(f"{f.path('options')}: {Choice.APPROVE_RUN!r} is only offered at a "
                            f"{Rule.SELF_ASSIGN} pause")
    # A question pause names the questions it asks: one in "question_id",
    # several in "question_ids" (the same split as in an ask_user decision).
    question_id = f.str("question_id", required=False)
    question_ids = f.raw("question_ids", required=False)
    if question_ids is not None:
        if question_id is not None:
            raise ProtocolError(f"{f.where}: give question_id or question_ids, not both")
        ids = _check_str_list(question_ids, f.path("question_ids"))
        if len(ids) < 2:
            raise ProtocolError(f"{f.path('question_ids')}: list two or more questions "
                                "(use question_id for one)")
        if len(set(ids)) != len(ids):
            raise ProtocolError(f"{f.path('question_ids')}: a question is listed twice")
    if kind == PauseKind.QUESTION and question_id is None and question_ids is None:
        raise ProtocolError(f"{f.path('question_id')}: required for a question pause")
    if kind != PauseKind.QUESTION and (question_id is not None or question_ids is not None):
        raise ProtocolError(f"{f.where}: only a question pause names questions")
    limit = f.raw("limit", required=False)
    if limit is not None:
        _validate_limit(limit, f.path("limit"))
    message_id = f.raw("message_id", required=False)
    if message_id is not None:
        _check_pattern(message_id, MESSAGE_ID_PATTERN, f.path("message_id"),
                       "a message id like m1")
        if kind not in MESSAGE_PAUSE_KINDS:
            raise ProtocolError(f"{f.path('message_id')}: a {kind} pause is not about a message")
    elif kind in MODE_PAUSE_KINDS:
        raise ProtocolError(f"{f.path('message_id')}: required for a {kind} pause")


def _validate_answer(f: _Fields) -> None:
    f.str("question_id")
    f.str("text")


def _validate_user_reply(f: _Fields) -> None:
    f.str("pause_id")
    choice = _check_choice_of(f.raw("choice"), CHOICES, f.path("choice"))
    f.str("text", required=False, nonempty=False)
    value = f.raw("value", required=False)
    if choice == Choice.RAISE and value is None:
        raise ProtocolError(f"{f.path('value')}: required when the choice is 'raise'")
    if value is not None:
        _check_number(value, f.path("value"), positive=True)
    # A race's choice names the copy; an approved split may come with the
    # parts as the user changed them (DESIGN section 19).
    pick = f.str("pick", required=choice == Choice.PICK)
    if pick is not None and choice != Choice.PICK:
        raise ProtocolError(f"{f.path('pick')}: only with the choice 'pick'")
    parts = f.raw("parts", required=False)
    if parts is not None:
        if choice != Choice.APPROVE:
            raise ProtocolError(f"{f.path('parts')}: only with the choice 'approve'")
        _validate_parts(parts, f.path("parts"))
    # The parts of the dispatcher's proposal the user left empty at approval,
    # as proposed: work the user does not want done.
    removed = f.raw("removed", required=False)
    if removed is not None:
        if parts is None:
            raise ProtocolError(f"{f.path('removed')}: only with the approved parts")
        _check_list_of(removed, f.path("removed"), _validate_part)
        if not removed:
            raise ProtocolError(f"{f.path('removed')}: left out when nothing was removed")


def _validate_run_resumed(f: _Fields) -> None:
    pass


CHECK_FACT_STATUSES = ("ok", "error")


def _validate_check_fact(f: _Fields) -> None:
    """One review or test step of the run as the engine recorded it at the
    end: the step, its member (id and name), its role, how it ended, the
    steps it checked, whether it checked none of the run's changes (only
    present, as true, when the run had changes and it checked none) and,
    for one that failed, why."""
    f.str("step")
    check_id(f.raw("member"), f.path("member"))
    f.str("name")
    f.str("role")
    _check_choice_of(f.raw("status"), CHECK_FACT_STATUSES, f.path("status"))
    _check_str_list(f.raw("covers"), f.path("covers"))
    nothing = f.raw("checked_nothing", required=False)
    if nothing is not None:
        _check_bool(nothing, f.path("checked_nothing"))
    no_tool = f.raw("no_tool_activity", required=False)
    if no_tool is not None:
        _check_bool(no_tool, f.path("no_tool_activity"))
    f.str("error", required=False, nonempty=False)


def _validate_run_finished(f: _Fields) -> None:
    _check_choice_of(f.raw("status"), RUN_END_STATUSES, f.path("status"))
    f.str("say", required=False, nonempty=False)
    # The reviews and tests of the run, written by the engine when the
    # dispatcher finishes (absent when there were none, and in older logs).
    checks = f.raw("checks", required=False)
    if checks is not None:
        _check_list_of(checks, f.path("checks"), _validate_check_fact)


PROJECT_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
RECORD_RUN_ENDS = ("finished", "stopped", "waiting", "unfinished", "unknown")


def _check_list_of(value: Any, where: str, check) -> None:
    if not isinstance(value, list):
        raise ProtocolError(f"{where}: expected an array, got {_type_name(value)}")
    for i, item in enumerate(value):
        f = _Fields(item, f"{where}[{i}]")
        check(f)
        f.done()


def _validate_record_answer(f: _Fields) -> None:
    f.str("id")
    f.str("question")
    f.str("answer")


def _validate_record_question(f: _Fields) -> None:
    f.str("id")
    f.str("question")


def _validate_record_unreviewed(f: _Fields) -> None:
    f.str("assignment")
    check_id(f.raw("member"), f.path("member"))
    _check_str_list(f.raw("files"), f.path("files"))


def _validate_record_entry(f: _Fields) -> None:
    """One earlier run in full."""
    check_id(f.raw("run_id"), f.path("run_id"))
    f.str("started")
    f.str("workdir", nonempty=False)
    f.str("request", nonempty=False)
    _check_choice_of(f.raw("end"), RECORD_RUN_ENDS, f.path("end"))
    _check_list_of(f.raw("answers"), f.path("answers"), _validate_record_answer)
    _check_list_of(f.raw("unanswered"), f.path("unanswered"), _validate_record_question)
    _check_str_list(f.raw("files"), f.path("files"))
    _check_int(f.raw("unreported_writes"), f.path("unreported_writes"))
    _check_list_of(f.raw("unreviewed"), f.path("unreviewed"), _validate_record_unreviewed)
    for key in ("report", "stop_note", "waiting_for"):
        f.str(key, required=False, nonempty=False)
    undone = f.raw("undone", required=False)
    if undone is not None:
        _check_list_of(undone, f.path("undone"), _validate_record_undone)
    # The reviews and tests the engine recorded when the run finished.
    checks = f.raw("checks", required=False)
    if checks is not None:
        _check_list_of(checks, f.path("checks"), _validate_check_fact)


def _validate_record_undone(f: _Fields) -> None:
    f.str("assignment")
    check_id(f.raw("member"), f.path("member"))
    f.str("by")
    _check_str_list(f.raw("files"), f.path("files"))


def _validate_record_line(f: _Fields) -> None:
    """One older run, one line."""
    check_id(f.raw("run_id"), f.path("run_id"))
    f.str("started")
    f.str("request", nonempty=False)
    _check_choice_of(f.raw("end"), RECORD_RUN_ENDS, f.path("end"))


def _validate_record_skipped(f: _Fields) -> None:
    f.str("file")
    f.str("reason")
    # A kept reply that could not be read (step 2): its name.
    f.str("kept", required=False)


KEPT_BY = ("dispatcher", "user")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def _check_kept_name(value: Any, where: str) -> str:
    problem = kept_name_problem(value)
    if problem is not None:
        raise ProtocolError(f"{where}: {problem}")
    return value


def _validate_record_kept_ref(f: _Fields) -> None:
    """A kept reply named by the record: which run and step, when and by whom."""
    _check_kept_name(f.raw("name"), f.path("name"))
    check_id(f.raw("run_id"), f.path("run_id"))
    f.str("step")
    at = f.str("at")
    try:
        datetime.fromisoformat(at)
    except ValueError:
        raise ProtocolError(f"{f.path('at')}: expected an ISO 8601 timestamp, got {at!r}") from None
    _check_choice_of(f.raw("by"), KEPT_BY, f.path("by"))


def _validate_record_kept(f: _Fields) -> None:
    """A kept reply given to the dispatcher: the reference, the member, the
    length and digest of the complete reply, and the text the dispatcher
    sees (``cut``: shortened to the record's ``kept_chars``)."""
    _validate_record_kept_ref(f)
    check_id(f.raw("member"), f.path("member"))
    _check_int(f.raw("chars"), f.path("chars"), minimum=1)
    _check_pattern(f.raw("sha256"), SHA256_HEX, f.path("sha256"), "a sha256 hex digest")
    f.str("text")
    _check_bool(f.raw("cut"), f.path("cut"))


def _validate_project_record(f: _Fields) -> None:
    p = _Fields(f.raw("project"), f.path("project"))
    project_id = p.raw("id", required=False)
    if project_id is not None and (not isinstance(project_id, str)
                                   or not PROJECT_ID_PATTERN.match(project_id)):
        raise ProtocolError(f"{p.path('id')}: expected 32 lowercase hex digits, got "
                            f"{project_id!r}")
    match = _check_choice_of(p.raw("match"), ("id", "path"), p.path("match"))
    if (match == "id") != (project_id is not None):
        raise ProtocolError(f"{p.path('match')}: 'id' exactly when the project has an id")
    p.str("note")
    _check_bool(p.raw("created"), p.path("created"))
    p.done()
    workdir = f.str("workdir")
    if not os.path.isabs(workdir):
        raise ProtocolError(f"{f.path('workdir')}: must be an absolute path, got {workdir!r}")
    _check_int(f.raw("full_runs"), f.path("full_runs"))
    _check_list_of(f.raw("runs"), f.path("runs"), _validate_record_entry)
    _check_list_of(f.raw("older"), f.path("older"), _validate_record_line)
    _check_list_of(f.raw("skipped"), f.path("skipped"), _validate_record_skipped)
    # Step 2: the project's kept replies, present only when it
    # has some. "kept" are given to the dispatcher (newest first), those over
    # the limit are in "kept_left_out"; "kept_limit" and "kept_chars" are the
    # settings used.
    kept = f.raw("kept", required=False)
    if kept is not None:
        _check_list_of(kept, f.path("kept"), _validate_record_kept)
    left = f.raw("kept_left_out", required=False)
    if left is not None:
        _check_list_of(left, f.path("kept_left_out"), _validate_record_kept_ref)
    for key in ("kept_limit", "kept_chars"):
        value = f.raw(key, required=False)
        if value is not None:
            _check_int(value, f.path(key))


# ---------------------------------------------------------------------------
# Snapshots and undo

SNAPSHOT_ID_PATTERN = re.compile(r"^s[1-9][0-9]*$")
UNDO_ID_PATTERN = re.compile(r"^u[1-9][0-9]*$")
OBJECT_ID_PATTERN = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
SNAPSHOT_KINDS = ("before", "after")
CHANGE_KINDS = ("added", "modified", "deleted", "renamed")
UNDO_MODES = ("alone", "and_later")
SNAPSHOT_REF_PREFIX = "refs/crewdesk/"


def _check_pattern(value: Any, pattern: "re.Pattern[str]", where: str, what: str) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise ProtocolError(f"{where}: expected {what}, got {value!r}")
    return value


def _check_opt_pattern(value: Any, pattern: "re.Pattern[str]", where: str, what: str) -> None:
    if value is not None:
        _check_pattern(value, pattern, where, what)


def _validate_not_covered(f: _Fields) -> None:
    f.str("path")
    f.str("why")


def _validate_change(f: _Fields) -> None:
    f.str("path")
    change = _check_choice_of(f.raw("change"), CHANGE_KINDS, f.path("change"))
    source = f.str("from", required=False)
    if (change == "renamed") != (source is not None):
        raise ProtocolError(f"{f.path('from')}: given exactly for a renamed file")


def _validate_git_state(obj: Any, where: str) -> None:
    f = _Fields(obj, where)
    _check_opt_pattern(f.raw("head", required=False), OBJECT_ID_PATTERN, f.path("head"),
                       "a git object id")
    f.str("branch", required=False)
    for key in ("index", "exclude"):
        _check_opt_pattern(f.raw(key, required=False), SHA256_PATTERN, f.path(key),
                           "a sha256 hex digest")
    _check_pattern(f.raw("refs"), SHA256_PATTERN, f.path("refs"), "a sha256 hex digest")
    f.done()


def _validate_snapshot(f: _Fields) -> None:
    """A snapshot of the project folder, or why one could not be taken."""
    of = f.str("of")
    if not (UNDO_ID_PATTERN.match(of) or of.startswith("a")):
        raise ProtocolError(f"{f.path('of')}: expected an assignment or undo id, got {of!r}")
    kind = _check_choice_of(f.raw("kind"), SNAPSHOT_KINDS, f.path("kind"))
    f.str("note", required=False)
    error = f.str("error", required=False)
    if error is not None:
        if kind != "after":
            raise ProtocolError(f"{f.path('error')}: only an \"after\" snapshot is recorded as "
                                "failed (a failed \"before\" snapshot pauses the run instead)")
        return
    _check_pattern(f.raw("snapshot_id"), SNAPSHOT_ID_PATTERN, f.path("snapshot_id"),
                   "a snapshot id like s1")
    _check_pattern(f.raw("tree"), OBJECT_ID_PATTERN, f.path("tree"), "a git object id")
    ref = f.str("ref")
    if not ref.startswith(SNAPSHOT_REF_PREFIX):
        raise ProtocolError(f"{f.path('ref')}: expected a ref under {SNAPSHOT_REF_PREFIX}")
    _check_int(f.raw("files"), f.path("files"))
    _check_int(f.raw("bytes"), f.path("bytes"))
    _check_list_of(f.raw("not_covered"), f.path("not_covered"), _validate_not_covered)
    _validate_git_state(f.raw("git"), f.path("git"))
    changes = f.raw("changes", required=False)
    notes = f.raw("git_changes", required=False)
    if kind == "after":
        _check_list_of(changes, f.path("changes"), _validate_change)
        _check_str_list(notes, f.path("git_changes"))
    elif changes is not None or notes is not None:
        raise ProtocolError(f"{f.where}: only an \"after\" snapshot lists changes")


def _validate_undo(f: _Fields) -> None:
    _check_pattern(f.raw("undo_id"), UNDO_ID_PATTERN, f.path("undo_id"), "an undo id like u1")
    f.str("target")
    _check_choice_of(f.raw("mode"), UNDO_MODES, f.path("mode"))
    _check_str_list(f.raw("undoes"), f.path("undoes"))
    _check_str_list(f.raw("restores"), f.path("restores"))
    _check_str_list(f.raw("overwrote"), f.path("overwrote"))
    f.str("error", required=False)
    # An undo the engine made for a race (absent: the user's own undo).
    purpose = f.raw("purpose", required=False)
    if purpose is not None:
        _check_choice_of(purpose, UNDO_PURPOSES, f.path("purpose"))
        _check_pattern(f.raw("message_id"), MESSAGE_ID_PATTERN, f.path("message_id"),
                       "a message id like m1")
    elif f.raw("message_id", required=False) is not None:
        raise ProtocolError(f"{f.path('message_id')}: only an undo made for a race names a "
                            "message")


def _validate_question_list(value: Any, where: str) -> None:
    if not isinstance(value, list) or not value:
        raise ProtocolError(f"{where}: expected a non-empty array of questions")
    if len(value) > MAX_QUESTIONS_PER_ASK:
        raise ProtocolError(f"{where}: at most {MAX_QUESTIONS_PER_ASK} questions")
    for i, item in enumerate(value):
        q = _Fields(item, f"{where}[{i}]")
        _parse_question(q)
        q.done()


def _validate_mode(f: _Fields) -> None:
    """What happens to the user's debate, race or split (DESIGN section 19):

    started       the engine starts it (it was first in the queue)
    verdict       the dispatcher's verdict as the debate's judge
                  (assignment_id, say, optional questions for the user)
    split_plan    the parts proposed by the dispatcher (assignment_id, parts)
    pick_refused  the copy the user picked could not be put back (pick, reason)
    restore_failed  the project could not be put back to the race's start after
                  a racer (racer, reason): the race goes no further
    ended         it is over (outcome done | stopped | failed, reason, and for a
                  race the copy kept: pick, an assignment id, or absent)
    """
    _check_pattern(f.raw("message_id"), MESSAGE_ID_PATTERN, f.path("message_id"),
                   "a message id like m1")
    event = _check_choice_of(f.raw("event"), MODE_EVENTS, f.path("event"))
    if event == "verdict":
        f.str("assignment_id")
        f.str("say")
        questions = f.raw("questions", required=False)
        if questions is not None:
            _validate_question_list(questions, f.path("questions"))
    elif event == "split_plan":
        f.str("assignment_id")
        _validate_parts(f.raw("parts"), f.path("parts"))
        f.str("say", required=False, nonempty=False)
    elif event == "pick_refused":
        f.str("pick")
        f.str("reason")
        conflicts = f.raw("conflicts", required=False)
        if conflicts is not None:
            _check_list_of(conflicts, f.path("conflicts"), _validate_not_covered)
    elif event == "restore_failed":
        f.str("racer")
        f.str("reason")
    elif event == "ended":
        _check_choice_of(f.raw("outcome"), MODE_OUTCOMES, f.path("outcome"))
        f.str("reason", required=False, nonempty=False)
        f.str("pick", required=False)


def _validate_kept(f: _Fields) -> None:
    """The dispatcher kept the reply of member step ``assignment_id`` (by
    ``member``) under ``name``."""
    _check_kept_name(f.raw("name"), f.path("name"))
    f.str("assignment_id")
    check_id(f.raw("member"), f.path("member"))


def _validate_snapshots_removed(f: _Fields) -> None:
    refs = _check_str_list(f.raw("refs"), f.path("refs"))
    for i, ref in enumerate(refs):
        if not ref.startswith(SNAPSHOT_REF_PREFIX):
            raise ProtocolError(f"{f.path('refs')}[{i}]: expected a ref under "
                                f"{SNAPSHOT_REF_PREFIX}")


_RECORD_VALIDATORS = {
    RecordType.RUN_STARTED: _validate_run_started,
    RecordType.ASSIGNMENT_STARTED: _validate_assignment_started,
    RecordType.AGENT_EVENT: _validate_agent_event,
    RecordType.ASSIGNMENT_FINISHED: _validate_assignment_finished,
    RecordType.LOG_RECOVERED: _validate_log_recovered,
    RecordType.RUN_CONFIG: _validate_run_config,
    RecordType.DECISION: _validate_decision,
    RecordType.GUARD: _validate_guard,
    RecordType.PAUSED: _validate_paused,
    RecordType.ANSWER: _validate_answer,
    RecordType.USER_REPLY: _validate_user_reply,
    RecordType.RUN_RESUMED: _validate_run_resumed,
    RecordType.RUN_FINISHED: _validate_run_finished,
    RecordType.PROJECT_RECORD: _validate_project_record,
    RecordType.SNAPSHOT: _validate_snapshot,
    RecordType.UNDO: _validate_undo,
    RecordType.SNAPSHOTS_REMOVED: _validate_snapshots_removed,
    RecordType.USER_MESSAGE: _validate_user_message,
    RecordType.MODE: _validate_mode,
    RecordType.KEPT: _validate_kept,
}
RECORD_TYPES: Tuple[str, ...] = tuple(_RECORD_VALIDATORS)


def validate_record_data(record_type: str, data: Any, where: str = "record.data") -> None:
    validator = _RECORD_VALIDATORS.get(record_type)
    if validator is None:
        raise ProtocolError(
            f"record.type: expected one of {', '.join(RECORD_TYPES)}, got {record_type!r}"
        )
    f = _Fields(data, where)
    validator(f)
    f.done()


@dataclass(frozen=True)
class LogRecord:
    """One line of a run's event log."""

    seq: int
    ts: str
    type: str
    source: Source
    data: JsonDict = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_int(self.seq, "record.seq", minimum=1)
        _check_str(self.ts, "record.ts")
        try:
            datetime.fromisoformat(self.ts)
        except ValueError:
            raise ProtocolError(f"record.ts: expected an ISO 8601 timestamp, got {self.ts!r}") from None
        _check_is(self.source, Source, "record.source")
        validate_record_data(self.type, self.data)

    def to_json(self) -> JsonDict:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "type": self.type,
            "source": self.source.value,
            "data": self.data,
        }

    @classmethod
    def from_json(cls, obj: Any, where: str = "record") -> "LogRecord":
        f = _Fields(obj, where)
        record = cls(
            seq=_check_int(f.raw("seq"), f.path("seq"), minimum=1),
            ts=f.str("ts"),
            type=f.str("type"),
            source=_check_enum(f.raw("source"), Source, f.path("source")),
            data=f.raw("data"),
        )
        f.done()
        return record


__all__ = [
    "AgentEvent",
    "CHOICES",
    "Choice",
    "GuardSettings",
    "PauseKind",
    "Role",
    "Rule",
    "RULES",
    "RunConfig",
    "AskUserDecision",
    "AssignDecision",
    "MAX_QUESTIONS_PER_ASK",
    "UserQuestion",
    "Billing",
    "Decision",
    "ErrorCategory",
    "ErrorEvent",
    "EVENT_KINDS",
    "FileEvent",
    "FinalEvent",
    "FinishDecision",
    "KEEPS_PER_DECISION",
    "KEPT_NAME_MAX",
    "KEPT_PREFIX",
    "KeepEntry",
    "Level",
    "LogRecord",
    "MESSAGE_MODES",
    "MODE_STEPS",
    "Member",
    "ModelEvent",
    "ProtocolError",
    "RECORD_TYPES",
    "RecordType",
    "SessionEvent",
    "Source",
    "StepEvent",
    "TextEvent",
    "Turn",
    "UsageEvent",
    "check_id",
    "kept_name_key",
    "kept_name_problem",
    "decision_from_json",
    "error_from_json",
    "error_to_json",
    "validate_record_data",
]
