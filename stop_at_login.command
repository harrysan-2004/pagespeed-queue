#!/bin/bash
# Double-click to stop the background PageSpeed queue and stop it starting at login.
# Audits already saved stay in psi_reports/. An audit that was running can be continued from History.
LABEL="local.pagespeed-queue"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
echo "Stopped. PageSpeed queue no longer starts at login."
