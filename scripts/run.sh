#!/usr/bin/env bash
# Bot lifecycle manager.
# Supports: start, stop, restart, status, and bare exec (for launchd/systemd).
# Resolves all paths dynamically so it works on any machine.
# Cross-platform: macOS and Linux.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# Detect OS
case "$(uname -s)" in
    Darwin) OS="macos" ;;
    Linux)  OS="linux" ;;
    *)      OS="unknown" ;;
esac

# Derive bot name from BOT_NAME env, personality.yaml, or directory name
if [ -z "${BOT_NAME:-}" ] && [ -f "$PROJECT_DIR/personality.yaml" ]; then
    BOT_NAME=$(grep -m1 '^name:' "$PROJECT_DIR/personality.yaml" | sed 's/^name:[[:space:]]*//')
fi
BOT_NAME="${BOT_NAME:-$(basename "$PROJECT_DIR")}"
BOT_NAME_LOWER=$(echo "$BOT_NAME" | tr '[:upper:]' '[:lower:]')

export HOME="${HOME:-$(eval echo ~)}"

LOG_FILE="$PROJECT_DIR/$BOT_NAME_LOWER.log"
BOT_PROCESS_PATTERN="ic_digital_twin\\.main"
CHROME_DEBUG_PORT=9222
CHROME_USER_DATA_DIR="/tmp/chrome-$BOT_NAME_LOWER"

# Source user's shell profile to inherit the full environment.
# Claude Code CLI needs Node.js (nvm), AWS/Bedrock config, ANTHROPIC_* vars, etc.
# Without this, `claude -p` fails silently in the minimal launchd/systemd environment.
load_env() {
    set +u
    if [ "$OS" = "macos" ]; then
        # macOS users typically run zsh with Oh My Zsh and nvm init in .zshrc.
        # Since this script is bash, source the env via a zsh login shell.
        # Filter to only 'export VAR=value' lines (skip zsh-specific flags like -T, -i).
        eval "$(zsh -l -c 'export -p' 2>/dev/null | grep -E '^export [A-Za-z_][A-Za-z_0-9]*=' )" || true
    else
        [ -f "$HOME/.bashrc" ] && source "$HOME/.bashrc"
        [ -f "$HOME/.profile" ] && source "$HOME/.profile"
    fi
    set -u
    export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
}

# Start a dedicated Chrome instance for debugging (used by Chrome DevTools MCP).
# Launches with --remote-debugging-port so MCP tools can connect without the
# "Allow remote debugging?" approval dialog.
start_chrome() {
    if curl -s "http://localhost:$CHROME_DEBUG_PORT/json/version" &>/dev/null; then
        echo "Debug Chrome already running (port $CHROME_DEBUG_PORT)"
        return 0
    fi

    local chrome_bin=""
    if [ "$OS" = "macos" ]; then
        chrome_bin="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    else
        # Linux: try common Chrome binary names
        for candidate in google-chrome-stable google-chrome chromium-browser chromium; do
            if command -v "$candidate" &>/dev/null; then
                chrome_bin="$candidate"
                break
            fi
        done
    fi

    if [ -z "$chrome_bin" ] || { [ "$OS" = "macos" ] && [ ! -x "$chrome_bin" ]; }; then
        echo "Chrome not found, skipping debug browser"
        return 0
    fi

    local chrome_args=(
        --remote-debugging-port="$CHROME_DEBUG_PORT"
        --user-data-dir="$CHROME_USER_DATA_DIR"
        --no-first-run
        --no-default-browser-check
    )
    # Linux servers need headless mode and --no-sandbox (when running as root)
    if [ "$OS" = "linux" ]; then
        chrome_args+=(--headless --disable-gpu --no-sandbox)
    fi

    "$chrome_bin" "${chrome_args[@]}" &>/dev/null &
    echo "Debug Chrome started (port $CHROME_DEBUG_PORT)"
}

stop_chrome() {
    # Chrome forks itself, so we can't rely on the original PID.
    # Kill by matching the user-data-dir argument instead.
    local pids
    pids=$(pgrep -f "user-data-dir=$CHROME_USER_DATA_DIR" 2>/dev/null || true)
    if [ -n "$pids" ]; then
        echo "$pids" | xargs kill 2>/dev/null || true
        echo "Debug Chrome stopped"
    fi
}

# Check if the bot is running. Sets RUNNING_PID if alive.
check_running() {
    RUNNING_PID=$(pgrep -f "$BOT_PROCESS_PATTERN" 2>/dev/null | head -1 || true)
}

do_start() {
    check_running
    if [ -n "$RUNNING_PID" ]; then
        echo "$BOT_NAME is already running (PID $RUNNING_PID)"
        return 1
    fi

    load_env
    cd "$PROJECT_DIR"

    # Clear bytecache to ensure code changes take effect
    find "$PROJECT_DIR/src" -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

    start_chrome

    nohup uv run python -m ic_digital_twin.main >> "$LOG_FILE" 2>&1 &
    sleep 1
    check_running
    if [ -n "$RUNNING_PID" ]; then
        echo "$BOT_NAME started (PID $RUNNING_PID). Logging to $LOG_FILE"
    else
        echo "$BOT_NAME failed to start. Check $LOG_FILE"
        return 1
    fi
}

do_stop() {
    check_running
    if [ -z "$RUNNING_PID" ]; then
        echo "$BOT_NAME is not running."
        return 0
    fi

    echo "Stopping $BOT_NAME (PID $RUNNING_PID)..."
    pkill -f "$BOT_PROCESS_PATTERN" 2>/dev/null || true

    # Wait up to 10s for graceful shutdown
    local waited=0
    while pgrep -f "$BOT_PROCESS_PATTERN" &>/dev/null && [ $waited -lt 10 ]; do
        sleep 1
        waited=$((waited + 1))
    done

    if pgrep -f "$BOT_PROCESS_PATTERN" &>/dev/null; then
        echo "Graceful shutdown timed out. Sending SIGKILL..."
        pkill -9 -f "$BOT_PROCESS_PATTERN" 2>/dev/null || true
    fi

    stop_chrome
    echo "$BOT_NAME stopped."
}

do_status() {
    check_running
    if [ -n "$RUNNING_PID" ]; then
        echo "$BOT_NAME is running (PID $RUNNING_PID)"
    else
        echo "$BOT_NAME is not running."
    fi
    if curl -s "http://localhost:$CHROME_DEBUG_PORT/json/version" &>/dev/null; then
        echo "Debug Chrome is running (port $CHROME_DEBUG_PORT)"
    else
        echo "Debug Chrome is not running."
    fi
}

case "${1:-}" in
    start)
        do_start
        ;;
    stop)
        do_stop
        ;;
    restart)
        do_stop
        do_start
        ;;
    status)
        do_status
        ;;
    "")
        # No subcommand: foreground exec for launchd compatibility
        load_env
        cd "$PROJECT_DIR"
        start_chrome
        exec uv run python -m ic_digital_twin.main >> "$LOG_FILE" 2>&1
        ;;
    *)
        echo "Usage: $(basename "$0") {start|stop|restart|status}"
        echo "  No arguments runs in foreground (for launchd)."
        exit 1
        ;;
esac
