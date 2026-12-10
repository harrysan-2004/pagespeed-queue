#!/bin/bash
# Starts the PageSpeed dashboard in the background if it isn't running, then opens it.
# $1 = the folder holding psi_ui.py
DIR="$1"; URL="http://127.0.0.1:8765"
up() { curl -s -m 2 -o /dev/null -w "%{http_code}" "$URL/api/state" | grep -q 200; }
if up; then open "$URL"; exit 0; fi
[ -f "$DIR/psi_ui.py" ] || { echo "Can't find psi_ui.py next to this app. Keep the app in the pagespeed-queue folder."; exit 1; }
PY=""
for p in /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /usr/local/bin/python3 /opt/homebrew/bin/python3 /usr/bin/python3; do
  [ -x "$p" ] && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null && { PY="$p"; break; }
done
[ -n "$PY" ] || { echo "Python 3 isn't installed. Get it from python.org, then open this app again."; exit 1; }
mkdir -p "$DIR/psi_reports"
cd "$DIR" && nohup "$PY" psi_ui.py --no-open >> psi_reports/server.log 2>&1 < /dev/null &
for i in $(seq 1 30); do sleep 0.5; if up; then open "$URL"; exit 0; fi; done
echo "The dashboard didn't start. Last lines of psi_reports/server.log:"; tail -5 "$DIR/psi_reports/server.log"; exit 1
