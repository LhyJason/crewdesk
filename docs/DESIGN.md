# CrewDesk design

[中文](DESIGN-zh.md)

This document describes the architecture of CrewDesk 0.1.0 and the trade-offs behind it: how each part works and why. For installation and everyday use see the [README](../README.md); for measured details of each command-line tool see [CLI-NOTES.md](CLI-NOTES.md); for common problems see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

How verification is marked: **measured** means run against the real tool or a real model; **documented** means based only on official documentation or `--help`; **inferred** means derived from other results without its own test; **not verified** means not tried. Behaviour without a mark is covered by offline unit tests (the tests use fake command-line tools, cost nothing and use no network).

English names from the code (levels, guards, record types, API paths, settings keys) are used as they are.

## 0. Basic choices

| Topic | Choice |
|---|---|
| Users | Developers who already have the vendors' official coding CLIs installed and signed in |
| Form | A local web app started with one command, plus a plain command-line mode. No desktop installer |
| Stack | Python 3.10 or later, standard library only at run time |
| Flow | Led by an AI dispatcher that decides who does what next; boundaries are kept by guard rules in code |
| Members that call an API directly | Chat only; they do not read or write files |
| License | MIT |
| Orca | The engine is independent; Orca is only an optional shell, see section 17 |

## 1. Goals and non-goals

**Goals**

1. Put the AIs a user already has (subscription sign-ins and API keys mixed) into one group, and let a dispatcher divide a task by what each is good at.
2. Decisions that belong to the user are always made by the user; an AI never fills them in with defaults.
3. Every member that changes files or runs commands does so inside clear permission boundaries, and every step can be looked at and undone.
4. Spending is visible and can be capped.

**Non-goals (not in 0.1.0)**

- Several members changing the same project at the same time (parallel writes).
- Cloud hosting, multi-user collaboration, accounts.
- Desktop installers, code signing, automatic updates.
- File access for members that call an API directly.
- Replacing the vendors' tools: CrewDesk only dispatches; it does not implement a coding agent of its own.

## 2. Stack and form

| Layer | Choice | Why |
|---|---|---|
| Core engine | Pure Python package, standard library only | One command installs it, no dependency conflicts; one person can maintain it |
| Server | The standard library's HTTP server, listening on 127.0.0.1 only | The page and the engine exchange only events and commands |
| Interface | A plain web page that needs no build step (HTML, JS, CSS) | Get the core solid first; switch to a framework when the page becomes hard to grow, without touching the backend |
| Command-line mode | The same engine without the page | Developers can stay in the terminal, and it is easy to script |
| Storage | Append-only JSONL files | No dependencies; one event log per run |
| Keys | Read from environment variables only; the settings hold only the variable's name | CrewDesk stores no key of its own |

Why not a desktop app: the users already have to install and sign in to each vendor's CLI, so typing one more command is no obstacle; packaging, signing on two platforms and automatic updates would cost a lot and give these users little.

Room left: the engine does not depend on the interface, which talks to it only through events and commands. Another shell can replace the page later.

## 3. Overall structure

```
  Browser page                         Terminal
  timeline · plan · waiting on you     command-line mode
  changes and undo · cost · team and settings
        ▲  local HTTP (event stream and commands, never keys)  ▲
        └───────────────────┬──────────────────────────────┘
                            ▼
  Core engine (pure Python, standard library only)
   dispatch loop ─▶ guard rules ─▶ executor ─▶ event log
      ▲                              │
      │ dispatch decision (JSON)     ▼
   dispatcher member            adapter interface
                    ┌───────────────┴──────────────┐
               CLI adapters                   API adapter
       claude · agy · dsh · codex     OpenAI-compatible (chat only)
                    ▼                              ▼
   official CLIs installed and signed in    vendors' APIs
   on the user's machine (unmodified)       (the user's own keys)
```

Repository layout:

```
crewdesk/
  engine/        dispatch loop (loop), guards (guards), decision parsing (decision),
                 prompts (prompts), executor (executor), event log (log),
                 project record (project), kept replies (kept),
                 message box (messages), debates, races and splits (modes),
                 running git safely (gitsafe), workspace snapshots (workspace),
                 looking at and undoing steps (undo), holding a run (runlock)
  adapters/      one adapter per tool; box.py is the bubblewrap box,
                 proc.py the shared child-process and network-error code
  protocol.py    events, dispatch decisions, log records, a run's configuration
                 (shared by the interface and the engine)
  settings.py    the settings file, the data folder, the crewdesk init template
  defaults.py    the default roles and playbook
  groups.py      folders and run names in the page's runs list (groups.json)
  cli.py         command-line mode (crewdesk / python -m crewdesk)
  server.py      the local HTTP server: JSON API, event stream, runs driven in
                 background threads
  shortcut.py    crewdesk install-shortcut: put the launcher on the Windows desktop
  web/           the page: index.html, app.js, logic.js, i18n.js, style.css
  windows/       the Windows launcher (crewdesk-launcher.ps1, crewdesk-wsl.sh)
scripts/         smoke scripts for real tools, the Windows entry used from a source tree
tests/           unit tests; fake_clis/ holds fake CLIs and a scripted fake dispatcher
docs/
```

The page and the command line use the same engine: the server drives runs in its own process the same way (the same `Engine`, the same run lock, the same guards and pauses), and the page only hands it the user's choices. The checks before a run starts (is the folder a git repository, may `git init` run, can the repository hold snapshots) are functions shared by both.

## 4. Core concepts

**Member**: an AI that can be given work.

```jsonc
{
  "id": "claude",
  "name": "Claude",
  "adapter": "claude-cli",
  "model": "sonnet",             // optional; an assignment may override it
  "effort": "high",              // optional
  "ceiling": "read",             // permission ceiling set by the user; nobody can exceed it
  "billing": "subscription",     // subscription | api. Subscription members count as 0 in USD budgets
  "vendor": "anthropic",         // optional: the model's vendor, for "reviewer from another vendor" and the
                                 // member list the dispatcher sees; unset, the adapter's default is used
                                 // (built-in CLI adapters have one, openai-compatible has none)
  "budget": { "usd": 5, "tokens": 2000000 },   // optional: this member's cost and token limits per run
  "price": { "input_per_mtok": 3, "output_per_mtok": 15 },  // optional: used to estimate cost for a member
                                 // billed by use whose tool reports none; "cached_input_per_mtok" and
                                 // "cache_write_per_mtok" may be added, else input_per_mtok is used
  "strengths": "architecture, code review, long-context reasoning"   // what the dispatcher is told
}
```

Which member is the dispatcher is chosen in the settings (`dispatcher`) or for one run with `--dispatcher`; there is no default. The model and effort of the dispatcher's own turns (reading the record, deciding) can be set apart (`dispatcher_model`, `dispatcher_effort`); unset, they are the member's `model` and `effort`. When the dispatcher's member is given work as a member, it uses the member's settings or the model the dispatcher chose for that step.

**Run**: one request from the user, from start to end.

**Assignment**: one step of work the dispatcher gives to a member, with a brief, a role, and that step's level and model. Model, effort and level are set **per assignment**, so one member can work differently in different steps.

**Roles**: an editable library of prompts (plan, critique, write, test, review, document…). The dispatcher names one when it assigns work, or writes its own brief. Each role has an id, a prompt, aliases, and a `checks` flag: roles with it (by default test and review) count as "reviewing or testing changes", which the writer/reviewer guard and the finish check rely on.

**Playbook**: plain-language guidance for the dispatcher, such as "agree a plan with the user first, then write, then test, then have a model from another vendor review". It is advice, not a hard rule; hard rules are the guards' job.

## 5. The dispatch loop

The dispatcher is an ordinary member given the role of project manager. In the turns where it decides, it can only talk and look; it can never change files. When it is given work as a member, it uses the `ceiling` the user set for it, like any other member; but when the dispatcher gives file-changing work to itself, the run stops for the user to allow it (section 6, `self_assign`).

```
the user states a task
   └▶ the dispatcher sees: the task, the members (strengths, ceilings, billing, budget left), the record so far
        └▶ the dispatcher outputs a dispatch decision
             └▶ the guard rules check it (sent back to the dispatcher with the reason, or the run waits for the user)
                  ├▶ assign   → the executor runs the member → the result goes into the record → back to the dispatcher
                  ├▶ ask_user → pause until the user answers → back to the dispatcher
                  └▶ finish   → report to the user; the run ends
```

**The decision format**: the dispatcher ends its reply with a JSON object. No vendor's "tool calling" is needed, so any model can be the dispatcher.

```jsonc
{
  "say": "The plan is agreed; agy implements it now.",   // one line shown to the user
  "action": "assign",                                    // assign | ask_user | finish
  "to": "agy",
  "role": "write",
  "brief": "Implement wordcount.py and its tests from the spec above…",
  "level": "run",                                        // chat | read | edit | run, within the member's ceiling
  "model": "some-model-name",                            // optional
  "attach": ["a2"],                                      // optional: give the member earlier steps' complete replies
  "covers": ["a7", "a14"],                               // optional, reviews and tests only: which steps' changes this checks
  "part": 2,                                             // optional, approved splits only: which part this is
  "plan": ["implement", "dsh tests", "claude reviews"],  // the dispatcher's plan, shown on the page
  "keep": [{ "step": "a2", "name": "spec" }]             // optional, any of the three actions: keep a step's reply for later runs
}
```

`attach` may also name `"kept:spec"`, which attaches the complete reply kept under that name (section 18).

`ask_user` carries questions, several at once if needed, each with its own options and reason:

```jsonc
{
  "action": "ask_user",
  "say": "Three things to settle before starting.",
  "questions": [
    { "question": "Error messages in English or Chinese?", "options": ["English", "Chinese"], "why": "argparse's own errors are English" },
    { "question": "What is the program called?", "options": ["wc.py", "wordcount.py"] },
    { "question": "What should an empty file print?", "why": "this is the program's behaviour, the user's call" }   // no options: the user writes the answer
  ]
}
```

A single question may also be written at the top level, without the list:

```jsonc
{ "action": "ask_user", "question": "Error messages in English or Chinese?", "options": ["English", "Chinese"], "why": "argparse's own errors are English" }
```

The two forms cannot be mixed (`question` and `questions` together, or `questions` next to a top-level `options` / `why`, are malformed). `questions` cannot be empty, the same question cannot appear twice, and there are at most 10; more is malformed and the dispatcher retries; extra questions are never cut off. The engine records a one-question decision in the top-level form and several in the list form.

What the user sees in command-line mode: the run stops once, says how many questions the dispatcher asks, then lists them, each with its number, reason and options:

```
>>> The run needs you (question): the dispatcher asks 3 questions (q1, q2, q3). Answer each one, or leave some for later.

  Question q1 (1 of 3): Error messages in English or Chinese?
  Why you: argparse's own errors are English
    1. English
    2. Chinese
  Your answer (a number picks an option; empty = answer later; /stop ends the run): 1
```

A number picks that option, or the user writes an answer; empty leaves it for later; `/stop` ends the run (answers already given are kept). Afterwards the user may add a note for the dispatcher.

When a decision is malformed, the engine lets the dispatcher retry once; if it fails again, the run pauses for the user instead of guessing.

Details:

