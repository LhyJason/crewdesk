#!/bin/sh
# The WSL half of the Windows launcher (crewdesk-launcher.ps1 next to it).
# The launcher runs it as `bash -l crewdesk-wsl.sh MODE`, a login shell so
# that PATH is the user's own (pipx puts crewdesk in ~/.local/bin).
#
# MODE
#   probe  print what a start would run, where the log is, and whether a
#          server this launcher started is still running
#   start  run crewdesk serve, its output in the log; this process waits
#          for it, then removes the launcher's key file (below)
#   stop   stop the server this launcher started (SIGTERM, like Ctrl-C:
#          a working run is interrupted and stays resumable)
#   log    print the end of the log
#
# Input, from the environment (the launcher hands it over through WSLENV,
# so no value is ever read again by a shell):
#   CREWDESK_LAUNCHER_PORT        the port (default 8787)
#   CREWDESK_LAUNCHER_HOME        the data folder (--home); default
#                                 $CREWDESK_HOME or ~/.crewdesk
#   CREWDESK_LAUNCHER_SOURCE      a source folder to fall back on (Linux or
#                                 Windows path) when there is no crewdesk
#                                 command
#   CREWDESK_LAUNCHER_USE_SOURCE  1: use the source folder even when the
#                                 crewdesk command exists
#   CREWDESK_SERVE_TOKEN          start only: the key the launcher made
#                                 (crewdesk serve takes it out of the
#                                 environment at once and never prints it)
#   CREWDESK_LAUNCHER_TOKEN_FILE  start only: the Windows file the launcher
#                                 keeps that key in
#                                 (%LOCALAPPDATA%\crewdesk\serve-PORT.token,
#                                 Windows or Linux path). Removed when the
#                                 server has stopped, however it stopped
#                                 (the page, -Stop, Ctrl-C, SIGTERM, an
#                                 error); only a plain file named
#                                 serve-PORT.token for this port, directly in
#                                 a folder named crewdesk, is ever removed.
#
# Output lines meant for the launcher start with "crewdesk-launcher: ".
# The log is serve.log in the data folder; the one before is serve.log.1.
# Nothing here writes the key to the log (no set -x, no address with it).

mode=${1:-probe}
port=${CREWDESK_LAUNCHER_PORT:-8787}
case $port in
    '' | *[!0-9]*) echo "crewdesk-launcher: bad port: $port"; exit 2 ;;
esac

home_opt=${CREWDESK_LAUNCHER_HOME:-}
case $home_opt in
    '' | /*) ;;
    *) home_opt=$HOME/$home_opt ;;
esac
data=${home_opt:-${CREWDESK_HOME:-$HOME/.crewdesk}}
log=$data/serve.log
pidfile=$data/serve-$port.pid

case :$PATH: in
    *":$HOME/.local/bin:"*) ;;
    *) PATH=$PATH:$HOME/.local/bin ;;
esac
export PATH

source_dir() {
    s=${CREWDESK_LAUNCHER_SOURCE:-}
    [ -n "$s" ] || return 1
    case $s in
        /*) ;;
        *) s=$(wslpath -u "$s" 2>/dev/null) || return 1 ;;
    esac
    [ -f "$s/crewdesk/server.py" ] || return 1
    printf '%s\n' "$s"
}

# Sets kind (installed, source or missing) and what: the command or the
# source folder.
choose() {
    if [ "${CREWDESK_LAUNCHER_USE_SOURCE:-}" != 1 ] && what=$(command -v crewdesk 2>/dev/null); then
        kind=installed
        return 0
    fi
    if what=$(source_dir); then
        kind=source
        return 0
    fi
    kind=missing
    what=
    return 1
}

# True when the process is a crewdesk serve (a stale pid file may name a
# process that has since ended, or a pid now used by something else).
is_server() {
    [ -r "/proc/$1/cmdline" ] || return 1
    tr '\000' ' ' <"/proc/$1/cmdline" | grep -q 'crewdesk.* serve '
}

# Prints the launcher's key file as a Linux path when it is one CrewDesk
# may remove: an absolute path with no "." or ".." part, named
# serve-PORT.token for this port, directly in a folder named crewdesk.
token_file() {
    f=${CREWDESK_LAUNCHER_TOKEN_FILE:-}
    [ -n "$f" ] || return 1
    case $f in
        /*) ;;
        *) f=$(wslpath -u "$f" 2>/dev/null) || return 1 ;;
    esac
    case $f in
        /*) ;;
        *) return 1 ;;
    esac
    case /$f/ in
        */./* | */../*) return 1 ;;
    esac
    case $f in
        */crewdesk/"serve-$port.token") ;;
        *) return 1 ;;
    esac
    printf '%s\n' "$f"
}

