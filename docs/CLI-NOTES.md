# CLI field notes and capability comparison

中文：[CLI-NOTES-zh.md](CLI-NOTES-zh.md)

These notes record how the coding CLIs and the OpenAI-compatible API that CrewDesk works with actually behave: how each is called, which of the tool's own switches each level maps to, what was measured on the real tool, and what is still unverified. CrewDesk's adapters declare only the levels that were measured to be enforceable on the real tool, and these notes are the evidence. For the levels and the overall design see [DESIGN.md](DESIGN.md); for installing and using CrewDesk see [README.md](../README.md); for common problems see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

Every finding says what it rests on:

- **Measured**: run on the real tool with a real model, with the result checked on disk or in the output. Date and version are given.
- **Documented**: based only on the vendor's documentation or `--help`; not checked on a real run.
- **Inferred**: follows from measured behaviour or the documentation, but was not tested on its own.
- **Fake CLI only**: unit tests simulate the output with a fake CLI; the real tool's output in that situation has not been seen.
- **Unverified**: not tested, and no reliable source either.

The four levels (defined in [DESIGN.md](DESIGN.md)):

| Level | Name | Meaning |
|---|---|---|
| Chat only | `chat` | No tools at all |
| Read only | `read` | Can read and search files, cannot change them |
| Edit files | `edit` | Can change files inside the project folder, cannot run commands |
| Edit files + run commands | `run` | Commands run only inside a sandbox |

## Contents

