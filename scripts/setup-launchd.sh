#!/bin/bash
# Generates and installs a macOS launchd agent to keep the bot running.
# The service name and log file are derived from the bot's configured name.
#
# Usage: ./scripts/setup-launchd.sh [install|uninstall|status]

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
RUN_SCRIPT="$SCRIPT_DIR/run.sh"

# Derive bot name from BOT_NAME env, personality.yaml, or directory name
if [ -z "$BOT_NAME" ] && [ -f "$PROJECT_DIR/personality.yaml" ]; then
    BOT_NAME=$(grep -m1 '^name:' "$PROJECT_DIR/personality.yaml" | sed 's/^name:[[:space:]]*//')
fi
BOT_NAME="${BOT_NAME:-$(basename "$PROJECT_DIR")}"
BOT_NAME_LOWER=$(echo "$BOT_NAME" | tr '[:upper:]' '[:lower:]')

PLIST_LABEL="com.slackbot.$BOT_NAME_LOWER"
PLIST_PATH="$HOME/Library/LaunchAgents/$PLIST_LABEL.plist"

install() {
    if [ ! -x "$RUN_SCRIPT" ]; then
        chmod +x "$RUN_SCRIPT"
    fi

    mkdir -p "$HOME/Library/LaunchAgents"

    cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$PLIST_LABEL</string>

    <key>ProgramArguments</key>
    <array>
        <string>$RUN_SCRIPT</string>
    </array>

    <key>KeepAlive</key>
    <true/>

    <key>ThrottleInterval</key>
    <integer>30</integer>

    <key>RunAtLoad</key>
    <true/>
</dict>
</plist>
EOF

    launchctl load "$PLIST_PATH"

    echo "$BOT_NAME launchd agent installed and started."
    echo "  Label: $PLIST_LABEL"
    echo "  Plist: $PLIST_PATH"
    echo "  Auto-restarts on exit (throttled to 30s between restarts)."
    echo ""
    echo "Commands:"
    echo "  Stop:      launchctl unload $PLIST_PATH"
    echo "  Start:     launchctl load $PLIST_PATH"
    echo "  Uninstall: $0 uninstall"
    echo "  Status:    $0 status"
}

uninstall() {
    if [ -f "$PLIST_PATH" ]; then
        launchctl unload "$PLIST_PATH" 2>/dev/null || true
        rm "$PLIST_PATH"
        echo "$BOT_NAME launchd agent uninstalled."
    else
        echo "No launchd agent found at $PLIST_PATH"
    fi
}

status() {
    if launchctl list "$PLIST_LABEL" &>/dev/null; then
        PID=$(launchctl list | grep "$PLIST_LABEL" | awk '{print $1}')
        if [ "$PID" = "-" ]; then
            echo "$BOT_NAME launchd agent is loaded but process is not running."
        else
            echo "$BOT_NAME launchd agent is running (PID: $PID)."
        fi
    else
        echo "$BOT_NAME launchd agent is not loaded."
        if [ -f "$PLIST_PATH" ]; then
            echo "  Plist exists at $PLIST_PATH"
            echo "  Start with: launchctl load $PLIST_PATH"
        else
            echo "  Not installed. Run: $0 install"
        fi
    fi
}

case "${1:-install}" in
    install)   install ;;
    uninstall) uninstall ;;
    status)    status ;;
    *)
        echo "Usage: $0 [install|uninstall|status]"
        exit 1
        ;;
esac
