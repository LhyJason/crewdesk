# CrewDesk

Put the AI coding CLIs you already use into one group: an AI dispatcher divides the work, guard rules in code keep every step within bounds, and the decisions that are yours stay yours.

[中文说明](https://github.com/LhyJason/crewdesk/blob/main/README-zh.md)

> **0.1.3 is an early preview.** Verified on Linux / WSL2 and macOS (Apple Silicon, for `agy-cli`, `dsh-cli` and `codex-cli`). Expect rough edges, and read "Platform support" and "Security, privacy and credentials" below before you start.

## What it is

- **Several coding CLIs in one group.** CrewDesk starts the official command-line tools you have installed and signed in to yourself (Claude Code, Antigravity CLI, DeepSeek Harness, Codex CLI), and can add chat-only members through any OpenAI-compatible API. It does not bundle or modify any of these tools.
- **An AI dispatcher.** One member, the one you choose, acts as the dispatcher. In each round it reads the record of the run and decides: give the next step to a member (with a brief, a role, a permission level and optionally a model), ask you something, or finish. Its own rounds only read and talk; they never change files.
- **Guard rules enforced in code, not in prompts.** Every decision passes the guard rules before anything happens. A member never works above the permission ceiling you set for it. The first step that changes files waits for your approval (on by default). A change cannot be reviewed by the member that made it, and if the dispatcher wants to finish while changes are neither reviewed nor tested, the run asks you first. Start a run with `--review` / `--reviewer` (or tick "Review required" on the page) to require an independent review step after the changes; `@name` direct messages can also attach an optional check role. Under the final report, the engine lists the reviews and tests from the log, noting whether each passed and whether file-read or tool activity was observed. Only one member writes at a time. Budgets (steps, total cost, cost per member), configurable per-turn wall-clock timeouts and step caps, and loop detection pause or stop runaway turns. When the dispatcher wants to give file-changing work to itself, the run pauses for you.
- **Your decisions wait for you.** While a question the dispatcher asked you is unanswered, no step that changes files may start. Members get your answers word for word, not only the dispatcher's summary.
- **Hidden git snapshots and step-by-step undo.** Before and after every step that may change files, CrewDesk records the project folder in the project's own `.git`, under hidden refs (`refs/crewdesk/...`). Your branches, index and commits are not touched. You can see what each step changed, undo one step alone, go back to before a step, and undo an undo. CrewDesk never commits or pushes for you.
- **Project record and kept replies.** When a new run starts, the dispatcher sees what earlier runs in the same project did. A member's full reply (a plan, a spec) can be kept under a name and attached word for word in later runs.
- **Several ways to work.** *Normal*: the dispatcher decides. *`@name`*: a message goes straight to that member, read-only by default. *Race*: two or more members each make their own version from the same starting point, one after another; another member compares them, and you pick one (or none), which is put back. *Split*: the dispatcher proposes who does which part (or you write the parts), and after you approve, the parts are done one by one. *Debate*: members argue for, against or neutral in two read-only rounds, and the dispatcher gives a verdict.
- **A local web page and a command line.** `crewdesk serve` runs a chat-group web page that only this computer can reach: light, dark, and system theme switching, a top-bar alerts dropdown, a compact 2-row sticky run header, streamlined sidebar task cards without raw IDs or JSON key names in the interface, merged dispatcher bubbles with expandable details, sticky pending-decision jump bar, quick `@member` chips, changes and undo, cost, kept replies, and team settings. If the package is upgraded while a server is running, the page and Windows launcher warn you instead of silently reusing stale assets, and launching again focuses the existing app window. The page's own text is in English and Chinese, with localized explanations above engine snapshot/undo notes. `crewdesk run` does the same in a terminal.
- **Standard library only.** The backend is plain Python with no third-party dependencies, and the page needs no build step.

## Platform support

- **Linux and WSL2: verified.** Every permission level CrewDesk offers was measured on the real tools in WSL2 (Ubuntu 24.04).
- **Native Windows: use WSL2.** CrewDesk itself starts on native Windows, but none of the CLI adapters declares a permission level there, so those members cannot work. Install and run CrewDesk inside WSL2 for everything to work; the desktop shortcut described below opens it from Windows.
- **macOS (arm64): verified for `agy-cli`, `dsh-cli` and `codex-cli`.** On macOS 27.2 (Apple Silicon), `agy-cli` (all 4 levels), `dsh-cli` (all 4 levels, inside CrewDesk's outer Seatbelt `sandbox-exec` box) and `codex-cli` (`read` and `run`, using Codex's own Seatbelt permissions profile) passed real smoke tests. `claude-cli` is not yet verified on macOS and declares no level there; Intel Macs and real `openai-compatible` requests on macOS are not yet verified.
- **Python 3.10 or later**, as declared by the package. The full test suite has been run on Python 3.10, 3.11 and 3.12 on Linux (WSL2, Ubuntu 24.04), and on Python 3.12 on Windows.

## Before you start

- `git`. A run needs the project to be a git repository; when it is not, CrewDesk offers to run `git init`.
- The official CLIs you want as members, installed and signed in by you (or with your API key in an environment variable). See "Members and what they can do" below.
- `bubblewrap` (`bwrap`) on Linux / WSL2 for `dsh-cli` and `codex-cli`: CrewDesk runs those two tools inside its own bubblewrap box and refuses to run them without it (on Debian or Ubuntu: `sudo apt install bubblewrap`). On macOS, `dsh-cli` uses CrewDesk's outer Seatbelt (`sandbox-exec`) box and `codex-cli` uses Codex's own Seatbelt permissions profile, so `bwrap` is not needed there.
- DeepSeek Harness needs Node.js 24.9 or later and its key in `DEEPSEEK_API_KEY`.
- The `run` level of `claude-cli` turns on Claude Code's own sandbox and fails when that sandbox is not available; see Claude Code's documentation for what it needs on Linux.

## Install

pipx is the recommended way: it gives CrewDesk an environment of its own and puts the `crewdesk` command on your `PATH`. To get pipx on Ubuntu or Debian:

```sh
sudo apt install pipx
pipx ensurepath              # then open a new terminal
```

```sh
pipx install crewdesk
```

Or run it without installing:

```sh
uvx crewdesk --help
```

From a source folder:

```sh
pipx install .
python3 -m crewdesk --help   # or run it straight from the source folder, nothing installed
```

`pip install .` also works inside a virtual environment. Outside one, pip refuses to install into a system Python that is marked as externally managed (PEP 668), as on Ubuntu 24.04.

### Upgrade

Upgrading keeps your settings and run records in `~/.crewdesk` (or `$CREWDESK_HOME`) untouched.

1. **Stop any running CrewDesk server first** (*Stop the server* in the page's sidebar, `Stop CrewDesk.lnk`, or Ctrl-C in the terminal) so an older running process is not reused against replaced package files.
2. **Upgrade the package** (inside WSL on Windows, or your terminal on Linux / macOS):

   ```sh
   pipx upgrade crewdesk
   # or, if installed with uv:
   uv tool upgrade crewdesk
   ```

   If `pipx` reports `this record has no preinstall history`, run `pipx uninstall crewdesk && pipx install crewdesk` instead (see [docs/TROUBLESHOOTING.md](https://github.com/LhyJason/crewdesk/blob/main/docs/TROUBLESHOOTING.md#upgrading-or-reinstalling-crewdesk)).
3. **Check the version and refresh Windows shortcuts** (if you use the desktop shortcut):

   ```sh
   crewdesk --version
   crewdesk install-shortcut   # Windows / WSL2 only: updates the launcher and icon
   ```

   If the desktop shortcut still shows an older icon, press F5 on the desktop or restart Windows Explorer to refresh its icon cache.

## Quick start

1. **Write a settings file.**

   ```sh
   crewdesk init
   ```

   This writes `~/.crewdesk/settings.json`. The data folder is `$CREWDESK_HOME` if it is set, else `~/.crewdesk`; `--home DIR` overrides both, and `--settings FILE` uses another settings file. The new file has one member for each of `claude`, `agy`, `dsh` and `codex` found on your `PATH`, each with the ceiling `read`, and no dispatcher yet.

2. **Edit it.** Choose the `dispatcher`, raise each member's `ceiling` where you want, and set `billing`, budgets and `strengths` (what the dispatcher reads about each member). For a member billed by API whose tool reports no cost, set a `price` so that CrewDesk can estimate it. `vendor` may be left out: the built-in CLI adapters have a default vendor, and the rule that reviews come from a different vendor uses it. You can also edit the file on the page, under *Team and settings*: it lists every change before saving and keeps the last 5 versions as backups. On the page a member's `id` cannot be changed once added, and the vendor is shown, not edited in the form.

   A chat-only member through an OpenAI-compatible API is an entry under `adapters` plus a member that uses it. The file holds only the *name* of the environment variable with the key:

   ```json
   "adapters": {
     "deepseek-api": {
       "type": "openai-compatible",
       "base_url": "https://api.deepseek.com/v1",
       "model": "deepseek-flash",
       "key_env": "DEEPSEEK_API_KEY"
     }
   }
   ```

   ```json
   {"id": "dschat", "name": "DeepSeek chat", "adapter": "deepseek-api",
    "ceiling": "chat", "billing": "api", "vendor": "deepseek"}
   ```

3. **Check the members.**

   ```sh
   crewdesk check
   ```

   It shows whether each member's tool is installed and signed in, and which levels it can use here. The web page's start page also checks once by itself after each server start (not while a run is working), and the start page and the team page both have a "Check members" button. When a member is not signed in, `crewdesk check` prints one more line on how to sign in, and the page shows that tool's own sign-in command under the member (with a copy button) and a "Check again" button; a member billed by API key (`dsh-cli`, `openai-compatible`) gets how to set its environment variable instead. Among those sign-in commands, `codex login --device-auth` has been verified on WSL2 (it returns `403 Forbidden` until device code sign-in is turned on in ChatGPT's security settings, then succeeds); the other commands (`codex login`, `claude auth login`, `agy login --no-browser`) come from the tools' help or the vendors' documentation and have not been tried by CrewDesk yet. See [docs/TROUBLESHOOTING.md](https://github.com/LhyJason/crewdesk/blob/main/docs/TROUBLESHOOTING.md).

4. **Start.** The web page:

   ```sh
   crewdesk serve
   ```

   It listens on `127.0.0.1`, port 8787 (`--port` for another; a port in use is an error), prints the address to open with this start's token in it, and tries to open a browser: on a Linux desktop with `xdg-open`, on other systems the default browser. In WSL it opens none; open the printed address in a browser on Windows, or use the desktop shortcut described below. `--no-browser` only prints the address.

   Or the command line:

   ```sh
   crewdesk run --project DIR "what to do"
   ```

   A run starts at once with the models and efforts in your settings, after listing them. The only question before a run starts is whether to run `git init` when the folder is not a repository. During the run, CrewDesk stops for you when the dispatcher asks something, before the first write, at a budget limit, and so on. Other commands: `resume`, `stop`, `runs`, `show`, `steps`, `diff`, `undo`, `snapshots`, `record`; each has `--help`.

### Windows: desktop shortcut

Inside WSL, after installing CrewDesk there with `pipx`:

```sh
crewdesk install-shortcut    # --port PORT; --dry-run only prints what it would do
```

It copies the launcher and an icon to `%LOCALAPPDATA%\crewdesk` and makes two shortcuts:

- `CrewDesk.lnk` on the Windows desktop. Double-click it: `crewdesk serve` starts in WSL with no terminal window (its output goes to `serve.log` in the data folder, `~/.crewdesk/serve.log` by default), and the page opens in a window of its own: Chrome or Edge in `--app` mode with a separate profile, or the default browser when neither is found.
- `Stop CrewDesk.lnk` in `%LOCALAPPDATA%\crewdesk`. You can also stop the server with *Stop the server* in the page's side bar.

The launcher looks for the installed `crewdesk` command in WSL (on the `PATH` of a login shell, and in `~/.local/bin`), so when you want the shortcut, install with `pipx` or `uv tool install crewdesk`. `uvx crewdesk` does not work for this: it runs CrewDesk without leaving a command behind. This flow was tested on Windows 10 with WSL2, with Chrome and Edge; what was covered and what was not (Windows 11, for one) is listed in [docs/TROUBLESHOOTING.md](https://github.com/LhyJason/crewdesk/blob/main/docs/TROUBLESHOOTING.md#3-the-windows-launcher-and-desktop-shortcut).

If WSL cannot reach the network while a full-tunnel corporate or campus VPN is on, see [docs/TROUBLESHOOTING.md](https://github.com/LhyJason/crewdesk/blob/main/docs/TROUBLESHOOTING.md).

## Members and what they can do

You install and sign in to each vendor's CLI yourself. CrewDesk does not bundle or modify them: it starts them with its own flags and, for some, inside a sandbox box.

The four permission levels:

- `chat`: no tools; the member only replies.
- `read`: reads and searches files; changes nothing.
- `edit`: changes files inside the project folder; runs no commands.
- `run`: changes files and runs commands, always inside a sandbox; it can write the project folder, temporary folders and the tool's own state folder. No level runs commands without a sandbox.

An adapter declares only the levels it was measured to enforce. Asking for a level it does not declare is an error, not a silent downgrade.

| Adapter | Tool | Levels verified on Linux / WSL | `run`: network | `run`: can write `.git` | An action that needs approval | Cost | Model list |
|---|---|---|---|---|---|---|---|
| `claude-cli` | Claude Code (`claude`) | chat, read, edit, run | No | Yes | Only that action is refused; the turn goes on | Reported by the tool (an estimate on a subscription) | Aliases haiku, sonnet, opus, fable; a full model name can be written in the settings |
| `agy-cli` | Antigravity CLI (`agy`) | chat, read, edit, run | No | No | Ends the turn at once, with no reply | Not reported | `agy models` |
| `dsh-cli` | DeepSeek Harness (`dsh`) | chat, read, edit, run | Yes | No | Only that action is refused; the turn goes on | Estimated from the prices in your settings | The DeepSeek API's model list (a built-in list when that fails) |
| `codex-cli` | Codex CLI (`codex`) | read, run | No | No | Only that action is refused; the turn goes on (inferred from the help and from real runs) | Not reported | `codex debug models`, for the signed-in account (when that fails, the catalog shipped with codex, marked as not checked against the account) |
| `openai-compatible` | Any OpenAI-compatible chat API | chat (on every platform) | Not applicable | Not applicable | Not applicable (no tools) | Estimated from the prices in your settings | The API's `/models` |

Notes:

- The levels on Linux / WSL2 were measured on Claude Code 2.1.337, Antigravity CLI 1.5.25, DeepSeek Harness 0.2.2-rc.5 and Codex CLI 0.177.4. The levels on macOS 27.2 (arm64) were measured on Antigravity CLI 1.6.4 (4 levels), DeepSeek Harness 0.4.0-rc.1 (4 levels) and Codex CLI 0.180.0 (`read`, `run`); `claude-cli` is not yet verified on macOS. `openai-compatible` was tried against DeepSeek's API on WSL only. Other versions may behave differently.
- On native Windows the four CLI adapters declare no level. On macOS, `claude-cli` declares no level yet.
- `codex-cli` offers no `chat` or `edit` level: there is no working way to turn off its shell tool.
- `dsh-cli` and `codex-cli` always run inside a sandbox box: on Linux / WSL2, CrewDesk's bubblewrap box hides your own folders (home, `/mnt`, `/media` and so on) except the project and the tool's own state, and keeps the project's `.git` read-only. On macOS, `dsh-cli` runs inside CrewDesk's single-layer Seatbelt (`sandbox-exec`) box (hiding `/Users` and `/Volumes`, keeping `.git` read-only) and `codex-cli` runs with Codex's native Seatbelt permissions profile (denying `/Users` and `/Volumes`, keeping `.git` read-only, network disabled, `GIT_CONFIG_GLOBAL=/dev/null`).
- `agy-cli` cannot read files outside the project: headless, such a read needs approval, and that ends its turn.
- An `openai-compatible` member has no tools and cannot read the project. It sees only its brief, which can include earlier replies that the dispatcher attaches in full.
- Members billed by subscription count as 0 in the dollar budget; their steps and tokens are still counted.

The measurements in detail: [docs/CLI-NOTES.md](https://github.com/LhyJason/crewdesk/blob/main/docs/CLI-NOTES.md).

## Security, privacy and credentials

**Credentials**

- CrewDesk never reads, stores or forwards subscription credentials or session tokens. It only starts the unmodified official CLIs you signed in to. To see whether you are signed in, it asks the tool itself (a status command, or whether its model list comes back) and never opens the tool's credential files; for `codex-cli` it uses only the exit code of `codex login status`, never its output.
- The settings file never holds an API key, only the name of the environment variable that holds it (`key_env`). The key is read from the environment at run time and goes only to that tool, or into that API's `Authorization` header. It is not written to the settings, the run logs, events or error messages.
- When a member is not signed in, the page only shows that tool's own sign-in command for you to run in a terminal. CrewDesk never runs a sign-in or sign-out command for you, and has no box to type a key into.
- Signing in with a subscription is meant for one person using their own subscription on their own computer. Follow each vendor's terms of service. For a team or for commercial use, use members billed by API key.

**What stays on your computer, and what does not**

- CrewDesk has no server or telemetry of its own. The settings and the run logs (the whole chat of every run) stay in the data folder on your computer. In the project, CrewDesk writes only inside `.git`: a project id file and the snapshot refs `refs/crewdesk/...`. An ordinary `git push` does not push those refs; `git push --mirror` does.
- **Your code does go to the model vendors.** Each member's CLI sends its brief, your request and whatever project files it reads to its own vendor; that is how these tools work. For an `openai-compatible` member, CrewDesk itself sends the brief to the API address you set. To list models, CrewDesk asks the DeepSeek API (for `dsh-cli`) and each `openai-compatible` API, with your key.
- After each server start, the start page's automatic member check (when the start page is first shown, again after the settings file changes, never while a run is working) runs each tool's version and status commands (`claude auth status`, `codex login status`; for `agy-cli` it is `agy models`, which fetches the model list from Antigravity), and for each member billed by key whose key is set (`dsh-cli`, `openai-compatible`) it asks that API for its model list once, with the key. The "Check members" and "Check again" buttons do the same.
- Each CLI keeps its own session records in its own folders, as it does when you use it directly.

**Telemetry and update checks, per tool**

CrewDesk turns off what each tool lets it turn off from the command line or the environment:

- `claude-cli`: sets `DISABLE_TELEMETRY`, `DISABLE_ERROR_REPORTING`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY` and `CLAUDE_CODE_DISABLE_AUTO_MEMORY`, and loads no MCP servers.
- `agy-cli`: turns off the feedback survey only. Antigravity's usage telemetry is an account setting that CrewDesk cannot turn off, and CrewDesk sets nothing about its update checks.
- `dsh-cli`: turns off its OpenTelemetry rows and sets `DSH_TELEMETRY_MODE=DISABLED`. CrewDesk sets nothing about its update checks.
- `codex-cli`: passes `analytics.enabled=false`, `feedback.enabled=false`, the three OpenTelemetry exporters set to `"none"`, and `check_for_update_on_startup=false`, on every run and when listing models.
- `openai-compatible`: CrewDesk's own HTTP client; there is nothing to turn off.

The tools accept these settings, but whether they really send nothing anymore has not been checked by capturing traffic. Whether your content may be used for training is an account setting with each vendor; no command-line flag changes it.

**The local server**

- It listens on `127.0.0.1` only.
- A random token is made at every start and put in the address to open, after `#`, so it never reaches a server log. The page moves it into the tab's `sessionStorage` and sends it in a header with every API call. A token made by `crewdesk serve` is kept in memory only.
- Every request must name this server in `Host` (`127.0.0.1` or `localhost` with this port), against DNS rebinding. Changes are `POST` requests with a JSON body and an `Origin` of this server. No CORS header is ever sent. The page has a strict Content-Security-Policy (no inline script, nothing remote).
- The Windows launcher keeps this start's token in `%LOCALAPPDATA%\crewdesk\serve-<port>.token`, so that the next double-click can reuse the running server. The file is removed when the server stops; a file left behind by a killed server or a power cut is removed at the next start. `serve.log` holds no token.
- Opening the window with `--app=<address>`, and on a Linux desktop handing the address to `xdg-open`, puts this start's token on that process's command line, which other programs running as the same user on this computer can read.

## Documentation

- [docs/DESIGN.md](https://github.com/LhyJason/crewdesk/blob/main/docs/DESIGN.md): how CrewDesk works (the dispatch loop, guard rules, adapters, snapshots and undo, the project record, the modes).
- [docs/CLI-NOTES.md](https://github.com/LhyJason/crewdesk/blob/main/docs/CLI-NOTES.md): what was measured on each CLI.
- [docs/TROUBLESHOOTING.md](https://github.com/LhyJason/crewdesk/blob/main/docs/TROUBLESHOOTING.md): common problems, including WSL behind a VPN.

## Contributing

Bug reports are welcome in [Issues](https://github.com/LhyJason/crewdesk/issues) and questions in [Discussions](https://github.com/LhyJason/crewdesk/discussions). External contributions, including pull requests, are not accepted at this time.

## License

MIT. Copyright (c) 2026 LhyJason. See [LICENSE](https://github.com/LhyJason/crewdesk/blob/main/LICENSE).