remove_token_file() {
    [ -n "$1" ] || return 0
    if [ -f "$1" ] && [ ! -L "$1" ]; then
        rm -f -- "$1"
    fi
}

running_pid() {
    [ -f "$pidfile" ] || return 1
    pid=$(cat "$pidfile" 2>/dev/null)
    case $pid in
        '' | *[!0-9]*) return 1 ;;
    esac
    is_server "$pid" || return 1
    printf '%s\n' "$pid"
}

case $mode in
probe)
    exec 2>&1
    echo "crewdesk-launcher: distro ${WSL_DISTRO_NAME:-}"
    echo "crewdesk-launcher: log $log"
    if pid=$(running_pid); then
        echo "crewdesk-launcher: running $pid"
    fi
    if choose; then
        echo "crewdesk-launcher: run $kind $what"
    else
        echo "crewdesk-launcher: missing"
    fi
    ;;
start)
    mkdir -p "$data" || exit 1
    if [ -f "$log" ]; then
        mv -f "$log" "$log.1"
    fi
    # The log never holds the key, but it holds the user's paths: readable by
    # the user only.
    (umask 077 && : >"$log") || exit 1
    exec >>"$log" 2>&1 </dev/null
    echo "crewdesk-launcher: $(date '+%Y-%m-%d %H:%M:%S') starting on port $port"
    if pid=$(running_pid); then
        echo "crewdesk-launcher: already running (pid $pid); not starting another"
        exit 3
    fi
    if ! choose; then
        echo "crewdesk-launcher: crewdesk not found: no crewdesk command in a login shell, and no source folder to fall back on"
        exit 127
    fi
    keyfile=
    if [ -n "${CREWDESK_LAUNCHER_TOKEN_FILE:-}" ] && ! keyfile=$(token_file); then
        keyfile=
        echo "crewdesk-launcher: the key file given is not one crewdesk removes; it is left alone"
    fi
    set --
    if [ -n "$home_opt" ]; then
        set -- --home "$home_opt"
    fi
    unset CREWDESK_LAUNCHER_PORT CREWDESK_LAUNCHER_HOME CREWDESK_LAUNCHER_SOURCE \
        CREWDESK_LAUNCHER_USE_SOURCE CREWDESK_LAUNCHER_TOKEN_FILE
    PYTHONUNBUFFERED=1
    export PYTHONUNBUFFERED
    if [ "$kind" = source ]; then
        cd "$what" || exit 1
        echo "crewdesk-launcher: command python3 -m crewdesk (in $what)"
        set -- python3 -m crewdesk "$@"
    else
        cd "$HOME" || cd /
        echo "crewdesk-launcher: command $what"
        set -- "$what" "$@"
    fi
    # The server runs as a child so that this shell can clean up after it.
    # The pid file names the server itself (stop sends it SIGTERM); a signal
    # sent to this shell is passed on to the server.
    "$@" serve --port "$port" --no-browser &
    child=$!
    echo "$child" >"$pidfile"
    trap 'kill -TERM "$child" 2>/dev/null' HUP INT TERM
    while :; do
        wait "$child"
        status=$?
        kill -0 "$child" 2>/dev/null || break
    done
    trap - HUP INT TERM
    remove_token_file "$keyfile"
    if [ "$(cat "$pidfile" 2>/dev/null)" = "$child" ]; then
        rm -f "$pidfile"
    fi
    echo "crewdesk-launcher: $(date '+%Y-%m-%d %H:%M:%S') server stopped (exit code $status)"
    exit "$status"
    ;;
stop)
    exec 2>&1
    if ! pid=$(running_pid); then
        rm -f "$pidfile"
        echo "crewdesk-launcher: not-running"
        exit 0
    fi
    kill -TERM "$pid" 2>/dev/null
    # crewdesk serve waits up to 60 s for a working run to let go.
    i=0
    while is_server "$pid"; do
        i=$((i + 1))
        if [ "$i" -ge 140 ]; then
            echo "crewdesk-launcher: still-stopping $pid"
            exit 1
        fi
        sleep 0.5
    done
    rm -f "$pidfile"
    echo "crewdesk-launcher: stopped $pid"
    ;;
log)
    exec 2>&1
    echo "crewdesk-launcher: log $log"
    if [ -f "$log" ]; then
        tail -n 20 "$log"
    fi
    ;;
*)
    echo "crewdesk-launcher: unknown mode: $mode"
    exit 2
    ;;
esac