- **How a decision is read**: the last JSON object at the end of the reply, optionally in a ```json code block, with no text after it. Unknown fields and optional fields written as empty strings are malformed. On a retry the dispatcher sees the exact reason.
- **What the dispatcher sees**: every turn is a new session whose prompt is rebuilt entirely from the event log (team, roles, playbook, the rules the engine enforces, the project record, the whole record so far, open questions, changes not yet reviewed). So after a resume the dispatcher sees exactly what it would have seen without the interruption.
- **What a member sees**: every assignment is a new session. Besides the dispatcher's brief, it gets the role prompt, the user's original request, all of the user's answers, open questions, and what the user wrote during the run. The user's decisions reach members directly, not only through the dispatcher's retelling. Members do not see each other's replies, so there is "attach": the dispatcher names earlier assignments in `attach` (e.g. `["a2", "a5"]`) and the engine puts their final replies into the brief complete and word for word, in the order given, each labelled with its step, author and role, never shortened. Only assignments a member finished with a reply can be attached, each once, at most `guards.max_attach_chars` in all (default 60000 characters); otherwise the whole decision goes back to the dispatcher with the reason, never silently cut. Every member result the dispatcher sees carries its assignment id, and a shortened one says that attaching it gives the member the full text.
- **Naming the steps a check covers** (`covers`): a review or test assignment may name the steps whose changes it checks, e.g. `["a7", "a14"]`. Then the checking member only needs not to be the author of those steps (the "different vendor" setting still applies), and the check counts for those steps only. Without it, a check counts for every change before it, so the checking member must not have made any change not yet checked. Only steps that still count as changes in this run can be named: existing, a member's file-changing assignment, finished, not undone, not "no change"; each once. Naming steps in an assignment whose role is not a review or test is refused too. The `writer_reviewer` guard refuses mistakes and lists the changes that can be named. A copy put back after a race is named by that racer's assignment id (e.g. `a3`); naming the undo that put it back (e.g. `u3`) is refused with the right id. The member's brief gets a section "changes for you to check" listing each step and its files, and saying that other changes, its own included, are not its to approve this time, though it may run all the tests.
- **Keeping replies** (`keep`): `assign`, `ask_user` and `finish` may carry `keep`, listing steps to keep and their names. Rules and effects: section 18, "Step 2".
- **The steps a report relies on** (`checks` in `finish`): a `finish` may list the review and test steps its report relies on, e.g. `"checks": ["a9", "a4"]`. Only `finish` takes it; on `assign` or `ask_user` it is malformed. Each step must be a finished review or test (a role marked `[checks]`), either assigned by the dispatcher or sent directly by the user with `@name` and a `[checks]` role; otherwise the `report_check` guard sends the finish back with the reason (the step does not exist, it was one of the dispatcher's own turns, it failed and why, it was a step of a debate, race or split, or it was an `@name` assignment without a `[checks]` role). The prompt tells the dispatcher: a review the user asks for is an assignment of its own with the role `review`, to the member the user named; if the user named the dispatcher's own tool, it is assigned to the dispatcher's own member at level read (reading files in its own deciding turn is not a review); if the member named cannot do it, the dispatcher asks the user instead of choosing someone else; when the user asks for a review without naming who does it, the dispatcher picks a member that can review and did not make the change itself, without asking the user; a review comes after the changes it reviews are done, and if files change after a review, another review is due before finishing; the report names only members whose steps actually reviewed or tested, and says so plainly when a review failed or the user did not agree to it.
- **The facts under the report**: when a run ends, the engine records every review and test step of the run as the log has it (`checks`: step, member id and name, role, `ok` or `error`, which changes it checked, and for a failed one why; a step cut off when the server shut down or crashed, and recorded as failed when the run resumed, counts as failed). When the run has changes and a review or test step checked none of them (for example, it came before all of them), that step says "checked none of the changes" (`checked_nothing`); a run without changes does not say it. When a finished review or test step had no `attach` and no observed file-read or non-metadata tool activity (only adapter startup/status/cleanup `StepEvent`s or none, and no `files`), it sets `no_tool_activity: true` ("no file-read or tool activity observed", purely factual and never blocking). A failure's reason is made one line before it is cut to 300 characters, so a multi-line error does not break the command line, the project record or its Markdown export. Manual stops (`Engine.stop()`, or choosing "stop" at a pause) and older stopped logs also expose these facts via `end_checks`. The page shows them under the report and on the end of the timeline, one line each, e.g. "a9 Review · Codex (codex) · checks a5 · finished"; the command line prints them too, and the project record keeps them next to the report. A run without any review or test step gets nothing added.
- **`ask_user`**: the run pauses once for all questions of one decision. The user can answer them one by one or leave some for later; each question has its own id (`q1`, `q2`…, numbered across decisions) and its own recorded answer. While any question is open, the dispatcher may still assign read-only work, but every file-changing assignment is stopped by a guard that lists only the open questions. In members' briefs the answered ones are listed under "decisions the user has made" and the open ones under "questions the user has not answered yet".
- **No model confirmation before a run**: `crewdesk run` first shows the request as it will be recorded and the model, effort and ceiling the dispatcher (as its own item) and each member will use ("tool default" where unset, with the settings key each value comes from), then starts at once without asking. `-y/--yes` is still accepted and does nothing. The only question before a run is whether to run `git init` when the folder is not a git repository (section 9). The page's `POST /api/runs` also starts at once. To use other models, change the settings. `resume` does not list them again, since the configuration is in the log.
- **A refused decision**: the guard's reason goes into the record, and the dispatcher decides again on its next turn.
- **What the user can do at a pause**: approve (the held decision goes ahead), send it back (it is dropped and the dispatcher decides again), raise a limit, have the dispatcher retry, end the run; each time with an optional note for the dispatcher.
- **Messages during a run**: messages sent from the run's message box are recorded as `user_message`. A normal message interrupts nothing: the dispatcher sees it on its next turn under "Messages from the user" and "New messages since your last decision" (without messages these sections do not appear); every member brief after it also includes what the user wrote. If a message arrives after the dispatcher's turn started and the dispatcher decides to finish in that turn, the finish is refused (`finish_check`) so it reads the message first. An "@name" message is assigned by the engine straight to that member, without the dispatcher; it waits in a queue that is checked before each next step. Details in section 19.
- **Debates, races and splits**: these messages wait in the queue too, until there is no pause and no other mode in progress. Debates and races are assigned by the engine in fixed steps (each step still passes the guards); in a split the dispatcher first proposes how to split (a turn of its own), and after the user approves, it assigns the parts one by one (with `"part": n`; the `split` guard checks that the part was approved for that member and is not done). Details in section 19.

## 6. Guard rules (enforced by the engine; no AI can change them)

This is the most important part of the design: the dispatcher is flexible, so the boundaries have to be kept by code, not by prompts.

Every time a rule fires, a `guard` record (source `guard`) is written with the rule's name, the outcome and the reason; the page shows which rule and why. What the dispatcher can fix itself is sent back to it; what only the user can allow pauses the run for the user's choice. The rules cannot be switched off; only their settings (`guards` in `settings.json`) can be changed.

| Rule | Name in the log | What it checks | Outcome | Settings |
|---|---|---|---|---|
| Level ceiling | `level_ceiling` | An assignment's level is within the member's `ceiling` and is a level the adapter enforces on this platform; the dispatcher's own deciding turns are at most read | Sent back | the member's `ceiling` |
| The dispatcher cannot approve itself | `self_assign` | When the dispatcher gives file-changing work (`edit`, `run`) to its own member, only the user can allow it | Pause: approve (this once), approve for this run (`approve_run`), back, stop | none; cannot be turned off |
| User approval before the first write | `write_approval` | Before the run's first file-changing assignment, the user approves once | Pause | `write_approval`: `first` (default), `every`, `off` |
| The user's decisions are the user's | `unanswered_question` | No file-changing assignment while an `ask_user` question is open | Pause and ask the open questions again; then back to the dispatcher | none |
| Writer and reviewer differ | `writer_reviewer` | The member reviewing or testing a change is not the one who made it; optionally from another vendor. Wrong `covers` is refused here too | Sent back | `different_vendor_review` (default false) |
| One writer at a time | `one_writer` | Only one file-changing assignment at a time | Sent back | none |
| Budget | `budget` | Step limit, total cost limit, each member's cost and token limits (checked between turns and mid-turn on each `usage` event) | Pause (or abort the running turn when hit mid-stream); the user can raise the limit | `max_steps` (default 20), `max_total_usd` (default unset); the member's `budget` |
| Anti-loop | `anti_loop` | The same assignment again and again, the dispatcher's decisions refused too many times in a row, too many dispatcher turns | Pause | `identical_assignments` (default 2), `max_rejections_in_a_row` (default 3), `max_dispatcher_turns` (default 40) |
| Per-turn timeouts and step caps | (executor / adapter) | Per-turn wall-clock timeout and internal `StepEvent` count, separate for dispatcher turns (`dispatch`) and member work turns (`work`). Member coding is not affected by the dispatcher timeout | Abort the turn and stop the child process (`dispatcher_error` pause for dispatcher turns; error result for work turns) | `dispatcher_timeout_seconds` (default 300), `work_timeout_seconds` (default 3600), `max_dispatcher_turn_steps` (default 30), `max_work_turn_steps` (default 150); `null` disables each cap |
| Finish check | `finish_check` | Before the dispatcher finishes: changes nobody reviewed or tested, messages from the user it has not seen, split parts not done | Pause by default (the user can finish anyway); with `warn` only a warning is recorded | `finish_check`: `ask` (default), `warn` |
| The report and its reviews | `report_check` | Before the dispatcher finishes: the steps in `checks` are finished reviews or tests (dispatcher-assigned, or direct `@name` with a `[checks]` role); a structured review requirement (`run_started.review`) was completed by the requested member (or any independent member) after the last change | Wrong `checks`: sent back. Missing required review (or done only before a change / by another member): sent back the first time, then merged with any `finish_check` problems into a single pause (or warning with `warn`) | follows `finish_check` |

A few helper checks: `decision_format` (malformed; one retry, then a pause), `unknown_member` (no such member, or the member has no usable adapter; sent back), `attach` (an attached step or kept reply does not exist, cannot be attached, or is over the limit; sent back), `keep` (an invalid `keep` sends the whole decision back unrecorded), `split` (a wrong split part; sent back). Every send-back counts towards `max_rejections_in_a_row`.

**The order of the checks** is part of the rules: first what the dispatcher can fix (member, level, writer, writer/reviewer, attachments, split part), then the limits only the user can lift (open questions, budget, loops), and the two approvals last: first the dispatcher assigning itself (`self_assign`), then the first-write approval. So the user only ever approves an assignment that passed every other rule.

**Details of `self_assign`**: it fires only when the dispatcher's decision gives its own member work above read. Read-only work for itself, and work the user assigned (an "@name" message, the steps of a debate, race or split the user started), never trigger it. Approving also approves this step's write, so the user is not asked twice in a row with `write_approval`. "Approve for this run" is recorded only in this run's log (that `user_reply`), computed again on replay, and not carried to other runs; nothing the dispatcher outputs can set it. When the user chooses "back", the dispatcher's next record shows a clear note: the user does not want it to give file-changing work to itself; give the work to another member or handle it read-only, and do not ask the user about it. A split part approved for its member does not trigger it (section 19).

**Details of `report_check`**: it runs in the finish check right after the unseen-message check. First `checks` (sent back on any wrong step). Then the structured review requirement recorded on `run_started.review` (`true` for any independent member, or a member id string; keyword guessing on free text has been removed): when enabled and a `review` role marked `[checks]` exists, if no matching member has finished a `review` step (or alias) after the last change that still counts, the finish goes back to the dispatcher once with the reason. When a specific member is required, reviews by other members do not satisfy it and the reason says who is still missing. On the next finish in the same run, if `report_check` fires alongside `finish_check` problems (unchecked writes, open questions, or unfinished split parts), both are **merged into one** `report_check` pause or warning listing every problem; approving that pause waives both `report_check` and the held decision's `finish_check` (no second pause; choosing "back" keeps `finish_check` active for later finishes). Without `run_started.review`, plain text containing "review" or "审查" never triggers false-positive pauses, and when the dispatcher leaves `checks` out nothing extra is added.

**What counts as a change**: every `edit` / `run` assignment counts as a change until a later review or test assignment finished by another member covers it (only the named steps when `covers` is used), or the user undoes it (section 9). An assignment whose before and after snapshots are identical (same files, and git's branch and commits unchanged) is not a change: it does not block writer/reviewer, the finish check does not list it, and its member may still review or test other changes. An assignment without both snapshots (none taken, or one failed) still counts as a change. The copies a race put back to the start do not count; the copy picked and put back counts as that racer's change.

After writer/reviewer or the finish check has refused the dispatcher over unreviewed changes, its prompt gains a section listing, for each unchecked change, who may still check it (e.g. "agy may check a4, a6 (by dsh); dsh may check a2 (by agy)"), with a hint that `covers` can split the checks; when nobody can check, the final report must say which changes nobody checked. So when two members both changed files, one can test the other's steps and the other (or a read-only member) can check the first one's, and once both are checked the finish check lets the run end.

The files the dispatcher sees as changed come from the snapshots when there are any, else from what the member reported.

**Cost**: USD counts only for members billed by use (`billing: api`): the tool's reported cost when it reports one; else an estimate from the member's `price`; with no `price` the cost is "unknown", and with a USD budget set the run pauses for the user. Subscription members count as 0 in USD budgets; steps, tokens and dispatcher turns are counted as usual.

Trade-offs:

- "The user's decisions are the user's" comes from early use: when a plan contained open questions, another tool started work as soon as "go ahead" was pressed and filled the open questions with the AI's own defaults.
- "Approval before the first write" is on by default because the first change to files is the moment a user most wants to see; later writes are backed by undo.
- The finish check pauses but does not forbid finishing, because sometimes the user really does want to skip review; but that should be the user's explicit choice.

## 7. The adapter interface

Each adapter answers three questions and offers one method to run a turn.

```python
class Adapter:
    id: str
    kind: str                      # "cli" | "api"

    def detect(self) -> Detected: ...          # installed? signed in? version
    def login_hint(self) -> dict | None: ...   # how to sign in, shown when signed out (never run)
    def capabilities(self, platform) -> Capabilities:
        """levels:  the levels it can really enforce on this system
           efforts: the reasoning efforts it accepts
           models:  a model list (live where possible); models_source / models_reason say where from
           notes:   e.g. "commands can reach the network at this level"
           limits:  what the member cannot do at those levels (Limits, below)"""
    def run(self, turn: Turn) -> Iterator[AgentEvent]: ...

