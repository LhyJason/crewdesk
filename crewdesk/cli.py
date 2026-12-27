"""Command-line mode: configure members and run tasks from the terminal.

    crewdesk init                    write a settings file to edit
    crewdesk check                   is each member's tool installed and signed in
    crewdesk run [--project DIR] TASK...
    crewdesk resume RUN_ID           continue a paused or interrupted run
    crewdesk stop RUN_ID             end a paused or interrupted run without
                                     going on with it
    crewdesk runs                    list runs
    crewdesk show RUN_ID             print a run's log
    crewdesk record [--project DIR] [--all]
                                     what earlier runs in a project did
    crewdesk record [--project DIR] --markdown [--output FILE [--force]]
                                     the same as Markdown, every run in full
    crewdesk record [--project DIR] --kept | --show-kept NAME | --remove-kept NAME
                                     the project's kept replies: list them, print
                                     one in full, stop keeping one
    crewdesk record --keep RUN_ID STEP NAME [--replace]
                                     keep a member's reply under a name
    crewdesk steps RUN_ID            the steps of a run that changed files
    crewdesk diff RUN_ID STEP        what one step changed
    crewdesk undo RUN_ID STEP        undo one step alone (refused if later
                                     changes are in the way)
    crewdesk undo RUN_ID STEP --and-later [--overwrite-other-changes]
                                     go back to before STEP
    crewdesk snapshots [RUN_ID] [--project DIR] [--remove [--yes]]
                                     list (or remove) a run's snapshot refs
    crewdesk serve [--port PORT] [--no-browser]
                                     the local web page (server.py)
    crewdesk install-shortcut [--port PORT] [--dry-run]
                                     in WSL: put the Windows launcher on the
                                     Windows desktop (shortcut.py)
    crewdesk --version               print the version

The data folder is ``$CREWDESK_HOME`` or ``~/.crewdesk`` (``--home`` overrides).
``run`` drops complete bracketed-paste markers (ESC [200~ and ESC [201~)
from the task request. It starts the run at once, without asking
first: it shows the request as it will be recorded and lists the model
and effort the dispatcher and each member will use, then the run begins.
``--yes`` is still accepted and does nothing. When a run needs the user, the
terminal asks. SIGTERM while ``run`` or ``resume`` drives a run is handled
like Ctrl-C (unless crewdesk was started with SIGTERM ignored). Ctrl-C or end of input at a prompt leaves the run paused;
``crewdesk resume`` picks it up later (without listing the models again: the
run keeps the configuration recorded in its log).

When a run starts, the dispatcher is shown the project record: what earlier
runs in the same project did (DESIGN section 18). ``record`` shows it without
starting a run and never writes anything into the project.

A run needs a git repository: before every step that may change files the
engine records the project folder there (hidden refs under
``refs/crewdesk/``; DESIGN section 9). When the folder is not in a
repository, ``run`` offers to run ``git init`` and does it only on an
explicit "y" at that prompt (``--yes`` does not answer it; this is the only
question before a run starts). ``run`` and
``resume`` hold the run while they drive it; ``stop``, ``undo`` and
``snapshots --remove`` refuse a run another process holds.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, TextIO, Tuple

from crewdesk import __version__
from crewdesk.adapters.base import Adapter
from crewdesk.engine.gitsafe import GitError, init_repo
from crewdesk.engine.guards import validate_review_request
from crewdesk.engine.log import (
    EventLog,
    LogError,
    RunState,
    describe_changes,
    read_log,
    replay,
    scrub,
)
from crewdesk.engine.loop import Engine, EngineError
from crewdesk.engine.modes import good_copies, recommendation
from crewdesk.engine.kept import DEFAULT_KEPT, DEFAULT_KEPT_CHARS, Refused
from crewdesk.engine.project import (
    DEFAULT_RECORD_RUNS,
    build_record,
    find_git_dirs,
    git_ceilings,
    identify,
    keep_reply,
    kept_full_text,
    kept_list,
    markdown,
    path_key,
    remove_kept,
    terminal_text,
    when,
)
from crewdesk.engine.prompts import describe_record, reported_model_text
from crewdesk.engine.runlock import RunLock
from crewdesk.engine.undo import UndoError, step_diff, steps_text, undo
from crewdesk.engine.workspace import GitWorkspace, SnapshotError
from crewdesk.protocol import (
    Choice,
    Level,
    LogRecord,
    Member,
    PauseKind,
    ProtocolError,
    RecordType,
    Rule,
    RunConfig,
    Source,
    check_id,
)
from crewdesk.settings import (
    BUILTIN_CLI,
    Settings,
    SettingsError,
    data_home,
    load_settings,
    runs_dir,
    save_settings,
    settings_path,
    template,
    template_skipped,
)

DEFAULT_PORT = 8787  # crewdesk serve

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_WAITING = 3
EXIT_STOPPED = 4

CHOICE_HELP = {
    Choice.APPROVE: "go ahead",
    Choice.BACK: "do not do this; the dispatcher decides again",
    Choice.CONTINUE: "continue",
    Choice.RAISE: "raise the limit",
    Choice.RETRY: "ask the dispatcher again",
    Choice.STOP: "end the run",
    Choice.APPROVE_RUN: "go ahead, and allow the same for the rest of this run",
}

# The note may be left empty; a choice may not (there is no default choice).
NOTE_PROMPT = "  Note for the dispatcher (optional; press Enter to continue without one): "
CHOICE_PROMPT = "  Your choice (type a number or a word; there is no default): "

InputFn = Callable[[str], str]
AdapterFactory = Callable[[Settings, Sequence[Member]], Mapping[str, Adapter]]


class Console:
    def __init__(self, out: TextIO, input_fn: InputFn, verbose: bool = False) -> None:
        self.out = out
        self.input_fn = input_fn
        self.verbose = verbose
        self.state: Optional[RunState] = None  # for details of finished assignments
        self.last_interrupt = False

    def say(self, text: str = "") -> None:
        self.out.write(text + "\n")
        self.out.flush()

    def ask(self, prompt: str) -> Optional[str]:
        """One line from the user; None on end of input or Ctrl-C."""
        self.last_interrupt = False
        try:
            return self.input_fn(prompt)
        except KeyboardInterrupt:
            self.last_interrupt = True
            self.say()
            return None
        except EOFError:
            self.say()
            return None

    def show(self, record: LogRecord) -> None:
        if record.type == "agent_event" and self.verbose:
            event = record.data["event"]
            if event["kind"] == "step":
                self.say(f"      · {event['text']}")
                return
            if event["kind"] == "model":
                text = reported_model_text(event.get("model"), event.get("model") is not None)
                self.say(f"      · model {text}")
                return
        line = describe_record(record, self.state)
        if line:
            what = line["what"].replace("\n", "\n      ")
            self.say(f"[{record.seq:>3}] {line['who']:<10} {what}")


# ---------------------------------------------------------------------------
# Pauses


def _pick(console: Console, prompt: str, options: List[str]) -> Optional[str]:
    while True:
        raw = console.ask(prompt)
        if raw is None:
            return None
        value = raw.strip().lower()
        if value.isdigit() and 1 <= int(value) <= len(options):
            return options[int(value) - 1]
        if value in options:
            return value
        console.say(f"Please type one of: {', '.join(options)} (or its number).")


def _answer_questions(console: Console, engine: Engine) -> Optional[bool]:
    """Ask the open questions one by one. False if the user stopped the run,
    None if input ended. Answers already given stay recorded either way."""
    open_qs = engine.state.open_questions()
    total = len(open_qs)
    for n, q in enumerate(open_qs, start=1):
        count = f" ({n} of {total})" if total > 1 else ""
        console.say(f"\n  Question {q.id}{count}: {q.question}")
        if q.why:
            console.say(f"  Why you: {q.why}")
        for i, option in enumerate(q.options, start=1):
            console.say(f"    {i}. {option}")
        raw = console.ask("  Your answer (a number picks an option; empty = answer later; "
                          "/stop ends the run): ")
        if raw is None:
            return None
        text = raw.strip()
        if text == "/stop":
            return False
        if not text:
            continue
        if text.isdigit() and 1 <= int(text) <= len(q.options):
            text = q.options[int(text) - 1]
        engine.answer(q.id, text)
    return True


def handle_pause(console: Console, engine: Engine) -> bool:
    """Ask the user about the pause the run waits on. False leaves it waiting."""
    pause = engine.state.pending
    assert pause is not None
    title = f"rule {pause.rule}" if pause.rule else pause.kind.replace("_", " ")
    if pause.kind == PauseKind.QUESTION and len(pause.question_ids) > 1:
        # Each question is shown in full below.
        console.say(f"\n>>> The run needs you (question): the dispatcher asks "
                    f"{len(pause.question_ids)} questions ({', '.join(pause.question_ids)}). "
                    "Answer each one, or leave some for later.")
    else:
        console.say(f"\n>>> The run needs you ({title}): {pause.reason}")

    if pause.kind == PauseKind.MESSAGE:
        # A run started with "@name" waits for the user's next message.
        # Messages are written on the run's page; the terminal can only
        # end the run or leave it waiting (DESIGN section 19).
        console.say("    Messages are sent from the run's page (crewdesk serve). Type stop to "
                    "end the run, or press Enter to leave it waiting.")
        raw = console.ask("  Stop the run? (type stop; Enter leaves it waiting): ")
        if raw is None or raw.strip().lower() != Choice.STOP:
            return False
        engine.reply(Choice.STOP)
        return True

    if pause.kind == PauseKind.QUESTION or pause.rule == "unanswered_question":
        answered = _answer_questions(console, engine)
        if answered is None:
            return False
        if answered is False:
            engine.reply(Choice.STOP)
            return True
        note = console.ask(NOTE_PROMPT)
        if note is None and console.last_interrupt:
            return False
        engine.reply(Choice.CONTINUE, note.strip() or None if note is not None else None)
        return True

    help_text = dict(CHOICE_HELP)
    if pause.rule == Rule.SELF_ASSIGN:
        help_text[Choice.APPROVE] = "let the dispatcher do this one assignment itself"
        help_text[Choice.APPROVE_RUN] = ("let it, and let the dispatcher give itself "
                                         "file-changing work for the rest of this run")
    if pause.kind == PauseKind.SNAPSHOT:
        help_text[Choice.RETRY] = "try the snapshot again (fix the problem first)"
    mode = engine.state.modes.get(pause.message_id or "")
    if mode is not None:
        # A pause of the user's debate, race or split.
        console.say(f"    (This is about your {mode.mode} {mode.message}.)")
        help_text[Choice.BACK] = f"end the {mode.mode} here; the run goes on without the rest"
        help_text[Choice.RETRY] = "try this step again"
        if pause.kind == PauseKind.RACE:
            return _race_choice(console, engine, mode)
        if pause.kind == PauseKind.SPLIT:
            console.say("    The parts can be changed on the run's page (crewdesk serve); here "
                        "they can be approved as they are.")
            help_text[Choice.APPROVE] = "approve these parts; the dispatcher does them in order"
    elif pause.message_id is not None:
        # The pause is about the user's own direct assignment ("@name ...").
        msg = engine.state.message(pause.message_id)
        if msg is not None:
            console.say(f"    (This is about your message {msg.id} to {msg.to}, level "
                        f"{msg.level}.)")
        help_text[Choice.BACK] = "drop your message's assignment; the run goes on without it"
    for i, option in enumerate(pause.options, start=1):
        console.say(f"    {i}. {option}: {help_text.get(option, '')}")
    choice = _pick(console, CHOICE_PROMPT, pause.options)
    if choice is None:
        return False
    value = None
    if choice == Choice.RAISE:
        spent = pause.limit["spent"] if pause.limit else 0
        while value is None:
            raw = console.ask(f"  New limit (now {pause.limit['limit']:g}, used {spent:g}): "
                              if pause.limit else "  New limit: ")
            if raw is None:
                return False
            try:
                value = float(raw.strip())
            except ValueError:
                console.say("  Please type a number.")
                continue
            if value <= spent:
                console.say(f"  It must be above {spent:g}.")
                value = None
    note = None
    if choice in (Choice.BACK, Choice.RETRY, Choice.APPROVE, Choice.APPROVE_RUN, Choice.RAISE,
                  Choice.STOP):
        raw = console.ask(NOTE_PROMPT)
        if raw is None and console.last_interrupt:
            return False
        note = raw.strip() or None if raw is not None else None
    engine.reply(choice, note, value)
    return True


def _race_choice(console: Console, engine: Engine, mode) -> bool:
    """The choice at the end of a race: a copy by its id, none, or stop."""
    state = engine.state
    good = good_copies(state, mode)
    rec = recommendation(state, mode)
    for aid in good:
        a = state.assignments[aid]
        mark = " (recommended)" if aid == rec else ""
        console.say(f"    {aid}: the copy of {a.member}{mark}"
                    + (f"; see it with: crewdesk diff {state.run_id} {aid}" if mode.writes
                       else ""))
    console.say("    none: keep none of them (the project stays as it was before the race)")
    console.say("    stop: end the run")
    options = list(good) + [Choice.NONE, Choice.STOP]
    choice = _pick(console, "  Your choice (a copy's id, none or stop; there is no default): ",
                   options)
    if choice is None:
        return False
    if choice in good:
        engine.reply(Choice.PICK, pick=choice)
    else:
        engine.reply(choice)
    return True


def drive(console: Console, engine: Engine) -> int:
    """Advance the run, asking the user at every pause."""
    console.state = engine.state
    while True:
        status = engine.advance()
        if status == "finished":
            console.say(f"\nRun {engine.state.run_id} finished.")
            return EXIT_OK
        if status == "stopped":
            console.say(f"\nRun {engine.state.run_id} stopped.")
            return EXIT_STOPPED
        if not handle_pause(console, engine):
            console.say(f"\nRun {engine.state.run_id} is paused. Continue it with: "
                        f"crewdesk resume {engine.state.run_id}")
            return EXIT_WAITING


# ---------------------------------------------------------------------------
# Commands


def _settings(args) -> Settings:
    return load_settings(args.settings or settings_path(args.home))


def unrecognised_git(project: str) -> Optional[str]:
    """For a folder that is not inside a git repository: the folder (the
    project or one above it) holding a ``.git`` that CrewDesk does not
    recognise, or None. ``git init`` is not offered then."""
    current = project
    while True:
        if os.path.lexists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current or path_key(parent) in git_ceilings():
            return None
        current = parent


def run_git_init(project: str) -> Optional[str]:
    """Run ``git init`` in ``project`` (only on the user's explicit yes).
    None when it worked, else what went wrong."""
    try:
        result = init_repo(project)
    except GitError as exc:
        return f"git init could not be run: {exc}"
    if not result.ok:
        return f"git init failed: {result.error_text()}"
    return None


def snapshot_problem(project: str) -> Optional[str]:
    """Why the project's repository cannot be used for snapshots, or None."""
    try:
        GitWorkspace(project).repo()
    except SnapshotError as exc:
        return str(exc)
    return None


def offer_git_init(console: Console, project: str) -> bool:
    """The project folder is not in a git repository: say why one is
    needed and run ``git init`` only on an explicit yes. True when the
    folder is a repository now."""
    odd = unrecognised_git(project)
    if odd is not None:
        console.say(f"{odd} has a .git that CrewDesk does not recognise as a git "
                    "repository. Fix or remove it yourself; the run was not started.")
        return False
    console.say(f"{project} is not inside a git repository. A run needs one: before every step "
                "that may change files, CrewDesk records the project folder in the repository "
                "(hidden refs under refs/crewdesk/; your branches, index and commits are not "
                "touched), so that every step can be looked at and undone.")
    raw = console.ask(f"Run `git init` in {project} now? [y/N] ")
    if raw is None:
        console.say("No answer (input ended), so git init was not run and the run was not "
                    "started.")
        return False
    if raw.strip().lower() not in ("y", "yes"):
        console.say("git init was not run, so the run was not started. Run `git init` there "
                    "yourself, or answer y, and start the run again.")
        return False
    problem = run_git_init(project)
    if problem is not None:
        console.say(f"{problem}. The run was not started.")
        return False
    console.say(f"Ran git init in {project}.")
    return True


def init_settings(path: str) -> Settings:
    """Write a starting settings file (``crewdesk init``): one member per
    built-in tool found on PATH, each with ceiling "read". Shared by ``init``
    and the local server; the caller decides about an existing file."""
    settings = template()
    save_settings(settings, path)
    return settings


def cmd_init(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    path = args.settings or settings_path(args.home)
    if os.path.exists(path) and not args.force:
        console.say(f"{path} already exists; use --force to overwrite it.")
        return EXIT_USAGE
    settings = init_settings(path)
    found = ", ".join(m.id for m in settings.members) or "none"
    console.say(f"Wrote {path}.")
    console.say(f"Members added for the tools found on PATH: {found}. Every member starts with "
                "ceiling \"read\".")
    skipped = [BUILTIN_CLI[name][0] for name in template_skipped()]
    if skipped:
        console.say(f"Found on PATH but not added: {', '.join(skipped)} (not verified on a real "
                    "model yet). You can still add such a member to the settings file by hand.")
    console.say("Before the first run: choose the dispatcher (\"dispatcher\"), set each "
                "member's ceiling, billing, budget and strengths. Keys never go in this file; "
                "API adapters name an environment variable (\"key_env\").")
    if not settings.members and not skipped:
        tools = ", ".join(exe for exe, _, _, _ in BUILTIN_CLI.values())
        console.say(f"No AI command-line tool ({tools}) was found on PATH. Install and sign in "
                    "to one, then run `crewdesk init --force`; or add an openai-compatible "
                    "member to the settings file (see the README, Quick start).")
    return EXIT_OK


def member_checks(settings: Settings,
                  factory: Optional[AdapterFactory] = None) -> List[Dict[str, Any]]:
    """For each member: is its tool installed and signed in, its version, and
    the levels it can use here (within its ceiling). Shared by ``check`` and
    the local server; ``usable`` is False when ``check`` counts a problem.

    Members that share an adapter share its answer: each adapter's
    ``detect`` runs once, one after another (never in parallel).
    ``login_hint`` is what the adapter says the user can do to sign in
    (``Adapter.login_hint``); it is only shown, never run. ``name`` is the
    member's display name (its id when the settings give none)."""
    adapters = (settings.build_adapters() if factory is None
                else factory(settings, settings.members))
    found_by: Dict[str, Any] = {}
    out: List[Dict[str, Any]] = []
    for member in settings.members:
        adapter = adapters.get(member.adapter)
        if adapter is None:
            out.append({"member": member.id, "name": member.name, "adapter": member.adapter,
                        "missing": True, "usable": False})
            continue
        if member.adapter not in found_by:
            found_by[member.adapter] = adapter.detect()
        found = found_by[member.adapter]
        levels = [lv.value for lv in adapter.supported_levels() if lv.within(member.ceiling)]
        hint = getattr(adapter, "login_hint", None)
        out.append({"member": member.id, "name": member.name, "adapter": member.adapter,
                    "kind": getattr(adapter, "kind", None),
                    "missing": False, "installed": found.installed, "signed_in": found.signed_in,
                    "version": found.version, "levels": levels, "detail": found.detail,
                    "login_hint": hint() if callable(hint) else None,
                    "usable": bool(found.installed and found.signed_in is not False and levels)})
    return out


# What a login hint's note code says on the command line (the page has its
# own words for it in i18n.js).
LOGIN_NOTES = {
    "codex_device_auth": ("device code sign-in must first be turned on in ChatGPT's security "
                          "settings"),
}


def login_hint_line(hint: Any) -> Optional[str]:
    """The line ``crewdesk check`` prints under a member that is not signed
    in, or None when its adapter gives no hint."""
    if not isinstance(hint, dict):
        return None
    if hint.get("kind") == "command" and hint.get("command"):
        line = f"  to sign in, run in a terminal: {hint['command']}"
        note = LOGIN_NOTES.get(hint.get("note") or "")
        if hint.get("alt"):
            line += f" ({note + '; ' if note else ''}otherwise: {hint['alt']})"
        elif note:
            line += f" ({note})"
        if not hint.get("verified"):
            line += " [not yet tried by CrewDesk]"
        return line
    if hint.get("kind") == "env" and hint.get("env"):
        name = hint["env"]
        return (f"  to fix: put `export {name}=...` in ~/.profile (in ~/.bash_profile or "
                "~/.bash_login instead if you have one), then run `chmod 600` on the file you "
                "wrote it in (`chmod 600 ~/.profile` for ~/.profile) and do not commit that file "
                "to git or sync it elsewhere; then open a new terminal; a CrewDesk server already "
                "running must be stopped and started again")
    return None


def cmd_check(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    settings = _settings(args)
    if not settings.members:
        console.say("No members configured.")
        console.say("Run `crewdesk init` to add a member for each AI command-line tool found on "
                    "PATH, or add members to the settings file by hand (see the README, Quick "
                    "start).")
        return EXIT_USAGE
    console.say(f"Dispatcher: {settings.dispatcher or 'not chosen yet'}")
    problems = 0
    for c in member_checks(settings, factory):
        if c["missing"]:
            console.say(f"- {c['member']}: no adapter {c['adapter']!r}")
            problems += 1
            continue
        signed = {True: "yes", False: "NO", None: "unknown"}[c["signed_in"]]
        # An openai-compatible member runs no local command: there is nothing
        # installed and no version to show.
        spec = settings.adapter_spec(c["adapter"])
        local = spec is None or spec.type != "openai-compatible"
        installed = f"installed: {'yes' if c['installed'] else 'NO'}; " if local else ""
        version = f"version: {c['version'] or '?'}; " if local else ""
        console.say(f"- {c['member']} ({c['adapter']}): {installed}signed in: {signed}; "
                    f"{version}usable levels here: "
                    f"{', '.join(c['levels']) or 'none'}" + (f"; {c['detail']}" if c['detail']
                                                             else ""))
        if c["installed"] and c["signed_in"] is False:
            hint = login_hint_line(c.get("login_hint"))
            if hint:
                console.say(hint)
        if not c["usable"]:
            problems += 1
    return EXIT_OK if problems == 0 else EXIT_ERROR


def _adapters(settings: Settings, config: RunConfig,
              factory: Optional[AdapterFactory]) -> Mapping[str, Adapter]:
    if factory is not None:
        return factory(settings, config.members)
    return settings.build_adapters(config.members)


def resume_adapters(settings_file: str, config: RunConfig,
                    factory: Optional[AdapterFactory]) -> Mapping[str, Adapter]:
    """Adapters to resume a run with. They come from the current settings;
    the team and limits come from the run's log (``config``). When the
    settings cannot be read, the run's own members are used."""
    try:
        settings = load_settings(settings_file)
    except SettingsError:
        settings = Settings(members=config.members)
    return _adapters(settings, config, factory)


TOOL_DEFAULT = "tool default"


def model_choices(config: RunConfig) -> Dict[str, Any]:
    """Who uses which model and effort in a run, and where each value comes
    from: "own" (dispatcher_model / dispatcher_effort), "member" (the
    dispatcher member's model / effort) or "none" (the tool's default). None
    as a value means the tool's default. Shared by the start screen and the
    local server's preview."""
    me = config.member(config.dispatcher)
    assert me is not None  # RunConfig checks it
    model, effort = config.dispatcher_turn_model()

    def origin(own: Optional[str], member_value: Optional[str]) -> str:
        if own is not None:
            return "own"
        return "member" if member_value is not None else "none"

    members = []
    for m in config.members:
        # The dispatcher's member works up to its own ceiling; file-changing
        # work it assigns itself waits for the user (rule self_assign).
        members.append({"id": m.id, "model": m.model, "effort": m.effort,
                        "ceiling": m.ceiling.value,
                        "self_assign": m.id == config.dispatcher
                        and not m.ceiling.within(Level.READ)})
    return {"dispatcher": {"id": me.id, "level": config.dispatcher_level.value,
                           "model": model, "model_from": origin(config.dispatcher_model, me.model),
                           "effort": effort,
                           "effort_from": origin(config.dispatcher_effort, me.effort)},
            "members": members}


def model_overview(config: RunConfig, settings_file: str, dispatcher_from_flag: bool) -> List[str]:
    """The lines shown before a run starts: who uses which model and effort,
    and where each value comes from."""
    choices = model_choices(config)
    me = choices["dispatcher"]

    def origin(kind: str, own_key: str, key: str) -> str:
        if kind == "own":
            return f"\"{own_key}\""
        if kind == "member":
            return f"\"{own_key}\" not set, so {me['id']}'s \"{key}\""
        return f"neither \"{own_key}\" nor {me['id']}'s \"{key}\" is set"

    chosen = "--dispatcher" if dispatcher_from_flag else "\"dispatcher\""
    width = max(len(m.id) for m in config.members)
    lines = [
        f"Models for this run (settings: {settings_file}):",
        f"  Dispatcher: {me['id']} ({chosen}), its own turns at level {me['level']}",
        f"    model:  {me['model'] or TOOL_DEFAULT}  "
        f"({origin(me['model_from'], 'dispatcher_model', 'model')})",
        f"    effort: {me['effort'] or TOOL_DEFAULT}  "
        f"({origin(me['effort_from'], 'dispatcher_effort', 'effort')})",
        "  Members, for the work assigned to them (\"model\" and \"effort\" of each member):",
    ]
    for m in choices["members"]:
        note = (" (the dispatcher: edit or run work it gives itself waits for your approval)"
                if m["self_assign"] else "")
        lines.append(f"    {m['id']:<{width}}  model: {m['model'] or TOOL_DEFAULT}; "
                     f"effort: {m['effort'] or TOOL_DEFAULT}; ceiling: {m['ceiling']}{note}")
    lines += [
        f"  \"{TOOL_DEFAULT}\": nothing is set, so the tool picks its own model or effort.",
        "  The dispatcher may still choose another model or effort for a single assignment.",
        "  To change these for later runs, edit the settings file (this run keeps them).",
    ]
    return lines


# Terminals with bracketed paste wrap pasted text in these two sequences.
# Only complete sequences are removed: a leftover such as "01~" cannot be
# told apart from text the user meant.
PASTE_MARKERS = ("\x1b[200~", "\x1b[201~")


def clean_request(text: str) -> str:
    """The task request without bracketed-paste markers, trimmed."""
    for marker in PASTE_MARKERS:
        text = text.replace(marker, "")
    return text.strip()


def _visible(line: str) -> str:
    """``line`` with every character that does not print written as an
    escape (\\xNN, \\uNNNN or \\UNNNNNNNN), so stray control characters show."""
    out = []
    for ch in line:
        if ch.isprintable():
            out.append(ch)
            continue
        code = ord(ch)
        if code < 0x100:
            out.append(f"\\x{code:02x}")
        elif code < 0x10000:
            out.append(f"\\u{code:04x}")
        else:
            out.append(f"\\U{code:08x}")
    return "".join(out)


def recorded_request(request: str) -> Tuple[str, List[str], bool]:
    """The task request as it will be recorded (after the log's secret
    filter), the same split into lines with every character that does not
    print written as an escape, and whether any was. Shared by the start
    screen and the local server's preview."""
    recorded = scrub(request)
    lines = recorded.split("\n")
    shown = [_visible(line) for line in lines]
    return recorded, shown, shown != lines


def request_lines(request: str) -> List[str]:
    """The task request as it will be recorded (after the log's secret
    filter), in full, one indented screen line per line of the request."""
    _, shown, escaped = recorded_request(request)
    lines = ["Task request, as it will be recorded:"] + ["    " + line for line in shown]
    if escaped:
        lines.append("  (Characters that do not print are shown as \\x.., \\u.. or \\U.. "
                     "escapes.)")
    return lines


def start_screen(request: str, config: RunConfig, settings_file: str,
                 dispatcher_from_flag: bool, review: Optional[object] = None) -> List[str]:
    """Everything shown before a run starts: the request first, then the models."""
    lines = request_lines(request)
    if isinstance(review, str) and review:
        lines += ["", f"Review required before finishing: by {review} (role \"review\")"]
    elif review is True:
        lines += ["", "Review required before finishing: by any independent member (role \"review\")"]
    return lines + [""] + model_overview(config, settings_file, dispatcher_from_flag)


def cmd_run(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    request = clean_request(" ".join(args.task))
    if request == "-":
        request = clean_request(sys.stdin.read())
    if not request:
        console.say("Say what the task is: crewdesk run \"...\"")
        return EXIT_USAGE
    project = os.path.realpath(args.project or os.getcwd())
    if not os.path.isdir(project):
        console.say(f"No such folder: {project}")
        return EXIT_USAGE
    settings = _settings(args)
    config = settings.run_config(args.dispatcher)
    raw_review = args.reviewer if args.reviewer is not None else (True if args.review else None)
    try:
        review = validate_review_request(config, raw_review)
    except ProtocolError as exc:
        console.say(f"crewdesk: {exc}")
        return EXIT_USAGE
    adapters = _adapters(settings, config, factory)
    if find_git_dirs(project) is None and not offer_git_init(console, project):
        return EXIT_USAGE
    problem = snapshot_problem(project)
    if problem is not None:
        console.say(f"The project's git repository cannot be used for snapshots: {problem}. "
                    "The run was not started.")
        return EXIT_USAGE
    # Shown, not asked: the run starts right after. --yes
    # changes nothing any more.
    for line in start_screen(request, config, args.settings or settings_path(args.home),
                             bool(args.dispatcher), review=review):
        console.say(line)
    engine = Engine.start(runs_dir(args.home), request, config, adapters, project,
                          record_runs=settings.project_record_runs,
                          kept_limit=settings.project_record_kept,
                          kept_chars=settings.project_record_kept_chars,
                          review=review, on_record=console.show)
    console.say(f"Run {engine.state.run_id}; log: {engine.log.path}")
    with RunLock(runs_dir(args.home), engine.state.run_id) as lock:
        lock.acquire()
        _say_unsupported(console, lock)
        return _drive_safely(console, engine)


def _say_unsupported(console: Console, lock: RunLock) -> None:
    if lock.unsupported:
        console.say(f"(This file system has no file locks ({lock.unsupported}), so CrewDesk "
                    "cannot tell whether another process works on the same run.)")


def _hold(console: Console, args, run_id: str) -> Optional[RunLock]:
    """Hold the run for this command, or say who holds it and return None."""
    lock = RunLock(runs_dir(args.home), run_id)
    if not lock.acquire():
        pid = lock.holder()
        console.say(f"Run {run_id} is held by another CrewDesk process"
                    + (f" (pid {pid})" if pid else "") + ", which is running or resuming it, "
                    "or undoing a step. Wait for it to stop (at a pause, Ctrl-C leaves the run "
                    "paused) and try again.")
        return None
    _say_unsupported(console, lock)
    return lock


@contextlib.contextmanager
def _terminate_as_interrupt() -> Iterator[None]:
    """While driving a run, SIGTERM is handled like Ctrl-C (as ``crewdesk
    serve`` does): the member's tool is stopped, the step is recorded as
    interrupted and the adapters' cleanup runs, instead of the process
    ending on the spot. Only in the main thread, where signals arrive, and
    not when SIGTERM is ignored (a program that started crewdesk asked for
    that, and it is kept)."""
    def terminate(signum, frame):
        raise KeyboardInterrupt

    installed = False
    previous = None
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        previous = signal.getsignal(signal.SIGTERM)
        if previous is not signal.SIG_IGN:
            signal.signal(signal.SIGTERM, terminate)
            installed = True
    try:
        yield
    finally:
        # None: the handler before was not set from Python, and
        # signal.signal cannot put it back; ours stays until the command
        # returns.
        if installed and previous is not None:
            signal.signal(signal.SIGTERM, previous)


def _drive_safely(console: Console, engine: Engine) -> int:
    try:
        with _terminate_as_interrupt():
            return drive(console, engine)
    except KeyboardInterrupt:
        console.say(f"\nInterrupted. The run is kept; continue it with: "
                    f"crewdesk resume {engine.state.run_id}")
        return EXIT_WAITING


def _run_file(args, run_id: str) -> str:
    check_id(run_id, "run id")
    return os.path.join(runs_dir(args.home), run_id + ".jsonl")


def cmd_resume(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    path = _run_file(args, args.run_id)
    if not os.path.exists(path):
        console.say(f"No run {args.run_id!r} in {runs_dir(args.home)}")
        return EXIT_USAGE
    state = replay(read_log(path).records)
    if state.end is not None:
        console.say(f"Run {args.run_id} has already {state.end['status']}.")
        return EXIT_OK if state.end["status"] == "finished" else EXIT_STOPPED
    if state.config is None:
        console.say(f"Run {args.run_id} is not a dispatch run.")
        return EXIT_USAGE
    config = RunConfig.from_json(state.config)
    adapters = resume_adapters(args.settings or settings_path(args.home), config, factory)
    lock = _hold(console, args, args.run_id)
    if lock is None:
        return EXIT_USAGE
    with lock:
        engine = Engine.resume(path, adapters, on_record=console.show)
        console.say(f"Resuming run {args.run_id}: {engine.state.request}")
        return _drive_safely(console, engine)


def cmd_stop(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    """End a run that waits for the user or was interrupted, without going
    on with it: the same as the page's "end the run" (and as `resume`, then
    stop at once). Steps the engine did not see end are closed first, as on
    resume. Refused for a run that has ended and for one another process
    holds (it is running or resuming it)."""
    path = _run_file(args, args.run_id)
    if not os.path.exists(path):
        console.say(f"No run {args.run_id!r} in {runs_dir(args.home)}")
        return EXIT_USAGE
    state = replay(read_log(path).records)
    if state.end is not None:
        console.say(f"Run {args.run_id} has already {state.end['status']}; nothing to stop.")
        return EXIT_ERROR
    if state.config is None:
        console.say(f"Run {args.run_id} is not a dispatch run.")
        return EXIT_USAGE
    lock = _hold(console, args, args.run_id)
    if lock is None:
        return EXIT_USAGE
    with lock:
        # Read again now that the run is held: it may have ended meanwhile.
        state = replay(read_log(path).records)
        if state.end is not None:
            console.say(f"Run {args.run_id} has already {state.end['status']}; nothing to stop.")
            return EXIT_ERROR
        engine = Engine.resume(path, {}, on_record=console.show)
        engine.stop()
    console.say(f"Run {args.run_id} is stopped. Its steps stay as they are; see them with "
                f"crewdesk steps {args.run_id}.")
    return EXIT_OK


def cmd_runs(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    folder = runs_dir(args.home)
    names = sorted(n for n in os.listdir(folder) if n.endswith(".jsonl")) if os.path.isdir(
        folder) else []
    if not names:
        console.say("No runs yet.")
        return EXIT_OK
    for name in names:
        try:
            state = replay(read_log(os.path.join(folder, name)).records)
        except LogError as exc:
            console.say(f"{name[:-6]}  unreadable: {exc}")
            continue
        request = (state.request or "").splitlines()[0] if state.request else ""
        console.say(f"{name[:-6]}  {state.status:<9} {request[:70]}")
    return EXIT_OK


def cmd_show(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    path = _run_file(args, args.run_id)
    if not os.path.exists(path):
        console.say(f"No run {args.run_id!r} in {runs_dir(args.home)}")
        return EXIT_USAGE
    records = read_log(path).records
    state = replay(records)
    console.verbose = args.verbose
    console.state = state
    for record in records:
        console.show(record)
    console.say(f"\nStatus: {state.status}")
    if state.pending is not None:
        console.say(f"Waiting for you: {state.pending.reason}")
    if state.operations:
        console.say(f"Steps that may have changed files: crewdesk steps {args.run_id}")
    return EXIT_OK


def _kept_command(args, console: Console, logs: str, identity, limit: int) -> int:
    """``record --kept``, ``--show-kept``, ``--keep`` and ``--remove-kept``
    (DESIGN section 18, step 2). Keeping and removing write only the data
    folder's ``kept.json``, never a run log or the project."""
    try:
        if args.keep:
            run_id, step, name = args.keep
            result = keep_reply(logs, run_id, step, name, replace=args.replace)
            k = result["kept"]
            if result["unchanged"]:
                console.say(f"{k['step']} of run {k['run_id']} is already kept as {k['name']!r}.")
            else:
                console.say(f"Kept {k['step']} of run {k['run_id']} (by {k['member']}) as "
                            f"{k['name']!r}; later runs of its project will see it.")
            if result.get("replaced"):
                r = result["replaced"]
                console.say(f"It replaces {r['step']} of run {r['run_id']}, kept under that "
                            "name before.")
            return EXIT_OK
        if args.remove_kept is not None:
            removed = remove_kept(logs, identity, args.remove_kept)["removed"]
            console.say(f"No longer keeping {removed['name']!r} ({removed['step']} of run "
                        f"{removed['run_id']}). Its run's log is unchanged.")
            return EXIT_OK
        listing = kept_list(logs, identity, limit)
        if not listing["ok"]:
            console.say(f"{listing['file']} cannot be used: {listing['error']}")
            return EXIT_USAGE
        if args.show_kept is not None:
            wanted = args.show_kept.strip().casefold()
            match = [k for k in listing["kept"] if k["name"].casefold() == wanted]
            if not match:
                console.say(f"There is no kept reply named {args.show_kept!r} in this project.")
                return EXIT_USAGE
            k = match[0]
            full = kept_full_text(logs, identity, k["run_id"], k["step"])
            by = "you" if full["by"] == "user" else "a dispatcher"
            console.say(f"{full['name']}: {full['step']} by {full['member']} in run "
                        f"{full['run_id']}, kept by {by}"
                        f" on {when(full['at'])} ({full['chars']} characters)\n")
            console.out.write(full["text"].rstrip("\n") + "\n")
            console.out.flush()
            return EXIT_OK
    except Refused as exc:
        console.say(str(exc))
        return EXIT_USAGE
    console.say(f"Project folder: {identity.workdir}")
    if not listing["kept"]:
        console.say("No kept replies in this project.")
        return EXIT_OK
    console.say(f"Kept replies, newest first (a run's dispatcher is given at most {limit}):")
    for k in listing["kept"]:
        by = "you" if k["by"] == "user" else "a dispatcher"
        head = (f"- {k['name']}: {k['step']}" + (f" by {k['member']}" if k.get("member") else "")
                + f" in run {k['run_id']}, kept by {by} on {when(k['at'])}")
        if k.get("problem"):
            console.say(f"{head}; cannot be read: {k['problem']}")
            continue
        extra = "; over the limit, not given to the next run" if k["over_limit"] else ""
        console.say(f"{head} ({k['chars']} characters{extra})")
        first = " ".join(k["preview"].split())[:160]
        console.say(f"    {first}" + ("..." if k["chars"] > 160 else ""))
    console.say("Print one in full: crewdesk record --show-kept NAME")
    return EXIT_OK


def cmd_record(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    """What earlier runs in a project did, computed from the run logs now.
    Never writes into the project (a folder without a project id yet is
    matched by its path)."""
    kept_ops = [o for o, on in (("--kept", args.kept), ("--show-kept", args.show_kept is not None),
                                ("--keep", bool(args.keep)),
                                ("--remove-kept", args.remove_kept is not None)) if on]
    if len(kept_ops) > 1 or (kept_ops and (args.all or args.markdown or args.output)):
        console.say("Use one of --kept, --show-kept, --keep and --remove-kept at a time, and "
                    "not with --all, --markdown or --output.")
        return EXIT_USAGE
    if args.replace and not args.keep:
        console.say("--replace goes with --keep.")
        return EXIT_USAGE
    if args.keep and args.project:
        console.say("--keep uses the project of the run it names; leave out --project.")
        return EXIT_USAGE
    folder = os.path.realpath(args.project or os.getcwd())
    if not os.path.isdir(folder):
        console.say(f"No such folder: {folder}")
        return EXIT_USAGE
    full_runs = DEFAULT_RECORD_RUNS
    kept_limit, kept_chars = DEFAULT_KEPT, DEFAULT_KEPT_CHARS
    path = args.settings or settings_path(args.home)
    if os.path.exists(path):
        settings = load_settings(path)
        full_runs = settings.project_record_runs
        kept_limit, kept_chars = settings.project_record_kept, settings.project_record_kept_chars
    logs = runs_dir(args.home)
    identity = identify(folder, create=False)
    if kept_ops:
        return _kept_command(args, console, logs, identity, kept_limit)
    if not (args.markdown or args.output):
        record = build_record(logs, identity, full_runs, all_full=args.all,
                              kept_limit=kept_limit, kept_chars=kept_chars)
        console.say(terminal_text(record, logs))
        return EXIT_OK
    record = build_record(logs, identity, full_runs, all_full=True, kept_limit=kept_limit,
                          kept_chars=kept_chars)
    exported = datetime.now(timezone.utc).isoformat(timespec="seconds")
    text = markdown(record, logs, exported)
    if not args.output:
        console.out.write(text)
        console.out.flush()
        return EXIT_OK
    target = os.path.abspath(args.output)
    if os.path.exists(target) and not args.force:
        console.say(f"{target} already exists; use --force to overwrite it.")
        return EXIT_USAGE
    if not os.path.isdir(os.path.dirname(target)):
        console.say(f"No such folder: {os.path.dirname(target)}")
        return EXIT_USAGE
    tmp = f"{target}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, target)
    count = len(record["runs"]) + len(record["older"])
    console.say(f"Wrote the record of {count} earlier run(s) of {folder} to {target}.")
    for s in record["skipped"]:
        console.say(f"Skipped {s['file']}: {s['reason']}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Steps, diffs, undo and snapshot refs


def _run_state(args, console: Console, run_id: str) -> Optional[RunState]:
    path = _run_file(args, run_id)
    if not os.path.exists(path):
        console.say(f"No run {run_id!r} in {runs_dir(args.home)}")
        return None
    state = replay(read_log(path).records)
    if state.config is None or state.workdir is None:
        console.say(f"Run {run_id} is not a dispatch run; it has no steps to look at.")
        return None
    return state


def cmd_steps(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    state = _run_state(args, console, args.run_id)
    if state is None:
        return EXIT_USAGE
    console.say(f"Steps of run {args.run_id} that may change files (project: {state.workdir}):")
    if not state.operations:
        console.say("  none with snapshots (a step gets snapshots when it may change files; "
                    "runs from older versions of CrewDesk have none)")
        return EXIT_OK
    ws: Optional[GitWorkspace] = GitWorkspace(state.workdir)
    try:
        ws.repo()
    except SnapshotError as exc:
        console.say(f"  (the repository cannot be read, so changes between steps are not shown: "
                    f"{exc})")
        ws = None
    if state.snapshots_removed is not None:
        console.say("  (the snapshots of this run were removed: nothing can be undone or diffed)")
    for line in steps_text(state, ws):
        console.say("  " + line)
    console.say(f"\nSee one step: crewdesk diff {args.run_id} STEP")
    console.say(f"Undo one step alone: crewdesk undo {args.run_id} STEP")
    console.say(f"Go back to before a step: crewdesk undo {args.run_id} STEP --and-later")
    return EXIT_OK


def cmd_diff(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    state = _run_state(args, console, args.run_id)
    if state is None:
        return EXIT_USAGE
    try:
        header, patch = step_diff(state, GitWorkspace(state.workdir), args.step)
    except (UndoError, SnapshotError) as exc:
        console.say(f"crewdesk: {exc}")
        return EXIT_ERROR
    for line in header:
        console.say(line)
    if patch:
        console.say("")
        console.out.write(patch.decode("utf-8", errors="replace"))
        console.out.flush()
    return EXIT_OK


def cmd_undo(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    state = _run_state(args, console, args.run_id)
    if state is None:
        return EXIT_USAGE
    if args.overwrite_other_changes and not args.and_later:
        console.say("--overwrite-other-changes only goes with --and-later; one step alone is "
                    "never undone over other changes.")
        return EXIT_USAGE
    lock = _hold(console, args, args.run_id)
    if lock is None:
        return EXIT_USAGE
    with lock:
        try:
            result = undo(_run_file(args, args.run_id), args.step, and_later=args.and_later,
                          overwrite_other=args.overwrite_other_changes)
        except UndoError as exc:
            console.say(str(exc))
            return EXIT_ERROR
    if result.mode == "alone":
        console.say(f"Undid {result.target} alone ({result.undo_id}).")
    else:
        console.say(f"Went back to before {result.target} ({result.undo_id}); undone: "
                    f"{', '.join(result.undoes) or 'nothing'}.")
    if result.restores:
        console.say(f"Changes back in place: {', '.join(result.restores)}.")
    console.say("Files put back: " + describe_changes(result.changes))
    if result.overwrote:
        console.say("Changes made outside the steps that were overwritten: "
                    + ", ".join(result.overwrote))
    console.say(f"The files as they were before this undo are in snapshot "
                f"{result.safety_snapshot}; to take this undo back: crewdesk undo "
                f"{args.run_id} {result.undo_id}")
    for note in result.notes:
        console.say("Note: " + note)
    return EXIT_OK


class RunNotEnded(Exception):
    """The snapshot refs of a run that has not ended are not removed."""


def not_ended_reason(run_id: str) -> str:
    """Why the snapshot refs of a run that has not ended are kept; the same
    words on the command line and in the local server."""
    return (f"Run {run_id} has not ended, so its snapshot refs were not removed: the engine "
            "still takes snapshots of the run's next steps, and removing the refs now would stop "
            "it. Remove them once the run has ended (finished or stopped).")


def _how_to_end(run_id: str, state: RunState) -> str:
    return (f"To end it now without going on: crewdesk stop {run_id} (or end it on its page in "
            "crewdesk serve).")


def remove_snapshots(ws: GitWorkspace, refs: Sequence[Tuple[str, str]],
                     log_file: Optional[str]) -> None:
    """Remove a run's snapshot refs (``snapshots RUN_ID --remove``) and, when
    the run's log is given, record that in it. The caller holds the run.
    Shared by the command and the local server.

    Raises RunNotEnded, changing nothing, when the log is that of a dispatch
    run that has not ended: the engine would go on taking snapshots, and a
    snapshot recorded after the removal makes the log unreadable."""
    if log_file is not None:
        state = replay(read_log(log_file).records)
        if state.config is not None and state.end is None:
            raise RunNotEnded(not_ended_reason(state.run_id or "?") + " "
                              + _how_to_end(state.run_id or "?", state))
    names = [name for name, _ in refs]
    ws.remove_refs(names)
    if log_file is not None:
        EventLog.open(log_file).append(RecordType.SNAPSHOTS_REMOVED, Source.USER,
                                       {"refs": names})


def cmd_snapshots(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    state: Optional[RunState] = None
    if args.run_id:
        check_id(args.run_id, "run id")
        if os.path.exists(_run_file(args, args.run_id)):
            state = replay(read_log(_run_file(args, args.run_id)).records)
    folder = args.project or (state.workdir if state is not None else None) or os.getcwd()
    folder = os.path.realpath(folder)
    ws = GitWorkspace(folder)
    try:
        refs = ws.list_refs(args.run_id or None)
    except SnapshotError as exc:
        console.say(f"crewdesk: {exc}")
        return EXIT_ERROR
    if args.remove:
        if not args.run_id:
            console.say("Name the run whose snapshots to remove: crewdesk snapshots RUN_ID "
                        "--remove")
            return EXIT_USAGE
        if not refs:
            console.say(f"Run {args.run_id} has no snapshot refs in {folder}.")
            return EXIT_OK
        lock = _hold(console, args, args.run_id)
        if lock is None:
            return EXIT_USAGE
        log_file = (_run_file(args, args.run_id)
                    if state is not None and state.config is not None else None)
        with lock:
            if log_file is not None:
                # Read again now that the run is held: it may have moved on.
                current = replay(read_log(log_file).records)
                if current.end is None:
                    console.say(not_ended_reason(args.run_id))
                    console.say(_how_to_end(args.run_id, current))
                    return EXIT_ERROR
            console.say(f"This removes the {len(refs)} snapshot ref(s) of run {args.run_id} from "
                        f"{folder}. Afterwards none of its steps can be undone or shown, and git "
                        "may delete the stored files at its next garbage collection.")
            if not args.yes:
                raw = console.ask("Remove them? [y/N] ")
                if raw is None or raw.strip().lower() not in ("y", "yes"):
                    console.say("Nothing was removed.")
                    return EXIT_STOPPED
            try:
                remove_snapshots(ws, refs, log_file)
            except (SnapshotError, GitError, RunNotEnded) as exc:
                console.say(f"crewdesk: {exc}")
                return EXIT_ERROR
        console.say(f"Removed {len(refs)} snapshot ref(s).")
        return EXIT_OK
    if not refs:
        which = f"of run {args.run_id} " if args.run_id else ""
        console.say(f"No CrewDesk snapshot refs {which}in {folder}.")
        return EXIT_OK
    by_run = {}
    for name, oid in refs:
        run = name[len("refs/crewdesk/"):].split("/", 1)[0]
        by_run.setdefault(run, []).append((name, oid))
    for run, items in sorted(by_run.items()):
        known = os.path.exists(_run_file(args, run))
        console.say(f"Run {run}: {len(items)} snapshot ref(s)"
                    + ("" if known else f" (no log of this run in {runs_dir(args.home)})"))
        if args.run_id:
            for name, oid in items:
                console.say(f"  {name}  {oid}")
    console.say("They are refs in the repository: git for-each-ref refs/crewdesk/ lists them, "
                "git gc keeps what they point to, and git push --mirror would push them (a "
                "normal push does not). Remove a run's with: crewdesk snapshots RUN_ID --remove")
    return EXIT_OK


def cmd_serve(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    from crewdesk import server

    try:
        return server.serve(args.home, args.settings or settings_path(args.home), args.port,
                            browser=not args.no_browser, out=console.out,
                            adapter_factory=factory)
    except server.ServeError as exc:
        console.say(f"crewdesk: {exc}")
        return EXIT_ERROR


def cmd_install_shortcut(args, console: Console, factory: Optional[AdapterFactory]) -> int:
    from crewdesk import shortcut

    try:
        shortcut.install_shortcut(console.out, port=args.port, dry_run=args.dry_run)
    except shortcut.ShortcutError as exc:
        console.say(f"crewdesk: {exc}")
        return EXIT_ERROR
    return EXIT_OK


COMMANDS = {
    "init": cmd_init,
    "check": cmd_check,
    "run": cmd_run,
    "resume": cmd_resume,
    "stop": cmd_stop,
    "runs": cmd_runs,
    "show": cmd_show,
    "record": cmd_record,
    "steps": cmd_steps,
    "diff": cmd_diff,
    "undo": cmd_undo,
    "snapshots": cmd_snapshots,
    "serve": cmd_serve,
    "install-shortcut": cmd_install_shortcut,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="crewdesk", description=(
        "Several AI coding tools in one group: an AI dispatcher hands out the work, guard "
        "rules in code keep it in bounds, and the user's decisions stay the user's."))
    parser.add_argument("--home", help="data folder (default: $CREWDESK_HOME or ~/.crewdesk)")
    parser.add_argument("--settings", help="settings file (default: <home>/settings.json)")
    parser.add_argument("--version", action="version", version=f"crewdesk {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="write a settings file to edit")
    p.add_argument("--force", action="store_true", help="overwrite an existing file")
    sub.add_parser("check", help="check that each member's tool is installed and signed in")
    p = sub.add_parser("run", help="run a task")
    p.add_argument("task", nargs="+", help="what to do (\"-\" reads it from stdin)")
    p.add_argument("--project", help="project folder (default: the current folder)")
    p.add_argument("--dispatcher", help="member id of the dispatcher for this run")
    p.add_argument("--review", action="store_true",
                   help="require an independent review step before finishing")
    p.add_argument("--reviewer", metavar="MEMBER",
                   help="require MEMBER to finish a review step before finishing")
    p.add_argument("-y", "--yes", action="store_true",
                   help="no effect, kept so older commands still work: a run starts without "
                        "asking anyway (it never answers the offer to run git init)")
    p.add_argument("-v", "--verbose", action="store_true", help="show members' progress steps")
    p = sub.add_parser("resume", help="continue a paused or interrupted run")
    p.add_argument("run_id")
    p.add_argument("-v", "--verbose", action="store_true", help="show members' progress steps")
    p = sub.add_parser("stop", help="end a waiting or interrupted run without going on with it")
    p.add_argument("run_id")
    sub.add_parser("runs", help="list runs")
    p = sub.add_parser("show", help="print a run's log")
    p.add_argument("run_id")
    p.add_argument("-v", "--verbose", action="store_true", help="include progress steps")
    p = sub.add_parser("record", help="show what earlier runs in a project did")
    p.add_argument("--project", help="project folder (default: the current folder)")
    p.add_argument("--all", action="store_true",
                   help="show every run in full (default: like the dispatcher, the most recent "
                        "ones in full and older ones one line each)")
    p.add_argument("--markdown", action="store_true",
                   help="print the record as Markdown, every run in full")
    p.add_argument("-o", "--output", metavar="FILE",
                   help="write the Markdown to FILE instead of printing it")
    p.add_argument("--force", action="store_true", help="overwrite FILE if it exists")
    p.add_argument("--kept", action="store_true",
                   help="list the project's kept replies (members' replies kept under a name "
                        "for later runs)")
    p.add_argument("--show-kept", metavar="NAME", help="print the kept reply NAME in full")
    p.add_argument("--keep", nargs=3, metavar=("RUN_ID", "STEP", "NAME"),
                   help="keep the reply of STEP (such as a3) in run RUN_ID under NAME, for "
                        "later runs of that run's project")
    p.add_argument("--replace", action="store_true",
                   help="with --keep: replace another reply kept under NAME")
    p.add_argument("--remove-kept", metavar="NAME",
                   help="stop keeping the reply kept as NAME, whoever kept it")
    p = sub.add_parser("steps", help="list the steps of a run that may change files")
    p.add_argument("run_id")
    p = sub.add_parser("diff", help="show what one step changed")
    p.add_argument("run_id")
    p.add_argument("step", help="a step like a3, or an undo like u1")
    p = sub.add_parser("undo", help="undo one step alone, or go back to before it")
    p.add_argument("run_id")
    p.add_argument("step", help="a step like a3, or an undo like u1")
    p.add_argument("--and-later", action="store_true",
                   help="go back to before STEP: undo it and every later step")
    p.add_argument("--overwrite-other-changes", action="store_true",
                   help="with --and-later: also put back files that were changed outside the "
                        "steps since (by you or another program); what they hold now stays in "
                        "the undo's safety snapshot")
    p = sub.add_parser("snapshots", help="list or remove the snapshot refs of runs")
    p.add_argument("run_id", nargs="?")
    p.add_argument("--project", help="project folder (default: the run's folder, else the "
                                     "current folder)")
    p.add_argument("--remove", action="store_true", help="remove the run's snapshot refs")
    p.add_argument("-y", "--yes", action="store_true", help="remove without asking")
    p = sub.add_parser("serve", help="run the local web page (only this computer can connect)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT,
                   help=f"port on 127.0.0.1 (default {DEFAULT_PORT}); a port in use is an error")
    p.add_argument("--no-browser", action="store_true",
                   help="only print the address; do not try to open a browser")
    p = sub.add_parser("install-shortcut",
                       help="in WSL: put a CrewDesk launcher on the Windows desktop")
    p.add_argument("--port", type=int, default=DEFAULT_PORT,
                   help=f"the port the launcher uses (default {DEFAULT_PORT})")
    p.add_argument("--dry-run", action="store_true",
                   help="print what would be done; write nothing")
    return parser


def main(argv: Optional[List[str]] = None, *, out: Optional[TextIO] = None,
         input_fn: Optional[InputFn] = None,
         adapter_factory: Optional[AdapterFactory] = None) -> int:
    """Entry point. Tests pass ``out``, ``input_fn`` and ``adapter_factory``."""
    if out is None:
        out = sys.stdout
        if hasattr(out, "reconfigure"):
            out.reconfigure(errors="replace")  # type: ignore[union-attr]
    args = build_parser().parse_args(argv)
    args.home = os.path.abspath(args.home) if args.home else data_home()
    console = Console(out, input_fn or input, verbose=getattr(args, "verbose", False))
    try:
        return COMMANDS[args.command](args, console, adapter_factory)
    except (SettingsError, EngineError, LogError, SnapshotError) as exc:
        console.say(f"crewdesk: {exc}")
        return EXIT_USAGE if isinstance(exc, SettingsError) else EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
