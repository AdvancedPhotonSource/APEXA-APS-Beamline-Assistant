#!/bin/bash
# APEXA Startup Script
# Advanced Photon EXperiment Assistant

# Add uv to PATH
export PATH="$HOME/.local/bin:$PATH"

# Prevent stale VIRTUAL_ENV from another project causing uv warnings
unset VIRTUAL_ENV

# Silence numexpr thread count banner
export NUMEXPR_MAX_THREADS=10

# Change to script directory
cd "$(dirname "$0")"

# Per-host environment. Hosts sharing this home directory share .venv, but an
# offline host on an older OS can't use one built elsewhere and `uv run` would try
# to rebuild it from the internet. scripts/build_host_env.sh <host> (run on an
# internet host) builds .venv-<host>; when it exists, use it and stay offline.
_apexa_host="$(hostname -s 2>/dev/null || hostname)"
if [ -z "$UV_PROJECT_ENVIRONMENT" ] && [ -d ".venv-$_apexa_host" ]; then
    export UV_PROJECT_ENVIRONMENT=".venv-$_apexa_host"
    export UV_OFFLINE=1
fi

# Argo relay. Some beamline hosts (ancho at 6-BM) have no route to Argo while a
# host sharing this home (chiltepin) does. If Argo is unreachable here and
# APEXA_ARGO_RELAY names an SSH host (in .env or the shell), open a SOCKS tunnel
# through it (reused if already open) and route HTTPS through it. A host that
# reaches Argo directly never uses the relay, so one shared .env serves both.
_relay="${APEXA_ARGO_RELAY:-$(sed -n 's/^APEXA_ARGO_RELAY=["'\'']\{0,1\}\([^"'\'' ]*\).*/\1/p' .env 2>/dev/null | tail -1)}"
if [ -n "$_relay" ] && [ -z "$HTTPS_PROXY" ] && command -v curl >/dev/null 2>&1 \
        && ! curl -s -o /dev/null -m 4 https://apps.inside.anl.gov/argoapi/v1/models; then
    _port="${APEXA_ARGO_RELAY_PORT:-18080}"
    if ! (exec 3<>"/dev/tcp/127.0.0.1/$_port") 2>/dev/null; then
        ssh -f -N -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
            -o StrictHostKeyChecking=accept-new -D "127.0.0.1:$_port" "$_relay" \
            </dev/null >/dev/null 2>>"$HOME/.apexa/argo_relay.log" \
            || echo "⚠ Argo relay: could not open an SSH tunnel to $_relay (key-based SSH needed; see ~/.apexa/argo_relay.log)"
    fi
    export HTTPS_PROXY="socks5h://127.0.0.1:$_port"
    export NO_PROXY="localhost,127.0.0.1"
    echo "  Argo via SSH relay $_relay (no direct route from $(hostname -s))"
fi

# ── Screen recording (on by default; opt out with APEXA_NO_SCREENLOG=1) ────────
# Record the ENTIRE terminal session verbatim — narration, ▸ tool markers,
# APEXA: replies, and any traceback — to a timestamped file, so there is always a
# log to attach when something breaks. Done at the terminal level (via `script`)
# rather than inside Python, so it also captures crashes and output before/after
# the interpreter. `_APEXA_SCREENLOG_ACTIVE` stops `script` from wrapping twice.
# Only when attached to a real terminal: `script` needs a TTY, so a piped or
# harness-driven run skips recording rather than failing to start.
if [ -z "$_APEXA_SCREENLOG_ACTIVE" ] && [ "$APEXA_NO_SCREENLOG" != "1" ] \
        && [ -t 0 ] && [ -t 1 ] && command -v script >/dev/null 2>&1; then
    _logdir="${APEXA_SCREENLOG_DIR:-$HOME/.apexa/screenlogs}"
    if mkdir -p "$_logdir" 2>/dev/null; then
        # Bounded retention: keep the N most recent logs (default 50), delete older.
        # Logs are text-only (no progress-bar redraws), so this is plenty of history
        # for troubleshooting without unbounded growth on a long beamtime.
        _keep="${APEXA_SCREENLOG_KEEP:-50}"
        if [ "$_keep" -gt 0 ] 2>/dev/null; then
            ls -1t "$_logdir"/apexa_*.log 2>/dev/null | tail -n +"$((_keep+1))" | while IFS= read -r _old; do
                rm -f "$_old" 2>/dev/null
            done
        fi
        _logfile="$_logdir/apexa_$(date +%Y%m%d-%H%M%S).log"
        echo "📝 Recording this session to: $_logfile"
        echo "   (disable with APEXA_NO_SCREENLOG=1)"
        export _APEXA_SCREENLOG_ACTIVE=1
        # BSD/macOS: script -q <file> <cmd...>   util-linux/Linux: script -q -c "<cmd>" <file>
        if script --version 2>&1 | grep -qi "util-linux"; then
            exec script -q -c "$0 $*" "$_logfile"
        else
            exec script -q "$_logfile" "$0" "$@"
        fi
        # If exec fails for any reason, fall through and start APEXA unrecorded.
    fi
fi

# Check servers.config
if [ ! -f "servers.config" ]; then
    echo "Error: servers.config not found!"
    exit 1
fi

# argo_mcp_client.py loads .env with python-dotenv, like the WebUI.
# Do not source configuration as shell code; setup writes dotenv quoting and
# expands paths itself. The selected LLM lives in APEXA_HOME/connection.json.

# Parse servers.config and build server argument list
SERVER_ARGS=""
while IFS= read -r line; do
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
    if [[ $line =~ ^([^:]+):(.+)$ ]]; then
        server_name="${BASH_REMATCH[1]}"
        server_path="${BASH_REMATCH[2]}"
        if [ -f "$server_path" ]; then
            SERVER_ARGS="$SERVER_ARGS ${server_name}:${server_path}"
        else
            echo "  ${server_name}: not found (${server_path})"
        fi
    fi
done < servers.config

if [ -z "$SERVER_ARGS" ]; then
    echo "Error: No valid servers found in servers.config"
    exit 1
fi

# Start APEXA
uv run argo_mcp_client.py $SERVER_ARGS
