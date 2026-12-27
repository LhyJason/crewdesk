<#
.SYNOPSIS
Opens CrewDesk from Windows: crewdesk serve runs in WSL (where the members'
tools run) with no window of its own, and the page opens in a window of its
own (Chrome or Edge in app mode, else the default browser).

.DESCRIPTION
`crewdesk install-shortcut` (run in WSL) copies this file and
crewdesk-wsl.sh to %LOCALAPPDATA%\crewdesk and puts a desktop shortcut to it;
in the source tree, scripts\windows\crewdesk-web.cmd runs it.

What a start does:
1. If a server this launcher started still answers on the port with the key
   kept in %LOCALAPPDATA%\crewdesk\serve-PORT.token, it only opens the window.
   When the server answers with anything else, or nothing listens on the
   port, the kept key is stale and the file is removed (a file left behind
   when the server was killed or the computer lost power).
2. If something else answers on the port (a CrewDesk started in a terminal,
   or another program), it says so and stops.
3. It asks WSL (crewdesk-wsl.sh probe) which CrewDesk to run: the installed
   crewdesk command first (found by a login shell, so ~/.local/bin from pipx
   counts), else `python3 -m crewdesk` in the source folder (-Source, or the
   folder two levels above this file when that is a CrewDesk source tree).
4. It makes this start's key, hands it to the server through the environment
   (CREWDESK_SERVE_TOKEN, which the server removes at once), starts the server
   with no window (its output goes to serve.log in the data folder in WSL,
   ~/.crewdesk/serve.log by default; the server never prints a key it was
   handed, so the log holds none), and waits until the server answers with
   that key on http://localhost:PORT (falling back to http://127.0.0.1:PORT,
   bypassing the system proxy).
5. It keeps the key in %LOCALAPPDATA%\crewdesk\serve-PORT.token (so that the
   next start can reuse the running server) and opens
   http://localhost:PORT/#token=KEY (or http://127.0.0.1:PORT/#token=KEY if
   only 127.0.0.1 answered).

