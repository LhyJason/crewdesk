# Troubleshooting and advanced use

[中文](TROUBLESHOOTING-zh.md) | [README](../README.md) | [Design](DESIGN.md) | [CLI notes](CLI-NOTES.md)

This guide covers the problems people run into most when they use CrewDesk on
Windows through WSL2: a VPN that cuts WSL off from the internet, projects kept
on the Windows drive, the Windows launcher and its desktop shortcut, and
running CrewDesk from another tool's terminal.

Every step says how much it has been checked:

- **Tested**: done on a real machine with CrewDesk.
- **Docs only**: taken from the official documentation of WSL or of the tool
  named; not tried with CrewDesk.
- **Not verified**: follows from CrewDesk's code, but has not been tried end
  to end.

Commands are marked with where they run: **Windows PowerShell** or
**WSL bash**.

## Contents

- [1. WSL loses the internet behind a full-tunnel VPN](#1-wsl-loses-the-internet-behind-a-full-tunnel-vpn)
- [2. Keep projects on the WSL file system](#2-keep-projects-on-the-wsl-file-system)
- [3. The Windows launcher and desktop shortcut](#3-the-windows-launcher-and-desktop-shortcut)
- [4. Using CrewDesk from Orca's terminal](#4-using-crewdesk-from-orcas-terminal)
- [5. Other common questions](#5-other-common-questions)

## 1. WSL loses the internet behind a full-tunnel VPN

### Symptoms

- A member's step fails with the error category `network`. The page shows:
  "The member could not reach its model: check the network. With a VPN on in
  WSL, check that wsl-vpnkit is running (systemctl is-active wsl-vpnkit)."
- In the terminal and in the run log, the error message ends with this hint:
  "Check this computer's network connection. In WSL behind a VPN that cuts
  WSL off (such as a full-tunnel corporate or campus VPN), start wsl-vpnkit,
  then retry."
- In WSL bash, plain requests fail, while the same address opens fine in a
  Windows browser:

  ```bash
  # WSL bash
  curl -sS -o /dev/null -w '%{http_code}\n' https://example.com
  ```

The `network` category is a best guess from the tool's error text. Only one
tool's wording (dsh: `transport failed (TRANSPORT)`) has been seen with the
network really cut; the patterns for the others come from the usual error
wording of the runtimes they are built on. A network failure can therefore
also show up as `other`. If the `curl` above fails, treat it as this problem
whatever the category says.

### Why

A full-tunnel corporate or campus VPN takes over all routing on Windows. WSL2
in its default NAT networking mode sits behind a virtual network adapter, and
its traffic no longer gets out. **Tested**: with such a VPN connected, WSL2
could not even ping its own virtual gateway or connect by IP address, and
every member's tool failed to reach its model. Programs on Windows were not
affected. `wsl --shutdown` did not help.

### Fix A: wsl-vpnkit (tested)

[wsl-vpnkit](https://github.com/sakai135/wsl-vpnkit) (MIT) gives WSL2 network
access when a Windows VPN blocks it, without changing Windows settings. It
runs as a small WSL distribution of its own. Your traffic still goes through
the VPN.

Install it by following the project's README; the steps change between
releases. In outline (from the README at the time of writing):

1. Download `wsl-vpnkit-amd64.wsl` (or `-arm64`) from the project's latest
   release and open it, which imports it as a WSL distribution named
   `wsl-vpnkit`. (Older WSL versions need `wsl --import`; see the README.)
2. Try it in the foreground:

   ```powershell
   # Windows PowerShell (or cmd), not Git Bash
   wsl.exe -d wsl-vpnkit --cd /app wsl-vpnkit
   ```

   **Tested**: from Git Bash this command fails, because Git Bash rewrites
   `/app` into a Windows path. Run it from PowerShell or cmd.

3. To have it start with your main distribution, install it as a systemd
   service there (the README gives the exact commands):

   ```bash
   # WSL bash, in your main distribution (systemd must be on)
   wsl.exe -d wsl-vpnkit --cd /app cat /app/wsl-vpnkit.service | sudo tee /etc/systemd/system/wsl-vpnkit.service
   sudo systemctl enable wsl-vpnkit
   sudo systemctl start wsl-vpnkit
   ```

Check that it is running and that WSL can reach the internet:

```bash
# WSL bash
systemctl is-active wsl-vpnkit     # prints "active"
ip route                           # the default route goes through wsltap
curl -sS -o /dev/null -w '%{http_code}\n' https://example.com
```

**Tested** (wsl-vpnkit 0.4.6, Ubuntu 24.04, run as a systemd service): with
the VPN on, WSL reached the internet and the members reached their models;
after restarting the distribution the service came back up by itself and the
default route went through `wsltap`. One item of wsl-vpnkit's own start-up
self-check (an `nslookup` against `192.168.127.1`) failed, but name lookups
worked normally.

To turn it off:

```bash
# WSL bash
sudo systemctl disable --now wsl-vpnkit
```

Then resume the failed run: `crewdesk resume <run id>` in WSL bash, or open
the run in the page and press "Resume".

### Fix B: mirrored networking on Windows 11 (docs only, not tested with CrewDesk)

On Windows 11 22H2 and later, WSL has a mirrored networking mode, which
Microsoft lists as improving compatibility with VPNs. It is not available on
Windows 10. CrewDesk has not been tried in this mode; everything below comes
from Microsoft's documentation:
[Accessing network applications with WSL](https://learn.microsoft.com/en-us/windows/wsl/networking)
and
[Advanced settings configuration in WSL](https://learn.microsoft.com/en-us/windows/wsl/wsl-config).

1. Create or edit `%UserProfile%\.wslconfig` on Windows (it does not exist by
   default):

   ```ini
   [wsl2]
   networkingMode=mirrored
   ```

2. Restart WSL so the change takes effect:

   ```powershell
   # Windows PowerShell
   wsl --shutdown
   ```

In mirrored mode Windows and WSL reach each other on `localhost`
(`127.0.0.1`); the `localhostForwarding` setting is ignored. The wsl-vpnkit
README suggests trying the `.wslconfig` options first and using wsl-vpnkit
when they do not work. We suggest trying one fix at a time, so you know which
one helped.

### Opening the page from Windows while the VPN is on

`crewdesk serve` runs in WSL and listens on `127.0.0.1` only. A Windows
browser reaches it through WSL's localhost forwarding, at
`http://localhost:8787` (the Windows launcher opens this address).
**Tested**: Windows reached a server in WSL listening on `127.0.0.1:8787`
through both `localhost` and `127.0.0.1`. In the Windows 10 test of the
desktop shortcut (see [section 3](#3-the-windows-launcher-and-desktop-shortcut))
this also worked with a VPN on and wsl-vpnkit running. **Not verified**:
whether a VPN can break this forwarding in other setups. The launcher assumes
it can, and says so in two of its messages (see
[3.5](#35-launcher-messages-and-what-to-do)).

To tell where the problem is, ask for the page (it needs no token) from both
sides:

```bash
# WSL bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/
```

```powershell
# Windows PowerShell
curl.exe -s -o NUL -w "%{http_code}`n" http://localhost:8787/
```

`200` in WSL but no answer on Windows means the server is fine and the
forwarding is not. Stop the server (the launcher's `-Stop`, or `wsl --shutdown`
as a last resort), then start it again. If it keeps happening with the VPN on,
mirrored networking is the documented alternative (not tested with CrewDesk).

## 2. Keep projects on the WSL file system

Keep the projects CrewDesk works on inside WSL's own file system, for example
`~/projects/<project>`, not under `/mnt/c/...`.

- **Speed (tested)**: before every step that may change files, and after it,
  CrewDesk records a snapshot of the project folder. With about 3,000 files a
  snapshot took about 0.1 s on the WSL file system and about 36 s under
  `/mnt/c`, so each such step waited over a minute longer there. Microsoft's
  [Working across file systems](https://learn.microsoft.com/en-us/windows/wsl/filesystems)
  page also recommends the WSL file system for speed.
- **File modes (tested)**: `git init` under `/mnt/c` sets
  `core.fileMode=false`, because every file there shows as executable.
  CrewDesk follows `core.fileMode` the way git does, so snapshots are right,
  but anything else that relies on Linux file modes behaves differently there.
- **Sandboxes**: CrewDesk's own bubblewrap box (used for dsh and codex) hides
  all of `/mnt`, along with the home folders, and binds back only the project
  folder and the tool's own state and program files, so a project under
  `/mnt/c` is handled the same way in code. How the
  other tools' own sandboxes treat a project on the Windows drive has **not
  been verified**. Files under `/mnt/c` are also ordinary Windows files:
  Windows programs (editors, sync tools, antivirus) can change them while a
  member works, outside anything that runs in WSL.

To move a project, clone it again inside WSL, or copy it:

```bash
# WSL bash
mkdir -p ~/projects
cp -r /mnt/c/<path to project> ~/projects/
```

To reach WSL files from Windows (File Explorer, an editor), use
`\\wsl.localhost\<distribution>\home\<user>\projects\<project>`; older WSL
versions use `\\wsl$\<distribution>\...`. `wsl -l -v` in PowerShell lists the
distribution names.

## 3. The Windows launcher and desktop shortcut

**Tested on Windows 10 with WSL2**, with Chrome and Edge. CrewDesk 0.1.0 was
installed from its wheel with `pipx` in Ubuntu 24.04 (Python 3.10), and the
machine's default WSL distribution was a different one. What worked:

- `crewdesk install-shortcut` made both shortcuts, with their icon. Their
  target and arguments came to 205 and 211 characters, within the limit
  Windows sets for a shortcut.
- Double-clicking the desktop shortcut started the server and left no
  terminal window open. The page opened in a separate app window of the
  browser, with a taskbar button of its own.
- The shortcut worked although WSL's default distribution was another one: it
  names the distribution where CrewDesk is installed.
- "Stop the server" in the page's sidebar stopped the server, and the page
  then said the server had stopped. The `Stop` shortcut stopped it too and
  showed the stopped message in Chinese and English; an already-open page
  automatically showed the top "Cannot reach the local server" warning banner
  without reloading (it does not switch to the full "server stopped" page).
- After stopping, the token file `serve-<port>.token` and the pid file were
  gone and the port was free. `serve.log` holds no token.
- With a VPN on (and wsl-vpnkit running), Windows reached the server in WSL.

Seen in that test: double-clicking the desktop shortcut while the server is
already running opens another, identical window; it does not switch to the
window that is open. Both windows work.

**Not verified** so far: the message for a port taken by a CrewDesk that the
launcher did not start ("A CrewDesk is already running ..."); falling back to
the default browser when neither Chrome nor Edge is installed; Windows 11; a
CrewDesk installed with `uv tool install` behind the shortcut (from reading
the code it should work). Where this section describes those, it follows the
code.

### 3.1 Requirements

- WSL2 with a Linux distribution (Ubuntu 24.04 is used as the example here).
- CrewDesk installed in that distribution, so a login shell finds the
  `crewdesk` command (if WSL says it is not found, see
  [`crewdesk: command not found` in WSL](#crewdesk-command-not-found-in-wsl)):

  ```bash
  # WSL bash
  pipx install crewdesk
  crewdesk --version
  ```

- The members' tools installed and signed in inside the same distribution
  (`crewdesk check` lists them).
- Optional: Chrome or Edge on Windows, for a window of its own.

### 3.2 `crewdesk install-shortcut`

Run it in WSL, in the distribution where CrewDesk is installed:

```bash
# WSL bash
crewdesk install-shortcut --dry-run   # prints what it would do, writes nothing
crewdesk install-shortcut             # does it
crewdesk install-shortcut --port 8790 # shortcuts that use another port
```

It writes:

| File | Where |
|---|---|
| `crewdesk-launcher.ps1`, `crewdesk-wsl.sh` (the launcher) | `%LOCALAPPDATA%\crewdesk\` |
| `crewdesk.ico` (the icon) | `%LOCALAPPDATA%\crewdesk\` |
| `CrewDesk.lnk` (start) | the Windows desktop |
| `Stop CrewDesk.lnk` (stop) | `%LOCALAPPDATA%\crewdesk\` |

Both shortcuts run `powershell.exe -NoProfile -ExecutionPolicy Bypass
-WindowStyle Hidden -File "...\crewdesk-launcher.ps1" -Distro <distribution>`,
with `-Port` when it is not 8787 and `-Stop` for the stop shortcut. The
distribution is the one you ran the command in. When CrewDesk runs from a
source folder and no `crewdesk` command is installed, the shortcuts get
`-Source <that folder>` instead.

Running `install-shortcut` again overwrites both shortcuts, including any
options you added to them by hand.

### 3.3 Launcher options

All options, from `crewdesk-launcher.ps1`:

| Option | Meaning | Default |
|---|---|---|
| `-Distro <name>` | the WSL distribution to use | WSL's default distribution (the shortcut always sets it) |
| `-Port <n>` | the port, 1 to 65535 | 8787 |
| `-CrewdeskHome <path>` | CrewDesk's data folder, as a path inside WSL; `serve.log` goes there too. A relative path is taken from the WSL home folder | `$CREWDESK_HOME`, else `~/.crewdesk` |
| `-Browser auto\|chrome\|edge\|default` | `auto`: Chrome, else Edge, else the default browser | `auto` |
| `-NoBrowser` | open nothing; print the address (with the token) in the launcher's console | off |
| `-Stop` | stop the server this launcher started on the port; open nothing | off |
| `-WaitSeconds <n>` | how long to wait for the server to answer, 1 to 600 | 30 |
| `-Source <folder>` | a CrewDesk source folder (Windows or WSL path) to run with `python3 -m crewdesk` when WSL has no `crewdesk` command | none |
| `-UseSource` | run the source folder even when WSL has a `crewdesk` command; needs `-Source` | off |

To add options to the desktop shortcut: right-click `CrewDesk.lnk`, choose
**Properties**, and add them at the end of the **Target** field, after the
existing `-Distro <distribution>`. For example, to always use Edge and wait
longer:

```text
... -File "<...>\crewdesk-launcher.ps1" -Distro Ubuntu-24.04 -Browser edge -WaitSeconds 60
```

If you change `-Port` there, change it in `Stop CrewDesk.lnk` too (or rerun
`crewdesk install-shortcut --port <n>`, which writes both).

You can also run the launcher from a PowerShell window, which helps when you
want to see its output:

```powershell
# Windows PowerShell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\crewdesk\crewdesk-launcher.ps1" -Distro Ubuntu-24.04 -NoBrowser
```

In a source checkout, `scripts\windows\crewdesk-web.cmd` runs the same
launcher and passes its arguments on.

### 3.4 Logs

The server the launcher starts has no window. Its output goes to `serve.log`
in CrewDesk's data folder in WSL: `~/.crewdesk/serve.log` by default, or the
folder given by `CREWDESK_HOME` or `-CrewdeskHome`. Each start moves the
previous log to `serve.log.1`, so one older log is kept. The log is readable
by your user only.

The log holds no token: the server never prints a token the launcher handed
it, and the launcher scripts never write the token or an address carrying it.
It does hold your paths (project folders, the command that was run).

```bash
# WSL bash
tail -n 50 ~/.crewdesk/serve.log
```

From Windows the same file is at
`\\wsl.localhost\<distribution>\home\<user>\.crewdesk\serve.log`. The
launcher's error messages give the log's path, in WSL form and as a
`\\wsl$\...` path.

### 3.5 Launcher messages and what to do

Every failure appears in a message box, in Chinese and English. The English
text of each, and what it means:

| Message (start of it) | Meaning | What to do |
|---|---|---|
| "wsl.exe was not found." | WSL is not installed. | Install WSL2. |
| "crewdesk-wsl.sh is missing next to the launcher." | The two launcher files are no longer together. | Run `crewdesk install-shortcut` in WSL again. |
| "-UseSource needs -Source" | `-UseSource` without a source folder. | Add `-Source <folder>`, or drop `-UseSource`. |
| "WSL could not run the launcher script (distribution: ...)" | The distribution in `-Distro` does not exist, or WSL is not working. | `wsl -l -v` in PowerShell; set `-Distro` to the distribution where CrewDesk is installed (or rerun `install-shortcut` there). |
| "No crewdesk command was found in WSL (...)" | A login shell in that distribution does not find `crewdesk`, and there is no source folder. | `pipx install crewdesk` in that distribution (check with `bash -lc 'command -v crewdesk'`), or give `-Source`. |
| "Port 8787 is used by another program." | Something that is not CrewDesk answers on the port. | Close it, or use `-Port` (in both shortcuts). |
| "A CrewDesk is already running on port 8787, but this launcher did not start it" | For example one started with `crewdesk serve` in a terminal. The launcher does not have its token. | Open the address that terminal printed, or stop that server (Ctrl-C in its terminal, or "Stop the server" in its page) and start again. The launcher's `-Stop` only stops servers the launcher started. |
| "The CrewDesk this launcher started is still running in WSL (port 8787), but Windows cannot reach it" | The server is alive in WSL, but Windows gets no answer on `localhost`. A VPN breaking WSL's port forwarding is one possible cause. | Stop it with `-Stop` (or `Stop CrewDesk.lnk`), or `wsl --shutdown` in PowerShell, then start again. See [Opening the page from Windows while the VPN is on](#opening-the-page-from-windows-while-the-vpn-is-on). |
| "CrewDesk did not start." with "Port 8787 is in use." | The server could not listen on the port. | As for a port in use above. |
| "CrewDesk did not start." with "CrewDesk was not found in WSL." | As "No crewdesk command" above. | As above. |
| "CrewDesk did not start." with "crewdesk serve stopped right after it started." | The server exited at once. | Read the log lines shown in the message, or `serve.log`. |
| "CrewDesk did not start." with "crewdesk serve did not answer on http://localhost:8787 or http://127.0.0.1:8787 within 30 s, so it was stopped." | Either the server was slow, or it ran but Windows could not reach it (for example a VPN). The launcher bypasses the Windows system proxy, tries both `localhost` and `127.0.0.1`, and includes the last probe error (with no token) in the message box. | Try again with `-WaitSeconds 60`. If the log shows the server listening, use the probe error and treat it as a forwarding problem, as above. |
| "Stopping CrewDesk did not work." | `-Stop` asked the server to stop, but it was still running after about 70 s. | Try `-Stop` again; as a last resort `wsl --shutdown` (below). |
| "The CrewDesk launcher failed:" | An unexpected error in the launcher. | The message includes the error text and the log path. |

The message for a CrewDesk that the launcher did not start has not come up in
a test yet; the table gives it as the code has it.

### 3.6 Stopping the server

- **The page**: "Stop the server" at the bottom of the sidebar. Runs that are
  working are interrupted safely (each stops at its current step, its log
  complete) and can be resumed after the next start. **Tested** on Windows 10:
  the page then says the server has stopped.
- **`Stop CrewDesk.lnk`** in `%LOCALAPPDATA%\crewdesk\`, or the launcher with
  `-Stop`. This sends the server the same signal as Ctrl-C; the server waits
  up to 60 s for a working run to let go. It only stops a server that this
  launcher started (it finds it through `serve-<port>.pid` in the data
  folder). **Tested** on Windows 10: it shows a message in Chinese and English
  once the server has stopped, the token file and the pid file are gone and
  the port is free afterwards, and an open page automatically shows the top
  warning banner "Cannot reach the local server. It may have stopped; start it
  again and open the new address it prints." without needing a manual refresh.
- **Ctrl-C** in the terminal, for a server you started with `crewdesk serve`.
- **`wsl --shutdown`** in PowerShell, as a last resort. It stops all of WSL,
  every distribution and program in it (wsl-vpnkit too, until it starts again).
  Working members are killed without a clean interruption. CrewDesk keeps all
  state in its run logs and is designed to pick a run up again after a crash,
  so resume the run afterwards; this case has not been specially tested.

`crewdesk stop <run id>` is something else: it ends one run that is waiting or
interrupted, and leaves the server running.

### 3.7 The browser window

When the launcher finds Chrome (or Edge), it opens the page with `--app=<address>`,
a window without tabs or address bar, and with
`--user-data-dir=%LOCALAPPDATA%\crewdesk\browser-profile\<chrome|edge>`. That
separate profile keeps the window apart from your other browser windows and
gives it a taskbar button of its own. It also means your usual extensions,
bookmarks and sign-ins are not in that window. With `-Browser default`, or
when neither browser is found, the page opens in the default browser
instead (**not verified** without Chrome and Edge installed).

Double-clicking the shortcut while the launcher's server is already running
does not start a second server. In Chrome or Edge app mode, the launcher now
looks for the existing window belonging to its dedicated browser profile (the
default port `8787` keeps `browser-profile\<browser>`; other ports use
`browser-profile\<browser>-<port>`) and restores/focuses it when found, only
opening a new window if no window is open (unit-tested via PowerShell AST;
real desktop Chrome/Edge focus behavior is **not verified** yet). With
`-Browser default`, it opens the address as before.

### 3.8 Security notes

- The server listens on `127.0.0.1` only. Every request must name
  `127.0.0.1:<port>` or `localhost:<port>` as its host; every API request
  needs the token of this start, and state changes must also come from the
  page itself.
- Each start gets a new random token. Started from a terminal, the token is
  never written to disk: it lives in the server's memory and is printed once,
  in the address to open.
- The hidden Windows launcher is the exception. So that a second
  double-click can reuse the running server, it keeps this start's token in
  `%LOCALAPPDATA%\crewdesk\serve-<port>.token`, in your own user folder. The
  file is removed when the server stops (the page's stop button, Ctrl-C, an
  error, or `-Stop`). If the server was killed or the computer lost power, the
  file stays behind; the next start sees that the token no longer works and
  removes it. Only a plain file with exactly that kind of name, directly in
  that folder, is ever removed.
- `--app=<address>` puts this start's token on the browser process's command
  line (the address carries it after `#token=`). Other processes running as
  the same Windows user can read process command lines. The token is good
  only for this start, and only on this computer.
- `serve.log` holds no token (see [3.4](#34-logs)).

## 4. Using CrewDesk from Orca's terminal

[Orca](https://github.com/stablyai/orca) is a separate, third-party desktop
app (MIT licensed) that runs several coding CLIs side by side. CrewDesk does
not depend on it and contains none of its code.

You can use them together like this:

- **Do**: run CrewDesk's own commands in a terminal inside Orca, as in any
  other terminal: `crewdesk run "..."`, `crewdesk resume <run id>`,
  `crewdesk serve`, `crewdesk check`. CrewDesk then starts the members
  itself, at the level each assignment allows, under its guard rules.
- **Don't**: let Orca start CrewDesk's member CLIs directly to work on a
  CrewDesk run. A member started that way bypasses CrewDesk's dispatcher, its
  levels and its guard rules, and its work is not in the run log or the
  step-by-step undo.

What was observed on one version of Orca (its default permissions for the
members it starts, its telemetry switch, the hooks it writes and more) is in
[CLI-NOTES.md](CLI-NOTES.md); later versions may differ.

The status hooks Orca writes and CrewDesk: on its first start Orca writes
status hooks into the user settings of the CLIs it supports. CrewDesk starts
Claude Code with `--restricted` and hooks off, and Codex with
`--ignore-user-config`, so those two do not load their user settings; the
other CLIs may still read theirs when CrewDesk starts them. Whether those
hooks affect CrewDesk's runs has not been verified.

## 5. Other common questions

### `crewdesk: command not found` in WSL

First check which distribution you are in. `wsl` with no arguments opens
WSL's default distribution, which need not be the one where CrewDesk is
installed: it may be `docker-desktop` or the like, where the prompt is `#`
and the shell is `sh`. List the distributions, then open the one where
CrewDesk is installed by name:

```powershell
# Windows PowerShell
wsl -l -v
wsl -d <distribution>    # for example: wsl -d Ubuntu-24.04
```

If the command is still not found there, make sure `~/.local/bin` (where
pipx puts it) is on your `PATH`: run `pipx ensurepath`, then open a new
terminal.

```bash
# WSL bash
pipx ensurepath
```

The desktop shortcut does not depend on the default distribution: it names
its own with `-Distro`.

### Upgrading or reinstalling CrewDesk

- **Stop any running CrewDesk server first** ("Stop the server" in the page's
  sidebar, `Stop CrewDesk.lnk`, or Ctrl-C in the terminal) before upgrading or
  reinstalling CrewDesk. **Tested**: if an older server process (for example
  running under an earlier Python version) is left running while you reinstall
  with `pipx`, reusing the old process fails to load replaced static files.
  The server now detects missing assets or a changed on-disk version (returns
  a bilingual HTTP 503 page instead of `FileNotFoundError`, shows a warning
  banner on an open page, and the Windows launcher pops up a notice asking you
  to stop the old server first instead of opening a broken window; covered by
  unit tests, not yet re-tested across a live `pipx` upgrade). Stopping the
  old server and starting again fixes it.
- **`pipx` reports `this record has no preinstall history`**: **Tested** when
  running `uvx pipx install --force` against an older pipx virtual
  environment. Uninstall first, then install again:

  ```bash
  # WSL bash
  pipx uninstall crewdesk
  pipx install crewdesk
  ```
- **Windows desktop shortcut still shows the old icon after `crewdesk install-shortcut`**:
  Windows Explorer caches shortcut icons by file path (`%LOCALAPPDATA%\crewdesk\crewdesk.ico`).
  Press F5 on the desktop; if it still shows the previous icon, restart *Windows Explorer* in
  Task Manager to rebuild the icon cache. (If you also have an older `crewdesk (WSL).lnk`
  pointing at a source checkout, make sure you are looking at `CrewDesk.lnk`.)

### `crewdesk check` says "signed in: NO" (the page says "Signed in: no")

Sign in to that tool yourself, in a terminal in the same environment where
CrewDesk runs (WSL sign-ins and Windows sign-ins are separate; with the
Windows launcher, open Ubuntu or the distribution you installed from the Start
menu, or run `wsl -d <distribution>` in PowerShell, and run it in its
terminal). CrewDesk never handles sign-ins, passwords
or keys: it starts the official tools you installed and signed in to.
`crewdesk check` prints one more line under that member on how to sign in; the
page's member check shows the same command under the member (with a copy
button) and a "Check again" button, and the start page has a "some members are
not signed in" notice at the top, naming the members that are not signed in
(after "Got it" it stays away while the list of signed-out tools stays the
same). The page only shows the command; it never
runs it for you, and it shows no sign-out command.

Each tool's sign-in command. **`codex login --device-auth` has been tested on
WSL2** (it fails with `403 Forbidden` until device code sign-in is turned on
in ChatGPT's security settings, and succeeds once turned on); the remaining
commands (`codex login`, `claude auth login`, `agy login --no-browser`) have
**not been tried** and come from each tool's help or the vendor's
documentation. What the tool asks of you while signing in (open an address,
enter a code, paste an authorization code back) is up to its own prompts.

| Tool | Command | Source |
|---|---|---|
| Claude Code (`claude-cli`) | `claude auth login` | tool help, vendor documentation; not tried |
| Antigravity CLI (`agy-cli`) | `agy login --no-browser` (prints the sign-in address and asks you to paste the authorization code back; WSL usually has no browser) | tool help; not tried |
| Codex CLI (`codex-cli`) | `codex login --device-auth` (shows an address and a one-time code to enter in the browser). Device code sign-in must first be turned on in ChatGPT's security settings (otherwise `403 Forbidden`); fallback: `codex login` | `codex login --device-auth`: **tested** on WSL2; `codex login`: tool help, vendor documentation; not tried |

Members billed by API key (`dsh-cli`, `openai-compatible`) have no sign-in
command: the key is read from the environment variable named in the settings
(`key_env`; `DEEPSEEK_API_KEY` for `dsh-cli` unless you changed it). The page
shows the name your settings actually use. Steps:

1. Put the line `export NAME=your-key` in `~/.profile` (in `~/.bash_profile` or
   `~/.bash_login` instead if you have one; see the notes below).
2. Run `chmod 600` on the file you wrote it in, so only you can read it:
   `chmod 600 ~/.profile` for `~/.profile`; if you wrote it in
   `~/.bash_profile` or `~/.bash_login`, put that file's name instead. Do not
   commit this file to git or sync it anywhere else.
3. Click "Stop the server" on the left of the page, then open CrewDesk again.
   The server reads the environment only when it starts; after changing
   `~/.profile` it does not see the key until it is started again.

Two notes (**not verified**: inferred from bash's rules, not tried on a real
machine): if you have `~/.bash_profile` or `~/.bash_login`, a bash login shell
reads one of those instead of `~/.profile`, so put the line there; if you run
`crewdesk serve` yourself in a terminal, start it again from a new terminal.

"signed in: unknown" (the page says "Whether it is signed in cannot be told;
it can be used as usual") means CrewDesk could not tell from the tool; such a
member is still used.

### "is not inside a git repository"

A run needs a git repository: before each step that may change files,
CrewDesk records the project folder in hidden refs under `refs/crewdesk/`
(your branches, index and commits are not touched), so each step can be
looked at and undone. `crewdesk run` asks `Run git init in <folder> now? [y/N]`
and runs it only if you answer `y`; the page asks the same in a dialog. If a
folder above has a `.git` that CrewDesk does not recognise as a repository, it
does not offer `git init`; fix or remove that `.git` yourself.

### Error categories

When a member's step fails, CrewDesk sorts the error by its text (best
effort):

| Category | Meaning | What to do |
|---|---|---|
| `network` | The tool could not reach its model's servers. | Check the network; in WSL behind a VPN see [section 1](#1-wsl-loses-the-internet-behind-a-full-tunnel-vpn). |
| `auth` | The tool is not signed in, or its sign-in expired. | Sign in to it again in a terminal. |
| `quota` | A quota or rate limit is used up. | Wait and resume, or give the work to another member. |
| `denied` | The tool refused an action that needs approval at this level. | Brief it again without that action, or use a member or level that allows it. |
| `other` | Anything else. | Read the message and the run log (`crewdesk show <run id>`). |

### "bubblewrap (bwrap) is not installed"

Some members (dsh, codex) always run inside CrewDesk's bubblewrap box, and
CrewDesk refuses to run them without it. Install the package:

```bash
# WSL bash (Ubuntu)
sudo apt install bubblewrap
```

### "the project contains a .codex folder"

CrewDesk does not start Codex in a project that holds a `.codex` folder: Codex
might load the project's own settings or hooks from it, which CrewDesk has not
checked. Look at what is inside: if it is your own Codex configuration, give
the step to another member, or move `.codex` out of the project while Codex
works; if you do not need it, remove it. The same goes for "the project
contains a .codex file" and "... a .codex symbolic link" (even a link that
points nowhere): CrewDesk does not start Codex while anything named `.codex`
is in the project.

An empty `.codex` does not count. While Codex runs a command at the run level
it makes empty `.codex`, `.agents` and `.aws` folders in the project for a
moment, leaves them when it is interrupted, and CrewDesk removes them itself
(only empty ones, see the [CLI notes](CLI-NOTES.md#empty-folders-left-by-an-interrupted-run)).
If the message says "the project contains an empty .codex folder ...
CrewDesk did not remove it", the reason after "did not remove it" says which
of three it is: the Codex of another CrewDesk run is working in this project;
this file system has no file locks (or the project folder could not be
opened); or the folder could not be removed (no permission, or it is a mount
point). Once no Codex runs there, remove it with the `rmdir` command the
message gives (with `sudo`, or after unmounting, for the third) and try
again.

### "port 8787 on 127.0.0.1 is already in use"

Another `crewdesk serve` (perhaps one the launcher started) or another program
has the port. Stop it, or choose another port with `crewdesk serve --port
<n>`. CrewDesk never switches ports by itself.