# kinds of AgentEvent
#   session  a session id, for resuming
#   text     reply text as it streams
#   step     one line of live progress, e.g. "reading a.py"
#   file     a file it changed
#   usage    input, output and cache tokens, and the cost when known
#   model    the model the tool reports it used
#   error    categorised as auth / quota / denied / network / other
#   final    the final reply
```

**Principle: an adapter declares only the levels it was measured to enforce.** A level it cannot enforce is not offered; it is never replaced by a prompt saying "please don't change files". Asking for an undeclared level is an error (`UnsupportedLevel`), never a silent downgrade.

**Limits (`Limits`)**: `Capabilities.limits` lists four things the user does not normally see but that matter for who does what. `GET /api/models` passes them on unchanged in each adapter's entry (`"limits"`); `null` means not verified.

| Adapter | Commands at run reach the network (`run_network`) | Commands at run write `.git` (`run_writes_git`) | An action needing approval ends the headless turn (`approval_ends_turn`) | Where cost comes from (`cost`) |
|---|---|---|---|---|
| claude-cli | No (measured; the sandbox blocks it) | Yes (measured) | No: `--permission-prompts none` refuses only that action and the turn goes on (measured) | `tool`: the tool reports it (an estimate under a subscription) |
| agy-cli | No (measured) | No (measured; `.git` read-only) | Yes (measured; the turn ends at once without a reply) | `none`: tokens only |
| dsh-cli | Yes (measured) | No (measured; read-only in the box) | No: `--approval-policy never` fails that one tool call and the turn goes on | `estimate`: from the prices in the settings |
| codex-cli | No (measured) | No (measured; read-only in the box) | No (inferred from the help text on `approval_policy="never"` and from the measured runs, where blocked actions never ended a turn early; not tested on its own) | `none`: the tool reports no cost |
| openai-compatible | `null` (no run level) | `null` (no run level) | `null` (no tools) | `estimate`: from the prices in the settings |

The evidence is in [CLI-NOTES.md](CLI-NOTES.md), and next to each adapter's `LIMITS` in the code.

In the page's settings, the "Tools" table shows these four columns before the "notes" column, so a 1024-pixel-wide window shows them without scrolling; the notes come last. How the page shows them: an adapter that declares no level on this platform (such as the CLI adapters on native Windows) shows "not verified" in all four columns; one that declares levels but not `run` shows "not applicable" in the first two; a `null` value shows "not verified" (so openai-compatible's third column says "not verified"); a server too old to send `limits` shows "unknown".

**Cannot reach the model (`network` errors)**: when a member cannot reach its model, the error is `network`, not a vague `other`, and a fixed hint is added to the message: check this computer's network; in WSL behind a VPN that cuts WSL off, start wsl-vpnkit and retry. The page adds a localized line of its own for this category (check that wsl-vpnkit is running). The test is `looks_like_network_error` in `adapters/proc.py`, which looks for the typical wording of each tool and runtime when the connection fails. dsh's "transport failed (TRANSPORT)" was seen on a real outage (measured); Claude Code's "Connection error.", Node.js's ECONNREFUSED / ENOTFOUND / ETIMEDOUT / "fetch failed", Go's "dial tcp" / "no such host", the resolver's "Temporary failure in name resolution", Codex's possible "error sending request" and the like are inferred from documentation and common error text, without a real outage test. An error with an HTTP status means a server answered, so it is never `network`. When a CLI process fails, only its own stderr is read, not unrecognised lines of its output (those may come from commands the member ran). openai-compatible decides by exception type first (DNS errors inside `URLError`, `ConnectionError`, timeouts), and by text only as a fallback. Older logs without `network` replay as before.

The adapters in 0.1.0:

| Adapter | Sign-in | Levels (Linux / WSL2) | Key points |
|---|---|---|---|
| claude-cli | Subscription or API key | `chat`, `read`, `edit`, `run` | `-p` with streaming JSON; besides the permission mode and the allowed tools it passes `--restricted` (no user or project settings files; file tools reach only the project folder), `--strict-mcp-config`, `--permission-prompts none`, and turns hooks off; at `run` its own sandbox is forced on in the settings (it fails if the sandbox is unavailable and may not retry outside it). Commands at this level cannot reach the network but can write the project's `.git`. The model list is a set of built-in aliases; any name may be typed |
| agy-cli | Google account | `chat`, `read`, `edit`, `run` | Headless edits need `accept-edits`; levels come from this session's deny rules; commands run in its terminal sandbox only with an explicit `--sandbox`; writing the project's `.agents` (workspace hooks run outside the sandbox), `.gemini` and `.git` is denied, reading `.git` is allowed; it refuses to start when the project holds `.agents/hooks.json`. Reading a file outside the project needs approval, which in headless mode ends the turn at once, and no deny rule can express "outside the project", so at `read` and above the brief starts with a fixed note: use only files inside the project (added by the adapter; the brief in the log does not include it). The model list comes from `agy models` |
| dsh-cli | API key (`DEEPSEEK_API_KEY`) | `chat`, `read`, `edit`, `run` | Tools, model and effort are set through a patch file. Its own switches cannot stop writes to `.git`, so the whole CLI always runs inside CrewDesk's bubblewrap box: the project's `.git` is read-only (no commits even at `run`), and the user's own folders are hidden. Commands at `run` can reach the network |
| codex-cli | Subscription (ChatGPT) or API key | `read`, `run` | `codex exec --json`; the whole CLI runs inside the bubblewrap box (as dsh), with only the project, `$CODEX_HOME` and its program files bound back; every run passes `--ignore-user-config`, `--ignore-rules` and `approval_policy="never"`; `read` is `--sandbox read-only` (commands run but cannot write), `run` is `workspace-write` with command network access off, and the box keeps `.git` read-only. `chat` and `edit` are not offered: there is no working switch that turns off its shell tool. Usage statistics, feedback uploads, OpenTelemetry export and the update check at start are turned off by default (six `-c` keys). It refuses to start when the project holds a `.codex` folder (except an empty one: Codex's sandbox makes empty `.codex`, `.agents` and `.aws` folders in the project while a command runs at the run level and leaves them when interrupted; CrewDesk removes only those new in the turn that are empty and not links, and an empty `.codex` found at the start, and only when no other Codex turn of CrewDesk runs in the project, see CLI-NOTES), and stops at any MCP tool call. The model list is first asked for the signed-in account with `codex debug models` (online), keeping only models with `visibility` `list`; when that fails, or gives back exactly the bundled catalog, it falls back to `codex debug models --bundled` (the catalog shipped in the program, no network), marked as not checked against the account; efforts are low, medium, high, xhigh |
| openai-compatible | API key | `chat` | DeepSeek, Qwen, Kimi, Zhipu, Doubao and others share this adapter with different base URLs, model names and key variables; the key is read at each run. Such a member cannot read project files and gets no diffs automatically: it sees only the brief and the complete earlier replies the dispatcher names in `attach`. Measured against DeepSeek only |

On native Windows the four CLI adapters declare no level; on macOS (verified on macOS 27.2 arm64), `agy-cli` (4 levels), `dsh-cli` (4 levels, inside CrewDesk's single-layer `sandbox-exec` Seatbelt box) and `codex-cli` (`read` and `run`, using Codex's own Seatbelt permissions profile with `GIT_CONFIG_GLOBAL=/dev/null`) declare levels, while `claude-cli` remains unverified.

## 8. Permissions and platforms

| Level | Name | Meaning |
|---|---|---|
| Chat only | `chat` | No tools at all |
| Read | `read` | Can read and search files, cannot change them |
| Edit | `edit` | Can change files inside the project folder, cannot run commands |
| Edit and run | `run` | Commands run only in a sandbox; writable are the project folder, the temporary folder and the tool's own state folder |

The names are used in the settings and in dispatch decisions, ordered from low to high. There is no level that runs commands without a sandbox.

How far "read" reaches differs by tool (measured): claude's file tools reach only the project folder; agy needs approval to read outside the project, which headless mode auto-denies (and the turn ends); dsh and codex run in the box, where home folders, `/mnt`, `/media` and other user folders are hidden, leaving the project, the tool's own state folder and its program files, though system folders and files readable by everyone elsewhere can still be read. At codex's read level commands can run, but cannot write.

Network at `run`: commands of claude, agy and codex cannot reach the network; dsh's can. Writing `.git` at `run`: only claude's commands can, so only claude can `git add` and `git commit` at `run`.

**Platforms**: levels are declared only on platforms where they were measured on the real tools (Linux / WSL2 for all four CLIs; macOS arm64 for `agy-cli`, `dsh-cli` and `codex-cli`).

**Windows**: on native Windows neither Claude Code nor Antigravity has a command sandbox, so `run` cannot be offered safely, and CrewDesk's bubblewrap box exists only on Linux. The answer is simple: install and run CrewDesk inside WSL2 and open the page in a Windows browser (the Windows launcher in section 12 makes that a double-click). There is no automatic detection or switching. What native Windows could offer has not been measured; no level is declared there.

**macOS**: macOS Seatbelt (`sandbox-exec`) cannot be nested with real deny rules (an inner `sandbox-exec` exits 71). On macOS 27.2 arm64, `agy-cli` (all 4 levels, writing both the literal and resolved project paths for `/tmp` → `/private/tmp`), `dsh-cli` (all 4 levels, wrapped in CrewDesk's single-layer outer `sandbox-exec` box with `run` passing `--permission-mode danger-full-access` so `dsh` does not nest) and `codex-cli` (`read` and `run`, using Codex's native Seatbelt `[permissions]` profile with `/Users` and `/Volumes` denied, `.git` read-only, network off and `GIT_CONFIG_GLOBAL=/dev/null`) were verified on real tools. `claude-cli`, Intel Macs and real `openai-compatible` runs on macOS have not been verified yet.

## 9. Workspace safety: snapshots and undo

- A run must take place in a git repository; when the folder is not one, CrewDesk says why and runs `git init` only with the user's explicit agreement.
- Before and after every file-changing assignment the engine takes a snapshot (without touching the user's branches, index or commits).
- Each step's changes can be looked at and undone on their own.
- The engine never commits or pushes for the user.

**What a snapshot is**: the project folder at one moment, stored as a git tree object in the project's own repository and kept by a hidden ref `refs/crewdesk/<run id>/s<n>`. It lives in the project's own `.git` to share the object store, so content is not stored twice. The ref points at a tree, not a commit, so `git log --all` does not show it; `git for-each-ref` lists it; `git gc` keeps what it points to; a normal `git push` does not push it, `git push --mirror` does.

**When**: for every `edit` or `run` assignment, one before it starts (before) and one after it ends, whatever the outcome (success, error, timeout, interrupted) (after). The difference between the two is the step's change, computed by the engine rather than taken from the member's report (the files the member reports are still logged). Each snapshot is a `snapshot` record in the log: number, tree id, ref name, file and byte counts, what it did not cover, and fingerprints of HEAD / branch / index at the time; the after record also holds the step's changes (added, modified, deleted, renamed) and what the step did to git itself (commits, branch switch, index changes, ref changes). Read and chat assignments take none.

**How a snapshot is taken** (every git command goes through `gitsafe.run_git` with explicit `GIT_DIR` and `GIT_WORK_TREE`, so `core.worktree` or `core.bare` in the repository's config cannot point elsewhere):

1. `git ls-files -z --cached --others --exclude-standard --full-name` (only the subfolder when the project is a subfolder of the repository) lists the files: tracked ones plus untracked ones that are not ignored. Only `.gitignore` and `.git/info/exclude` count as ignore rules; `core.excludesFile` is replaced by an empty file.
2. Each path is checked on disk (`lstat`): missing means deleted and is left out; a folder is a submodule or nested repository, left out and recorded as not covered; a symlink is stored as a link; a regular file is stored byte for byte, with the executable bit on POSIX (not when the repository has `core.fileMode=false`, as git does).
3. `git hash-object -w --no-filters --stdin-paths` stores each file exactly as it is on disk: no filters, no line-ending conversion, no `ident` expansion, no `working-tree-encoding`. LFS pointer files are stored as they are on disk.
4. `git update-index -z --index-info` writes the entries into a temporary private index (in the system's temporary folder, not in the repository), and `git write-tree` makes the tree. The user's index is only read, in step 1, never written.
5. `git update-ref --no-deref refs/crewdesk/<run>/<number> <tree>` keeps it. `core.logAllRefUpdates` is off, so there is no reflog.

What stays unchanged: HEAD, branches, the user's index (content and modification time), stash, reflogs of the user's refs, config, the working tree's files and their timestamps. A merge or rebase in progress, a detached HEAD, no commits yet, a linked worktree, a subfolder, staged and unstaged changes, file names with spaces, non-ASCII, a leading dash or a newline: all work (all tested).

**How the engine runs git** (`run_git` in `crewdesk/engine/gitsafe.py`): only the built-in subcommands the engine uses (aliases cannot override built-ins, so no alias runs); no system or global git config is read; settings in the project config that name programs are overridden on the command line (hooks point at a fresh empty folder, `core.fsmonitor` off, credential helpers, askpass and ssh commands cleared, every network protocol forbidden, no signing, no auto gc, no submodule recursion); filter, diff and merge drivers named in the project config are cleared; the caller's `GIT_*` variables are never passed on (only `GIT_CEILING_DIRECTORIES`); `GIT_OPTIONAL_LOCKS=0`; no pager, no prompts, stdin closed, a timeout; git is looked up only in absolute PATH entries, so a `git.exe` in the current folder is never found.

**Looking at changes**:

```
crewdesk steps RUN_ID                 # every step that may change files: who, role and level, which files, undone or not; changes between steps are listed too
crewdesk diff RUN_ID a4               # one step's diff (git's unified format); binary files are only named, files over 256 KiB show their size and a command to look yourself
```

**Undo**:

```
crewdesk undo RUN_ID a4               # undo this step alone
crewdesk undo RUN_ID a2 --and-later   # go back to before this step (undo it and every later step)
crewdesk undo RUN_ID a2 --and-later --overwrite-other-changes
crewdesk undo RUN_ID u1               # undo an undo
```

Both kinds exist because they answer different questions: "this step was wrong" and "drop everything from this step on".

- **Undo one step**: puts the files the step changed back as they were before it. It does so only if all of them are still exactly as the step left them; if a later step, the user or another program changed any of them, nothing is touched: it lists the files in the way and who changed them, and gives the "go back to before" command.
- **Go back to before a step**: puts every file changed by this step and every later step back as it was before this step. If any of those files was also changed outside the steps (by the user between steps or after the last step), it refuses by default and lists them; `--overwrite-other-changes` overwrites them. Files changed only by the user, never by a step, are left alone.
- Changes between steps belong to no step; they are not blamed on a member, and undo never takes them back as part of a step.
- Undo takes a snapshot (the safety snapshot) before touching files, so an undo is itself a step and can be undone.
- Undo changes only files in the working tree: not the index, commits or branches. When a step committed or changed the index (possible at `run`), undo says so and leaves that to the user and git.
- Things the snapshots do not cover (ignored files, folders, symlinks in the middle of a path) that stand where undo must write are neither overwritten nor deleted; they count as in the way.
- Every undo is logged with source "user" (two snapshots and an `undo` record: which steps were undone, which steps' changes came back, which outside changes were overwritten), so replaying the log shows which steps were undone: an undone step no longer counts as an unreviewed change, the dispatcher's record says "the user undid it", and the project record lists it apart. Paused and ended runs can be undone too.
- Files are written to a temporary file next to them and renamed into place; every piece of content taken from the store is checked against its object id, and borrowed (alternates) or altered objects are not used.

**Refusals and failures**:

| Situation | Result |
|---|---|
| A snapshot cannot be taken before an assignment (not a repository, git missing or too old, a broken repository, a timeout…) | The assignment does not start; the run pauses with the reason. The user can fix it and retry, send the decision back, or end the run. Read and chat assignments need no snapshot |
| A snapshot cannot be taken after an assignment | A `snapshot` record with the error is written; the step's change is "unknown": it cannot be undone alone, and going back to before it treats every later change as outside the steps, which needs `--overwrite-other-changes` |
| Undoing one step whose files were changed later | Nothing is touched; the files and the step (or "outside the steps") that changed them are listed, with the `--and-later` command |
| Going back with changes outside the steps | Nothing is touched; they are listed. With `--overwrite-other-changes` it goes ahead, and the overwritten content is in the safety snapshot |
| Something the snapshots do not cover is where undo must write | Nothing is touched; it is listed and the user is asked to move it |
| Undoing alone a step already undone | Refused; the user is told to undo that undo |
| The run's snapshot refs were removed | Diffs and undo are refused |
| The log says the refs were removed but the run has not ended (older versions allowed this) | No more snapshots: a later file-changing assignment does not start and the run pauses with the reason; it can only be sent back (read-only work goes on) or ended. The log always replays |
| Another CrewDesk process holds the run (in `run`, `resume`, `undo`) | Refused, with that process's pid |
| An undo fails halfway | Logged with the error; the user is told the safety snapshot's number and the command that undoes this undo |

**Holding a run**: `run` and `resume` hold the run for as long as they drive it (including while waiting at a prompt); `undo`, `stop` and removing snapshot refs hold it while they work. Holding is an operating-system file lock (`locks/<run id>.lock` in the data folder), released however the process ends. The web server holds the runs it drives too, so the page and a terminal never advance the same run.

**Not a repository**: `crewdesk run` explains why a repository is needed and asks "Run `git init` in this folder now? [y/N]"; only y or yes runs it. Enter, any other answer or end of input runs nothing and starts nothing. `--yes` does not answer this question. The page's `POST /api/runs` without `"init_git": true` answers 409 with `code` `not_a_git_repo` (and the `project`); the page shows a confirmation dialog and, on yes, sends the same request with `"init_git": true`; a failing `git init` answers 400 `init_git_failed`. The old field name `git_init` is no longer read: it is an unknown field, answered with 400 `bad_request`, and nothing is done. When the folder or a parent holds a `.git` CrewDesk does not recognise, no `git init` is offered (409 `unrecognised_git` on the page); the user fixes it. `git init` uses the user's own global config (default branch name, templates), with hooks and prompts off as usual.

**Keeping snapshots**: snapshots stay until the user removes them; the engine never removes them on its own.

```
crewdesk snapshots [RUN_ID] [--project DIR]          # list snapshot refs
crewdesk snapshots RUN_ID --remove [--yes]           # remove one run's snapshot refs (asks first)
```

After removal the run's steps can no longer be diffed or undone, and the log gets a `snapshots_removed` record; git may then drop content only those refs kept at its next garbage collection. Only ended runs can have their refs removed (on the command line and on the page alike): an unfinished run still needs snapshots for its later steps. The refusal says how to end it: `crewdesk stop RUN_ID`, or "Stop the run" on the page. Removing refs with git directly (not through CrewDesk) does not affect later steps: they take new snapshots as usual; only the removed steps can no longer be diffed or undone.

**Only ending a run**: `crewdesk stop RUN_ID` ends a waiting or interrupted run without going on with it. It takes the same path as choosing stop at a pause after `resume`, or "Stop the run" on the page: an interrupted step is first wrapped up as `resume` would (the interruption recorded, the after snapshot taken), then the run's end is recorded. An ended run is refused; a run another process holds is refused with that process. Steps and snapshots are untouched.

**Scope and limits**:

- Only the project folder is covered (only the subfolder when it is a subfolder of the repository). Changes outside it are not in the snapshots, and undo cannot reach them.
- Ignored files are not in the snapshots; undo neither restores nor deletes them (and refuses when they are in the way).
- Submodules and nested repositories are not in the snapshots; they are listed as not covered, and undo mentions them.
- Empty folders are not in the snapshots (git does not store them). When undo deletes files, folders left empty are removed too; folders empty before are left.
- Every snapshot hashes every file again; git's index cache is not used (the index is the user's and may not match the disk). One measurement (about 3000 files): about 0.1 s per snapshot on WSL's Linux file system, about 3 s on native Windows, about 36 s in WSL with the repository under `/mnt/c`. So projects are best kept on WSL's own file system.
- A rename that only changes case is seen only on case-sensitive file systems.
- "This step changed the index" is judged by the index file's fingerprint: if a member only ran `git status`, git may refresh timestamps in the index, which is reported as an index change too (erring on the side of reporting).

**Races use the same snapshots and undo**: a file-changing race can start only in a project that can hold snapshots (refused otherwise, code `no_repo`). Each racer takes before and after snapshots as usual; then the engine undoes that racer's step with one undo (source "engine", `purpose` `race_restore`), putting the project back at the start; when undoing the step alone is refused because of a conflict, it goes back to before the step and overwrites the outside changes instead (during a race the folder belongs to the race; the overwritten content stays in the snapshot taken before the undo). When the user picks a copy, the engine undoes that racer's `race_restore` (`purpose` `race_pick`), so putting a copy back is "undoing an undo": the same conflict checks, all or nothing, and the putting back can itself be undone. On a conflict no file is touched, the conflict is shown, and the user picks again. With "none", the project stays as it was at the start.

## 10. Credentials and compliance

- **Subscription sign-ins**: CrewDesk never touches, stores or forwards subscription credentials. It only starts the official, unmodified CLIs the user installed and signed in to. This way of connecting is meant for **personal use**; whether it fits any other use depends on each vendor's terms, which the user judges.
- **API keys**: CrewDesk stores no key. The settings hold only the environment variable's name (`key_env`); the key is read from the environment at run time, handed to the tool or API, and never written to logs or events; values that look like keys are refused when saving settings on the page. When adapters check sign-in, they read only an exit code or a boolean field, never the credential itself.
- **Commercial use**: should go through API keys only. A one-click "API-key members only" switch in the settings is planned; 0.1.0 does not have it.
- **Logs and the page**: the event log and every JSON answer from the server pass through a secret filter (strings that look like keys become `[redacted]`).
- The product's name and icon use no model vendor's name or mark.

## 11. Data

```
<data folder>/
  settings.json            members, dispatcher, adapters, roles, playbook, guard settings (no keys)
  settings.json.bak-<UTC time>   backups made before the page saves settings; the newest 5 are kept
  runs/<id>.jsonl          every event of one run, append-only
  locks/<id>.lock          which process holds the run (locked only while held; holds the pid)
  groups.json              folders in the page's runs list, which project is in which folder, run names
  kept.json                replies the user kept or removed on the page or the command line (section 18)
  locks/_groups.lock, locks/_kept.lock   locks used while changing those two files
  serve.log, serve.log.1   output of a server the Windows launcher started (no token in it)
  serve-<port>.pid         process id of a server the Windows launcher started
