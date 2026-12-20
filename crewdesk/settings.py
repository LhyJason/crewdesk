"""The settings file and the app data folder (DESIGN section 11).

    <data folder>/settings.json   members, adapters, role library, playbook, guards
    <data folder>/runs/<id>.jsonl one event log per run; the project record of
                                  a new run is computed from these logs

The data folder is ``$CREWDESK_HOME`` if set, else ``~/.crewdesk``. It is never
inside the project being worked on.

The settings never hold a key: an API adapter names the environment variable
that holds its key (``key_env``) and the key is read from the environment at
run time. Unknown fields are rejected, so a misspelt setting is an error, not
a silently ignored default.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from crewdesk.adapters.base import Adapter
from crewdesk.defaults import DEFAULT_PLAYBOOK, DEFAULT_ROLES
from crewdesk.engine.kept import DEFAULT_KEPT, DEFAULT_KEPT_CHARS, MIN_KEPT_CHARS
from crewdesk.engine.project import DEFAULT_RECORD_RUNS
from crewdesk.protocol import (
    DEFAULT_MAX_RESULT_CHARS,
    GuardSettings,
    JsonDict,
    Level,
    Member,
    ProtocolError,
    Role,
    RunConfig,
    _Fields,
    _check_enum,
    _check_int,
    _check_str_list,
    check_id,
)

SETTINGS_VERSION = 1
HOME_ENV = "CREWDESK_HOME"
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SettingsError(Exception):
    """The settings file is missing, unreadable or invalid."""


def data_home(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    value = env.get(HOME_ENV, "").strip()
    if value:
        return os.path.abspath(os.path.expanduser(value))
    return os.path.join(os.path.expanduser("~"), ".crewdesk")


def settings_path(home: str) -> str:
    return os.path.join(home, "settings.json")


def runs_dir(home: str) -> str:
    return os.path.join(home, "runs")


# The built-in CLI adapters: (member id, name, vendor, billing) of the member
# `crewdesk init` writes for each. The vendor and billing are also each
# adapter's defaults (adapter_defaults).
BUILTIN_CLI = {
    "claude-cli": ("claude", "Claude", "anthropic", "subscription"),
    "agy-cli": ("agy", "Antigravity", "google", "subscription"),
    "dsh-cli": ("dsh", "DeepSeek", "deepseek", "api"),
    # Read and run verified on a real model on Linux (2026-12-14, codex_cli.py).
    "codex-cli": ("codex", "Codex", "openai", "subscription"),
}
ADAPTER_TYPES = ("claude-cli", "agy-cli", "dsh-cli", "codex-cli", "openai-compatible")
# The built-in CLI adapters `crewdesk init` may put in a new settings file:
# only those verified on a real model (tests/test_settings.py checks that
# every name here declares a level on some platform). codex-cli joined on
# 2026-12-14, after its read and run levels passed the real smoke test.
# A built-in adapter left out of this set is reported by `init` as found but
# not added; a member of it can still be written into the settings file by
# hand.
TEMPLATE_ADAPTERS = frozenset({"claude-cli", "agy-cli", "dsh-cli", "codex-cli"})


def adapter_defaults(adapter_type: str) -> Dict[str, Optional[str]]:
    """What a member of an adapter of this type gets when its settings say
    nothing: ``billing``, the billing the page gives a new member (as
    ``crewdesk init`` does), and ``vendor``, the vendor the engine uses for a
    member that names none (the "different vendor" review rule and the
    member list the dispatcher sees). A built-in CLI adapter has both; an
    ``openai-compatible`` one is billed by use and has no vendor, since its
    server could be anyone's."""
    if adapter_type in BUILTIN_CLI:
        _, _, vendor, billing = BUILTIN_CLI[adapter_type]
        return {"billing": billing, "vendor": vendor}
    return {"billing": "api", "vendor": None}


VENDOR_SET = "settings"  # written in the member's settings
VENDOR_ADAPTER = "adapter"  # the default of the member's adapter type
VENDOR_NONE = "none"  # neither


# ---------------------------------------------------------------------------
# Adapter definitions