The key file is removed when the server stops: by crewdesk-wsl.sh when
crewdesk serve exits (the page's stop button, Ctrl-C, SIGTERM, an error), by
-Stop, and at the next start when the key no longer works. Only a plain file
named serve-NUMBER.token directly in %LOCALAPPDATA%\crewdesk is ever removed.

Every failure is shown in a message box that says which log to read.
Stop the server with -Stop (or `wsl --shutdown`).

.PARAMETER Distro
The WSL distribution to use. Default: WSL's default distribution.

.PARAMETER Port
The port (default 8787).

.PARAMETER CrewdeskHome
The CrewDesk data folder, as a path inside WSL (for example /home/NAME/other).
Default: the server's own default ($CREWDESK_HOME or ~/.crewdesk in WSL).
serve.log goes to the same folder.

.PARAMETER Source
A CrewDesk source folder (Windows or WSL path) to run with `python3 -m
crewdesk` when WSL has no crewdesk command.

.PARAMETER UseSource
Run the source folder even when WSL has a crewdesk command.

.PARAMETER Browser
auto (Chrome, else Edge, else the default browser), chrome, edge, or default.

.PARAMETER NoBrowser
Do not open a window; print the address to open instead.

.PARAMETER Stop
Stop the server this launcher started on the port, and open nothing.

.PARAMETER WaitSeconds
How long to wait for the server to answer (default 30).
#>
param(
    [string]$Distro = "",
    [ValidateRange(1, 65535)][int]$Port = 8787,
    [string]$CrewdeskHome = "",
    [string]$Source = "",
    [switch]$UseSource,
    [ValidateSet("auto", "chrome", "edge", "default")][string]$Browser = "auto",
    [switch]$NoBrowser,
    [switch]$Stop,
    [ValidateRange(1, 600)][int]$WaitSeconds = 30
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[System.Net.WebRequest]::DefaultWebProxy = New-Object System.Net.WebProxy

$LauncherVersion = "0.1.2"
$Here = $PSScriptRoot
$AppDir = Join-Path $env:LOCALAPPDATA "crewdesk"
$TokenFile = Join-Path $AppDir ("serve-" + $Port + ".token")
$ProbeHosts = @("localhost", "127.0.0.1")
$script:Base = "http://localhost:$Port"
$script:LastProbeError = ""
$script:SessionInfo = $null
$Marker = "crewdesk-launcher: "
$script:DistroName = $Distro
$script:LogPath = ""

function Show-Message([string]$Text, [switch]$Info) {
    Write-Host $Text
    try {
        $icon = 16
        if ($Info) { $icon = 64 }
        $shell = New-Object -ComObject WScript.Shell
        [void]$shell.Popup($Text, 0, "CrewDesk", $icon)
    } catch { }
}

function Stop-WithMessage([string]$Text) {
    Show-Message $Text
    exit 1
}

function Get-DistroText {
    if ($script:DistroName) { return $script:DistroName }
    return "WSL 默认发行版 / the default WSL distribution"
}

function Get-LogText {
    # Where serve.log is, in WSL and as a Windows path.
    if (-not $script:LogPath) {
        return "serve.log（WSL 里 CrewDesk 的数据文件夹，默认 ~/.crewdesk）/ serve.log in the CrewDesk data folder in WSL (default ~/.crewdesk)"
    }
    $text = $script:LogPath
    if ($script:DistroName -and $script:LogPath.StartsWith("/")) {
        $text += "`n\\wsl$\" + $script:DistroName + ($script:LogPath -replace '/', '\')
    }
    return $text
}

function Format-Argument([string]$Text) {
    # One argument for a Windows command line, quoted only when it has to be
    # (wsl.exe does not take a quoted "-d" as an option).
    if ($Text -and $Text -notmatch '[\s"]') { return $Text }
    $quoted = $Text -replace '(\\*)"', '$1$1\"'
    $quoted = $quoted -replace '(\\+)$', '$1$1'
    return '"' + $quoted + '"'
}

function Get-WslDir([string]$Path) {
    # wsl.exe --cd takes a Windows path or a Linux one; a \\wsl$\ or
    # \\wsl.localhost\ path is given in its Linux form.
    if ($Path -match '^\\\\wsl(?:\.localhost|\$)\\[^\\]+(\\.*)?$') {
        if (-not $Matches[1]) { return "/" }
        return ($Matches[1] -replace '\\', '/')
    }
    return $Path
}

function Get-WslArguments([string]$Mode) {
    $list = @()
    if ($Distro) { $list += @("-d", $Distro) }
    $list += @("--cd", (Get-WslDir $Here), "-e", "bash", "-l", "crewdesk-wsl.sh", $Mode)
    return (($list | ForEach-Object { Format-Argument $_ }) -join " ")
}

function Add-WslEnv([string]$Name, [string]$Value) {
    # Hand a value to WSL through the environment (WSLENV, /u: Windows to
    # WSL only), so that no shell ever reads it as code. A Windows path is
    # handed over as it is; crewdesk-wsl.sh turns it into a Linux one.
    Set-Item -Path ("Env:" + $Name) -Value $Value
    $entry = $Name + "/u"
    if (-not $env:WSLENV) {
        $env:WSLENV = $entry
    } elseif ((":" + $env:WSLENV + ":") -notlike ("*:" + $entry + ":*")) {
        $env:WSLENV = $env:WSLENV + ":" + $entry
    }
}

function New-WslStartInfo([string]$Mode, [bool]$Capture) {
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = "wsl.exe"
    $info.Arguments = Get-WslArguments $Mode
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    if ($Capture) {
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        $info.StandardOutputEncoding = [System.Text.Encoding]::UTF8
        $info.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    }
    return $info
}

function Invoke-Wsl([string]$Mode, [int]$Seconds) {
    # Runs crewdesk-wsl.sh MODE and waits; returns its exit code and output.
    $process = [System.Diagnostics.Process]::Start((New-WslStartInfo $Mode $true))
    $out = $process.StandardOutput.ReadToEndAsync()
    $err = $process.StandardError.ReadToEndAsync()
    if (-not $process.WaitForExit($Seconds * 1000)) {
        try { $process.Kill() } catch { }
        return @{ Code = -1; Output = "(wsl.exe did not finish within $Seconds s)" }
    }
    $process.WaitForExit()
    # wsl.exe's own messages may be UTF-16 when WSL_UTF8 is not honoured.
    $text = ($out.Result + $err.Result) -replace "`0", ""
    return @{ Code = $process.ExitCode; Output = $text.Trim() }
}

function Get-MarkerValues([string]$Output, [string]$Key) {
    $values = @()
    foreach ($line in ($Output -split "`r?`n")) {
        if ($line.StartsWith($Marker + $Key)) {
            $values += $line.Substring(($Marker + $Key).Length).Trim()
        }
    }
    return ,$values
}

function New-DirectWebSession {
    # Bypass any system proxy or PAC script for local probes (PowerShell 5.1
    # Invoke-WebRequest has no -NoProxy).
    $session = New-Object Microsoft.PowerShell.Commands.WebRequestSession
    $session.Proxy = New-Object System.Net.WebProxy
    return $session
}

function Format-ProbeError($Record, [string]$Secret = "") {
    $ex = $Record.Exception
    while ($ex.InnerException) { $ex = $ex.InnerException }
    $code = ""
    if ($Record.Exception -is [System.Net.WebException] -and $Record.Exception.Response) {
        try {
            $status = [int]$Record.Exception.Response.StatusCode
            if ($status -gt 0) { $code = "HTTP $status " }
        } catch { }
    }
    $msg = ($code + $ex.Message) -replace '\s+', ' '
    if ($Secret) { $msg = $msg.Replace($Secret, "[redacted]") }
    return $msg.Trim()
}

function Test-Token([string]$Key) {
    $errors = @()
    foreach ($h in $ProbeHosts) {
        $url = "http://${h}:$Port"
        try {
            $answer = Invoke-WebRequest -UseBasicParsing -Uri "$url/api/session" `
                -WebSession (New-DirectWebSession) -TimeoutSec 2 `
                -Headers @{ "X-Crewdesk-Token" = $Key }
            if ($answer.StatusCode -eq 200) {
                $script:Base = $url
                $script:LastProbeError = ""
                return $true
            }
            $errors += "${h}: HTTP $($answer.StatusCode)"
        } catch {
            $errors += "${h}: " + (Format-ProbeError $_ $Key)
        }
    }
    $script:LastProbeError = ($errors -join "; ")
    return $false
}

function Get-TokenState([string]$Key) {
    # "valid": the server answers 200 with this key. "stale": it answers with
    # another status (a server with another key), or nothing listens on the
    # port. "unknown": no answer in time (a busy server keeps its key file).
    $script:SessionInfo = $null
    $sawResponse = $false
    $sawConnectFailure = $false
    $sawUnknown = $false
    foreach ($h in $ProbeHosts) {
        $url = "http://${h}:$Port"
        try {
            $answer = Invoke-WebRequest -UseBasicParsing -Uri "$url/api/session" `
                -WebSession (New-DirectWebSession) -TimeoutSec 2 `
                -Headers @{ "X-Crewdesk-Token" = $Key }
            if ($answer.StatusCode -eq 200) {
                $script:Base = $url
                try {
                    $script:SessionInfo = ($answer.Content | ConvertFrom-Json)
                } catch {
                    $script:SessionInfo = $null
                }
                return "valid"
            }
            $sawResponse = $true
        } catch [System.Net.WebException] {
            if ($_.Exception.Response) {
                $sawResponse = $true
            } elseif ($_.Exception.Status -eq [System.Net.WebExceptionStatus]::ConnectFailure) {
                $sawConnectFailure = $true
            } else {
                $sawUnknown = $true
            }
        } catch {
            $sawUnknown = $true
        }
    }
    if ($sawResponse) { return "stale" }
    if ($sawUnknown) { return "unknown" }
    if ($sawConnectFailure) { return "stale" }
    return "unknown"
}

function Test-PortInUse {
    foreach ($h in $ProbeHosts) {
        $client = New-Object System.Net.Sockets.TcpClient
        try {
            $wait = $client.BeginConnect($h, $Port, $null, $null)
            if ($wait.AsyncWaitHandle.WaitOne(1500)) {
                $client.EndConnect($wait)
                $script:Base = "http://${h}:$Port"
                return $true
            }
        } catch {
        } finally {
            $client.Close()
        }
    }
    return $false
}

function Test-CrewdeskPage {
    try {
        $answer = Invoke-WebRequest -UseBasicParsing -Uri "$script:Base/" `
            -WebSession (New-DirectWebSession) -TimeoutSec 2
        # -match ignores letter case: pages that still say "crewdesk" count too.
        return ($answer.Content -match "<title>CrewDesk</title>")
    } catch {
        return $false
    }
}

function Read-SavedToken {
    if (-not (Test-Path -LiteralPath $TokenFile)) { return "" }
    try {
        return ([System.IO.File]::ReadAllText($TokenFile)).Trim()
    } catch {
        return ""
    }
}

function Test-OwnTokenFile([string]$Path) {
    # True only for CrewDesk's own key file: serve-NUMBER.token directly in
    # %LOCALAPPDATA%\crewdesk. Nothing else is ever removed.
    if (-not $Path -or -not $env:LOCALAPPDATA) { return $false }
    try {
        $full = [System.IO.Path]::GetFullPath($Path)
        $dir = [System.IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA "crewdesk")).TrimEnd('\')
    } catch {
        return $false
    }
    if ([System.IO.Path]::GetDirectoryName($full) -ne $dir) { return $false }
    return ([System.IO.Path]::GetFileName($full) -match '^serve-[0-9]+\.token$')
}

function Remove-TokenFile([string]$Path) {
    # Removes the key file, after checking that it is CrewDesk's own and a
    # plain file (not a folder, not a link).
    if (-not (Test-OwnTokenFile $Path)) { return }
    try {
        $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    } catch {
        return
    }
    if ($item.PSIsContainer) { return }
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return }
    try { Remove-Item -LiteralPath $Path -Force -ErrorAction Stop } catch { }
}

function Save-Token([string]$Key) {
    try {
        New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
        [System.IO.File]::WriteAllText($TokenFile, $Key)
    } catch { }
}

function New-Token {
    # A new key for this start (32 random bytes, URL-safe base64).
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($bytes)
    $rng.Dispose()
    return [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

function Join-Under([string]$Root, [string]$Child) {
    # Join-Path, but nothing when the folder is not set (ProgramFiles(x86)
    # on 32-bit Windows).
    if (-not $Root) { return $null }
    return (Join-Path $Root $Child)
}

function Find-Browser {
    $kinds = @()
    if ($Browser -eq "auto" -or $Browser -eq "chrome") {
        $kinds += , @("chrome", "chrome.exe", @(
            (Join-Under $env:ProgramFiles "Google\Chrome\Application\chrome.exe"),
            (Join-Under ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe"),
            (Join-Under $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")))
    }
    if ($Browser -eq "auto" -or $Browser -eq "edge") {
        $kinds += , @("edge", "msedge.exe", @(
            (Join-Under ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe"),
            (Join-Under $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe")))
    }
    foreach ($kind in $kinds) {
        $paths = @()
        foreach ($root in @("HKCU:", "HKLM:")) {
            $key = "$root\Software\Microsoft\Windows\CurrentVersion\App Paths\" + $kind[1]
            try {
                $value = (Get-ItemProperty -LiteralPath $key -ErrorAction Stop).'(default)'
                if ($value) { $paths += $value.Trim('"') }
            } catch { }
        }
        $paths += $kind[2]
        foreach ($path in $paths) {
            if ($path -and (Test-Path -LiteralPath $path)) {
                return @{ Name = $kind[0]; Path = $path }
            }
        }
    }
    return $null
}

function Get-StaleServerMessage($Session) {
    if ($null -eq $Session) { return "" }
    $assetsMissing = ($null -ne $Session.assets_ok -and $Session.assets_ok -eq $false)
    $isStale = ($null -ne $Session.stale -and $Session.stale -eq $true)
    if ($assetsMissing -or $isStale) {
        return ("端口 $Port 上仍在运行的 CrewDesk 服务是升级或重装前启动的，它的网页文件已经变更或不存在。" +
            "请先运行 Stop CrewDesk（或用 -Stop）停掉旧服务，再重新双击打开。`n`n" +
            "The CrewDesk server running on port $Port was started before an upgrade or reinstall, " +
            "and its installed web files have changed or are missing. Stop it first with Stop CrewDesk " +
            "(or -Stop), then open CrewDesk again.")
    }
    $runningVersion = ""
    if ($null -ne $Session.version) { $runningVersion = [string]$Session.version }
    if ($runningVersion -and $runningVersion -ne $LauncherVersion) {
        return ("端口 $Port 上仍在运行的 CrewDesk 服务版本是 $runningVersion，与当前启动器版本（$LauncherVersion）不一致。" +
            "请先运行 Stop CrewDesk（或用 -Stop）停掉旧服务，再重新双击打开。`n`n" +
            "The CrewDesk server running on port $Port is version $runningVersion, which differs from " +
            "this launcher ($LauncherVersion). Stop the old server first with Stop CrewDesk (or -Stop), " +
            "then open CrewDesk again.")
    }
    return ""
}

function Get-BrowserProfileDir([string]$BrowserName) {
    if ($Port -eq 8787) {
        return (Join-Path $AppDir ("browser-profile\" + $BrowserName))
    }
    return (Join-Path $AppDir ("browser-profile\" + $BrowserName + "-" + $Port))
}

function Focus-ExistingWindow([string]$BrowserName, [string]$ProfileDir) {
    $exe = ""
    if ($BrowserName -eq "chrome") { $exe = "chrome.exe" }
    elseif ($BrowserName -eq "edge") { $exe = "msedge.exe" }
    else { return $false }
    try {
        $procs = $null
        if (Get-Command Get-CimInstance -ErrorAction SilentlyContinue) {
            $procs = Get-CimInstance -ClassName Win32_Process -Filter ("Name='" + $exe + "'") -ErrorAction Stop
        } else {
            $procs = Get-WmiObject -Class Win32_Process -Filter ("Name='" + $exe + "'") -ErrorAction Stop
        }
        $needle = $ProfileDir.ToLowerInvariant()
        $pids = @()
        foreach ($p in $procs) {
            $cmd = ""
            if ($null -ne $p.CommandLine) { $cmd = ([string]$p.CommandLine).ToLowerInvariant() }
            if ($cmd -and $cmd.Contains($needle)) {
                $pids += [int]$p.ProcessId
            }
        }
        if ($pids.Count -eq 0) { return $false }
        if (-not ("CrewDeskWin32" -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;

public static class CrewDeskWin32 {
    private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsProc enumProc, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);

    [DllImport("user32.dll", CharSet = CharSet.Auto)]
    private static extern int GetWindowTextLength(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool IsIconic(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

    [DllImport("user32.dll")]
    private static extern bool BringWindowToTop(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr hWnd);

    private const uint GW_OWNER = 4;
    private const int SW_RESTORE = 9;

    public static bool FocusProcessWindow(int[] targetPids) {
        if (targetPids == null || targetPids.Length == 0) return false;
        HashSet<uint> wanted = new HashSet<uint>();
        foreach (int pid in targetPids) {
            if (pid > 0) wanted.Add((uint)pid);
        }
        IntPtr found = IntPtr.Zero;
        EnumWindows(delegate(IntPtr hWnd, IntPtr lParam) {
            if (!IsWindowVisible(hWnd)) return true;
            if (GetWindow(hWnd, GW_OWNER) != IntPtr.Zero) return true;
            if (GetWindowTextLength(hWnd) <= 0) return true;
            uint pid;
            GetWindowThreadProcessId(hWnd, out pid);
            if (wanted.Contains(pid)) {
                found = hWnd;
                return false;
            }
            return true;
        }, IntPtr.Zero);
        if (found == IntPtr.Zero) return false;
        if (IsIconic(found)) {
            ShowWindow(found, SW_RESTORE);
        }
        BringWindowToTop(found);
        SetForegroundWindow(found);
        return true;
    }
}
'@ -ErrorAction Stop
        }
        return [bool][CrewDeskWin32]::FocusProcessWindow([int[]]$pids)
    } catch {
        return $false
    }
}

function Open-Page([string]$Key) {
    $page = "$script:Base/#token=$Key"
    if ($NoBrowser) {
        Write-Host "CrewDesk is running. Open $page in your browser."
        return
    }
    $found = $null
    if ($Browser -ne "default") { $found = Find-Browser }
    if ($found) {
        # A profile of its own: the window is not mixed with the user's
        # browser windows, and gets a taskbar button of its own.
        $profileDir = Get-BrowserProfileDir $found.Name
        New-Item -ItemType Directory -Force -Path $profileDir | Out-Null
        $browserArgs = @(
            ("--app=" + $page),
            ('--user-data-dir="' + $profileDir + '"'),
            "--no-first-run",
            "--no-default-browser-check")
        Start-Process -FilePath $found.Path -ArgumentList ($browserArgs -join " ")
    } else {
        Start-Process $page
    }
}

function Stop-Server {
    $result = Invoke-Wsl "stop" 90
    Remove-TokenFile $TokenFile
    $stopped = Get-MarkerValues $result.Output "stopped"
    $notRunning = Get-MarkerValues $result.Output "not-running"
    if ($stopped.Count -gt 0) {
        Show-Message ("CrewDesk 已停止（端口 $Port）。`nCrewDesk has stopped (port $Port).") -Info
        exit 0
    }
    if ($notRunning.Count -gt 0) {
        Show-Message ("没有这个启动器起的 CrewDesk 在端口 $Port 上运行。`n" +
            "No CrewDesk started by this launcher is running on port $Port.") -Info
        exit 0
    }
    Stop-WithMessage ("停止 CrewDesk 没有成功（WSL：" + (Get-DistroText) + "）。`n" +
        "Stopping CrewDesk did not work.`n`n" + $result.Output)
}

try {
    if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) {
        Stop-WithMessage ("找不到 wsl.exe。CrewDesk 在 WSL 里运行，请先安装 WSL。`n" +
            "wsl.exe was not found. CrewDesk runs in WSL; install WSL first.")
    }
    if (-not (Test-Path -LiteralPath (Join-Path $Here "crewdesk-wsl.sh"))) {
        Stop-WithMessage ("启动器旁边缺少 crewdesk-wsl.sh（$Here）。在 WSL 里重新运行 crewdesk install-shortcut。`n" +
            "crewdesk-wsl.sh is missing next to the launcher. Run crewdesk install-shortcut in WSL again.")
    }

    # The source folder to fall back on.
    $sourceDir = $Source
    if (-not $sourceDir) {
        $guess = Join-Path $Here "..\.."
        if (Test-Path -LiteralPath (Join-Path $guess "crewdesk\server.py")) {
            $sourceDir = (Resolve-Path -LiteralPath $guess).Path
        }
    }
    if ($UseSource -and -not $sourceDir) {
        Stop-WithMessage ("-UseSource 需要 -Source（CrewDesk 源码文件夹）。`n-UseSource needs -Source (a CrewDesk source folder).")
    }

    $env:WSL_UTF8 = "1"
    Add-WslEnv "CREWDESK_LAUNCHER_PORT" ([string]$Port)
    if ($CrewdeskHome) { Add-WslEnv "CREWDESK_LAUNCHER_HOME" $CrewdeskHome }
    if ($sourceDir) { Add-WslEnv "CREWDESK_LAUNCHER_SOURCE" (Get-WslDir $sourceDir) }
    if ($UseSource) { Add-WslEnv "CREWDESK_LAUNCHER_USE_SOURCE" "1" }

    if ($Stop) { Stop-Server }

    # 1. A server this launcher started, still running: check it is not stale
    # or from another version, then focus its window (or open a new one).
    # A key that no longer works is removed.
    $saved = Read-SavedToken
    if ($saved) {
        $state = Get-TokenState $saved
        if ($state -eq "valid") {
            $staleMsg = Get-StaleServerMessage $script:SessionInfo
            if ($staleMsg) { Stop-WithMessage $staleMsg }
            if (-not $NoBrowser -and $Browser -ne "default") {
                $found = Find-Browser
                if ($found -and (Focus-ExistingWindow $found.Name (Get-BrowserProfileDir $found.Name))) {
                    exit 0
                }
            }
            Open-Page $saved
            exit 0
        }
        if ($state -eq "stale") { Remove-TokenFile $TokenFile }
    } elseif (Test-Path -LiteralPath $TokenFile) {
        Remove-TokenFile $TokenFile
    }

    # 2. Something else on the port.
    if (Test-PortInUse) {
        if (Test-CrewdeskPage) {
            Stop-WithMessage ("端口 $Port 上已经有一个 CrewDesk 在运行，但不是这个启动器起的（比如在终端里起的），启动器没有它的令牌。" +
                "打开它在终端里打印的地址；或者先在它的终端里按 Ctrl-C 停掉它，再双击。`n`n" +
                "A CrewDesk is already running on port $Port, but this launcher did not start it (for example it was started " +
                "in a terminal), so the launcher does not have its key. Open the address it printed, or stop it with Ctrl-C in " +
                "its terminal and start again.")
        }
        Stop-WithMessage ("端口 $Port 被别的程序占用。关掉那个程序，或者给启动器加 -Port 换一个端口。`n`n" +
            "Port $Port is used by another program. Close that program, or give the launcher another port with -Port.")
    }

    # 3. Which CrewDesk WSL would run.
    $probe = Invoke-Wsl "probe" 120
    if ((Get-MarkerValues $probe.Output "log").Count -eq 0) {
        Stop-WithMessage ("WSL 没能运行启动脚本（发行版：" + (Get-DistroText) + "）。可能是这个发行版不存在，或者 WSL 没装好。" +
            "在 PowerShell 里运行 wsl -l -v 看有哪些发行版；快捷方式的 -Distro 要写装了 CrewDesk 的那个。`n`n" +
            "WSL could not run the launcher script (distribution: " + (Get-DistroText) + "). The distribution may not " +
            "exist, or WSL is not working. Run wsl -l -v in PowerShell to list the distributions; -Distro must name the " +
            "one where CrewDesk is installed.`n`nwsl.exe (exit code " + $probe.Code + "):`n" + $probe.Output)
    }
    $distroSeen = Get-MarkerValues $probe.Output "distro"
    if ($distroSeen.Count -gt 0 -and $distroSeen[0]) { $script:DistroName = $distroSeen[0] }
    $script:LogPath = (Get-MarkerValues $probe.Output "log")[0]
    if ((Get-MarkerValues $probe.Output "running").Count -gt 0) {
        Stop-WithMessage ("WSL 里这个启动器起的 CrewDesk 还在运行（端口 $Port），但从 Windows 连不上它" +
            "（开着 VPN 时 WSL 的端口转发可能断开）。先用启动器的 -Stop 停掉它，或者在 PowerShell 里运行 wsl --shutdown，再双击。日志：`n" +
            (Get-LogText) + "`n`nThe CrewDesk this launcher started is still running in WSL (port $Port), but Windows " +
            "cannot reach it (a VPN can break WSL's port forwarding). Stop it with the launcher's -Stop, or run " +
            "wsl --shutdown in PowerShell, then start again.")
    }
    if ((Get-MarkerValues $probe.Output "missing").Count -gt 0) {
        Stop-WithMessage ("在 WSL（" + (Get-DistroText) + "）里找不到 crewdesk 命令，也没有可用的源码文件夹。" +
            "在 WSL 里安装 CrewDesk（例如 pipx install crewdesk），或者给启动器加 -Source 源码文件夹，再双击。`n`n" +
            "No crewdesk command was found in WSL (" + (Get-DistroText) + "), and there is no source folder to fall " +
            "back on. Install CrewDesk in WSL (for example: pipx install crewdesk), or give the launcher -Source, then " +
            "start again.")
    }

    # 4. Start the server with no window, with a key made here.
    $token = New-Token
    Add-WslEnv "CREWDESK_LAUNCHER_TOKEN_FILE" $TokenFile
    Add-WslEnv "CREWDESK_SERVE_TOKEN" $token
    $server = [System.Diagnostics.Process]::Start((New-WslStartInfo "start" $false))
    Remove-Item Env:CREWDESK_SERVE_TOKEN

    # Ready when it answers with this start's key.
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    $ready = $false
    while ((Get-Date) -lt $deadline) {
        if (Test-Token $token) { $ready = $true; break }
        if ($server.HasExited) { break }
        Start-Sleep -Milliseconds 500
    }
    if (-not $ready -and (Test-Token $token)) { $ready = $true }

    if (-not $ready) {
        $exited = $server.HasExited
        if (-not $exited) { [void](Invoke-Wsl "stop" 90) }
        $tail = (Invoke-Wsl "log" 60).Output
        if ($tail -match "already in use") {
            $reason = "端口 $Port 被占用。关掉占用它的程序，或者用 -Port 换一个端口。`nPort $Port is in use. Close the program using it, or choose another port with -Port."
        } elseif ($tail -match "crewdesk not found") {
            $reason = "WSL 里找不到 CrewDesk。`nCrewDesk was not found in WSL."
        } elseif ($exited) {
            $reason = "crewdesk serve 启动后就退出了。`ncrewdesk serve stopped right after it started."
        } else {
            $probeNote = ""
            if ($script:LastProbeError) {
                $probeNote = "`n`n最后一次探测错误 / Last probe error:`n" + $script:LastProbeError
            }
            $reason = ("crewdesk serve 在 $WaitSeconds 秒内没有从 http://localhost:$Port 或 http://127.0.0.1:$Port 答话，已经停掉它。开着 VPN 或系统代理时 WSL 的端口转发可能不通；" +
                "也可以用 -WaitSeconds 多等一会。`ncrewdesk serve did not answer on http://localhost:$Port or http://127.0.0.1:$Port within $WaitSeconds s, so it was " +
                "stopped. A VPN or proxy can break WSL's port forwarding; -WaitSeconds waits longer." + $probeNote)
        }
        Stop-WithMessage ("CrewDesk 没能启动（WSL：" + (Get-DistroText) + "）。`nCrewDesk did not start.`n`n" + $reason +
            "`n`n日志 / Log:`n" + (Get-LogText) + "`n`n" + $tail)
    }

    Save-Token $token
    Open-Page $token
    exit 0
} catch {
    Stop-WithMessage ("CrewDesk 启动器出错 / The CrewDesk launcher failed:`n" + $_.Exception.Message +
        "`n`n日志 / Log:`n" + (Get-LogText))
}