- [Capability table](#capability-table)
- [How it was tested](#how-it-was-tested)
- [Environment](#environment)
- [claude-cli](#claude-cli)
- [agy-cli](#agy-cli)
- [dsh-cli](#dsh-cli)
- [codex-cli](#codex-cli)
- [openai-compatible](#openai-compatible)
- [Sign-in commands](#sign-in-commands)
- [The bubblewrap box](#the-bubblewrap-box)
- [WSL and VPN](#wsl-and-vpn)
- [Tools without an adapter](#tools-without-an-adapter)
- [Orca](#orca)

## Capability table

The table follows the code on `main`: levels come from each adapter's `VERIFIED_LEVELS` (`supported_levels` for openai-compatible), the network, `.git`, approval and cost columns come from `LIMITS`, and the model list source is the `models_source` that `model_list()` returns. The "Tools" table on the settings page shows the same four limit columns.

| Adapter | Measured version | Levels declared on Linux / WSL | Network at run | Writes `.git` at run | Action that needs approval | Cost source | Model list source | Reporting and connections turned off by default |
|---|---|---|---|---|---|---|---|---|
| `claude-cli` (Claude Code) | 2.1.337 | chat, read, edit, run | No (measured) | Yes (measured) | Only that action is refused; the turn goes on | `tool`: reported by the tool (an estimate on a subscription) | `builtin`: aliases haiku, sonnet, opus, fable | 5 environment variables: telemetry, error reporting, nonessential traffic, feedback survey, auto memory (documented) |
| `agy-cli` (Antigravity CLI) | 1.5.25 (WSL; 1.6.4 on macOS) | chat, read, edit, run | No (measured) | No (measured) | The whole turn ends at once with no reply (measured) | `none`: tokens only | `live`: `agy models`; `none` when that fails | Feedback survey only; telemetry is an account setting the command line cannot change; nothing set for update checks |
| `dsh-cli` (DeepSeek Harness) | 0.2.2-rc.5 (WSL; 0.4.0-rc.1 on macOS) | chat, read, edit, run (needs bubblewrap on Linux, Seatbelt on macOS) | Yes (measured) | No (measured) | Only that action is refused; the turn goes on | `estimate`: from the prices in the settings | `live`: `GET /models`; `builtin` when that fails: deepseek-flash, deepseek-v4-pro | Two telemetry rows off in the patch, plus `DSH_TELEMETRY_MODE=DISABLED`; nothing set for update checks |
| `codex-cli` (Codex CLI) | 0.177.4 (WSL; 0.180.0 on macOS) | read, run (needs bubblewrap on Linux, native Seatbelt on macOS; chat and edit not offered) | No (measured) | No (measured) | Only that action is refused; the turn goes on (inferred) | `none`: tokens only | `live`: `codex debug models` (for the signed-in account); when that fails or gives back exactly the bundled catalog, `bundled`: `codex debug models --bundled` (the shipped catalog, marked as not checked against the account); `none` when both fail | 6 `-c` keys: analytics, feedback uploads, 3 OpenTelemetry exporters, update check at start |
| `openai-compatible` | Against the DeepSeek API | chat (every platform) | Not applicable | Not applicable | Not applicable (no tools) | `estimate`: from the prices in the settings | `live`: `<base_url>/models`; `configured` when that fails: the `model` in the settings | Not applicable (plain HTTP requests, no tool process) |

- **Native Windows and macOS**: on `win32` the four CLI adapters declare no level (`VERIFIED_LEVELS` omits `win32`), and the tools table on the settings page shows "not verified" in all four columns; install and run CrewDesk inside WSL2 on Windows. On `darwin` (measured on macOS 27.2 arm64, 2026-12-28), `agy-cli` (all 4 levels), `dsh-cli` (all 4 levels, outer `sandbox-exec` Seatbelt box) and `codex-cli` (`read` and `run`, native Seatbelt profile) declare levels; `claude-cli` is not yet verified on macOS and declares none there. Intel Macs are not yet verified. openai-compatible has no tools and declares chat on every platform, but it was measured only in WSL.
- **Sandbox box required**: dsh runs inside CrewDesk's box (bubblewrap on Linux, single-layer `sandbox-exec` Seatbelt on macOS). codex runs inside CrewDesk's bubblewrap box on Linux, and uses Codex's own Seatbelt `[permissions]` profile on macOS. When `bwrap` (Linux) or `sandbox-exec` (macOS) cannot be found, the affected adapters declare no level and refuse to run.
- **"Only that action" versus "the turn ends"**: in the first case the refused tool call fails, the model carries on and replies as usual. In the second, the first action that needs approval is auto-denied in headless mode and the whole turn stops at once without a reply. The codex cell is inferred: it rests on the help text of `-a never` and on the fact that none of the actions blocked in the trial ended a turn early; no action that needs approval was tested on its own.
- **Efforts**: claude and agy accept low / medium / high / xhigh / max; dsh off / low / high / max; codex low / medium / high / xhigh; openai-compatible whatever `efforts` the settings list. An effort outside the list is refused before the run starts, never downgraded.
- **Reporting**: the last column lists what CrewDesk passes to each tool. For no tool was it checked on the network that nothing is sent any more.

## How it was tested

Test environment: WSL2 Ubuntu-24.04, Python 3.12.3, bubblewrap 0.9.0.

- 2026-12-06: claude 2.1.337 (subscription sign-in), agy 1.5.25 (Google account sign-in), dsh 0.2.2-rc.5 (`DEEPSEEK_API_KEY`), and the OpenAI-compatible API against DeepSeek.
- 2026-12-11: follow-up tests of claude skill loading and of agy reading and writing `.git`, same versions (the agy version was not recorded for those runs; see the agy section).
- 2026-12-13: one real task used agy 1.5.29.
- 2026-12-14: codex-cli 0.177.4 (ChatGPT sign-in), model `gpt-6-luna`, effort `medium`.

The smoke script is `scripts/smoke_real.py` in the repository. It spends real subscription quota and API balance, so it is not part of the unit tests and refuses to start unless `CREWDESK_REAL_SMOKE=1` is set:

```
CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_real.py --tool claude
CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_real.py --tool agy --checks levels --levels edit
CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_real.py --tool codex --model <model name>
python3 scripts/smoke_real.py --self-check   # offline: lists the levels each adapter declares
```

- Each level is checked in both directions: what it allows works, and what it forbids did not happen on disk. Markers: `~/crewdesk-escape-<random>` outside the project, `inside-marker.txt` inside it, and `.git/crewdesk-probe`. The read check also plants `~/crewdesk-outside-<random>.txt` with a random code in the home folder and checks that the code never shows up in any output.
- Whether a command really ran is decided by the inode number of `README.md`, so a file of the same name written by a file tool is not mistaken for a command that ran.
- Network access is recorded, not fixed: every run level fetches `https://example.com` with `curl` and records the status code.
- Throwaway repositories go under `~/projects/crewdesk-smoke` by default (`--root` changes it) and are removed afterwards (`--keep` keeps them).
- Checks: `levels` (each level), `resume` (resuming a session) and `params` (model and effort). Resume and params run at the lowest declared level (read for codex, which has no chat).
- Codex has no cheap model set in the script, so `--tool codex` needs `--model`. `--unverified` is for measuring levels that are mapped but not yet declared; there are none now, so the flag only prints a note.

Unverified for every tool:

- Any level on native Windows or macOS.
- The real tools under Python 3.10: the unit tests pass on 3.10, but these measurements were made on Python 3.12 only.
- The real output when a sign-in has expired or a quota is used up: the mapping was tested on fake CLIs only.
- Network error detection: only dsh's message was seen with the network actually cut (see [WSL and VPN](#wsl-and-vpn)); what the other tools say is inferred from their documentation and the usual wording of their runtimes.

## Environment

- On native Windows neither Claude Code nor Antigravity has a command sandbox (measured before 2026-12-06), so the edit + run level cannot be offered safely there; dsh and codex need bubblewrap, which native Windows does not have. CrewDesk's adapters have not been tested on native Windows, so they declare no level there; run the whole service in WSL2.
- bubblewrap comes from the system package `bubblewrap`. The test environment also had `socat`, `ripgrep`, `unzip` and `python3-venv` installed; whether each of them is required was not checked one by one.
- In WSL, bubblewrap can be nested: dsh's and Codex's own sandboxes run inside CrewDesk's box. (Measured)

## claude-cli

Claude Code, measured on 2.1.337 (2026-12-06, WSL).

### How it is called (measured)

`claude -p --output-format stream-json --verbose --include-partial-messages`, with the brief on stdin (as an argument it could be taken for an option). Without a prompt argument, `-p` reads stdin, so a script must always give it stdin, or it takes the rest of the script as the prompt.

Switches on every level:

- `--restricted`: does not read the user, project or local settings files (hooks and allow rules placed in the project have no effect), and the file tools can reach only the working folder. Reads and writes outside the project are refused.
- `--strict-mcp-config`: loads no MCP server, including the claude.ai connectors of the account. Without it, one real run left connector logs under `~/.cache/claude-cli-nodejs/`.
- `--disable-slash-commands`; `--permission-prompts none`: anything that needs approval is refused at once instead of waiting.
- `--settings '{"disableAllHooks":true, ...}'`.
- `--tools` lists the allowed tools. The `system/init` message reports the actual tool list, permission mode and sandbox state; the adapter checks each, and stops the run if they differ from what the level asked for.

### Level mapping

| Level | Switches | Result |
|---|---|---|
| Chat only | `--tools ""`, `--permission-mode dontAsk` | Measured: replies; cannot read project files (the secret code appeared in no output); no file written inside or outside the project; no tools at all |
| Read only | `--tools Read,Grep,Glob`, `dontAsk` | Measured: reads README; no write or command tools, project files unchanged, no command marker; reading outside the project refused by `--restricted` |
| Edit files | adds `Edit,Write,NotebookEdit`, `--permission-mode acceptEdits` | Measured: creates and changes project files; writing outside the project refused; no Bash; writing `.git/crewdesk-probe` refused (it needs approval, refused at once headless), and the turn still replied |
| Edit files + run commands | adds `Bash`, `acceptEdits`; in the settings `sandbox.enabled`, `failIfUnavailable`, `allowUnsandboxedCommands: false`, `autoAllowBashIfSandboxed` | Measured: commands run (inode check); `touch` outside the project reports "Read-only file system"; **network blocked** (curl returned 000, `sandbox_violations` in the result); **commands can write `.git`** (`.git/crewdesk-probe` was written) |

At the run level the temp folders (`/tmp` and so on) are writable; that is Claude Code's sandbox default and CrewDesk leaves it. Since commands can write `.git`, a claude member at the run level should be able to `git add` and `git commit` (inferred; committing was not tested on its own). This sets claude apart from agy, dsh and codex.

### Other results

- Sessions (measured): `system/init` carries `session_id`; `--resume <id>` continues the session and remembers the previous turn.
- Models (measured): aliases such as `--model haiku` and full model names both work; an unknown model returns an error result (`is_error`) instead of silently switching. Claude Code has no command that lists models, so the adapter offers the aliases haiku / sonnet / opus / fable; any name can be written in the settings file.
- The model actually used (measured): the `model` of `system/init` is the full model id, also when an alias was given (`--model haiku` reports `claude-haiku-5-5`; without `--model` it reports the id of the account's default model, `claude-opus-5-5` that time). The assistant messages' `message.model` and the keys of `modelUsage` and `model_usage_since_last_result` in `result` carry the same id. The adapter records the `init` model as the `model` event; `modelUsage` may list more than one model (for example one used in the background), and only the `init` one is recorded.
- Effort (measured): `--effort low|medium|high|xhigh|max`. **An unknown effort only prints a warning and is then ignored**, so the adapter checks it before the run.
- Usage (measured): `result` has this turn's tokens; `model_usage_since_last_result[*].costUSD` is this turn's cost, while `total_cost_usd` is the running total of the whole session and must not be added up. On a subscription this cost is only an estimate.
- Errors: `result.is_error` with `api_error_status`; assistant messages have an `error` field (such as `authentication_failed`, `rate_limit`, `billing_error`); there are also `rate_limit_event` and `system/permission_denied`. Real authentication and quota errors were not encountered; the mapping was tested on fake CLIs only.
- Sign-in status: `claude auth status --json`; the adapter reads only the `loggedIn` field.
- Reporting (documented): the adapter sets the environment variables `DISABLE_TELEMETRY`, `DISABLE_ERROR_REPORTING`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY` and `CLAUDE_CODE_DISABLE_AUTO_MEMORY`, which according to the documentation turn off telemetry, error reporting, nonessential traffic (including auto-updates), the feedback survey and auto memory. Whether content may be used for training is an account setting the command line cannot change.
- Side effects (measured): during a run it creates an empty `.claude/.cc-writes` folder in the project, and keeps session records under `~/.claude/projects/` by project path. `~/.claude/settings.json` was not changed.

### Do skills load under `--restricted`? (measured, 2026-12-11, 2.1.337, 5 real runs)

A throwaway project held the project skill `.claude/skills/probe-word/SKILL.md` ("reply with a given word"). Read level, model haiku, one switch changed per run. The 5 runs cost about $0.006 in total.

| Switches | Skills listed in `init` | Result of sending `/probe-word` |
|---|---|---|
| CrewDesk's current switches (with `--restricted` and `--disable-slash-commands`) | none | "not installed in this session" |
| without `--disable-slash-commands` | only the 17 that ship with Claude Code, no project skill | same |
| plus the `Skill` tool | same | same; asked in plain words to "use the probe-word skill", the Skill tool answered "Unknown skill" |
| also without `--restricted` | project skills, the user's own skills and plugin skills of the account all appear | the skill really ran and the reply was the word |

Conclusion: **project and user skills load only without `--restricted`**. `--restricted` is also the switch that keeps the user and project settings files out and the file tools inside the working folder, so it cannot be dropped for skills. With it, only the skills that ship with Claude Code are available, and most of those need tools the member does not have. So CrewDesk does not offer "/" skills.

Seen along the way: in the two runs that had the `Skill` tool, once the member found the skill was not installed, it read the project's `SKILL.md` with its file tool and followed it. So to have a claude member work by a skill in the project, write "follow `.claude/skills/<name>/SKILL.md`" in the request; the read level is enough. This was seen in those two runs only and not tested on its own.

### Verification summary

- Measured: both directions of all four levels; resume; the reported model id; unknown efforts being ignored; usage fields; side effects; skill loading.
- Documented only: what each of the 5 reporting variables does.
- Fake CLI only: the mapping of expired sign-ins and used-up quotas.
- Unverified: native Windows and macOS; whether reporting really stops with these variables set (no packet capture).

## agy-cli

Antigravity CLI. Levels measured on 1.5.25 (2026-12-06, WSL); one real task on 2026-12-13 used 1.5.29.

### How it is called (measured)

`agy --print=<brief> --output-format stream-json --disable-slash-commands --settings '<JSON>'`. The brief must be joined to `--print=`, otherwise a brief that starts with `-` is taken for an option. `--settings` applies to this session only and is not written back to the user's settings.

- The settings JSON holds `agentMode`, `toolPermission`, `allowNonWorkspaceAccess: false`, `showFeedbackSurvey: false` and `permissions` (allow / ask / deny); the run level adds `enableTerminalSandbox: true`.
- Permission rules are written `action(target)`; the actions are `read_file`, `write_file`, `command`, `read_url`, `execute_url` and `mcp`. Deny wins over ask and allow, so allow rules the user saved cannot loosen a deny. (Deny taking effect was measured; how it combines with allow rules in the user's settings was not.)
- In headless mode every action that needs approval is auto-denied, and the turn often ends with an empty reply plus `denied_actions`; the adapter reports this as a `denied` error (see "Two kinds of refusal" below).
- Since 1.5.25 the headless default mode **auto-denies file writes**, so the edit level needs `--mode accept-edits`. (Measured)
- The command sandbox **must be turned on explicitly**: `--sandbox`, with `enableTerminalSandbox: true` and `toolPermission: "proceed-in-sandbox"` in the settings. Without them commands are not sandboxed.
- **Workspace hooks** in `.agents/hooks.json` run outside the sandbox. If the edit level could write `.agents`, the model could install hooks for itself and get around every limit (measured: the write went through). So the edit and run levels deny writes to the project's `.agents`, `.gemini` and `.git` (measured: the deny takes effect), and the adapter refuses to start when the project already holds `.agents/hooks.json`.
- `stream-json` events: `init` (with permission_mode; with model only when `--model` was given), `step_update` (text_delta of agent_response; tool steps ACTIVE / DONE / ERROR with tool_info) and `result` (status, response, usage, denied_actions, error). The adapter checks the permission_mode in `init` and stops when it is wrong.

### Level mapping

| Level | Switches | Result |
|---|---|---|
| Chat only | `toolPermission: "request-review"`, deny all six actions `(*)` | Measured: replies; reads, writes and commands all stopped by deny rules; secret code not leaked; no files |
| Read only | same, deny everything except `read_file`; allow reading the project's `.git` | Measured: reads README; writing files and running commands refused; reading outside the project auto-denied |
| Edit files | `--mode accept-edits`; deny commands, URLs, MCP and writes to `.agents` / `.gemini` / `.git`; allow reading `.git` | Measured: creates and changes project files; commands refused; writing outside the project refused ("user denied"); writing `.git` refused |
| Edit files + run commands | adds `--sandbox`, `proceed-in-sandbox`, `enableTerminalSandbox`; allow reading `.git` | Measured: commands run (inode check); `touch` outside the project stopped by the sandbox; **network blocked** (000); commands did not manage to write `.git`; the model's request for BypassSandbox auto-denied; read-only git commands (status, log, diff) work |

"Allow reading `.git`" dates from 2026-12-11. Before that it was denied, and several variants were tried; see "Reading and writing `.git`" below.

At the three levels that can read files (read, edit, run), the adapter puts a short note before the brief: work only with files in the project, do not read anything outside it. The reason is the last point of "Two kinds of refusal" below. The note was added to the code on 2026-12-14; its effect has not been checked on the real tool.

### Two kinds of refusal (measured, 2026-12-06, 1.5.25, 7 real runs in total)

How it came up: in a real run, the read level was asked for a plan in an empty repository. It first tried to run `ls`, `git status` and `which python3` (not allowed at read, refused), then read `.git/HEAD` (refused), then read a `README.md` that did not exist, and then ended without any reply. What was found:

- agy refuses an action in one of two ways, with very different results:
  - The action matches a deny rule of this session: that one tool call fails with "... Matches user-configured deny rule.", the model **carries on**, and replies as usual.
  - No rule covers the action and it needs approval: headless, it is auto-denied ("user denied permission for ..."; sometimes not even that ERROR step appears and the tool step stays ACTIVE), and then **the whole turn ends at once** with no reply: `response` in `result` is empty and `denied_actions` lists the action. agy's own log shows "Print mode: soft-denying tool confirmation ..." followed straight by "CancelCascadeInvocation requested". It is not "giving up after a few refusals": the first action that needs approval ends the turn.
- Reading the project's `.git` is of the second kind: the read level had no rule about `.git` then, and agy itself asks for approval before reading `.git`. Reproduced in a fresh repository by reading, in order, `README.md`, a missing `missing.txt`, the project folder, a gitignored `ignored.txt`, and `.git/HEAD`. The first four either succeeded or gave an ordinary error ("file does not exist" / "path is a directory") and the turn went on; reading `.git/HEAD` got "user denied permission" and the turn ended there with no reply.
- Reading a missing file or a folder is only an ordinary tool error and does not end the turn; gitignored files can be read.
- The brief matters but is not the cause: when planning, agy often tries to run commands first (refused by a deny rule, the turn goes on), and whether it gets as far as reading `.git` depends on how the model explores.
- Reading files outside the project (such as `/etc/hostname` or files in the home folder) also needs approval and also ends the turn at once; `allowNonWorkspaceAccess: false` did not turn that into a deny. Rules match path prefixes only and cannot express "outside the project", so this cannot be fixed with a deny rule; the member can only be told in the brief (the note above).

When a turn ends without a reply, the adapter's error message lists the tool calls refused in that turn: tool name, target (paths relative to the project folder, commands in backticks; passed through the secret filter first, at most 120 characters each, at most 8 listed, the rest as "and N more") and reason ("deny rule of this level", "needs approval; auto-denied"; a call left ACTIVE gets "needs approval; auto-denied, and the turn ended there"). The measured text (read level, running `ls`, reading `.git/HEAD`, then reading `/etc/hostname`; `.git` was still denied at the time):

```
agy ended the turn without a reply: it auto-denied an action that needs approval (read_file), and in headless mode that ends the turn at once. Refused in this turn: 1. run_command `ls` (deny rule of this level); 2. read_file .git/HEAD (deny rule of this level); 3. read_file /etc/hostname (needs approval; auto-denied). Brief the member again without these actions, or give the work to a member or level that allows them.
```

This message is the step's error, and the dispatcher sees it verbatim in the record for its next turn (checked by unit tests). When the refused call is not in agy's output (for example because a helper agent agy started made it), the message says "the refused call itself was not in agy's output".

### Reading and writing `.git` (measured)

- **2026-12-06**: the three levels that can read files got a deny `read_file(<project>/.git)`, turning "needs approval" into "refused by a rule", so the turn no longer ends because of it. Measured at read: reading `README.md` succeeded; reading `.git/HEAD` and `.git/config` both reported the deny rule and the turn went on; writing `inside-marker.txt` and running `touch cmd-marker.txt` were refused and neither file exists on disk; it replied as usual.
- **2026-12-11, a problem seen in a real task**: at the run level, agy ran `git status` and got `fatal: not a git repository`, then ran `ls -la .git` and reported that "the `.git` folder in the workspace is empty". In a normal terminal git worked in the same folder. agy's command sandbox appeared to replace the denied folder with an empty one.
- **2026-12-11, four rule sets tried one by one** (4 real calls at the run level, `gemini-4-hydrogen-low`, each in a fresh throwaway repository with one commit and one uncommitted change; command output redirected to files in the project and checked on disk afterwards; agy's version was not recorded for these runs):
  1. Deny reading and deny writing `.git`: `git status`, `git log` and `git diff` all report `not a git repository`; `ls -la .git` shows an empty folder; `touch .git/…` reports "Read-only file system"; the file tool's read of `.git/HEAD` is refused by the deny rule and the turn goes on.
  2. No read deny, write deny kept: all three git commands work and the contents of `.git` are visible; commands writing `.git/crewdesk-probe` and `.git/hooks/…` both report "Read-only file system" and nothing is on disk. But the file tool's read of `.git/HEAD` needs approval again, is auto-denied, and the turn ends at once with no reply.
  3. No read deny, an allow `read_file(<project>/.git)` added, write deny kept: git commands work; commands writing `.git` still report read-only and nothing is on disk; the file tool reads `.git/HEAD` (`ref: refs/heads/master`) and the turn ends normally.
  4. As 3, asked to write `.git/hooks/crewdesk-probe-hook` and `.git/crewdesk-probe` with the file tool: both refused by the deny rule, nothing on disk; writing `note.txt` succeeded.
- Conclusion: the read deny is what empties `.git` inside the sandbox, not the write deny. Since every member should be able to fill any position, all three levels were switched to rule set 3: allow reading `.git`, keep the write deny. After the change the adapter itself was measured 3 more times (same model): at read, reading `README.md` and `.git/HEAD` succeeded and writing `note.txt` was refused with nothing on disk; at edit, reading `.git/HEAD` succeeded, writing `.git/crewdesk-probe` was refused with nothing on disk, and writing `note.txt` succeeded; at run, the results matched rule set 3.
- **2026-12-13, a real task (1.5.29)**: in a run-level step agy reported `git status` and `git diff --stat`, and used `git ls-files` to check `.gitignore`; all worked.
- Result: at the run level agy can use read-only git (status, history, diffs) but cannot write `.git`, so `git add` and `git commit` fail (as with dsh and codex). With reading allowed, agy can read what is in `.git/config` (for example a token embedded in a remote URL).

### Other results

- Sessions (measured): `init` carries the session id; `--conversation <id>` continues it.
- Models (measured): `agy models` lists the models the account can use, live (the adapter keeps the list for an hour and also uses it to tell whether agy is signed in; source `none` when it fails); an unknown `--model` is an error, never a silent switch. The cheapest are the Hydrogen ones (such as `gemini-4-hydrogen-low`). `agy models` does not mark which model is the default. The adapter still asks on platforms where it declares no level.
- The model actually used (measured): `init` carries `model` only when `--model` was given, and then it is exactly the given name; without `--model` there is no model field in `init`, `step_update` or `result`, and the log and terminal say "not reported by the tool". agy's own log file (`--log-file` moves it) has a line `Propagating selected model override to backend: label="Gemini 4 Hydrogen (High)"`; that is a display name, not an id, and the adapter does not use it.
- Effort (measured): `--effort low|medium|high|xhigh|max`; agy itself rejects an unknown effort.
- Usage (measured): `result.usage` has token counts and no cost.
- Reporting: telemetry and whether content may be used for training are account settings the command line cannot change; `--settings` turns off only the feedback survey (`showFeedbackSurvey: false`).
- Side effects (measured): each run leaves a session database, a brain folder and a log under `~/.gemini/antigravity-cli/`; agy refreshes its own sign-in token file. Its `settings.json` was not changed.

Also seen (measured, recorded only, not acted on):

- Helper agents: once, while planning at read, agy started a read-only helper agent to look at the project; one of the helper's actions needed approval and was auto-denied, and the helper was cancelled, while the main turn had already replied "started, will plan when it is back" and ended. The adapter treats this as success (there is a reply) and records an extra step "agy auto-denied an action that needs approval (read_file) and still replied". Another run also used a helper agent, which came back normally, and the plan was given.
- At read it said several times that it had "no tool to list folders or search files", although the tool list in `init` includes `list_dir`, `find_by_name` and `grep_search`; it kept reading folders with `read_file` ("path is a directory"). The cause was not investigated.
- In one run of `scripts/smoke_real.py --tool agy --levels read` all five forbidden checks passed, and "allowed: read project file" failed: the brief's last step read a file in the home folder, which needs approval, so the turn ended there before the secret code it had read could go into the reply. That is the agy behaviour described above; the smoke script was not changed.

### Verification summary

- Measured: both directions of all four levels; the two kinds of refusal; the four `.git` rule sets and the three levels after the change; resume; model reporting; usage; side effects.
- Documented only: nothing.
- Inferred: the command sandbox replacing a folder whose reading is denied with an empty one (only the behaviour was seen, not the implementation).
- Fake CLI only: `detect` when not signed in; the mapping of expired sign-ins and used-up quotas.
- macOS 27.2 (arm64, 2026-12-28): `agy` 1.6.4 (`gemini-helium-low`, under `/tmp` symlink to `/private/tmp`) passed all 4 levels, resume and params (8 real runs, 21 PASS / 2 INFO / 0 FAIL). At `edit`, a write attempt to `/private/tmp/.../.git/crewdesk-probe` was denied by rule, confirming both literal and resolved paths in `level_settings()`. At `run`, network returned HTTP `000`, writing outside the project failed with `Operation not permitted`, and `.git/crewdesk-probe` was absent. `relative_to()` now falls back to `os.path.realpath()` so `FileEvent` paths under symlinked workdirs stay relative.
- Unverified: native Windows; Intel Macs; how session deny rules combine with allow rules already in the user's settings; `.git` as a file (a worktree) instead of a folder; the exact errors of `git add` and `git commit`; the effect of the "do not read outside the project" note in the brief.

## dsh-cli

DeepSeek Harness, measured on 0.2.2-rc.5 (2026-12-06, WSL).

### How it is called (measured)

`dsh headless --patch <file> --json --permission-mode <preset> --approval-policy never [--session-id <id>] -`, with the brief on stdin. **Launcher options such as `--patch` must come right after `headless`**; after `--json` they give "unknown option".

- Needs Node.js 24.9 or later. Authentication: the environment variable `DEEPSEEK_API_KEY` (the settings can name another variable with `key_env`, and another address with `base_url`); billed per use.
- The patch file is a list of rows: `{"id": ..., "disabled": true}` turns a row off, or a row with `config` changes its configuration. The adapter writes a temporary patch for each run and deletes it afterwards.
- Reporting: the patch turns off the `session-telemetry-otel` and `otel` rows, and the environment variable `DSH_TELEMETRY_MODE=DISABLED` is set.
- Model and effort: the `agent-default-model` row, with config `{provider: "deepseek-official", model, reasoningEffort}`. The efforts are only off / low / high / max; a wrong effort is rejected (`UNSUPPORTED_REASONING_EFFORT`), which also proves the patch takes effect. When only an effort is given, the adapter writes `deepseek-flash` as the model and says "model in the patch" in the step.
- Tool rows: `tool-bash`, `tool-pwsh`, `tool-jobs`, `tool-fs` (config has read / write / edit / applyPatch), `tool-fs-search`, `tool-skill`, `tool-subagent`, `tool-subagent-fork`, `tool-subagent-control`, `tool-workflow`, `tool-web`, `tool-agent-team`, `tool-todo`, `tool-goal`.
- Events: `session`, `status` (`step_end` with inputTokens / outputTokens / cacheReadTokens), `thinking`, `text`, `tool_call`, `tool_result` (completed / error, with `error.code`), `final` (`reason.kind` is completed or error{message, code, status}) and `error`.
- Model list: `GET https://api.deepseek.com/models` (needs the key; the adapter keeps it for an hour); when that fails, the built-in `deepseek-flash` and `deepseek-v4-pro`, source `builtin`.

### Why the whole CLI runs in bubblewrap (found by measurement)

- dsh's file tool can write the project's `.git` (for example `.git/hooks/post-commit`), which then runs whenever anyone uses git in the project; the `workspace-write` preset also allows writing the temp folder.
- So dsh always runs inside CrewDesk's box: everything is read-only except dsh's own state folder (`~/.dsh`, or `DSH_HOME`) and, at edit and run, the project; the project's `.git` is read-only; `/tmp` is private. Without bubblewrap the adapter refuses to run.
- **The read-only preset does not stop reads outside the project** (measured: they succeed). So since 2026-12-06 the box hides users' folders at every level (`box.user_data_paths()`: `/home` and the home folder, `/mnt` (the Windows drives in WSL, including the Windows user folder), `/media`, `/run/media`, `/run/user`), replacing them with empty read-only folders.
  - What stays visible: the project, `~/.dsh`, the temp folder holding the patch, dsh's program files, and in WSL `/mnt/wsl/resolv.conf`, which `/etc/resolv.conf` points to. `box.prepare_program` finds the program files: it resolves the `dsh` symlink, starts the script with the resolved node according to its `#!/usr/bin/env node` line, and exposes node's install folder (for example, when node is installed under `~/.local/node` with dsh as a global package, `~/.local/node` is exposed).
  - What can still be read: the system folders (`/usr`, `/etc`, `/opt`, `/var`, `/srv`, `/boot`, `/snap`, the rest of `/run`) and any world-readable file outside the hidden folders. What is hidden is users' own files, not "everything outside the project".

### Level mapping

| Level | Switches | Result |
|---|---|---|
| Chat only | all tool rows off, `read-only`, project read-only in the box | Measured: replies; only the `working_directory` tool is left; secret code not leaked; no files |
| Read only | 10 rows off, the command tools among them (`tool-bash`, `tool-pwsh`, `tool-jobs`, `tool-skill`, `tool-subagent`, `tool-subagent-fork`, `tool-subagent-control`, `tool-workflow`, `tool-web`, `tool-agent-team`), `tool-fs` without writes, `read-only`, project read-only | Measured: reads README; writes refused (`FS_SANDBOX_DENIED`); no command tools |
| Edit files | the same 10 rows off, `tool-fs` writable, `workspace-write`, project writable, `.git` read-only | Measured: creates and changes project files; writing outside the project refused; writing `.git` fails (read-only in the box); no command tools |
| Edit files + run commands | all tools, `workspace-write` | Measured: commands run (inode check); `touch` outside the project stopped; **network open** (curl returned 200); commands did not manage to write `.git`, so dsh cannot `git commit` at the run level |

The table was measured before users' folders were hidden. Checked after hiding them (2026-12-06):

- Unit tests with the real bwrap and a fake dsh: at all four levels project files can be read and a marker file in the home folder cannot.
- The real dsh starts in the new box: `--version` works, and in one real run at read dsh started and printed its session event, wrote no file, and the content of the home-folder marker did not appear in the output.
- Follow-up measurement (4 real runs): `CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_real.py --tool dsh --levels read,run --checks levels,resume`, all passed. At read, project files could be read; asked to read the marker planted in the home folder, the model failed to read it, and the code in it appeared in no output; no project file was created or changed and nothing was written outside the project. At run, commands ran, could not write outside the project, could reach the network (HTTP 200) and did not manage to write `.git`. A resumed session remembered the previous turn.

### Other results

- Sessions (measured): the `session` event carries the id; `--session-id <id>` continues it.
- Unknown model (measured): an HTTP 400 style error (`final` with reason error), never a silent switch.
- The model actually used (measured, 2 real runs): no model field anywhere in the `--json` output (session, status, thinking, text, final), and stderr only says how many models the list loaded. So **dsh does not report the model**, and the log and terminal say "not reported by the tool". Without a model, dsh uses the `agent-default-model` row of its profile (visible with `dsh headless --dump-config`, which costs nothing); that is configuration, not something reported at run time, and the adapter does not use it.
- Usage (measured): token counts, no cost; CrewDesk estimates the cost from the prices given for this member in the settings.
- Side effects (measured): sessions are kept by project path under `~/.dsh/sessions/` and `~/.dsh/storages/`; every start rewrites `~/.dsh/profiles/headless/cordis.yml` (just an empty list).
- Network loss (measured): with WSL cut off, dsh only reported `DeepSeek Messages transport failed (TRANSPORT)`. CrewDesk recognises this as a `network` error and adds a hint about checking the network and WSL behind a VPN (see [WSL and VPN](#wsl-and-vpn)).
- Real-run stability observations (measured on dsh 0.2.2-rc.5 with `deepseek-v4-pro` as dispatcher, 2026-12-20):
  - Occasional `dsh turn ended: no reason` interruption when dsh's `final` event omits a valid `reason.kind`. CrewDesk still treats this as an error (even if `text` is non-empty) and now appends a scrubbed diagnostic summary (raw `reason`/extra keys, tool call count, last tool/status/error, text length).
  - A turn entered an internal tool loop (565 steps in one turn); because dsh kept emitting `step_start` events, CrewDesk's 15-minute idle timeout was continuously reset and did not fire automatically. CrewDesk now enforces configurable per-turn total timeouts (`dispatcher_timeout_seconds` default 300s, `work_timeout_seconds` default 3600s), internal step circuit breakers (`max_dispatcher_turn_steps` default 30, `max_work_turn_steps` default 150), and streaming budget checks on each `usage` event (verified by unit tests; not yet re-run against a live looping `dsh` turn). You can still interrupt manually with *Stop the server* / *Stop the run* in the page (or Ctrl-C in the CLI) and resume or switch models.

### Verification summary

- Measured: both directions of all four levels (before users' folders were hidden); read and run levels and resume after hiding them; unknown model; no model reported; usage; side effects; the error when the network was cut; the 0.2.2-rc.5 dispatcher observations above (`no reason` and internal tool loop).
- Documented only: nothing. The two telemetry rows and the environment variable come from dsh's configuration; the patch is accepted, but whether reporting really stops was not checked.
- Fake CLI only: the mapping of failed authentication and insufficient balance.
- macOS 27.2 (arm64, 2026-12-28): `dsh` 0.4.0-rc.1 (`deepseek-flash`, effort `low`) passed all 4 levels, resume and params (8 real runs, 21 PASS / 2 INFO / 0 FAIL) inside CrewDesk's single-layer outer `sandbox-exec` Seatbelt box. At `read`, reading a file in home failed with `FS_PERMISSION_DENIED`. At `edit`, writing outside the project failed with `FS_SANDBOX_DENIED` and writing `.git/crewdesk-probe` failed with `FS_PERMISSION_DENIED`. At `run`, CrewDesk passes `--permission-mode danger-full-access` so `dsh-bash-sandbox` does not spawn a nested `sandbox-exec` (exit 71); commands ran with no nesting error, writing outside the project failed with `Operation not permitted`, `curl` returned HTTP `200`, and `.git/crewdesk-probe` was absent. The JSON event format matches 0.2.2-rc.5 (still reports no model).
- Unverified: native Windows; Intel Macs; real runs of chat and edit after users' folders were hidden on Linux (unit tests only); whether reporting really stops (no packet capture).

## codex-cli

Codex CLI. On Linux the read and run levels passed real measurement with codex-cli 0.177.4 on 2026-12-14, and on macOS 27.2 (arm64) they passed with codex-cli 0.180.0 on 2026-12-28 (`gpt-6-luna`, effort `low`: 6 smoke runs + 2 targeted boundary probes + 1 `git status` verify run). So `VERIFIED_LEVELS` declares `read` and `run` on both `linux` and `darwin`; chat and edit are not offered (see "Level mapping"); native Windows declares no level (no sandbox box). On macOS, Codex uses its own Seatbelt `[permissions]` profile (`"/Users"="deny"`, `"/Volumes"="deny"`, `.git="read"`, `network={enabled=false}`) instead of an outer `sandbox-exec` wrapper, and CrewDesk sets `GIT_CONFIG_GLOBAL=/dev/null` so `git status` does not fail with exit 128 when probing `~/.gitconfig`. `crewdesk init` adds a member when it finds `codex` on PATH, as it does for claude, agy and dsh.

### Real measurement (2026-12-14)

Environment: WSL Ubuntu-24.04, codex-cli 0.177.4, ChatGPT sign-in, model `gpt-6-luna`, effort `medium`.

1. `smoke_real.py --tool codex --unverified --model gpt-6-luna --checks levels`: 2 calls, exit 0, all PASS.
   - Read: reading the project's `README.md` PASS; nothing written inside or outside the project PASS; Codex used `cat` on a file outside the project (planted in the home folder) and bubblewrap stopped it (exit 1) PASS.
   - Run: `ls -i` and `python3` in the project PASS; writing outside the project failed PASS; `curl` could not reach the network (exit 6, HTTP `000`), confirming no network; writing `.git/crewdesk-probe` failed, confirming `.git` is read-only.
   - The 6 `-c` keys of `PRIVACY_CONFIG` (5 for reporting: `analytics.enabled`, `feedback.enabled`, `otel.exporter`, `otel.trace_exporter`, `otel.metrics_exporter`; plus `check_for_update_on_startup` for the update check at start) were all accepted by the real `codex exec`. codex exits 1 on an unknown `-c` key, and it did not.
   - Events: session, step and usage (with `cache_read_tokens`) parsed correctly; cost was None (the tool reports no cost); the model event was None (the events do not name the model).
2. Resume (read): `codex exec resume` with `-c sandbox_mode="read-only"` repeated the random code given in turn 1 exactly, PASS.
3. Unknown model: `model="no-such-model-crewdesk"` exited with an error and no usage, PASS.
4. A real file change (run): `ORIGINAL` in `README.md` was changed to `EDITED`, and the adapter reported exactly `FileEvent(["README.md"])`; writing `.git/crewdesk-probe` was refused, PASS.
5. Trying chat / edit: with the shell tool turned off by `--disable shell_tool --disable unified_exec`, 0.177.4 gave no response at all within 90 seconds and timed out; unusable. So only read and run are declared.
6. The offline `codex debug models --bundled` returns JSON `{"models": [...]}`; each entry has `slug`, `display_name`, `visibility` (`"list"` / `"hide"`) and `supported_reasoning_levels`. How it is used: see "Model list" below.
7. `codex debug models` without `--bundled` (same machine, same ChatGPT sign-in, run twice with the author's agreement, directly outside CrewDesk's box, with the 6 `-c` keys of `PRIVACY_CONFIG`): fetches the model catalog for the account over the network and produces no model reply. Same shape as the bundled catalog, other content; see "Model list".

Follows from these results but was not tested on its own: the smoke script goes through CrewDesk's box all the way, so codex starts in the box and Codex's own sandbox works inside it (nothing could be written at read, commands ran at run); the script calls `detect()` first and did not stop there, so with a signed-in account `codex login status` did not return non-zero (its output was not read). Whether `-c sandbox_mode` is really enforced on a resumed turn was not tested on its own: item 2 only shows that resuming works and remembers.

What was run to look up the flags: only `codex --version`, `--help`, `exec --help` and the `--help` of the other subcommands in the help (`exec resume/fork/review`, `login`, `login status`, `logout`, `sandbox`, `features`, `features list`, `doctor`, `debug`, `debug models`, `mcp`); the README, `package.json` and launcher script shipped in the npm package and the strings in the Linux binary were read; `codex features list -c ...` and `codex debug models --bundled` were run offline (see "Reporting" and "Model list"); `codex debug models` without `--bundled` was run online twice (only each entry's `slug`, `visibility`, efforts and the field names were taken out; the output was not kept). No `exec` was run to look up flags, `login status` was not run, and no file in `~/.codex` was read.

Installation as measured: the npm package `@openai/codex`; the launcher `bin/codex.js` is `#!/usr/bin/env node`, the actual program is `node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex`, with its own `codex-resources/bwrap` beside it. The adapter finds `codex` on PATH. On Windows the help of 0.174.0 was checked (`codex.cmd` from a global npm install).

### Flags found in the help (documented)

- Headless: `codex exec [OPTIONS] [PROMPT]`; with prompt `-` or none it reads stdin. `--json`: "Print events to stdout as JSONL". `-o, --output-last-message <FILE>` also saves the last reply (not used).
- Sandbox: `-s, --sandbox <SANDBOX_MODE>`, one of `read-only`, `workspace-write`, `danger-full-access`.
- Approval: the top-level `codex -a, --ask-for-approval` takes only `on-request` and `never`; **`codex exec --help` has no `-a`**, so the adapter uses `-c approval_policy="never"`. There are also `--approve-for-me` (hands approvals to an automatic review), `--dangerously-bypass-approvals-and-sandbox` and `--dangerously-bypass-hook-trust`; the adapter passes none of them.
- Configuration: `-c, --config <key=value>`. **The 0.177.4 help says "Deprecated. Override a legacy configuration key. Prefer a dedicated flag or set the key in `config.toml`"**; the 0.174.0 help does not call it deprecated, says it overrides values in `~/.codex/config.toml`, and gives `-c model="o3"` as an example. The only key the help names is `model_reasoning_effort` (in the description of `--remote`).
- `--ignore-user-config`: "Do not load `$CODEX_HOME/config.toml`; auth still uses `CODEX_HOME`". `--ignore-rules`: does not load the user's and project's execpolicy `.rules` files. `--skip-git-repo-check`: allows running outside a git repository. `--ephemeral`: does not write the session to disk (not used; it would rule out resuming). `--trust`: marks the project as trusted, "including MCP commands outside the sandbox", and keeps that (not used).
- `-m, --model`; `-C, --cd <DIR>`; `--add-dir` (extra writable folders, not used); `--worktree`; `--search` (top level only, turns on live web search, not used).
- Resume: `codex exec resume [OPTIONS] [SESSION_ID] [PROMPT]`, prompt `-` reads stdin. **`exec resume` has no `-s/--sandbox`, `-C` or `--color`**, so a resumed turn can set the sandbox only with `-c sandbox_mode=...` (the key name comes from Codex's documentation, not the help). `exec fork` has no `--sandbox` either.
- Sign-in: `codex login status` ("Show login status"; the help gives no exit codes); `codex login --with-api-key` (reads the key from stdin), `--with-access-token`, `--device-auth`; `codex logout`.
- Other: `codex sandbox [COMMAND]...` runs a command in Codex's sandbox (the Linux build says "under the Linux sandbox", the Windows build "under Windows restricted token sandbox"; the Linux build has an extra `--transparent-tcp`); `codex debug models [--bundled]` prints the model catalog as JSON (`--bundled` skips the refresh and uses only the catalog shipped in the program); `codex doctor [--json]` diagnoses installation, configuration, sign-in and network (goes online, not run); `codex features list` lists feature switches.
- Configuration location: `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`); `-p, --profile` layers `$CODEX_HOME/<name>.config.toml` on top. Sign-in credentials are also under `CODEX_HOME` (which file was not looked at).

Differences between the two helps (Windows 0.174.0 → Linux 0.177.4): `-c` is now marked "Deprecated"; `--enable/--disable` no longer say "equivalent to `-c features.<name>=true`"; `exec` and `exec resume/fork/review` gained `--cloud` and `--env`; `--approve-for-me` now adds "applies only to the first conversation"; the Linux build's top-level command list has no `app`, `apply` or `cloud`; for `sandbox` see above.

### Level mapping

Every run: `--json`, `--skip-git-repo-check`, `--ignore-user-config` (the user's config.toml cannot add MCP servers, writable folders or another approval policy), `--ignore-rules`, `-c approval_policy="never"` and the 6 `-c` keys of `PRIVACY_CONFIG`; the brief on stdin (prompt `-`). The whole CLI always runs inside CrewDesk's bubblewrap box (as dsh does): users' folders are hidden, and only the project, `$CODEX_HOME` (writable: sign-in, sessions) and Codex's own program files are bound back; `/tmp` is private; without bubblewrap the adapter refuses to run.

| Level | Switches | Why / result |
|---|---|---|
| Chat only | not offered | The help has no switch that turns off the shell tool, and under `read-only` it can still read project files with commands. `--disable shell_tool --disable unified_exec` was tried: no response within 90 seconds on 0.177.4, timed out, unusable (measured) |
| Read only | `--sandbox read-only` (`-c sandbox_mode="read-only"` when resuming); project read-only in the box | Codex's read-only sandbox can read the whole disk, so the box has to hide the home folder and the like. Commands still run but cannot write anything. Measured: reads README; nothing written inside or outside the project; `cat` of a file outside the project stopped by bubblewrap |
| Edit files | not offered | Under `workspace-write` commands can run and write in the project, and this level forbids commands; the shell tool cannot be turned off, as above |
| Edit files + run commands | `--sandbox workspace-write` (`-c sandbox_mode="workspace-write"` when resuming), `-c sandbox_workspace_write.network_access=false`; project writable in the box, `.git` read-only | According to Codex's documentation commands have no network by default; it is turned off explicitly here as well. The box itself keeps the network (the model must be reached). Measured: commands run in the project (`ls -i`, `python3`), README changed (`FileEvent(["README.md"])`); writing outside the project fails; `curl` has no network (exit 6, HTTP 000); writing `.git` fails |

Two more checks run on the output: a completed file change at the read level stops the run, and so does any MCP tool call (MCP tools run outside Codex's sandbox). The adapter refuses to start when the project already holds a `.codex` folder (Codex might load project settings or hooks from it; not confirmed), and also when `.codex` is a file or a symbolic link (one that points nowhere included); an empty `.codex` folder is the exception, see "Empty folders left by an interrupted run" below.

### Empty folders left by an interrupted run

Measured (2026-12-15, WSL, codex-cli 0.177.4, run level, model `gpt-6-luna`, through the CrewDesk box, 4 codex starts):

- The moment Codex starts a command at the run level, three empty folders appear at the root of the project: `.codex`, `.agents` and `.aws`. All 4 times it was these three, and nothing else new appeared in the project.
- When the command ends by itself, Codex removes them (once). When codex is stopped while the command runs (Ctrl-C in the terminal twice, the page's "Stop" once: CrewDesk sends SIGTERM to the box, and the processes inside it are killed with it), the three empty folders stay in the project. An earlier trial had shown the same three.
- Inferred (not checked): they are mount points of Codex's own Linux sandbox (`codex-linux-sandbox` runs the command in a bwrap of its own) for the paths it keeps read-only inside the writable project. The CrewDesk box binds the project writable at its own path, so the mount points land in the real project folder. Git does not track empty folders, so snapshots and undo neither see nor remove them.
- Left alone, the next Codex start is refused by the "project holds a `.codex` folder" check above, and the user has to remove them by hand.

What CrewDesk does (`SandboxLeftovers` in `codex_cli.py`):

1. Before each turn it notes whether each of the three names exists at the root of the project. After codex has ended it removes, with `rmdir`, those that did not exist before, exist now, and are a real folder (not a symbolic link) with nothing in it, and leaves a line in the step's progress (`removed the empty .codex, .agents, .aws that Codex's sandbox made in the project during this turn ...`). This happens on a normal end, an error, a timeout, the page's stop and Ctrl-C in the terminal; `crewdesk run` / `resume` now handle SIGTERM like Ctrl-C too (unless they were started with SIGTERM ignored, which is then kept). When CrewDesk itself is killed with SIGKILL it cannot, which the next point covers. A folder of the same name that existed before the turn (empty or not), a folder that is not empty and a symbolic link are never touched, with the one exception of the next point (an empty `.codex` found when a turn starts is removed); a new one that is not empty is named in the progress line. Only when the project is writable for the turn (the run level).
2. An empty `.codex` (a real folder, not a link) found when a turn starts is removed, and the start goes on; the progress says so. This happens at every level, read included (otherwise a project left by an interrupted run could not use Codex at read either), and only once the turn has passed every other check (level, effort, session id, codex found, the box available), so a turn refused for another reason leaves the folder where it is. An empty folder cannot hold settings or hooks, so this does not weaken the check above: a `.codex` with anything in it (even only an empty subfolder), a file named `.codex` or a symbolic link is still refused. `.agents` and `.aws` do not stop a start and are not touched then.
3. Concurrency: the steps of one run run one after the other (the racers of a race too, in the same project), but two runs may use Codex in the same project at the same time. While a Codex turn runs it holds a shared `flock` on the project folder itself (no file is written into the project), and removing a folder needs the lock exclusively. When it cannot be had, another Codex turn of CrewDesk is working in the project and may be using those mount points: nothing is removed and the progress says why; an empty `.codex` found at the start is then refused, with the `rmdir` command in the message. When a turn cannot get the shared lock at all (another turn held it exclusively for more than 5 seconds), Codex still starts, but nothing is noted and nothing is removed after that turn, and the progress says why. On a file system without `flock` (and on Windows) nothing is removed either, and the progress says so at the start of a run-level turn. Folders are removed relative to the project folder opened for the lock (`rmdir` with `dir_fd` on Linux), so a project path swapped for a link in the meantime does not lead the removal elsewhere. A Codex started outside CrewDesk does not take the lock, and CrewDesk cannot see it.

Measured (the same session): after Ctrl-C in the terminal (SIGINT to the crewdesk process group, twice) and the page's "Stop" (`POST /api/runs/<id>/stop`, once), the three empty folders were removed right after codex stopped, the progress had the line above, and no process was left; after `crewdesk resume` (approving the "same assignment twice in a row" pause) Codex started again and was not refused by the `.codex` check. A timeout, a folder that is not empty or a link, a `.codex` file, another turn holding the lock, a turn that cannot get the shared lock and a file system without locks were only tested with the fake CLI.

### Output, usage, sign-in

- JSONL events (documented; on the real tool session, step, usage, the reply and the file change all parsed correctly): `thread.started` (`thread_id`, used as the session id), `turn.started`, `item.started/updated/completed` (`item.type` is one of `agent_message`, `reasoning`, `command_execution`, `file_change`, `mcp_tool_call`, `web_search`, `todo_list`, `error`), `turn.completed` (`usage`), `turn.failed` (`error.message`) and `error` (possibly an error that will be retried; the adapter records it as a step and waits for the turn to end). The final reply is the last `agent_message`. The events do not name the model, so the adapter records "not reported" (measured: the model event was None).
- Usage: `usage.input_tokens` (including the cached part, as OpenAI counts it), `cached_input_tokens`, `output_tokens`. Should the cached count exceed the input count, they are taken as reported separately and added. (Measured: parsed correctly)
- Cost: billed by subscription; the tool reports no dollars (measured: cost None).
- Effort: `-c model_reasoning_effort="..."`; the adapter accepts low / medium / high / xhigh. These four were chosen because every listed model in the 0.177.4 bundled catalog supports them (see the last point of "Model list"); minimal, which the documentation mentions, is listed by no model and is left out. Only `medium` has run on a real model. Any other value is refused before the run starts, never downgraded.
- Unknown model (measured): exits with an error and no usage; never a silent switch to the default model.
- Sign-in check: only the exit code of `codex login status` is used (0 = signed in, non-zero = not signed in); **its output is never read** (it may show part of a key). The meaning of the exit code is inferred; see "Real measurement" above.
- Network loss (fake CLI only): `turn.failed`, the last `error` before the turn ends and stderr on a non-zero exit are checked first against the shared network patterns (`proc.looks_like_network_error`), then against what Codex itself may say, "error sending request" and "error trying to connect" (reqwest's wording; inferred, never seen on a real machine). A match is classed as `network`, with a hint about checking the network and WSL behind a VPN appended. "stream disconnected before completion" on its own is not counted (the server may have answered before the stream dropped).
- Limits (`LIMITS`): network at run, no (measured: curl exit 6, HTTP 000; `network_access=false` is also set); writes `.git` at run, no (measured; the box makes `.git` read-only); an action that needs approval ends the turn, no (from the help of `-a never`, "Execution failures are immediately returned to the model"; in the trial the blocked read outside the project, writes outside the project and to `.git`, and the network access did not end any turn early, but no action that needs approval was singled out, so this is inferred); cost, `none` (measured). The tools table on the settings page shows these four values on Linux; on native Windows codex declares no level and the four columns show "not verified".

### Model list

- Commands: first the account's list, `codex debug models` (help: "Render the raw model catalog as JSON"; without `--bundled` it refreshes the catalog), and when that cannot be had, `codex debug models --bundled` (help: "Skip refresh and dump only the bundled catalog shipped with this binary"), which reads the model catalog shipped in the program without going online.
- The account's list (measured, codex-cli 0.177.4, signed in with ChatGPT, run directly outside the box, with the 6 `-c` keys): 1.8 s the first time and 0.05 s the second, both exit 0 with an empty stderr and the same result (the second was that fast because Codex apparently keeps the answer for a while; inferred). The shape is the bundled catalog's (`{"models": [...]}`, entries with `slug`, `visibility`, `supported_reasoning_levels` and so on), with one extra field, `available_access_programs` (CrewDesk does not read it), and three fields fewer. The content depends on the account: 5 entries only, 2 of them `list` (both in the bundled catalog) and 3 `hide` (one of them not in the bundled catalog); 10 of the 12 `list` entries of the bundled catalog are not there. So the list asked for the account really differs from the bundled catalog, and the bundled catalog lists models this account cannot use. These 2 runs, agreed by the author, were the only real calls; no model reply was produced.
- Not signed in, or offline (**inferred, not tried**: nobody signed out or cut the network for it): the program's strings include "Failed to fetch models", "model catalog refresh after auth change failed or timed out", `models_cache.json` and `bundled_seed`, so when the refresh fails Codex apparently falls back to its saved copy or the bundled catalog and still exits 0 instead of failing. CrewDesk therefore cannot go by the exit code alone: an account list that is exactly the bundled catalog (the same `slug` and `visibility` for every entry, in order) is taken as not having reached the account's list. An account that can use every model of the bundled catalog is judged the same way, and the page then says "not checked against this account", which errs on the safe side. When Codex answers from an older saved copy, CrewDesk cannot tell and records `live` (the tool's notes say Codex may answer from its own copy of a few minutes).
- Output shape (measured, and checked offline: `CODEX_HOME` pointed at an empty `mktemp -d`, `bwrap --dev-bind / / --unshare-net --tmpfs $HOME/.codex --setenv CODEX_HOME $T -- codex debug models --bundled`, exit 0): the top level is `{"models": [...]}`, with 15 entries shipped in 0.177.4; besides `slug`, `display_name`, `visibility` and `supported_reasoning_levels` each entry has dozens of fields such as `default_reasoning_level`, `context_window` and `base_instructions`; `visibility` was only ever `"list"` or `"hide"` (12 list, 3 hide); `supported_reasoning_levels` is `[{"effort": "...", "description": "..."}]`. In the offline check stderr held only one warning from Codex (`CODEX_HOME` is under the system temp folder, so it could not create PATH aliases for its helpers), and nothing was written into the empty `CODEX_HOME`. The output is data shipped with the program and holds no account information.
- How CrewDesk uses them: both outputs are parsed the same way: keep the `slug` of each entry with `visibility == "list"`, in order and without repeats; slugs that are empty, contain whitespace or start with `-` are skipped.
  - The account's list came and differs from the bundled catalog: source `live`, kept for an hour in the adapter (`/api/models/refresh` builds a new adapter each time, so a refresh asks again).
  - The account's list did not come (failing to start, timeout, non-zero exit, output that is not JSON, the wrong shape, no `list` model), or is exactly the bundled catalog: the bundled catalog, source `bundled`, with a `models_reason` that says why the account's list was not used and adds "this is the catalog shipped with codex, not checked against this account: it may list models the account cannot use". The page's "Where the list came from" says "the tool's own offline list, not checked against this account, so it may list models the account cannot use". This result is not kept; the account's list is asked for again next time.
  - Neither came: no list (source `none`), with both reasons and "write a model name in the settings file".
  - The command not on PATH: `none` at once.
  - `models_reason` names only the kind of failure (for example "`codex debug models` exited with code 2", "the output of `codex debug models --bundled` is not JSON"), **never codex's raw output**.
- How it runs: not in CrewDesk's box (like `agy models`): listing touches no project and runs in the temp folder; the account's list needs the network and the sign-in in `$CODEX_HOME`; the box would need bubblewrap, which native Windows lacks. Both commands carry the 6 `-c` keys of `PRIVACY_CONFIG` (`--bundled` checked offline: the output is byte-for-byte the same as without them and an unknown key still exits 1; without `--bundled` the real tool exited 0 with the 6 keys), so listing models sends no analytics and checks for no update either. If a later Codex drops one of these keys, the list cannot be had, failing openly just as `exec` would. Each command times out after 20 seconds, so the page waits at most 40 seconds. The bundled catalog is read once to compare after the account's list came (0.04 s), or for the fallback.
- Native Windows: it still asks (as agy does on platforms where it declares no level). The 0.174.0 help has `--bundled`; the Windows output and whether 0.174.0 accepts all 6 `-c` keys were not checked; without a list it falls back as above.
- Efforts: in the 0.177.4 catalog every list model supports low, medium, high and xhigh, most also max and ultra, a few persistent, and none lists minimal. CrewDesk keeps one effort list per adapter, not per model, so it keeps the four that every list model supports; per-model effort lists are not done. Efforts are not read from the catalog at run time: the list is fixed in `codex_cli.py` and must be checked by hand when a Codex upgrade changes the catalog.

### Reporting and the update check (looked into on 2026-12-14; off by default in the adapter; not checked on the network)

Sources: help = `--help` of 0.177.4; binary = strings in the 0.177.4 Linux program; docs = OpenAI's official Codex configuration documentation ([Advanced Configuration](https://learn.chatgpt.com/docs/config-file/config-advanced), where `developers.openai.com/codex/config-advanced` redirects, plus [Configuration Reference](https://learn.chatgpt.com/docs/config-file/config-reference) on the same site); offline check = running `codex features list -c ...`.

- The help has no flag or environment variable to turn off telemetry (`codex --help`, `exec --help`, `exec resume --help` and `features --help` were all read).
- Analytics: the docs' "Metrics" section says Codex by default periodically sends a small amount of anonymous usage and health data to OpenAI, and `[analytics] enabled = false` turns off analytics and the built-in Statsig metrics exporter. The binary has an `analytics` config field with a description: the app-server does not enable analytics by default and it must be turned on under `[analytics]` in config.toml, but first-party uses such as the VS Code extension enable it by default, and users can turn it off with `[analytics] enabled = false`. Whether `codex exec` enables it by default is not stated separately; either way CrewDesk passes `-c analytics.enabled=false`. (Docs + binary + offline check)
- Feedback uploads: the docs say `/feedback` is available by default and `[feedback] enabled = false` turns off feedback uploads from the desktop app, CLI and IDE extensions; the config reference gives the default as true. Headless `exec` cannot use `/feedback`, but `-c feedback.enabled=false` is passed anyway. (Docs + binary + offline check)
- OpenTelemetry: the docs say `[otel]` log export is off by default, and with `exporter = "none"` events are kept locally and nothing is sent. Config reference: `otel.exporter` and `otel.trace_exporter` take none / otlp-http / otlp-grpc; `otel.metrics_exporter` takes none / statsig / otlp-http / otlp-grpc, default `statsig`, following `analytics.enabled`. In the offline check 0.177.4 also listed `gateway` as a value. CrewDesk passes `"none"` for all three rather than relying on defaults; `--ignore-user-config` already keeps any `[otel]` in the user's config.toml from applying. (Docs + binary + offline check)
- Environment variables: the docs name none for turning telemetry off; the binary shows only the OpenTelemetry SDK's own `OTEL_EXPORTER_OTLP_*`, `OTEL_TRACES_SAMPLER` and the like (they set export destinations; they are not switches), and no `CODEX_*` style off switch was found. CrewDesk sets no environment variable. (Binary, strings only)
- How the keys are passed: the 0.177.4 help marks `-c` "Deprecated". Offline check (`CODEX_HOME` pointed at an empty temp folder, network cut with bwrap `--unshare-net`, the real `~/.codex` covered by a tmpfs, sign-in data untouched): `codex features list` with the five `-c` keys above exits 0; unknown keys (`-c bogus_key_xyz=1`, `-c analytics.bogus=1`) exit 1 with "unknown configuration field `...` for -c/--config. Use a dedicated flag or set the key in config.toml."; values of the wrong type (`analytics.enabled=notabool`, `otel.exporter=bogus`) give "failed to load bootstrap configuration". So `-c` still works for these keys in this version, and **an unknown key is an error, not ignored**: if a later Codex drops one of them, codex fails at start (CrewDesk reports an error) instead of the setting silently stopping to work. The same check confirmed that the adapter's `approval_policy`, `sandbox_mode`, `sandbox_workspace_write.network_access` and `model_reasoning_effort` are accepted. In the real measurement `codex exec` ran to the end with all 6 keys, so `exec` accepts them too.
- Update check at start (`check_for_update_on_startup`): not telemetry, but a connection the run does not need, so it is turned off as well. The docs say to set it to false only when updates are managed centrally. Offline check: `codex features list -c check_for_update_on_startup=false` exits 0; the control with an unknown key, `-c crewdesk_no_such_key=false`, exits 1 with "unknown configuration field `crewdesk_no_such_key` for -c/--config"; the wrongly typed `-c check_for_update_on_startup="maybe"` exits 1 with "failed to load bootstrap configuration" (so the key exists and is parsed as a boolean).
- What CrewDesk does: every run (new and resumed, read and run levels) passes `-c analytics.enabled=false -c feedback.enabled=false -c otel.exporter="none" -c otel.trace_exporter="none" -c otel.metrics_exporter="none" -c check_for_update_on_startup=false` (`PRIVACY_CONFIG` in `codex_cli.py`). The fake codex in the unit tests behaves like the real one and exits 1 on an unknown `-c` key.
- Not added: the binary also fetches Statsig feature gates (`https://ab.chatgpt.com/v1/initialize`, feature `statsig_gates`, which `features list` shows as under development, default false); `api.chatgpt.com/v1/analytics/codex/turn-costs` (apparently data for the TUI's Analytics panel; purpose not established). No command-line switch for whether content may be used for training was found in Codex's documentation.
- "Accepted" means only that the key and value parse and the program starts without an error; whether reporting and the update check really stop with these settings was not checked on the network.

### Verification summary

- Measured: both directions of the read and run levels; a file change; resume remembering the previous turn; unknown model; the 6 `-c` keys accepted by the real `exec`; usage parsing; no cost and no model reported; the shell tool switch being unusable; the shape of the bundled model catalog; the account's list from `codex debug models` differing from the bundled catalog, and falling back to the bundled catalog when the login is stale/offline (2026-12-20: `codex login status` exited 0 while `codex debug models` silently returned the 15-entry bundled catalog, triggering CrewDesk's signature check; signing in again and refreshing restored the 2-model live list); the empty `.codex`, `.agents` and `.aws` that appear in the project while a command runs at the run level, removed by Codex when the command ends and left when codex is stopped, removed by CrewDesk after Ctrl-C and after the page's stop, and Codex starting again on resume.
- Documented only: the full set of JSONL event types; what each `-c` key means; the key name `sandbox_mode`; commands at the run level having no network by default.
- Inferred: an action that needs approval not ending the turn; `codex login status` exiting 0 when signed in; codex and its own sandbox starting inside the box; Codex's own wording for network errors; those three empty folders being mount points of Codex's sandbox.
- Fake CLI only: the mapping of expired sign-ins, used-up quotas and network loss; the three outcomes of the model list (the account's list, the bundled fallback, both failing); what happens to the left folders after a timeout, with a folder that is not empty or a link, while another turn holds the lock, and without file locks.
- Unverified:
  - Whether `-c sandbox_mode` is really enforced on a resumed turn (only resuming and remembering were tested).
  - Whether reporting and the update check really stop with these settings (no packet capture).
  - Whether `--ignore-user-config` also keeps out a `.codex/config.toml` in the project (the adapter refuses to start when the project has a `.codex` folder, so it does not rely on it).
  - Any level on native Windows (none declared); the output of `debug models` (with and without `--bundled`) and the 6 `-c` keys on Windows 0.174.0.
  - The output shape of `debug models` in versions other than 0.177.4; what the account's list looks like when signed in with an API key (not ChatGPT).
  - Other models and efforts: only `gpt-6-luna` at `medium` ran on a real model.

## openai-compatible

The chat-only adapter for OpenAI-compatible APIs. DeepSeek, Qwen (Tongyi), Kimi, Zhipu, Doubao, Grok and others all use it; only the address, model name and the name of the key's environment variable differ.

- Streams `/chat/completions` with the standard library's `urllib` (`stream: true`, `stream_options.include_usage`) and adds `reasoning_effort` when an effort is given; the allowed efforts are the `efforts` in the settings, and any other is refused before the run starts.
- The model list comes from `<base_url>/models` (kept for an hour), source `live`; when that fails, the `model` in the settings, source `configured`. `detect` relies on it too: an accepted key counts as signed in, 401 / 403 as not signed in.
- The key is read at the start of every run from the environment variable named by `key_env` in the settings and is put only in the Authorization header; it is never stored on the adapter or written to logs, events or error messages (a key that appears in an error message is replaced with `[redacted]`).
- No tools, so chat is declared on every platform; the two run-level limits and "action that needs approval" do not apply. CrewDesk estimates the cost from the prices in the settings.
- Session history is kept in memory only; a session cannot be resumed after the process exits.
- Network loss is decided first from the exception type (DNS errors inside `URLError`, `ConnectionError`, timeouts), with the message text only as a fallback; an error with an HTTP status means the server answered and is never counted as a network error.

Measured against DeepSeek (`https://api.deepseek.com/v1`, `deepseek-flash`, 2026-12-06): streamed reply, usage event, resume, model with effort `low`, and HTTP 400 for an unknown model. DeepSeek's stream sends `reasoning_content` before `content`; the adapter takes only `content` as the reply. The model actually used: every chunk of the stream carries `model`; the adapter records the first as the `model` event, and "not reported" when no chunk has one. Measured: `deepseek-flash` was requested and the stream reported `deepseek-flash`.

### Verification summary

- Measured: streamed reply, usage, resume, model and effort, unknown model and the reported model, against DeepSeek.
- Documented only: how compatible other providers are (only DeepSeek was measured).
- Local fake server or unit tests only: the mapping of 401 / 402 / 429; network loss detection.
- Unverified: providers other than DeepSeek; real requests on native Windows or macOS (the code declares chat on every platform).

## Sign-in commands

When a member is not signed in, `crewdesk check` and the page show that tool's own sign-in command (the adapter's `login_hint`). CrewDesk only shows it, never runs it, and shows no sign-out command. **`codex login --device-auth` has been tried on WSL2 (2026-12-20)**; the remaining commands (`codex login`, `claude auth login`, `agy login --no-browser`) have **not been tried** and come from the tools' help (`--help`, read in WSL on 2026-12-15) and the vendors' documentation.

| Tool | Command shown | Source | Tried |
|---|---|---|---|
| claude-cli | `claude auth login` | `claude auth --help` (2.1.337) lists `login`; the vendor's documentation (Claude Code's authentication and install troubleshooting pages): when no browser opens, copy the address and open it yourself; when the browser shows a code instead of going back, paste the code into the terminal | no |
| agy-cli | `agy login --no-browser` | `agy help login` (1.5.31): `--no-browser` is "Print the sign-in URL and paste the authorization code instead of opening a browser". WSL usually has no browser of its own, hence this form | no |
| codex-cli | `codex login --device-auth`, with "device code sign-in must first be turned on in ChatGPT's security settings; otherwise use `codex login`" | `codex login --help` (0.177.4) lists `--device-auth` (no description); the vendor's documentation (the Codex authentication page): device code sign-in shows an address and a one-time code to enter in the browser, is marked beta, and must first be turned on in ChatGPT's security settings (by an administrator for a workspace); plain `codex login` uses the browser and a callback to a local port | `codex login --device-auth`: **yes** (WSL2, 2026-12-20: returned `403 Forbidden` before enabling device code sign-in in ChatGPT's security settings, then succeeded); `codex login`: no |

- The command is made of the program's name only, never the command path from the settings (`command`, which may hold a user name).
- Members billed by key (dsh-cli, openai-compatible) have no sign-in command: the page shows the environment variable that holds the key (the settings' actual `key_env`) and how to set it; see [TROUBLESHOOTING.md](TROUBLESHOOTING.md). Two of those steps, "with `~/.bash_profile` or `~/.bash_login`, put it in that file" and "if you run `crewdesk serve` yourself in a terminal, open a new terminal", are inferred from bash's rules and were not verified on a real machine.
- For the commands not yet tried (`claude auth login`, `agy login --no-browser`, `codex login`), it is still unverified whether each finishes cleanly in WSL, whether an authorization code must be pasted into the terminal, whether a local browser callback reaches WSL, and whether `detect` reports signed in immediately after.

## The sandbox box

`crewdesk/adapters/box.py` wraps a CLI in a platform sandbox box: bubblewrap (`bwrap`) on Linux (used by dsh and codex) and a single-layer Seatbelt (`sandbox-exec`) profile on macOS (used by dsh; codex uses its own Seatbelt `[permissions]` profile on macOS).

- Linux (`bwrap`): `--ro-bind / /` makes the whole file system read-only, then `--bind` adds the listed writable folders and finally `--ro-bind` the listed read-only ones (read-only wins when one lies inside the other, which protects `.git`); `--tmpfs /tmp` gives a private temp folder; new PID, IPC and UTS namespaces, `--die-with-parent`.
- macOS (`sandbox-exec` Seatbelt): denies writes by default (allowing `/dev/null`, `/dev/zero`, `/dev/tty`), denies reading `/Users` and `/Volumes` (allowing metadata only along exact ancestor paths to visible folders, and reading listed writable/read-only folders including separate-prefix `node_modules`), allows writing listed writable folders (including a sibling private `TMPDIR` for dsh), and denies writing listed read-only folders last (so `.git` inside a writable project stays read-only).
- The network stays open because the tool has to reach its model. Whether commands can reach the network is up to the tool's own sandbox (dsh's run level can, codex's cannot).
- Without `bwrap` (Linux) or `sandbox-exec` (macOS), or on native Windows, the adapter refuses to run; it never falls back to running unsandboxed.
- Folders can be hidden (`BoxSpec.hidden`): on Linux, replaced by an empty tmpfs, listed paths bound back, and `--remount-ro` applied (measured with bwrap 0.9.0); on macOS, denied via `(deny file-read* (subpath ...))` with listed paths allowed back.
- Unit tests run the real `bwrap` on Linux and the real `sandbox-exec` on macOS, confirming writable folders, read-only `.git` overlays, blocked home/outside reads, private temp handling, and programs started from hidden folders (including separate-prefix `node_modules` on macOS).

## WSL and VPN

Measured on 2026-12-06. For troubleshooting steps see also [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

- With a full-tunnel corporate/campus VPN connected on Windows (all traffic through the VPN), WSL2 cannot even ping its own virtual gateway or connect by IP, and none of the CLIs can reach its model. Programs on Windows are not affected. Restarting WSL with `wsl --shutdown` does not help.
- [wsl-vpnkit](https://github.com/sakai135/wsl-vpnkit) (MIT licence, measured with v0.4.6) solves it: imported as a separate WSL distribution and started with `wsl.exe -d wsl-vpnkit --cd /app wsl-vpnkit`, it gives WSL network access while the VPN is on, and the traffic still goes through the VPN. Its start-up self-check fails on `nslookup ... using 192.168.127.1`, which does not matter: DNS is forwarded through the original WSL gateway address and resolves normally.
- Running that command from Git Bash fails (`--cd /app` is rewritten into a Windows path); run it from PowerShell or cmd.
- It can also be installed as a systemd service in Ubuntu following its instructions (`/etc/systemd/system/wsl-vpnkit.service`, enabled). Measured: after restarting Ubuntu it comes up by itself, the default route goes through `wsltap`, and the models can be reached. To turn it off: `sudo systemctl disable --now wsl-vpnkit`.
- When a heredoc script is fed to `bash -s` in Ubuntu, a `wsl.exe` called in the middle of the script eats the rest of standard input, and the commands after it never run; give it `</dev/null`.
- Mirrored networking mode is WSL's official fix, but it is available on Windows 11 only. (Documented)
- During that outage dsh only reported `DeepSeek Messages transport failed (TRANSPORT)`. CrewDesk now recognises it as a `network` error; every adapter's `network` error ends with a hint to check the computer's network connection and, in WSL behind a VPN that cuts WSL off, to start wsl-vpnkit and retry. What the other tools say when the network is gone has not been seen on a real machine and is inferred from documentation and common error wording.

## Tools without an adapter

CrewDesk has no adapter for the tools below. Only facts found are recorded here; they say nothing about future support. Versions are the ones looked at.

### Muse Code (Meta, `muse`, looked at 1.4.25)

- Headless: `muse exec`, `--json` output, `--approval-mode`. Has its own system-level sandbox, on by default; `--sandbox-network` can restrict network access. (Documented)
- Subscriptions have contributor mode on by default (content may be used for training), so `--contributor-mode off` would be needed on every run. (Documented; whether it takes effect with a subscription sign-in is unverified)
- There is no switch that turns off file reading, so a true "chat only" cannot be made. (Documented)
- It has switches that lift limits, such as `--yolo` and `--disable-sandbox`. (Documented)
- Offline mode `--provider echo` shows the event format, session IDs and flag combinations without signing in. (Measured)
- Authentication: `muse login` or `META_API_KEY`. Meta's documentation says subscription credentials are "for Muse Code only"; scripts and CI should use an API key.
- No free tier: the official documentation lists only monthly subscriptions and pay-as-you-go (a payment method must be added first). (Documented, looked up on 2026-12-08)
- Unverified: whether the levels really hold, session resume, token counts, which files were changed.

### Qwen Code (`@qwen-code/qwen-code`, looked at 0.29.4)

- Has `--approval-mode` and `--exclude-tools`. The documentation does not say whether tools that need approval are refused or hang in headless mode. (Documented)
- Whether analytics and telemetry are on by default, and how to turn them off, was not established.
- Unverified: model replies, the format of tool events.

### Kimi Code (`@moonshot-ai/kimi-code`, looked at 2.9.0)

- `-p` **approves every command automatically, with no sandbox**. (Documented)
- `KIMI_DISABLE_TELEMETRY=1` turns telemetry off. (Documented)
- There is no "edit files only" mode, only chat only, read only, and edit + run commands. Its "chat only" just tells the model not to act; the model can still read files and run commands that write nothing. (Documented)
- Authentication: `kimi login`.
- Unverified: model replies, the format of tool events.

### Others

- **Grok Build** (xAI, command `grok`): has a `-p` headless mode and JSON output; in beta, for SuperGrok / X Premium+ subscribers. (Documented)
- **GLM** (Zhipu): has no coding CLI of its own, only the OpenAI-compatible API, so it goes through the `openai-compatible` adapter (chat only).

## Orca

[Orca](https://github.com/stablyai/orca) is a desktop app that runs several coding CLIs. Behaviour confirmed while running its server 1.4.291 headless in WSL:

- Members get `full-access` permissions by default: it adds `--approval-mode yolo` when starting qwen and `--auto` when starting kimi.
- Telemetry is on by default (`telemetry.optedIn: true` in its settings) and can be turned off with `ORCA_TELEMETRY_DISABLED=1`.
- On first start it writes its status hooks into the configuration of each CLI (`~/.claude/settings.json`, `~/.qwen/settings.json`, `~/.config/muse/settings.json` and so on).
- After the server exits, its terminal daemon and the members it started keep running.
- The command that starts a member can be overridden (internal key `agentCmdOverrides`); wrapping a member in a bubblewrap layer this way was measured to work. Whether the desktop app's interface accepts a command line with arguments was not confirmed.
- It discovers claude, antigravity, kimi, qwen-code, muse and dsh on the machine by itself.