```

The data folder is `$CREWDESK_HOME`, or `~/.crewdesk` when unset (`--home` overrides), and is never inside the project being worked on. Unknown fields in `settings.json` are errors.

**`crewdesk init`** (and the same button on the page when there is no settings file) writes a template with one member for each built-in tool that is on PATH and has been verified on a real model: the list is `TEMPLATE_ADAPTERS` in `crewdesk/settings.py`, currently claude-cli, agy-cli, dsh-cli and codex-cli (a unit test requires every adapter on the list to declare a level on some platform). Each member starts with ceiling `read`, and no dispatcher is chosen; the user edits those. A tool found on PATH but not on the list gets one line ("found but not added"); such a member can still be written into the settings by hand.

**The log is the truth**: the second record of every run's log is `run_config`: the run's members, dispatcher (and the dispatcher's own model and effort if set), roles, playbook and guard settings. A resumed run uses this copy, unaffected by later edits of the settings. Later records hold the dispatcher's decisions, guard triggers, pauses, the user's answers and choices, resumes and the end; what waits for the user, approvals given, raised limits and spending are all computed by replaying them. So a crash or restart recovers exactly, and "who triggered this step" can always be answered. Every event records its source (user, dispatcher, guard, engine). This also comes from early use: an approval without any text once appeared in another tool, and nobody could tell what triggered it.

**Record types**: `run_started`, `run_config`, `project_record`, `decision`, `guard`, `paused`, `answer`, `user_reply`, `assignment_started`, `agent_event`, `assignment_finished`, `run_resumed`, `run_finished`, `snapshot`, `undo`, `snapshots_removed`, `user_message`, `mode`, `kept`, `log_recovered`. Some optional fields:

- `user_message`: `message_id` (`m1`, `m2`…), `text`, `mode` (`normal`, `race`, `split`, `debate`); a direct assignment adds `to` and `level`; a mode message adds `members`, `level`, `comparer`, `split`, `parts`. `run_started` may carry the same fields, meaning the run started with that message, which is then message `m1`.
- `assignment_started`: `snapshot` (the before snapshot's number), `message` (the message that assigned it), `step` (which step of a mode). A dispatcher's assign decision may carry `part`.
- `guard`, `paused`: `message_id`, `step`. Besides the guards' pauses there are the kinds `message` (waiting for your next message), `race`, `split`, `mode`.
- `user_reply`: `pick`, `parts`, `removed`; choices `pick`, `none`.
- `run_finished`: `checks`, the reviews and tests the engine recorded when the dispatcher finished (section 5); a `finish` decision may carry `checks`, the step ids its report relies on.
- `undo`: `purpose` (`race_restore`, `race_pick`) and `message_id`.
- `mode`: `started`, `verdict`, `split_plan`, `pick_refused`, `restore_failed`, `ended`.

The state of messages, the queue and how far a mode has got are all computed by replay, not stored apart, so after a crash a resumed run carries on. Older logs without these records or fields replay and resume as before.

**What is written in the project**: everything CrewDesk writes in the project is inside `.git`, not in the working tree, never tracked, and invisible to `git status`:

- `crewdesk-project-id` in the common git directory (one line with a random id that recognises the project, section 18);
- workspace snapshots (section 9): file contents and trees in the object store, and refs `refs/crewdesk/<run id>/s<n>`.

Undo is the user's command and changes working-tree files from the snapshots. Nothing is written into a folder that is not a git repository (such a folder cannot start a run unless the user agrees to `git init`).

**The project record** (section 18) has no file of its own and no cache: when a run starts, the engine computes it from the logs of the project's earlier runs and writes it as the third record of the new run's log, `project_record`.

**The local server** writes only: records in run logs (answers, choices, undo, removing snapshot refs on the page, the same records as the command line), `settings.json` (when settings are saved on the page, with a backup first), `groups.json` and `kept.json`. The runs list, the timeline and what waits for the user are read from the logs by replay.

**What the browser stores**: this start's token (in the tab's `sessionStorage`, gone when the tab closes), the run and pane the tab last showed, the pauses already scrolled to, unread marks (`sessionStorage`); the interface language, the last project folder typed, which folders and projects are collapsed in the runs list, and the desktop notification switches (`localStorage`).

**Where the token is kept**: when started from a terminal, the token lives only in the server process's memory, never on disk, and is printed once inside the address to open. The hidden Windows launcher keeps this start's token in the user's own `%LOCALAPPDATA%\crewdesk\` (`serve-<port>.token`) so that the next double-click can reuse the running server, and removes it when the server stops; `serve.log` holds no token. Details in section 12.

## 12. The web page and the local server

**Use**: run `crewdesk serve` where members can run (WSL2 on Windows), open the local address it prints, and do everything on that one page. On Windows a launcher can sit on the desktop for a double-click (end of this section).

| Area | Content |
|---|---|
| Left column | Runs list grouped by project, new run, team and settings, desktop notification switches, stop server |
| Top of a run | State and buttons, the "waiting on you" panel (always on top), the run's report, the dispatcher's current plan |
| Timeline | Each entry names its source (you, dispatcher, member, guard, engine); an assignment shows role, level, the model asked for and the model the tool reported, time, cost and tokens, files changed |
| Changes and undo | Changes by step, diffs, undo one step or go back |
| Cost | Totals per member and for the dispatcher's turns, with the run's limits and how much is used |
| Kept replies | Replies kept in this project (section 18) |
| Team and settings | Edit the settings file, see each tool's model list and limits, check members |

The page's own text is in English and Chinese; text from the engine (pause reasons, guard explanations, errors) is English. For pauses and guards the page also writes a line in its own language from the record's fields, with the engine's original below in small print.

### The local server and its security model

- **127.0.0.1 only**, default port 8787; a port in use is an error with a hint to use `--port`, never an automatic switch.
- **Token**: made at every start and printed inside the address to open: `http://127.0.0.1:PORT/#token=TOKEN`. It is after `#`, which a browser never sends to a server, so it does not reach request logs or a Referer. The page moves it into the tab's storage and out of the address bar, then sends it in the `X-Crewdesk-Token` header with every API call and the event stream (read with `fetch`), so the token never appears in a request URL. Every path under `/api/` (reads and the event stream included) needs it; static files do not.
- **Every request** must name this server in `Host` (127.0.0.1 or localhost with this port), against DNS rebinding. State changes are POST with a JSON object body and need an `Origin` of this server; API reads refuse a foreign `Origin`. No CORS header is ever sent. Answers carry a strict CSP (no inline script, nothing remote), `nosniff`, `no-referrer`, API answers are not cached, and every JSON answer passes the secret filter once more.
- **Where the token can be seen**: started from a terminal, only in the server's memory and the line it printed. On a Linux desktop the server hands the address with the token to `xdg-open` when it opens a browser (in WSL it does not open one). When the Windows launcher opens a window of its own with Chrome's or Edge's `--app=<url>`, the address with the token is in the browser process's command line, visible to programs of the same user on this computer; the token file is in that user's folder too. So this design protects against other websites, other machines and other users, not against programs running as the same user on the same computer.
- **One process drives a run** (the run lock of section 9). A run another process holds (for example `crewdesk resume` in a terminal) is read-only on the page, with the reason. Several tabs can watch the same run; when two places answer the same pause, the later one gets a clear "already answered" error.
- **Live updates** use server-sent events (SSE); after a disconnect the page reconnects and continues from the last sequence number, without repeats.