@dataclass(frozen=True)
class AdapterSpec:
    """One named adapter instance. Built-in CLI adapters need no entry; an
    entry can still give them another executable (``command``)."""

    name: str
    type: str
    command: Tuple[str, ...] = ()
    base_url: Optional[str] = None
    model: Optional[str] = None
    key_env: Optional[str] = None
    efforts: Tuple[str, ...] = ()

    def to_json(self) -> JsonDict:
        out: JsonDict = {"type": self.type}
        if self.command:
            out["command"] = list(self.command)
        for key in ("base_url", "model", "key_env"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        if self.efforts:
            out["efforts"] = list(self.efforts)
        return out

    @classmethod
    def from_json(cls, name: str, obj: Any, where: str) -> "AdapterSpec":
        f = _Fields(obj, where)
        kind = f.str("type")
        if kind not in ADAPTER_TYPES:
            raise ProtocolError(f"{f.path('type')}: expected one of {', '.join(ADAPTER_TYPES)}, "
                                f"got {kind!r}")
        command = f.raw("command", required=False)
        efforts = f.raw("efforts", required=False)
        key_env = f.str("key_env", required=False)
        if key_env is not None and not _ENV_NAME.match(key_env):
            raise ProtocolError(f"{f.path('key_env')}: expected the NAME of an environment "
                                "variable (letters, digits, '_'), never the key itself")
        spec = cls(
            name=name, type=kind,
            command=() if command is None else _check_str_list(command, f.path("command")),
            base_url=f.str("base_url", required=False),
            model=f.str("model", required=False),
            key_env=key_env,
            efforts=() if efforts is None else _check_str_list(efforts, f.path("efforts")),
        )
        f.done()
        if kind == "openai-compatible":
            for key in ("base_url", "model", "key_env"):
                if getattr(spec, key) is None:
                    raise ProtocolError(f"{where}.{key}: required for an openai-compatible "
                                        "adapter")
            if spec.command:
                raise ProtocolError(f"{where}.command: not used by an openai-compatible adapter")
        elif kind != "dsh-cli" and (spec.key_env or spec.base_url):
            raise ProtocolError(f"{where}: key_env and base_url are only for dsh-cli and "
                                "openai-compatible adapters")
        return spec


def build_adapter(spec: AdapterSpec) -> Adapter:
    command = list(spec.command) or None
    if spec.type == "claude-cli":
        from crewdesk.adapters.claude_cli import ClaudeCliAdapter
        return ClaudeCliAdapter(command)
    if spec.type == "agy-cli":
        from crewdesk.adapters.agy_cli import AgyCliAdapter
        return AgyCliAdapter(command)
    if spec.type == "dsh-cli":
        from crewdesk.adapters.dsh_cli import DshCliAdapter
        kwargs: Dict[str, Any] = {}
        if spec.key_env:
            kwargs["key_env"] = spec.key_env
        if spec.base_url:
            kwargs["base_url"] = spec.base_url
        return DshCliAdapter(command, **kwargs)
    if spec.type == "codex-cli":
        from crewdesk.adapters.codex_cli import CodexCliAdapter
        return CodexCliAdapter(command)
    if spec.type == "openai-compatible":
        from crewdesk.adapters.openai_compatible import ApiConfig, OpenAICompatibleAdapter
        assert spec.base_url and spec.model and spec.key_env
        return OpenAICompatibleAdapter(ApiConfig(base_url=spec.base_url, model=spec.model,
                                                 key_env=spec.key_env, efforts=spec.efforts),
                                       spec.name)
    raise SettingsError(f"unknown adapter type {spec.type!r}")


# ---------------------------------------------------------------------------
# The settings file


@dataclass(frozen=True)
class Settings:
    members: Tuple[Member, ...] = ()
    dispatcher: Optional[str] = None  # deliberately no default: the user picks
    dispatcher_level: Level = Level.READ
    # The dispatcher's own turns; unset, they use the dispatcher member's
    # model and effort.
    dispatcher_model: Optional[str] = None
    dispatcher_effort: Optional[str] = None
    adapters: Tuple[AdapterSpec, ...] = ()
    roles: Tuple[Role, ...] = DEFAULT_ROLES
    playbook: str = DEFAULT_PLAYBOOK
    guards: GuardSettings = field(default_factory=GuardSettings)
    max_result_chars: int = DEFAULT_MAX_RESULT_CHARS
    # How many earlier runs of the project the dispatcher sees in full when a
    # run starts; older ones get one line each (DESIGN section 18).
    project_record_runs: int = DEFAULT_RECORD_RUNS
    # How many of the project's kept replies the dispatcher is given when a
    # run starts (newest first), and how many characters of each it sees
    # (DESIGN section 18, step 2).
    project_record_kept: int = DEFAULT_KEPT
    project_record_kept_chars: int = DEFAULT_KEPT_CHARS

    def adapter_spec(self, name: str) -> Optional[AdapterSpec]:
        for spec in self.adapters:
            if spec.name == name:
                return spec
        if name in BUILTIN_CLI:
            return AdapterSpec(name=name, type=name)
        return None

    def vendor_of(self, member: Member) -> Tuple[Optional[str], str]:
        """The vendor runs use for ``member`` and where it comes from: the
        member's own ``vendor`` (VENDOR_SET) first, else its adapter type's
        default (VENDOR_ADAPTER), else none (VENDOR_NONE)."""
        if member.vendor:
            return member.vendor, VENDOR_SET
        spec = self.adapter_spec(member.adapter)
        vendor = adapter_defaults(spec.type)["vendor"] if spec is not None else None
        if vendor:
            return vendor, VENDOR_ADAPTER
        return None, VENDOR_NONE

    def run_members(self) -> Tuple[Member, ...]:
        """The members as a run gets them: each with the vendor it is used
        with (``vendor_of``), so a member that names none has its adapter's."""
        return tuple(m if m.vendor else replace(m, vendor=self.vendor_of(m)[0])
                     for m in self.members)

    def run_config(self, dispatcher: Optional[str] = None) -> RunConfig:
        chosen = dispatcher or self.dispatcher
        if not self.members:
            raise SettingsError("no members are configured; add them to the settings file")
        if not chosen:
            ids = ", ".join(m.id for m in self.members)
            raise SettingsError("no dispatcher is chosen: set \"dispatcher\" in the settings "
                                f"file or pass --dispatcher (members: {ids})")
        try:
            return RunConfig(dispatcher=chosen, members=self.run_members(), roles=self.roles,
                             playbook=self.playbook, guards=self.guards,
                             dispatcher_level=self.dispatcher_level,
                             max_result_chars=self.max_result_chars,
                             dispatcher_model=self.dispatcher_model,
                             dispatcher_effort=self.dispatcher_effort)
        except ProtocolError as exc:
            raise SettingsError(str(exc)) from None

    def build_adapters(self, members: Optional[Sequence[Member]] = None) -> Dict[str, Adapter]:
        """Adapter instances for the given members (default: all), keyed by name."""
        out: Dict[str, Adapter] = {}
        for member in members if members is not None else self.members:
            if member.adapter in out:
                continue
            spec = self.adapter_spec(member.adapter)
            if spec is None:
                raise SettingsError(f"member {member.id!r} uses adapter {member.adapter!r}, which "
                                    "is neither built in nor defined under \"adapters\"")
            out[member.adapter] = build_adapter(spec)
        return out

    def to_json(self) -> JsonDict:
        return {
            "version": SETTINGS_VERSION,
            "dispatcher": self.dispatcher,
            "dispatcher_level": self.dispatcher_level.value,
            "dispatcher_model": self.dispatcher_model,
            "dispatcher_effort": self.dispatcher_effort,
            "members": [m.to_json() for m in self.members],
            "adapters": {spec.name: spec.to_json() for spec in self.adapters},
            "roles": [r.to_json() for r in self.roles],
            "playbook": self.playbook,
            "guards": self.guards.to_json(),
            "max_result_chars": self.max_result_chars,
            "project_record_runs": self.project_record_runs,
            "project_record_kept": self.project_record_kept,
            "project_record_kept_chars": self.project_record_kept_chars,
        }

    @classmethod
    def from_json(cls, obj: Any, where: str = "settings") -> "Settings":
        f = _Fields(obj, where)
        version = f.raw("version")
        if version != SETTINGS_VERSION:
            raise ProtocolError(f"{f.path('version')}: expected {SETTINGS_VERSION}, got {version!r}")
        members_raw = f.raw("members", required=False) or []
        if not isinstance(members_raw, list):
            raise ProtocolError(f"{f.path('members')}: expected an array")
        members = tuple(Member.from_json(m, f"{f.path('members')}[{i}]")
                        for i, m in enumerate(members_raw))
        ids = [m.id for m in members]
        for mid in ids:
            if ids.count(mid) > 1:
                raise ProtocolError(f"{f.path('members')}: duplicate member id {mid!r}")
        dispatcher = f.raw("dispatcher", required=False)
        if dispatcher is not None:
            check_id(dispatcher, f.path("dispatcher"))
            if dispatcher not in ids:
                raise ProtocolError(f"{f.path('dispatcher')}: {dispatcher!r} is not a member")
        adapters_raw = f.raw("adapters", required=False) or {}
        if not isinstance(adapters_raw, dict):
            raise ProtocolError(f"{f.path('adapters')}: expected an object")
        adapters = tuple(AdapterSpec.from_json(check_id(name, f"{f.path('adapters')} name"),
                                               spec, f"{f.path('adapters')}.{name}")
                         for name, spec in adapters_raw.items())
        roles_raw = f.raw("roles", required=False)
        if roles_raw is not None and not isinstance(roles_raw, list):
            raise ProtocolError(f"{f.path('roles')}: expected an array")
        roles = DEFAULT_ROLES if roles_raw is None else tuple(
            Role.from_json(r, f"{f.path('roles')}[{i}]") for i, r in enumerate(roles_raw))
        playbook = f.raw("playbook", required=False)
        guards = f.raw("guards", required=False)
        level = f.raw("dispatcher_level", required=False)
        max_chars = f.raw("max_result_chars", required=False)
        record_runs = f.raw("project_record_runs", required=False)
        kept = f.raw("project_record_kept", required=False)
        kept_chars = f.raw("project_record_kept_chars", required=False)
        settings = cls(
            members=members,
            dispatcher=dispatcher,
            dispatcher_level=Level.READ if level is None else _check_enum(
                level, Level, f.path("dispatcher_level")),
            dispatcher_model=f.str("dispatcher_model", required=False),
            dispatcher_effort=f.str("dispatcher_effort", required=False),
            adapters=adapters,
            roles=roles,
            playbook=DEFAULT_PLAYBOOK if playbook is None else f.str("playbook", nonempty=False),
            guards=GuardSettings() if guards is None else GuardSettings.from_json(
                guards, f.path("guards")),
            max_result_chars=DEFAULT_MAX_RESULT_CHARS if max_chars is None else _check_int(
                max_chars, f.path("max_result_chars"), minimum=200),
            project_record_runs=DEFAULT_RECORD_RUNS if record_runs is None else _check_int(
                record_runs, f.path("project_record_runs"), minimum=0),
            project_record_kept=DEFAULT_KEPT if kept is None else _check_int(
                kept, f.path("project_record_kept"), minimum=0),
            project_record_kept_chars=DEFAULT_KEPT_CHARS if kept_chars is None else _check_int(
                kept_chars, f.path("project_record_kept_chars"), minimum=MIN_KEPT_CHARS),
        )
        f.done()
        if not settings.dispatcher_level.within(Level.READ):
            raise ProtocolError(f"{f.path('dispatcher_level')}: the dispatcher's own turns "
                                "are read-only; use chat or read")
        for member in members:
            if settings.adapter_spec(member.adapter) is None:
                raise ProtocolError(f"member {member.id!r}: adapter {member.adapter!r} is neither "
                                    "built in (" + ", ".join(BUILTIN_CLI) + ") nor defined "
                                    "under \"adapters\"")
        if members and dispatcher is not None:
            # Catch role and member problems now rather than at the first run.
            settings.run_config()
        return settings


def load_settings(path: str) -> Settings:
    return read_settings(path)[1]


def read_settings(path: str) -> Tuple[bytes, Settings]:
    """The settings file's bytes, read once, and the settings parsed from
    exactly those bytes (as ``load_settings``: UTF-8 text, any line ending).
    A caller that keys something on the file's content keys it on these
    bytes, so a file changed meanwhile cannot pair new content with an old
    key."""
    try:
        with open(path, "rb") as f:
            data = f.read()
        obj = json.loads(io.TextIOWrapper(io.BytesIO(data), encoding="utf-8").read())
    except FileNotFoundError:
        raise SettingsError(f"no settings file at {path}; create one with `crewdesk init`") from None
    except (OSError, ValueError) as exc:
        raise SettingsError(f"cannot read {path}: {exc}") from None
    try:
        return data, Settings.from_json(obj)
    except (ProtocolError, SettingsError) as exc:
        raise SettingsError(f"{path}: {exc}") from None


SETTINGS_BACKUPS = 5  # earlier versions kept next to the file by write_settings_object
BACKUP_MARK = ".bak-"
# The names write_settings_object gives its own backups (a UTC time down to the
# microsecond, then "-2", "-3" if taken). A copy the user made by hand, such as
# settings.json.bak-20261206, does not match and is never listed or removed.
_OWN_BACKUP = re.compile(r"^\d{8}-\d{6}-\d{6}(-\d+)?$")


def check_settings_object(obj: Any, where: str = "settings") -> Settings:
    """The settings an object stands for, checked exactly as a settings file
    is (unknown fields and invalid values are errors)."""
    try:
        return Settings.from_json(obj, where)
    except (ProtocolError, SettingsError) as exc:
        raise SettingsError(str(exc)) from None


def settings_backups(path: str) -> List[str]:
    """The backups ``write_settings_object`` kept of ``path``, oldest first.
    Only files it named itself count; other ``.bak-`` files are left alone."""
    folder = os.path.dirname(os.path.abspath(path))
    prefix = os.path.basename(path) + BACKUP_MARK
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return [os.path.join(folder, n) for n in sorted(
        n for n in names if n.startswith(prefix) and _OWN_BACKUP.match(n[len(prefix):]))]


def write_settings_object(path: str, obj: Any, *, backups: int = SETTINGS_BACKUPS) -> Optional[str]:
    """Write ``obj`` as the settings file, exactly as given (so fields the
    user left out stay out), after checking it like ``load_settings`` does;
    nothing is written when it is invalid. The previous file is first copied
    next to it (``settings.json.bak-<UTC time>``) and only the ``backups``
    newest copies are kept. The new file replaces the old one in one step
    (written to a temporary file in the same folder, flushed, then renamed).
    Returns the backup's path (None when there was no file before)."""
    check_settings_object(obj)
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    backup = None
    if os.path.exists(path):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        backup = path + BACKUP_MARK + stamp
        n = 1
        while os.path.exists(backup):
            n += 1
            backup = f"{path}{BACKUP_MARK}{stamp}-{n}"
        shutil.copy2(path, backup)
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    for old in settings_backups(path)[:-backups] if backups > 0 else []:
        try:
            os.remove(old)
        except OSError:
            pass
    return backup


def save_settings(settings: Settings, path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    text = json.dumps(settings.to_json(), ensure_ascii=False, indent=2) + "\n"
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def builtin_on_path() -> List[str]:
    """The built-in CLI adapters whose executable is on PATH, in BUILTIN_CLI order."""
    return [name for name, (exe, _, _, _) in BUILTIN_CLI.items() if shutil.which(exe)]


def template_skipped(found: Optional[Sequence[str]] = None) -> List[str]:
    """Built-in CLI adapters found on PATH (or in ``found``) that ``template``
    leaves out because they are not in TEMPLATE_ADAPTERS (not verified on a
    real model yet)."""
    return [name for name in (builtin_on_path() if found is None else found)
            if name not in TEMPLATE_ADAPTERS]


def template(found: Optional[Sequence[str]] = None) -> Settings:
    """A starting settings file: one member per built-in CLI found on PATH
    and listed in TEMPLATE_ADAPTERS, each with the lowest useful ceiling
    (read). The user raises ceilings, picks the dispatcher and fills in
    strengths. ``found`` (tests, callers that chose) is used as given."""
    if found is None:
        found = [name for name in builtin_on_path() if name in TEMPLATE_ADAPTERS]
    members: List[Member] = []
    for adapter in found:
        member_id, name, vendor, billing = BUILTIN_CLI[adapter]
        members.append(Member.from_json({"id": member_id, "name": name, "adapter": adapter,
                                         "vendor": vendor, "ceiling": "read",
                                         "billing": billing}))
    return Settings(members=tuple(members))
