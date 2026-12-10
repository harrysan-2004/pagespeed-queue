#!/bin/bash
# $1 = "check" prints notrunning / idle / busy:<site>; "stop" stops the dashboard server.
URL="http://127.0.0.1:8765"
pids=$(lsof -nP -iTCP:8765 -sTCP:LISTEN -t 2>/dev/null)
mine=""; for p in $pids; do ps -o command= -p "$p" | grep -q "psi_ui.py" && mine="$mine $p"; done
if [ "$1" = check ]; then
  [ -z "$mine" ] && { echo "notrunning"; exit 0; }
  st=$(curl -s -m 3 "$URL/api/state")
  if [ -z "$st" ] || echo "$st" | grep -q '"current": null'; then echo idle; exit 0; fi
  host=$(echo "$st" | sed -n 's/.*"current": {[^}]*"host": "\([^"]*\)".*/\1/p')
  echo "busy:${host:-a site}"; exit 0
fi
[ -n "$mine" ] && kill $mine; sleep 1; echo stopped