### API

Everything under `/api/` needs the token. The main paths:

| Path | Purpose |
|---|---|
| `GET /api/session` | data folder, settings file, platform; whether the server runs in WSL (`wsl`) and the distribution's name (`distro`); `assets_ok`, `disk_version` and `stale` (detects an upgrade or reinstall while the server is running) |
| `GET /api/settings`, `GET /api/check[?auto=1\|fresh=1\|cached=1]` | the team; whether each member's tool is installed and signed in, which levels it has, and how to sign in (as `crewdesk check`; the three ways of checking are below) |
| `GET /api/runs`, `GET /api/runs/ID[?after=N]`, `GET /api/runs/ID/events?after=N` | the runs list; one run's state and timeline entries after sequence N; the same as an event stream |
| `POST /api/runs` | start a run at once (below) |
| `POST /api/preview` | what a start would do (kept for callers that want it; the page no longer uses it, and a start does not need it) |
| `POST /api/runs/ID/answer`, `/reply`, `/stop`, `/resume`, `/message` | answer questions; reply to a pause; end the run; resume; the message box |
| `GET /api/runs/ID/changes`, `/diff?step=a4`, `/cost`; `POST /api/runs/ID/undo`, `/snapshots/remove` | changes, diffs, cost; undo; remove snapshot refs |
| `GET /api/runs/ID/kept`; `POST /api/runs/ID/keep`, `/kept/remove` | kept replies |
| `GET /api/settings/file`; `POST /api/settings/preview`, `/save`, `/init` | the settings editor; `adapter_defaults` gives each adapter type's default billing and vendor |
| `GET /api/models[?adapter=NAME]`, `POST /api/models/refresh` | each adapter's models, efforts, levels, notes, limits and where the list came from |
| `GET /api/groups`; `POST /api/folders`, `/folders/ID/rename`, `/folders/ID/delete`, `/projects/move`, `/runs/ID/name` | folders and run names in the runs list |
| `POST /api/server/stop` | stop the server |

Points worth knowing:

