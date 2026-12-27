"""Reading a message of the message box (DESIGN section 19).

A message is for the dispatcher unless it starts with "@name", which makes
it the user's own assignment of that member (a direct assignment). The rules
are strict on purpose, so a message never reaches a member the user did not
mean, and every refusal comes before anything is written:

- Only a name at the very start counts ("@ann look at x"; spaces before it
  are fine). The name ends at the first character that cannot be part of a
  member id; dots, dashes and underscores at its end are punctuation
  ("@ann, ..." and "@ann. ..." both name ann).
- Names match whatever their case, but must name exactly one member.
- An unknown name at the start is refused (no guessing).
- The dispatcher's member may be named like any member: a
  message without "@" asks the dispatcher to decide, while
  "@name" naming the dispatcher's member is the user's direct assignment of
  that member, under the same rules as any other and never a decision of
  the dispatcher (so no ``self_assign`` pause).
- One member per message: naming any other member with "@" anywhere else is
  refused, and so is naming a member with "@" later in a message that does
  not start with a name.
- "@" right after a letter or digit (an e-mail address such as a@b.com) and
  "@words" later in the text that name no member (@Override) are plain text.
- A message starting with "/" is plain text: skills are not built yet.

The text is kept exactly as typed, the "@name" included.

A message may also have a mode other than normal (DESIGN section 19, second
part): a debate or a race of the members the user ticked, or a split of the
task (the dispatcher proposes the parts, or the user writes them). Its
members come from the ticks, never from "@name": a mode message that starts
with "@name" is refused. ``mode_request`` checks everything before anything
is written and gives the mode's fields as they will be recorded.

The dispatcher's member may race and may have a part of a split, like any
member; it cannot debate, since the dispatcher judges the
debate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from crewdesk.protocol import Level, MESSAGE_MODES, RunConfig

# Longest message the box sends during a run (the first message, the
# request, has no limit of its own, as before).
MAX_MESSAGE_CHARS = 10000

_ID_CHARS = r"A-Za-z0-9_.\-"
_LEADING = re.compile(r"^\s*@([A-Za-z0-9][" + _ID_CHARS + r"]*)")
_MENTION = re.compile(r"(?<![" + _ID_CHARS + r"@])@([A-Za-z0-9][" + _ID_CHARS + r"]*)")
_TRAILING = ".-_"


class MessageError(ValueError):
    """A message that cannot be sent as it is; nothing was written."""

    def __init__(self, message: str, code: str = "bad_message") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Target:
    """Who a direct assignment is for, at which level, and with what optional
    [checks] role."""

    member: str
    level: Level
    role: Optional[str] = None


def _name(raw: str) -> str:
    return raw.rstrip(_TRAILING) or raw


def _find(name: str, ids: Sequence[str]) -> List[str]:
    return [i for i in ids if i.lower() == name.lower()]


def mentions(text: str, ids: Sequence[str]) -> List[Tuple[int, str]]:
    """Every "@id" in ``text`` that names a member of ``ids`` (any case),
    as (position, member id); e-mail addresses and unknown names are left out."""
    out = []
    for m in _MENTION.finditer(text):
        found = _find(_name(m.group(1)), ids)
        if len(found) == 1:
            out.append((m.start(), found[0]))
    return out


def leading_name(text: str) -> Optional[str]:
    """The "@name" the text starts with, as written (without "@"), or None."""
    m = _LEADING.match(text)
    return _name(m.group(1)) if m else None


def member_names(member_ids: Sequence[str], dispatcher: Optional[str]) -> str:
    """"@lead (the dispatcher's member), @ann, @bob": every member, for a
    message that says who can be named."""
    return ", ".join("@" + i + (" (the dispatcher's member)" if i == dispatcher else "")
                     for i in member_ids) or "none"


def addressee(text: str, member_ids: Sequence[str], dispatcher: Optional[str] = None,
              member: Optional[str] = None) -> Optional[str]:
    """The member a message is a direct assignment of, or None for a message
    to the dispatcher. ``member`` is the member the page named next to the
    text, if any. The dispatcher's member may be named like any other;
    ``dispatcher`` only marks it in the list of names. Raises
    ``MessageError`` for anything unclear."""
    if not text.strip():
        raise MessageError("The message is empty.", "empty")
    ids = list(member_ids)
    target: Optional[str] = None
    lead = _LEADING.match(text)
    if lead is not None:
        name = _name(lead.group(1))
        found = _find(name, ids)
        if len(found) > 1:
            raise MessageError(f"@{name} matches several members ({', '.join(found)}) that "
                               "differ only in upper and lower case; nothing was sent.",
                               "ambiguous_member")
        if not found:
            names = member_names(ids, dispatcher)
            raise MessageError(f"There is no member called @{name} in this run (members: "
                               f"{names}); nothing was sent. To write to the dispatcher, start "
                               "without @.", "unknown_member")
        target = found[0]
    if member is not None:
        found = _find(member, ids)
        if len(found) != 1:
            raise MessageError(f"There is no member called {member!r} in this run.",
                               "unknown_member")
        if target is not None and target != found[0]:
            raise MessageError(f"The message starts with @{target} but is addressed to "
                               f"{found[0]}; nothing was sent.", "two_members")
        target = found[0]
    skip = lead.end() if lead is not None else 0
    others = [(pos, mid) for pos, mid in mentions(text, ids) if pos >= skip and mid != target]
    if others:
        named = ", ".join(dict.fromkeys("@" + mid for _, mid in others))
        if target is not None:
            raise MessageError(f"One message gives work to one member: this one is for "
                               f"@{target} and also names {named}. Send a separate message "
                               "for each member (or write the other names without @); nothing "
                               "was sent.", "two_members")
        raise MessageError(f"The message names {named} in the middle. To give a member work "
                           "directly, start the message with @name; to write to the "
                           "dispatcher, write the names without @. Nothing was sent.",
                           "mention_inside")
    return target


def usable_levels(config: RunConfig, levels: Mapping[str, Iterable[Level]],
                  member_id: str) -> List[Level]:
    """The levels a direct assignment of ``member_id`` may use: what its
    adapter enforces here, up to its own ceiling."""
    member = config.member(member_id)
    if member is None:
        return []
    return [lv for lv in levels.get(member_id, ()) if lv.within(member.ceiling)]


def default_level(usable: Sequence[Level]) -> Optional[Level]:
    """Read; a member that can only chat gets chat."""
    if Level.READ in usable:
        return Level.READ
    if Level.CHAT in usable:
        return Level.CHAT
    return None


def direct_target(text: str, config: RunConfig, levels: Mapping[str, Iterable[Level]], *,
                  member: Optional[str] = None, level: Optional[str] = None,
                  role: Optional[str] = None
                  ) -> Optional[Target]:
    """Who a message is for, at which level, and with what optional [checks]
    role (None: the dispatcher). Raises ``MessageError`` when the message
    cannot be sent as it is."""
    ids = [m.id for m in config.members]
    to = addressee(text, ids, config.dispatcher, member)
    if to is None:
        if level is not None:
            raise MessageError("A level only goes with a message to a member (@name).",
                               "level_without_member")
        if role is not None and role != "":
            raise MessageError("A role only goes with a message to a member (@name).",
                               "role_without_member")
        return None
    norm_role: Optional[str] = None
    if role is not None and role != "":
        found = config.role(role)
        if found is None or not found.checks:
            raise MessageError(f"{role!r} is not a review or test role ([checks]) in the "
                               "settings; nothing was sent.", "bad_role")
        norm_role = found.id
    usable = usable_levels(config, levels, to)
    if not usable:
        raise MessageError(f"@{to} cannot be given work on this system (its tool is missing or "
                           "enforces no level); nothing was sent.", "member_unusable")
    if level is None:
        chosen = default_level(usable)
        if chosen is None:
            names = ", ".join(lv.value for lv in usable)
            raise MessageError(f"@{to} can only work at {names}; choose the level.",
                               "level_required")
        return Target(to, chosen, norm_role)
    try:
        wanted = Level(level)
    except ValueError:
        raise MessageError(f"Unknown level {level!r}; use chat, read, edit or run.",
                           "bad_level") from None
    if wanted not in usable:
        names = ", ".join(lv.value for lv in usable)
        raise MessageError(f"@{to} may work at {names} here, not at {wanted.value} (its ceiling "
                           "or its tool sets this); nothing was sent.", "level_ceiling")
    return Target(to, wanted, norm_role)


# -- debates, races and splits ------------------------------------------------

# The stances of a debate, given in the order the members were ticked and
# then again from the start.
STANCES = ("for", "against", "neutral")
# The level of a race when the page names none: the level that changes files.
DEFAULT_RACE_LEVEL = Level.EDIT
# Tells "the user chose no comparer" apart from "the user said nothing".
DEFAULT = object()


def stance(index: int) -> str:
    return STANCES[index % len(STANCES)]


@dataclass(frozen=True)
class ModeRequest:
    """A debate, race or split as it will be recorded (the fields of its
    ``user_message`` or ``run_started`` record besides the text)."""

    mode: str
    members: Tuple[str, ...] = ()
    level: Optional[Level] = None
    comparer: Optional[str] = None
    split: Optional[str] = None
    parts: Tuple[Tuple[str, str], ...] = ()

    def to_json(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"mode": self.mode}
        if self.members:
            out["members"] = list(self.members)
        if self.level is not None:
            out["level"] = self.level.value
        if self.comparer is not None:
            out["comparer"] = self.comparer
        if self.split is not None:
            out["split"] = self.split
        if self.parts:
            out["parts"] = [{"member": m, "text": t} for m, t in self.parts]
        return out

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "ModeRequest":
        return cls(mode=data["mode"], members=tuple(data.get("members") or ()),
                   level=Level(data["level"]) if data.get("level") else None,
                   comparer=data.get("comparer"), split=data.get("split"),
                   parts=tuple((p["member"], p["text"]) for p in data.get("parts") or ()))


def _one(name: Any, ids: Sequence[str], what: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise MessageError(f"Name each {what} by its member id.", "bad_request")
    found = _find(name.strip(), ids)
    if len(found) != 1:
        raise MessageError(f"There is no member called {name!r} in this run; nothing was "
                           "sent.", "unknown_member")
    return found[0]


def _ticked(names: Any, config: RunConfig, what: str) -> List[str]:
    """The ticked members, checked: two or more, known, each once; a
    debater is not the dispatcher (it judges the debate). The dispatcher's
    member may race."""
    if names is None:
        names = []
    if not isinstance(names, (list, tuple)):
        raise MessageError("\"members\" must be a list of member ids.", "bad_request")
    ids = [m.id for m in config.members]
    out = []
    for name in names:
        mid = _one(name, ids, what)
        if mid == config.dispatcher and what == "debater":
            raise MessageError(f"{mid} is the dispatcher; it cannot be a debater (it judges the "
                               "debate). Nothing was sent.", "dispatcher")
        if mid in out:
            raise MessageError(f"{mid} is ticked twice; nothing was sent.", "duplicate_member")
        out.append(mid)
    if len(out) < 2:
        raise MessageError(f"Tick at least two members for a {what.replace('er', 'e')} "
                           f"(ticked: {len(out)}); nothing was sent.", "too_few_members")
    return out


def _talk_level(config: RunConfig, levels, mid: str) -> Level:
    """Read, or chat for a member that can only chat; never above its ceiling."""
    usable = usable_levels(config, levels, mid)
    chosen = default_level(usable)
    if chosen is None:
        raise MessageError(f"{mid} cannot work read-only or chat on this system (its tool is "
                           "missing or enforces neither level); nothing was sent.",
                           "member_unusable")
    return chosen


def talk_level(config: RunConfig, levels, mid: str) -> Optional[Level]:
    """The level a debater or comparer works at, or None if it cannot."""
    try:
        return _talk_level(config, levels, mid)
    except MessageError:
        return None


def default_comparer(config: RunConfig, levels, racers: Sequence[str]) -> Optional[str]:
    """The first member, in the team's order, who does not race, is not the
    dispatcher and can work read-only (or chat); when there is none, the
    dispatcher's member if it does not race and can (its
    member may compare, read-only like any comparer; it may
    also race, and then it cannot compare). None: nobody can compare."""
    for m in config.members:
        if m.id in racers or m.id == config.dispatcher:
            continue
        if talk_level(config, levels, m.id) is not None:
            return m.id
    if config.dispatcher not in racers and config.member(config.dispatcher) is not None \
            and talk_level(config, levels, config.dispatcher) is not None:
        return config.dispatcher
    return None


def mode_request(text: str, mode: str, config: RunConfig, levels: Mapping[str, Iterable[Level]],
                 *, members: Any = None, level: Optional[str] = None, comparer: Any = DEFAULT,
                 split: Optional[str] = None, parts: Any = None,
                 snapshot_problem: Optional[Callable[[], Optional[str]]] = None
                 ) -> ModeRequest:
    """Check a debate, race or split before anything is written; raise
    ``MessageError`` (with a code) when it cannot be sent as it is.
    ``snapshot_problem`` says why a file-changing race could not take
    snapshots here (None: it can)."""
    if mode not in MESSAGE_MODES or mode == "normal":
        raise MessageError(f"Unknown mode {mode!r}; use normal, race, split or debate.",
                           "bad_mode")
    if not text.strip():
        raise MessageError("The message is empty.", "empty")
    ids = [m.id for m in config.members]
    if addressee(text, ids, config.dispatcher) is not None:
        raise MessageError(f"A {mode} takes its members from the ticks, not from @name; "
                           "remove the name at the start (nothing was sent).", "mode_with_name")
    if mode != "race" and (level is not None or comparer is not DEFAULT):
        raise MessageError("A level and a comparer only go with a race.", "bad_request")
    if mode != "split" and (split is not None or parts is not None):
        raise MessageError("\"split\" and \"parts\" only go with a split.", "bad_request")
    if mode == "debate":
        ticked = _ticked(members, config, "debater")
        for mid in ticked:
            _talk_level(config, levels, mid)
        return ModeRequest(mode="debate", members=tuple(ticked))
    if mode == "race":
        ticked = _ticked(members, config, "racer")
        try:
            wanted = DEFAULT_RACE_LEVEL if level is None else Level(level)
        except ValueError:
            raise MessageError(f"Unknown level {level!r}; use chat, read, edit or run.",
                               "bad_level") from None
        for mid in ticked:
            usable = usable_levels(config, levels, mid)
            if wanted not in usable:
                names = ", ".join(lv.value for lv in usable) or "none"
                raise MessageError(f"{mid} may work at {names} here, not at {wanted.value} (its "
                                   "ceiling or its tool sets this); nothing was sent.",
                                   "level_ceiling")
        if not wanted.within(Level.READ) and snapshot_problem is not None:
            problem = snapshot_problem()
            if problem:
                raise MessageError("A race that changes files needs snapshots of the project "
                                   f"(a git repository): {problem}. Race read-only instead, or "
                                   "nothing was sent.", "no_repo")
        if comparer is DEFAULT:
            chosen = default_comparer(config, levels, ticked)
        elif comparer is None or comparer == "":
            chosen = None
        else:
            chosen = _one(comparer, ids, "comparer")
            if chosen in ticked:
                raise MessageError(f"{chosen} races, so it cannot compare the copies; pick a "
                                   "member who does not race (or none).", "comparer_racer")
            # The dispatcher's member may compare (read-only, at most its
            # ceiling, through the guards like any step).
            _talk_level(config, levels, chosen)
        return ModeRequest(mode="race", members=tuple(ticked), level=wanted, comparer=chosen)
    # split
    by = split or "dispatcher"
    if by not in ("dispatcher", "user"):
        raise MessageError(f"Unknown way to split {by!r}; use dispatcher or user.", "bad_split")
    if by == "dispatcher":
        if parts:
            raise MessageError("The dispatcher proposes the parts; send no parts, or choose "
                               "to write the parts yourself.", "bad_split")
        return ModeRequest(mode="split", split="dispatcher")
    if not isinstance(parts, (list, tuple)):
        raise MessageError("Write the parts: one per member.", "bad_parts")
    out: List[Tuple[str, str]] = []
    for item in parts:
        if not isinstance(item, Mapping):
            raise MessageError("Each part is {\"member\", \"text\"}.", "bad_parts")
        mid = _one(item.get("member"), ids, "part")
        body = item.get("text")
        if empty_part(item):
            continue  # an empty box: no part for that member
        if any(mid == m for m, _ in out):
            raise MessageError(f"{mid} has two parts; one part per member.", "duplicate_member")
        if not usable_levels(config, levels, mid):
            raise MessageError(f"{mid} cannot be given work on this system; nothing was sent.",
                               "member_unusable")
        if len(body) > MAX_MESSAGE_CHARS:
            raise MessageError(f"The part of {mid} is {len(body)} characters long; at most "
                               f"{MAX_MESSAGE_CHARS}.", "too_long")
        out.append((mid, body))
    if len(out) < 2:
        raise MessageError(f"A split needs at least two parts, each for a different member "
                           f"(written: {len(out)}); nothing was sent.", "too_few_members")
    return ModeRequest(mode="split", split="user", parts=tuple(out))


def empty_part(item: Mapping[str, Any]) -> bool:
    """Whether a row of parts is empty (no text, or only blanks): such a
    row gives no part, both when the user writes the parts and when the
    user approves the dispatcher's."""
    body = item.get("text")
    return not isinstance(body, str) or not body.strip()


