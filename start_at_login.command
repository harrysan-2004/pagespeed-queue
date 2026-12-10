#!/bin/bash
# Double-click to keep the PageSpeed queue running in the background, starting it again at every login,
# so schedules run without a Terminal window. Undo with stop_at_login.command.
# The dashboard stays at http://127.0.0.1:8765. The API key is read from psi_reports/config.json
# (paste it once in the dashboard's Settings), so it is not written into this login item.
cd "$(dirname "$0")"
DIR="$(pwd)"
PY="$(command -v python3)"
LABEL="local.pagespeed-queue"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$HOME/Library/LaunchAgents" "$DIR/psi_reports"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$DIR/psi_ui.py</string><string>--no-open</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>StandardOutPath</key><string>$DIR/psi_reports/server.log</string>
  <key>StandardErrorPath</key><string>$DIR/psi_reports/server.log</string>
</dict></plist>
EOF
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null
launchctl bootstrap "gui/$(id -u)" "$PLIST" && echo "PageSpeed queue now runs in the background and starts at login." \
  && echo "Dashboard: http://127.0.0.1:8765" && sleep 2 && open "http://127.0.0.1:8765"