- **`POST /api/runs`** starts at once: no preview first and no fingerprint check; a `confirm` sent anyway is ignored (it is only checked to be a string or null). A folder outside a git repository answers 409 `not_a_git_repo`; after the user agrees, the request is sent again with `"init_git": true`; a failing `git init` answers 400 `init_git_failed` (section 9).
- **`POST /api/server/stop`**: checked like every other state change (token, Host, Origin, a JSON object body, which may be `{}` and takes no fields). It answers 200 `{"stopping": true, "interrupted": [ids of runs interrupted]}`, then shuts the server down as Ctrl-C does. Interrupted runs are not ended; they can be resumed on the page after the next start, or with `crewdesk resume`. While shutting down, further state changes get 503 `closing`. The page's "Stop the server" in the left column first says in a dialog how many unfinished runs this server drives, and that they can be resumed later.
- **`GET /api/models`**: one entry per adapter: `models`, `efforts`, `models_source` (`live` asked just now, `builtin` fixed in CrewDesk, `bundled` the tool's own offline list (not checked against the account), `configured` from the settings, `none` no list, `unknown` the adapter does not say), `models_reason` (why it is not live; never a key or a request header), `levels`, `notes`, `limits` (section 7; `null` means not verified), `asked_at`. The server asks once and remembers; `POST /api/models/refresh` asks again. Where the lists come from: claude-cli gives built-in aliases; agy-cli runs `agy models`, with no list when that fails; codex-cli first runs `codex debug models` (the signed-in account's list) and falls back to `codex debug models --bundled` (source `bundled`) when that fails or gives back exactly the bundled catalog, with no list when both fail (the reason names only the kind of failure, never the raw output); dsh-cli and openai-compatible fall back to a built-in list and the configured list, with the reason.
- **`GET /api/check`**: one row per member: `name` (the member's display name, its id when none is set), `installed`, `signed_in` (`null`: cannot be told), `version`, `levels`, `detail`, `usable`, `login_hint`. The adapter gives `login_hint` (`Adapter.login_hint`): for a command-line tool `{"kind": "command", "command", "verified"}`, the command made of the program's name only, never a command path from the settings (which may hold a user name), and `verified` saying whether it was tried on the real tool (`false` for all three now); codex adds `alt` (`codex login`) and `note` (the code `codex_device_auth`, which the page translates); a member billed by key (dsh-cli, openai-compatible) gets `{"kind": "env", "env": NAME}`, the adapter's actual `key_env`, never a value. When several members use one adapter its `detect` runs once; adapters are checked one after another, never in parallel. Three ways (`?fresh=1`, `?auto=1`, `?cached=1`, at most one; any other value of these, such as `auto=0`, `auto=yes` or `auto=`, or one given twice, answers 400 `bad_mode` and checks nothing): `fresh` (also with no parameter) is a new check: it takes only the answer of a check that started after the request came; when a check is already running as it comes (one that may have started before the user signed in), it waits for that check to end and then checks again itself (of several `fresh` requests waiting together, the first to get the lock checks and the others take its answer, since it started after they came); `auto` (the start page) takes the answer the server kept (waiting for a running check and taking its answer), and with none kept checks, except while a run this server drives is working: then it answers `{"ok": true, "skipped": "busy"}`; `cached` (the team page) never checks and never queues behind a running check: it answers with the kept answer at once, or `{"ok": true, "skipped": "not_checked"}` when nothing is kept. The answer carries `cached` (`false` only for a check that started after the request came) and `checked_at` (when the check started). The server keeps the last answer with a fingerprint of the settings file's bytes it came from: the fingerprint and the parsing use the same bytes, read once under the lock, so a file changed during a check never pairs new content with the answer; a changed file drops the kept answer. One check runs at a time. When an adapter's `detect` raises, the kept answer stays as it was and the next request checks again. The server only shows commands: no API starts a sign-in or a sign-out.
- **Upgrade boundary**: `GET /api/session` reports `assets_ok` (whether the web `index.html` is still readable), `disk_version` (from `__init__.py` on disk when readable) and `stale` (true when assets are missing or the disk version differs from the running process). When static web assets vanish while the server is running, static routes return a bilingual HTTP 503 page (preserving `<title>CrewDesk</title>`) instead of HTTP 500 `FileNotFoundError`, and an already open page shows a top warning banner. When the Windows launcher reuses an existing server, it checks `assets_ok`, `stale` and `version` against its own version and asks the user to stop the old server first instead of silently killing running work.
- **Timeline entries** (`records` in `GET /api/runs/ID` and in the event stream): an assignment's start entry (`work_start`) has `part`: which part of the approved split it carries out, counted from 1, null when it is not a split part; an assignment's end entry (`work_end`, or `dispatch_end` for a dispatcher turn) has `error_category`: the kind of error when it failed, `auth`, `quota`, `denied`, `network` or `other`, null when it did not fail. For `network`, `auth`, `quota` and `denied` the page adds a localized explanation.

### Stopping a run and the server

"Stop the run" on a run whose member is working first interrupts the member (its child processes are stopped and the assignment is recorded as interrupted with its after snapshot, as Ctrl-C does in a terminal), then ends the run. Shutting the server down (Ctrl-C, SIGTERM, `POST /api/server/stop`) interrupts working runs the same way but does not end them; they can be resumed later.

### Starting a run

The start form: project folder, the request (in the same message box as during a run, with modes and "@name"), and an optional dispatcher. "Start", or Enter in the box, starts the run at once with the models in the settings; there is no review page. When the folder is not a repository, a dialog on the page asks whether to run `git init`; "Cancel" starts nothing.

Ended runs are not reopened: the page offers "continue in this project", which starts a new run in the same project; the previous run's request, answers and report reach the dispatcher through the project record (section 18).

### Driving a run and "waiting on you"

A run is driven in a background thread of the server until it pauses, ends or is interrupted. Answers, approvals, raised limits, send-backs, retries and ends on the page become the same replies the command line sends; guards work as always, and the server makes no choice for the user. Questions can be answered in part and saved without going on.

- **New pauses**: when the run being viewed pauses, the page scrolls to the "waiting on you" panel, once per pause; the tab title says "(N) waiting on you", counting every run this server drives that waits for the user.
- **Answer cards**: when a new card appears and the user is not typing elsewhere, focus moves to the card itself (never to a button); clicks, Enter and Space within about 400 ms of it appearing, and auto-repeated Enter or Space from a held key, are ignored, so a key meant for something else cannot answer by accident.
- **Confirmations on the page**: the browser's own `confirm`, `alert` and `prompt` are not used (embedded browsers do not show them). Ending a run, undo, overwriting outside changes, removing snapshot refs, saving settings and stopping the server use a dialog on the page (`<dialog>`): Escape and "Cancel" do nothing, focus starts on "Cancel", and a dangerous button is never the default; overwriting outside changes also needs an "I am sure" tick.

### Changes, undo and cost

- **No rules of its own**: the changes list, diffs, undo, going back, overwriting outside changes, removing snapshot refs, `init` and settings checks all call the same functions as the command line; the cost totals use the budget guard's own arithmetic, so the figures are the ones the limits are checked against. A run this server drives can be undone only while it waits for the user, never while it works.
- **Changes and undo**: every step that may change files and every undo, in order (who, level, which files, which undo undid it), with changes between steps listed too. Each step can show its diff (folded per file, added and removed lines coloured, large ones in parts) and be undone alone; where going back to before it would undo something and differ from undoing it alone, a secondary "Go back to before this step…" button sits next to it. When the engine refuses, the page shows the reason and the files in the way; overwriting outside changes has its own button that needs a tick, and the dialog says that manual edits outside the steps are replaced only with "overwrite", and that what is replaced stays in the undo's snapshot. Above, the page shows how many snapshot refs the run keeps; after the run ends they can be removed (the dialog says this cannot be undone).
- **Cost**: per member and for the dispatcher's own turns: turns, input and output tokens, cache read and write tokens, USD. A member billed by use whose tool reports no cost and which has no price shows "unknown", never 0; subscription members show "subscription, not counted", with the tool's own estimate in brackets when there is one, and totals add only members billed by use. The run's limits and how much is used are listed, with raised limits marked. Each run in the runs list shows a line of cost too, with a total for all runs below.

### Team and settings

- A form edits the dispatcher, members, guards and a few number settings; adapters, roles and the playbook are edited as JSON text. Before saving, the page lists every change as "now → after saving" and marks those that raise a ceiling or limit, weaken a guard or use another program or address as "loosens"; invalid values and unknown fields are refused and nothing is written; values that look like keys are refused. Writing makes a backup, writes a temporary file and swaps it in in one step. For adapters the page shows only the name of the environment variable holding the key and whether the server can see it, never the value. The page says that runs already started keep the configuration recorded in their logs.
- **How field names and values are shown**: each field of the form is named in words, capitalized in English (in Chinese on the Chinese page), followed in small grey type by its key in the settings file (such as `dispatcher_level` or `budget.usd`; members' and guards' keys without the prefix), which is also the tooltip. When the label only repeats the key in other letter case (spaces and anything in brackets aside, as "Name" for `name`), the small key is left out and only the tooltip gives it (`labelRepeatsKey` in `logic.js`). Values from a fixed set (levels, efforts, billing, the guards' modes, roles) are shown capitalized (`xhigh` as XHigh, `api` as API), followed by the page's own words where it has them: "Read (read only)", in Chinese "Read（只读）". Only the display changes: option values and saved values stay lowercase. The same rule is used in the team table, the check results, the tools table, the cost table and the tags of the timeline and assignment cards ("level Run", "role Test"); it is `displayValue` in `logic.js`. Model names, adapter names, ids, paths, commands, the JSON editor and the engine's and logs' own text are not changed.
- **Member cards**: a card's title is the member's `name`, or its `id` when there is no name, and follows the name box while typing (the form is not drawn again). The `id` is shown but cannot be changed: the dispatcher, "@id" in messages and the run logs use it, and nothing would rename it there; to change it, remove the member and add it again. The form has no vendor box; one small line on the card says which vendor the member counts as and where that comes from (written in the settings file, or the adapter's default; when the file's value differs from the adapter's default, both are named); change it with the JSON text editor. A new member starts with ceiling `read` and the adapter's default billing from the server (`adapter_defaults`, the same as `crewdesk init` writes), and no vendor.
- **Models are picked from the list**: in the form, members' model and effort and the dispatcher's model and effort are drop-downs offering "unset (tool default)", what the adapter lists, and a value already in the file that the list lacks (marked "not in the tool's list"; saving does not change it). The dispatcher's two use the list of the dispatcher member's adapter. When a list cannot be had, only "unset" or the current value can be chosen, with the reason. The JSON editor and the settings file itself take any value.
- **Model and effort follow the adapter**: when the form changes the dispatcher or a member's adapter, the current model and effort are checked against the new adapter's list: kept if listed, otherwise cleared to "unset" with a note saying what was cleared and why. While the new list is still being fetched, the value stays and is marked "will be checked when the list arrives", and saving cannot be previewed; when fetching fails or the list is empty, the value stays and is marked "could not be checked" until the user clicks "keep" or unsets it. The logic is `matchChoice` in `logic.js`. The server does not judge whether a model belongs to an adapter.
- **The tools table**: one row per adapter in use: models, where the list came from, efforts, the four limits (section 7), then notes. "Check members" is here as well. Without a settings file, there is a button that does what `crewdesk init` does.
- **Member checks and sign-in hints**: the start page checks once by itself after each server start (`GET /api/check?auto=1`) and uses the kept answer after that; while a run is working and the server keeps no answer it does not check and says "a run is working; click Check members later": when the page already has an earlier answer, that table stays and the note goes under it; otherwise only the note shows. The team page never checks by itself: it shows the answer there is (the page's own, or the one the server kept, `cached`) and the "Check members" button; that button and "Check again" always ask for a new check (`fresh`, see `GET /api/check` above). In the check table, a member that is not signed in gets one more row: for a command-line tool the sign-in command (`<code>` with a "Copy" button, using `navigator.clipboard.writeText`; when copying is not allowed the page says to select it by hand), a "Check again" button and "CrewDesk has not tried this command"; a member billed by key gets no input box, only how to set it (the variable's name, put it in `~/.profile`, run `chmod 600` on the file it was written in (the page gives `chmod 600 ~/.profile` to copy and says to use `~/.bash_profile` or `~/.bash_login` instead when the line went there), do not commit that file to git or sync it elsewhere, stop the server on the page and open CrewDesk again, and two notes on `~/.bash_profile` / `~/.bash_login` and on running `crewdesk serve` yourself in a terminal). A member whose state cannot be told (`signed_in` is `null`) shows "Whether it is signed in cannot be told; it can be used as usual". When the server runs in WSL (`wsl` of `/api/session`, never the browser's user agent), the hint adds "open <distribution> from the Start menu, or run `wsl -d <distribution>` in PowerShell" (without the distribution's name: "open Ubuntu (or the WSL distribution you installed) from the Start menu, or run `wsl` in PowerShell"). No sign-out command is shown. The start page shows a notice at the top when some member is not signed in, naming every signed-out member by its display name (its id when it has none), also when several share one tool; "Got it" keeps the list of signed-out tools (adapter names) in the browser's localStorage (`crewdesk.loginNotice`): the same list is not announced again (a renamed member, or one more signed-out member of a tool already in the list, does not change it), a different list is, and a check that finds every tool signed in forgets the kept list. When the browser does not let the page read or write localStorage nothing fails: a read that fails counts as nothing kept, and a write that fails holds for this page only. The sign-in row of each member in the check table is always shown, whatever the notice. The decisions are in `logic.js` (`loginState`, `loginHelp`, `signedOutTools`, `signedOutNames`, `loginNoticeKey`, `showLoginNotice`). `crewdesk check` likewise prints one more line under a member that is not signed in.

### Page habits

These follow the behaviour of desktop coding tools such as Orca (behaviour only, not looks):

- **The timeline follows the bottom**: while the reader is at the bottom (within a few pixels), new content scrolls into view; scrolling up stops following, and returning to the bottom resumes it. Far from the bottom, a "jump to latest" button appears, with the count of what arrived while not following; content that arrived while not following, or while the page was in the background, is preceded by a "new below" divider. Long replies are folded.
- **Browser notifications**: off by default; the browser is asked for permission only when the user switches them on in the left column. Two kinds: a run waits for you; a run ended or failed; each can be turned off. No notification for the run being looked at; at most one per run in 5 seconds. Clicking one opens that run. A notification holds only a title and the first line of the request (about 80 characters). No sound, no service worker, no push.
- **Order of the runs list**: waiting for you first; then runs that ended within 30 minutes while you were not looking; then running ones; the rest as before. The list does not reorder while the mouse is over it or focus is in it.
- **Unread marks**: when a run starts waiting for you or ends while you are not reading it, it gets a dot in the list; "reading" means it is open, the page is visible and focused, and there was real input in the last 180 seconds.

### Grouping projects and naming runs

- **Grouped by project**: the runs list in the left column is grouped by project. Projects are recognised as in the project record (section 18): by the project id in the log; without one, by the only id ever seen in that folder, else by the folder path. A project appears only when it has runs. Its title is the folder name; when two projects share a folder name, parent folders are added until they differ, and hovering shows the full path.
- **Folders**: the user can make folders and put projects in them; one level only. Folders can be renamed; deleting one never deletes runs or projects, whose projects go back outside. Folders and projects can be collapsed; a collapsed title still shows how many runs inside wait for you and whether any are unread.
- **Run names**: a named run shows its name in the list and as the run's title, with the original request in the line below the title and in the first timeline entry; clearing the name shows the request again. Names are not written to the run's log.
- **Storage**: `groups.json`, with a `version`. The server changes it one operation at a time, each time rereading it under a lock, changing it, writing a temporary file and swapping it in, so two tabs changing it at once do not lose each other's changes. When the file cannot be read or is invalid, it is not overwritten: the page says so, the list is shown without folders or names, and changes are refused until the file is fixed or deleted.

### The message box, modes and kept replies

- **Message box**: at the bottom of a run, scrolling with the page. A row of modes above it (normal, race, split, debate); queued "@name" and mode messages below, with what each waits for. Enter sends, never while an input method is composing; Shift+Enter makes a new line. A message is at most 10000 characters. A run that is ending, held by another process, or driven by nobody cannot take messages (the box is greyed out with the reason). After a run ends, the box becomes "start a new run in this project". Text the user wrote is always put into the page with `textContent`. Rules in section 19.
- **Modes**: choosing race, split or debate adds member ticks, the race's level and comparer, who writes the split, and a "What will happen" line (how many steps, who, at what level; or why it cannot be sent). When a race ends, the "waiting on you" panel shows a card to pick one copy; a split card lists the dispatcher's proposed parts, each of whose member and text can be edited. The timeline says which debate round, which racer, the comparison or the judge each step is; split assignments show their part number.
- **Kept replies**: the fourth pane of a run lists the replies kept in its project, newest first: name, who kept it, which run, step and member it came from, when, how many characters, the first lines, with "show all" and "stop keeping". It also marks "the dispatcher of this run saw it", "over the limit, not given to the next run" and "could not be read, skipped when the run started". It lives in the run view rather than on the project's title because a project title is only a group without a page of its own. In the timeline, every assignment a member finished with a non-empty reply has a "Keep…" action.

### The Windows launcher

Goal: Windows users get CrewDesk with a double-click, no terminal. Members must run in WSL (section 8), so the launcher starts the server in WSL and opens the page on Windows.

- **Install**: run `crewdesk install-shortcut` in WSL. It copies the package's `windows/crewdesk-launcher.ps1`, `windows/crewdesk-wsl.sh` and an icon to `%LOCALAPPDATA%\crewdesk\`, puts `CrewDesk.lnk` on the Windows desktop (no console window, for the current WSL distribution) and `Stop CrewDesk.lnk` next to the launcher (the same launcher with `-Stop`). `--dry-run` only says what it would do. From a source tree, `scripts\windows\crewdesk-web.cmd` runs the launcher directly.
- **On a double-click**:
  1. If a server this launcher started is still running, it asks `/api/session` with the token in `%LOCALAPPDATA%\crewdesk\serve-<port>.token`; on 200 it only opens a window (a new one each time, also when one is already open).
  2. If something else answers on the port (a CrewDesk started in a terminal, or another program), it says so and stops, without touching it.
  3. It asks WSL which CrewDesk to run: the installed `crewdesk` command first (found by a login shell, so pipx's `~/.local/bin` counts), else `python3 -m crewdesk` in a source folder.
  4. It makes the token itself, hands it to the server in the environment variable `CREWDESK_SERVE_TOKEN` (the server takes it out of the environment at once, so members never see it), starts the server with no window and its output in `serve.log` in the WSL data folder, and waits until the server answers with that token.
  5. It keeps the token in `serve-<port>.token` and opens `http://localhost:PORT/#token=…`: in a window of its own with Chrome's or Edge's `--app` where available (with its own browser profile folder `%LOCALAPPDATA%\crewdesk\browser-profile\`, so it gets its own taskbar button), else in the default browser.
- **When a token is handed over**, the server prints only the address without it and says the launcher provides the token, since its output goes to `serve.log`. Neither script writes the token or an address containing it into logs or error messages (with `-NoBrowser` the launcher prints the address with the token in its own console, which is what the user asked for).
- **When the token file is removed**: after the page's "Stop the server", Ctrl-C or SIGTERM makes `crewdesk serve` return, `crewdesk-wsl.sh` removes it on the WSL side (the launcher hands it the file's path through `WSLENV`; it runs the server as a child, waits for it to exit, then removes the file, also when the server exits with an error); `Stop CrewDesk.lnk` removes it on the Windows side too; and at the next start a token that no longer works (the server answers with anything but 200, or nothing listens on the port) is removed, so a file left behind by a killed server or a power cut is cleaned up then (a server that does not answer within 2 seconds keeps its file, so a busy server's token is not deleted).
- **Only its own file is removed**: the launcher requires the file to be directly in `%LOCALAPPDATA%\crewdesk\`, named `serve-NUMBER.token`, and a plain file (not a folder, not a link); the WSL script requires an absolute path without `.` or `..`, directly in a folder named `crewdesk`, named exactly `serve-PORT.token` for this port, a plain file and not a link; otherwise it logs that it will not remove it.
- **Stopping**: `Stop CrewDesk.lnk` has the WSL side send SIGTERM to the server (as Ctrl-C: a working run is interrupted and stays resumable), waiting up to about 70 seconds. The page's "Stop the server" works too.
- Why keep a token file at all: without it, a second double-click could not know the running server's token, and could only report "port in use" or start another server. Keeping it in the user's own folder and removing it when the server stops is the compromise between reuse and exposure.

## 13. Testing

- **Fake CLIs**: each real tool has a fake executable that prints the same kind of event stream, at no cost and without network. Engine and adapter tests run on them.
- **Guard rules**: every rule has "should block" and "should allow" cases.
- **Dispatcher**: a scripted fake dispatcher covers malformed output, assignments above a ceiling, loops, ignored questions to the user, and so on.
- **Page**: the decisions in `logic.js` have unit tests (run when Node.js is installed, skipped otherwise); the server's API is tested over real HTTP on 127.0.0.1, with scripted members that run whole tasks.
- **Smoke tests with real tools**: `scripts/smoke_real.py` and `scripts/smoke_dispatch.py` run only with `CREWDESK_REAL_SMOKE=1`, by hand, never in the automatic suite (they spend the user's subscription quota and API balance).
- The tests run on Linux / WSL2 and on Windows, from the repository root: `PYTHONPATH=$PWD python3 -m unittest discover -s tests` on Linux / WSL2, `PYTHONIOENCODING=utf-8 python -m unittest discover -s tests` in Git Bash on Windows.

## 14. Distribution

- Published on PyPI as `crewdesk`; installed and run with `pipx install crewdesk` or `uvx crewdesk`. The page and the Windows launcher are in the package.
- No code signing, no automatic updates.
- No vendor's CLI is bundled; users install and sign in to them themselves. `crewdesk check` checks for each member whether its tool is installed, signed in, and which levels it has.
- Platforms: Linux / WSL2 and macOS arm64 (`agy-cli`, `dsh-cli`, `codex-cli`; `claude-cli` not yet verified on macOS). On Windows, run it inside WSL2 (with the launcher opening the page on the Windows side).

## 15. Status and what has been verified

As of these documents for 0.1.0:

| Area | Status |
|---|---|
| claude-cli, agy-cli, dsh-cli at all four levels | Measured with the real tools on WSL2 (Ubuntu 24.04); every level checked both ways: what is allowed works, what is forbidden did not happen |
| codex-cli at `read` and `run` | Measured with a real model on WSL2; `chat` and `edit` are not offered |
| openai-compatible | Measured against DeepSeek |
| Dispatch loop, guards, snapshots and undo, message box and modes, project record | Covered by unit tests; complete runs with real members done many times on the page and the command line |
| Members on native Windows | No level declared |
| macOS (arm64) | Verified on macOS 27.2 (arm64): `agy-cli` 1.6.4 (4 levels), `dsh-cli` 0.4.0-rc.1 (4 levels, outer Seatbelt box), `codex-cli` 0.180.0 (`read`/`run`, native Seatbelt + `GIT_CONFIG_GLOBAL=/dev/null`). `claude-cli`, Intel Macs and real `openai-compatible` runs on macOS are not yet verified |
| Python versions | 3.10 or later required; the full test suite has been run on 3.10, 3.11 and 3.12 on WSL2 and on 3.12 on Windows (on 3.10 the six tests that read `pyproject.toml` are skipped, as `tomllib` arrived in 3.11) |
| Recognising network errors | Only dsh's error was seen on a real outage; the rest is inferred from documentation |
| Real output of each CLI when signed out or out of quota | Never met; the mapping is tested on fake CLIs only |
| Windows launcher | Its parts have unit tests. Tested by hand on Windows 10 with WSL2 (Ubuntu 24.04, not WSL's default distribution), Chrome and Edge, with 0.1.0 installed by `pipx`: making the shortcuts, starting with no terminal window into a separate app window, stopping from the page and from the `Stop` shortcut, the token and pid files removed and the port freed afterwards, no token in `serve.log`, reaching the server with a VPN on (wsl-vpnkit). A second double-click opens another window. Not tested yet: the message for a CrewDesk the launcher did not start, falling back to the default browser, Windows 11, a `uv tool install`; see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#3-the-windows-launcher-and-desktop-shortcut) |

Item-by-item records are in [CLI-NOTES.md](CLI-NOTES.md).

## 16. Open questions

- **Can a member resume its previous session?** Every assignment starts a new session now. A candidate: the dispatcher may choose to resume in its decision, with a new session still the default.
- **A "can run commands but not write" level for reviewers?** Only the four standard levels exist now.
- **Limit rework rounds, ask writers to attach test output, give expensive models only small changes**: these may cut cost and loops; which comes first waits for more real use.
- **Removing snapshot refs by run age, in bulk**: snapshots are kept forever now and removed one run at a time.
- **Parallel races and splits**: several members, each in its own worktree, changing code at the same time.
- **The "API-key members only" switch** (section 10).
- **Usage of subscription members**: subscription members count no USD now; later the page might show how much of each vendor's quota was used, if the CLIs can report it.
- **Can the dispatcher's member debate?** It is only the judge now.
- **A native Windows sandbox**: whether it is worth the work.
- **When to move the page to a framework**: when the plain page becomes hard to grow.

## 17. Orca

[Orca](https://github.com/stablyai/orca) (MIT) is a desktop app that runs several coding CLIs and also has orchestration where one AI splits a task among workers. The features overlap, so the position is: CrewDesk's engine, page and command-line mode are the product, and Orca is one possible shell to run CrewDesk in.

- **Why CrewDesk is not built on Orca**: the guard rules must be enforced by CrewDesk's own code. Orca sets the permissions of the members it starts by its own defaults (what was measured is in [CLI-NOTES.md](CLI-NOTES.md)), and an AI can call its command line directly; with the dispatcher and guards as an Orca plugin, "no AI can change them" could not be guaranteed.
- **The rule when combining them**: Orca only starts CrewDesk (CrewDesk's command-line mode or `crewdesk serve` in an Orca terminal), and members are always started by CrewDesk's engine at each assignment's level. Orca must not start members to take part in a run, or they would bypass the dispatcher and the guards.
- **How**: only by running CrewDesk in an Orca terminal; there is no Orca plugin. The engine talks to the outside only through the events and commands in `protocol.py`, which was meant for more than one shell from the start. Steps and caveats are in [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## 18. The project record

### The problem

| Layer | What it is | Memory |
|---|---|---|
| Project | A code folder that lives on | The project record (this section) |
| Run | One request of the user, from start to end | Complete, in the run's event log |
| A member's session | What a member remembers while started once | New for every assignment; members pass things on through "attach" (section 5) |

Ended runs are not reopened, and the next request starts a new run; yet working on a project usually means many requests in a row. Without a project layer, a new run's dispatcher and members do not know what the previous run did or what the user decided.

Two approaches are common: every member reads the same ever-growing chat history, compressed into a summary when it gets long; or members' sessions stay open and memory is left to each CLI's own files. The first makes every member read everything, which costs a lot, and AI summaries make mistakes that pile up; with the second each tool remembers its own way, and there is no single set of facts that all members share and the tool maintains.

### Two different things, kept apart

| | Project record | A notes document in the project |
|---|---|---|
| What | A factual summary of what each run did | A document for people and AIs: what the project is, why things were decided, where it stands |
| Written by | The engine, from the event logs, without an AI | Members, and people may edit it |
| Can it be wrong? | No; it can be recomputed from the logs at any time | Yes; someone has to review it |
| Costs quota? | No | Yes |
| How | An engine feature, below | Not an engine feature, below |

### Design of the project record

- **Content**: one section per run: the user's request, every question the user answered (question and answer word for word), which files changed, the dispatcher's final report with the reviews and tests the engine recorded from the log, and how the run ended (finished, ended by the user, unreviewed changes or not).
- **No file of its own**: computed from the logs of the project's earlier runs when a run starts, so it cannot disagree with what happened.
- **Kept in the data folder**, not in the user's repository. Why: it holds the user's own words, which should not go into git by default; it keeps git status clean; it does not have to work around snapshots and undo. The cost: members cannot read it themselves (the engine puts it into the prompt), and it does not move to another machine (nor do the logs).
- **Use**: put into the dispatcher's prompt when a run starts. The latest few runs in full (default 5, setting `project_record_runs`), each older one in one line. No AI compression: only the dispatcher reads the record, and members get only what is attached by name; AI summaries make mistakes that pile up.
- **Keeping replies** (step 2): the dispatcher or the user can keep a step's complete reply under a name, visible to later runs, and attach the full text to a member by name.
- **Passes the same secret filter as the event log.**

Built in two steps: first what the engine records on its own plus commands to show it, then keeping replies. Both are implemented.

### A notes document in the project (not an engine feature)

It is an ordinary file in the project. Asking a member to update it is an ordinary assignment, under the usual guards: the first write needs the user's approval, and another member reviews it. A user who wants it adds a line to the playbook (for example "update the project notes before finishing"); the engine treats it like any file. Whether to commit it is the user's choice.

The engine never touches the CLIs' own memory files (`CLAUDE.md`, `AGENTS.md` and so on): they are the user's, and each tool reads only its own.

The project record does not replace "attach": the record holds what stays valid (the user's decisions, what was done, kept specs); one-off content (such as this round's review comments) is still attached.

### Step 1: what the engine records

**Recognising the same project**: when a project runs its first task, a random id is written into the project's `.git` folder (file `crewdesk-project-id`, one line of 32 hex digits) and recorded in the run's log; runs with the same id belong to the same project. It lives in `.git` because it survives renaming and moving the folder, and stays out of the working tree.

| Case | How it is recognised |
|---|---|
| Git repository with an id | By the id. It survives renaming and moving the folder, so the record continues |
| Git repository without an id | The first run writes it. Before writing, the engine asks safe git for `git rev-parse --git-common-dir` and writes only if it matches the common git directory it read itself; on a mismatch, without git, or with git older than 2.32 nothing is written and the project is recognised by path, with the reason |
| Subfolder | Belongs to its repository, same id |
| Linked worktree of the same repository | The id is in the common git directory, so all worktrees share one id and one record |
| A `git clone` | Clone does not copy this file in `.git`, so it is a new project and gets a new id at its first run |
| A copy of the whole folder (with `.git`) | The id is copied too, and both folders count as one project (not handled) |
| Not a git repository | Nothing is written; recognised by folder path, and the record says "by path" |
| An id file with bad content | Left alone; recognised by path, with a note |
| Older logs without an id | By path: if the folder it ran in is this folder, or a folder any run of this project (same id) ran in, it belongs to this project |

Reading the id needs no git: the engine reads `.git` (a folder, or the `gitdir:` line in the `.git` file of a worktree or submodule) and the `commondir` file, honouring `GIT_CEILING_DIRECTORIES` as git does. Paths are normalised before comparing (case-insensitive on Windows).

**One section per run** (from replaying that run's log): the user's request; every question the user answered (word for word); open questions; files changed; the dispatcher's final report, followed by the reviews and tests the engine recorded when the run finished (absent in older logs and in runs without any); how it ended: finished, ended by the user (with the note written then), not ended (waiting for the user, or interrupted and perhaps still running), and whether any changes were not reviewed or tested by another member, and which. Messages and modes during the run are not part of the record.

**What the dispatcher sees**: right after the opening identity paragraph and before "Team", the dispatcher's prompt has a section "Project record": the latest `project_record_runs` runs in full, each older one in one line (start time, how it ended, the first 120 characters of the request); oldest first; headed by a note that the engine took it from the logs, no AI wrote it, and it may be out of date, so the code wins. The section is fixed when the run starts and written into the run's log as the `project_record` record (how the project was recognised, which earlier runs and their content, which logs were skipped); every turn builds it from that record, so a resumed run's prompt does not change, and later changes elsewhere do not affect it. The starting run is not in its own record. Members do not see it.

**Bad logs**: earlier logs that cannot be read, are corrupt or half written never stop a new run: they are skipped, and the record and the terminal line say which file and why. The runs shown in full are replayed completely, and a bad one is skipped and replaced by an older one; the one-line runs read only the first and last few records, so damage in the middle goes unnoticed.

**Commands for the user**:

```
crewdesk record [--project DIR] [--all]          # default: the current folder; what the dispatcher sees, --all shows every run in full
crewdesk record [--project DIR] --markdown        # Markdown to the terminal, every run in full
crewdesk record [--project DIR] -o FILE [--force]  # write it to a file the user names; an existing file needs --force
```

`record` only reads; it never writes an id into the project. When `run` starts, a line in the terminal says how many earlier runs the dispatcher was shown, how the project was recognised and which logs were skipped; `show` has the same line.

**Speed**: when a run starts, only the first three lines of each log are read to find its project, and only the runs shown in full are replayed completely. One measurement (WSL): 200 logs of 1.2 MB each, computing the record at the start of a run took about 0.3 s; exporting 100 of them belonging to one project, all in full, took about 5 s. So there is no cache file.

### Step 2: keeping replies

**Keeping one**:

- **The dispatcher**: any ordinary decision (`assign`, `ask_user`, `finish`) may carry `"keep": [{"step": "a3", "name": "spec"}]`. The `keep` guard checks first: the step is a member assignment of this run finished with a non-empty reply (not a dispatcher turn, not failed, not in progress); the name is one line, not empty, without leading or trailing spaces, at most 60 characters; names in one decision are unique (ignoring case); at most 10 per decision. If any item fails, the whole decision is sent back, neither recorded nor carried out, and the reason lists the steps that can be kept. Otherwise the decision is recorded first, then one `kept` record per item: `{"name", "assignment_id", "member"}`, source dispatcher. The reply is not copied: it stays in the step's own record and passes the same secret filter when shown. Keeping takes effect when the decision is read; if another guard then stops the decision's assignment, the keep stands. The special decisions inside modes (a debate's verdict, a split proposal) do not take `keep`.
- **The user**: "Keep…" under a member's finished reply on the page, with a name, or `crewdesk record --keep RUN_ID STEP NAME`. Replies of ended runs can be kept too, since their logs are not written. A name already used by another reply in the project needs an explicit replace (the page asks again; the command line needs `--replace`).
- **Stop keeping**: "Stop keeping" in the page's kept replies, or `crewdesk record --remove-kept NAME`. Any kept reply can be removed, whoever kept it. What is removed is "the reply kept under this name at that time": if someone later keeps another reply under the same name, it shows again.

**Where the user's keeps and removals go**: `kept.json` in the data folder, with the same rules as `groups.json`: every change rereads it under a lock, changes it, writes a temporary file and swaps it in; a lock not had within two seconds is refused (`busy`); when the file cannot be read or is invalid it is not overwritten, the page and the command line name the file and the reason, a starting run then gets no kept replies at all (listed as skipped), and nothing can be kept or removed until the file is fixed or deleted. Format:

```jsonc
{
  "version": 1,
  "kept":    [{ "name": "spec", "run_id": "…", "step": "a3", "at": "…", "project_id": "32 hex digits or null", "workdir": "that run's folder" }],
  "removed": [{ the same fields: which reply was shown when it was removed, and when }]
}
```

`project_id` and `workdir` record that run's project, so it is known even after that run's log is gone. Each list holds at most 2000 entries.

**Which ones count**: the `kept` records in the logs of the project's runs, plus the entries in `kept.json` that belong to the project. For one name (ignoring case) the latest keep wins; if the user removed the name after it (or at the same moment), it does not count. To find the dispatcher's keeps, only lines containing `"type":"kept"` are parsed in each log, and the result is remembered by file size and modification time, so logs without keeps are read once and never replayed.

**What the dispatcher sees**: when a run starts, the keeps that count in the project, newest first, up to `project_record_kept` (default 10): each one's complete reply is replayed from its run's log, cut to the first `project_record_kept_chars` characters (default 1500, minimum 200), and frozen into the run's `project_record` (fields `kept`, `kept_limit`, `kept_chars`) together with name, run, step, member, who kept it, when, the full length, the full text's sha256 and whether it was cut. Those over the limit are recorded with name, origin and time only (`kept_left_out`), and the dispatcher sees one line saying these were not given and cannot be attached in this run. A reply whose log is gone or unreadable, or whose step is no longer a finished member reply, is skipped and recorded in `skipped`, and an older one takes its place. The prompt ends the project record section with "Kept replies": these are complete replies kept earlier, the latest keep of a name wins, each was right when kept and may be out of date now, the code wins when they disagree, and to give a member the full text it writes `"kept:NAME"` in `attach`. Because it is frozen in the log, a resumed run's prompt does not change. When the project has no keeps, none of these fields are written, and the prompt is exactly as in step 1.

**Giving a member the full text**: `"kept:NAME"` in `attach` (ignoring case; step ids contain no colon, so it never clashes with a step). The engine looks first for a reply the dispatcher kept in this run, then for the ones frozen in the project record; for the latter it rereads the full text from the original run's log and compares it with the sha256 frozen then, sending the decision back if they differ (the log changed since) or the text cannot be read. Names over the limit or unknown are sent back by the `attach` guard, which lists the names that can be attached. The full text counts towards `max_attach_chars`. In the member's brief the section names the run and step, the author and when it was kept, and says it may be out of date and the code wins.

**Within one run**: a reply the dispatcher kept in an earlier decision can be attached as `"kept:NAME"` in a later one. Replies the user keeps on the page are not written to the run's log, so they count from the next run on; within this run the step id works.

**Command line**: the output of `crewdesk record` already includes the "Kept replies" section the dispatcher sees (not cut with `--all` and `--markdown`), and there are:

```
crewdesk record [--project DIR] --kept                 # list the project's kept replies
crewdesk record [--project DIR] --show-kept NAME       # print one in full
crewdesk record --keep RUN_ID STEP NAME [--replace]    # keep one; uses that run's project
crewdesk record [--project DIR] --remove-kept NAME     # stop keeping it
```

Only one of these options at a time, and none with `--all`, `--markdown` or `-o`.

## 19. The message box and modes

The user can talk to the group while a run is going, name one member directly, or have several members work on one thing in a fixed way. Items 1 to 7 (the message box, normal messages during a run, the queue, the box after a run ends, "/", "@name") are the first batch; items 8 to 13 (race, split, debate, and who carries them out) are the second batch; both are implemented. Item 14 is for later.

Races and debates are run by the engine in fixed steps, a second way of running besides the dispatcher plus guards; the guards still check every assignment.

**The message box**

1. A message box at the bottom of the run, with a row of modes above it: normal, race, split, debate; "@name" is written in the message. After sending, the mode goes back to normal. Starting a run uses the same box: the first message is the request.
2. Messages can be sent while a run is going. A normal message is recorded and does not interrupt the member at work; the dispatcher sees it on its next turn and adjusts. A normal message sent while the run waits for you (a question, an approval, a budget…) is recorded the same way, and the waiting card is left as it is.
3. "@name", race, split and debate messages sent during a run are queued until the current step finishes; the page says which step they wait for.
4. After a run ends, the box becomes "start a new run in this project": ended runs are not reopened; the new run sits under the same project and is linked through the project record.
5. "/" skills are not offered: claude members run with `--restricted`, and a measurement showed that project and user skills load only without `--restricted` (see [CLI-NOTES.md](CLI-NOTES.md)), which also guards "no settings files, file tools stay in the project"; agy and dsh have no skills. To have a member follow a skill in the project, write "follow that `SKILL.md`" in the request. A message starting with "/" is sent as a normal message, with a hint below the box that it is not treated as a skill.

**@name (straight to that member, without the dispatcher)**

6. The engine creates an assignment for the user: the named member, with the message as the brief, plus what members normally see. Read-only by default; next to the box the user can choose "edit" or "run", up to the member's ceiling, and optionally attach a `[checks]` role (such as `review` or `test`; none by default). When a `[checks]` role is attached, writer/reviewer rules apply and the finished step counts in check facts and `finish.checks`; without one it does not count as a review or test. Approval before the first write and review or test of changes by someone else still apply.
7. After the reply, the run returns to where it was: running on (the dispatcher sees the reply on its next turn) or waiting as before. A run that started with "@name" waits for your next message after the reply, without calling the dispatcher; a later normal message calls the dispatcher.

**Race (one after another)**

8. The user ticks the members who take part, at least 2.
9. Each makes a copy from the same starting point: when one finishes, its snapshot is recorded, the project goes back to the start, and the next one begins. Then a member who did not race compares the copies and recommends one; the user picks one (or none) on a card, and the engine puts that copy back. Time and cost scale with the number of racers. A read-only race (comparing plans and answers only) needs no snapshots and puts nothing back.
10. Approval before the first write: once at the start of the race, for the whole race.

**Split**

11. The dispatcher first proposes how to split and who gets which part, and the work starts after the user approves or edits it; or the user writes one part per member. The parts are then done one after another, followed by the usual testing and review.

**Debate**

12. The user ticks the members who take part (at least 2), all read-only, assigned in order to for, against and neutral. Round 1 is independent; round 2 attaches all round-1 statements. The dispatcher judges, and its verdict may carry questions for the user.

**Who carries them out; later**

13. Races and debates run in fixed steps by the engine, so the outcome is predictable and the dispatcher costs nothing (except the judge's turn in a debate); splits are given to the dispatcher, which assigns the parts as the user approved.
14. Several members changing code at once, each in its own worktree, is for later, in line with "no parallel writes" in section 1.

**Cost**: races and debates take a multiple of the number of members in steps, all counted against the step limit for member assignments; before sending, the page says how many steps and which members. For tools that report no cost, USD budgets cannot limit them.

**The dispatcher's member**: every member should be able to fill every position, so the dispatcher's member has as few limits in modes as possible:

- "@name" can name it: a message starting with "@its name" is the user's direct assignment of that member, like any other (levels up to its own ceiling, guards as usual; the user assigned it, so `self_assign` does not fire). A message without @ still goes to the dispatcher to decide.
- It can race; while racing it cannot compare. When not racing it can compare (read-only).
- A split can give it a part, whether the user wrote the split or the dispatcher proposed it. When the dispatcher's proposal includes parts for itself, the split card says which, and approving the split approves those parts; afterwards an assignment carrying such a part's number does not pause for `self_assign` (the `split` guard has checked that the part was approved for it and is not done, and the parts come from the log, which the dispatcher cannot change). Other file-changing work it gives itself during a split still pauses. Approving a split is not a write approval; the first write is approved as for anyone else's part.
- In a debate it is the judge and cannot debate (section 16).

### The first batch

- **Recognising "@name"**: only an "@name" at the start of the message counts (spaces before it are fine); names ignore case, and a trailing `.`, `-` or `_` is not part of the name. An unknown name at the start, two members named in one message, or a member's name in the middle of a normal message (like "please have @cat look") is refused with the reason, and nothing is written. Email addresses and unknown "@words" in the middle (like `Java's @Override`) are sent as normal messages.
- **Levels**: read by default; chat for chat-only members. The page lists levels only up to the member's ceiling, and the server checks again against the ceiling and the levels the member's tool supports.
- **Direct assignments**: the brief is the message, plus the user's original request (unless the run started with this message), all answers, open questions, normal messages from the user during the run, and the files changed so far. It has no role and is not a review or test; the guards apply as usual: first-write approval, no file changes while a question is open, budget, step and loop checks. When a guard stops or pauses it, the timeline says it was "your message mN".
- **Queue**: "@name" messages during a run go one by one in the order sent, after the step that is running; with nothing running they start at once. While the run waits for you, read and chat direct assignments start at once and the waiting card stays; those that change files, run commands or would pause themselves wait until you deal with the card. An exception: when the run stopped at a budget limit, a read-only "@name" would hit the same limit, so it waits too, until you deal with the budget card. Below the box the page lists queued messages and what each waits for. The queue is computed from the log, survives a restart, and runs first on resume.
- **Pauses about a message**: when a guard pauses because of your message, the card says which message, and besides the usual choices offers "drop this message" (drops only this direct assignment; the dispatcher's held decision is untouched).
- **A run that starts with "@name"**: the hint below the box says who gets it directly and at what level. After that member replies, the run waits for your next message (so does a run that started with a debate or race; the engine's text and the page say how the run started): this is a pause (kind `message`, whose only choice is "end run"), so it appears in the list, the tab title's count and notifications like any other pause. A later normal message calls the dispatcher, which takes over from there; another "@name" is still assigned directly and the run waits again afterwards.
- **Command line**: `show` and `steps` show these records (who sent which message, assignments "you made"). `resume` at "waiting for your next message" says that messages are sent on the page, takes `stop` to end the run, and otherwise leaves it waiting. The command line cannot send messages; `crewdesk run "@ann …"` is still an ordinary request.

### The second batch

- **Common to all three modes**: the message is the work to do. Debates and races need at least 2 ticked members. The message cannot also start with "@name" (refused, code `mode_with_name`). Mode messages are queued until the running step finishes, there is no pause, and no other mode is in progress.
- **How each step runs**: debate statements, each race copy and the comparison are assignments the engine creates for the user. They carry `step` and pass the guards as usual: steps, budget, loops, first-write approval. The dispatcher's judging turn and its split proposal are turns of its own, counted as dispatcher turns and cost. None of these steps counts as a review or test. Meanwhile the dispatcher does not take turns and "@name" messages wait (except after a split is approved, below).
- **Start and end**: a mode's start and end are each recorded as `mode`. The end says the outcome: `done`, `stopped` or `failed`, with the reason. Afterwards the run returns to where it was: running on, with the dispatcher seeing the result on its next turn; a run that started with a debate or race waits for your next message. The dispatcher's prompt gets an extra section only when the run has such messages.
- **Errors and the user ending things**: when a step of a mode runs into trouble, the run stops for the user and the card says which step of which message. Such trouble: a guard needs the user's decision, the dispatcher's turn gives no usable reply, a race cannot get back to the start. Choosing "back" on such a card ends the mode and the run goes on. Ending the whole run during a race first puts the project back at the start, then records the mode's end and the run's end. After a crash, resume carries on with the next step from the log.
- **Debate**: everyone is read-only (chat-only members chat), within their ceilings. In the order ticked: for, against, neutral, starting again with "for" when there are more. In round 1 each sees only the question and its own side. In round 2 each gets all successful round-1 statements attached, at most `max_attach_chars` in all, each cut in proportion when too long. A member that fails is marked in the timeline and the debate goes on. When every statement fails, the debate has failed and no judge is called. Finally the dispatcher judges in a turn of its own, answering only with a verdict `{"action": "verdict", "say": …, "questions": [...]}`; `questions` is optional, at most 10, written as in `ask_user`; it cannot assign work. With questions the run stops to ask the user, and the debate ends once the user answers (or leaves them for later). An unusable verdict pauses the run: retry, back, or end the run.
- **Race**: the level is `edit` by default; the page lists only levels every racer has, and the server checks again. A file-changing race needs snapshots, otherwise it is refused (`no_repo`); a read-only race takes no snapshots and puts nothing back. The comparer is by default the first member of the team who does not race, is not the dispatcher and can read or chat; without one, the dispatcher's member (when it does not race). The user can choose someone else, or "nobody"; when nobody can compare, nobody does, and the "What will happen" line says so. When the dispatcher's member compares, it is an ordinary member assignment: read-only, within its ceiling, with its member model and effort, under the usual guards.
  1. First-write approval is asked once (before the first racer, when the run has not been approved yet), and the card says it covers the whole race; with `write_approval` set to `every`, the race still asks only this once.
  2. Racers go one after another in the order ticked, each with the same task. Each takes snapshots before and after, then the engine puts the project back at the start with one undo before the next one begins. Nobody sees another's copy.
  3. A racer that fails is marked in the timeline, its changes are put back too, and the race goes on. When no copy can be kept, the race has failed and the project stays as at the start.
  4. The comparer sees each copy's files, diff (cut to `max_attach_chars`) and final reply, and ends with a line `PICK: aN` or `PICK: none`. The engine accepts only copies that can be kept; anything else counts as no recommendation.
  5. The run stops at a card to pick a copy (pause kind `race`): keep one, none, or end the run. The card says who made each copy, whether it can be kept, which one the comparer recommends, and its diff can be looked at under "Changes". After a pick the engine puts that copy back (section 9). On a conflict nothing is touched, a `pick_refused` record lists the conflicts, and the card comes back for another pick.
  6. The copy put back counts as that racer's change. Before the run ends, another member must review or test it; the comparison does not count.
  7. When a race hits a budget limit and the user chooses "back", the race ends without a pick. Every copy that was put back can still be recovered by undoing that put-back under "Changes and undo".
  8. A known risk: when the normal undo is refused while going back to the start, the engine forces it, so files the user edited during the race are overwritten (a snapshot taken before the undo keeps them).
- **Split**:
  1. When the dispatcher proposes a split, it answers in a turn of its own with only `{"action": "split", "say": …, "parts": [{"to": member, "part": what to do}, ...]}` or `{"action": "no_split", "say": …}`. At least 2 parts, each for a different member.
  2. The proposal is recorded as `split_plan` and the run stops at a split card (pause kind `split`): approve (after editing each part's member and text if wanted), no split (this split ends and the run goes on), end the run. When the dispatcher says "no split", the split has failed and the run goes on.
  3. When the user writes the parts, there is no proposal step: the message itself is the user's decision.
  4. After approval the dispatcher assigns the parts one by one with `"part": n` in its decisions (the reply format in its prompt lists `part` as optional, and the split section says every part needs its number). The `split` guard checks that the part was approved for that member and is not done; the dispatcher's prompt lists every part and whether it is done. When all parts are done the split ends, and the dispatcher arranges testing and review as usual. Parts not done count in `finish_check` when it wants to finish (the user can finish anyway).
  5. While the dispatcher proposes and waits for approval, "@name" messages wait; after approval they run as usual. Other mode messages wait until the split ends.
  6. **Removed parts**: when the user empties a part's text on the card of a dispatcher's proposal and approves, that part counts as "not to be done". This exists because otherwise the dispatcher cannot tell that the user dropped it, and may assign that work again after the split as an ordinary assignment (the original request asks for it).
     - Matched by position: the emptied row is the part at the same position in the proposal. Rows with a changed member or text are not removed; approving unchanged removes nothing. When the number of rows sent does not match the number of proposed parts, rows cannot be matched to parts, so it is refused and nothing is written (the page always sends one row per part; the command line can only approve unchanged).
     - Record: the removed parts, with the member and text the dispatcher proposed, are logged with the approval (`removed` in `user_reply`) and computed on replay. A split sent back has no approval and removes nothing. With several approved splits in a run, the removals of each count.
     - The dispatcher is told: every later dispatcher turn of the run has a section: the user removed these from your proposal; the user does not want this done in this run, neither as a part nor as an ordinary assignment, for no member, even if the original request asks for it; unless the text of an approved part, the user's note at approval, or a later message from the user asks for it. The final report follows what was actually done: only parts that were in the end not done are reported as "not done, as the user chose"; parts the user later asked for and that were done are reported as done, and by whom. The judge's turn in a debate does not get this section.
     - Members are told: after approval, every member assignment in the run (split parts, later ordinary assignments, "@name") gets a paragraph after the user's request: the user removed this work from the run; do not do it even if it looks forgotten, unless your assignment asks for it. The engine adds it; it does not rely on the dispatcher passing it on. Race, debate and comparison steps do not get it.
     - This is prompts plus records, **not a guard**: no code decides whether an assignment "is" the removed work. It guards against members acting on their own, not against the dispatcher assigning the removed work.
     - A split the user wrote has no removed parts.
     - Page: the split card's hint says that emptying a part removes it and that the dispatcher will be told not to do it; to have that work done anyway, put it into another part or say so in the note to the dispatcher. The approval entry in the timeline lists the removed parts.
- **Command line**: `resume` can answer these pauses. The pick card lists every copy, the recommended one and the command to see each diff, and takes a copy's number, `none` or `stop`. The split card can only approve unchanged, send back or end; editing parts is done on the page. `show`, `steps`, `diff` and `undo` know these records: the engine's put-backs and restores take a line each in `steps` and can be undone with `undo`. The command line still cannot send messages.
- **Project record**: unchanged; modes are not included.