def check_parts(parts: Any, config: RunConfig, levels) -> Tuple[Tuple[str, str], ...]:
    """Parts of a split as the user approved or changed them (the same
    rules as parts the user writes when sending)."""
    return mode_request("parts", "split", config, levels, split="user", parts=parts).parts


def removed_parts(proposed: Sequence[Mapping[str, Any]], rows: Any) -> List[Dict[str, str]]:
    """The parts of the dispatcher's proposal the user removed at approval:
    each row the user left empty, matched by its position in
    the proposal, as the dispatcher proposed it ({"member", "text"}). A row
    whose member or text was changed is not removed. The rows must be one
    per proposed part, in the proposal's order (the page always sends them
    so): with any other number, which part a row is cannot be told, so the
    approval is refused rather than guessed."""
    if not isinstance(rows, (list, tuple)) or len(rows) != len(proposed):
        raise MessageError(f"Send one row per proposed part, in the proposal's order "
                           f"({len(proposed)} rows); leave a row's text empty to remove that "
                           "part. Nothing was approved.", "bad_parts")
    return [{"member": p["member"], "text": p["text"]} for p, row in zip(proposed, rows)
            if isinstance(row, Mapping) and empty_part(row)]


__all__ = ["DEFAULT", "DEFAULT_RACE_LEVEL", "MAX_MESSAGE_CHARS", "MessageError", "ModeRequest",
           "STANCES", "Target", "addressee", "check_parts", "default_comparer", "default_level",
           "direct_target", "empty_part", "leading_name", "member_names", "mentions",
           "mode_request", "removed_parts", "stance", "talk_level", "usable_levels"]
