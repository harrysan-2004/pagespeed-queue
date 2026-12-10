#!/bin/bash
# Double-click to open the PageSpeed queue dashboard (needs only Python 3). Close this window to stop it.
# To keep it running in the background (for schedules), use start_at_login.command instead.
cd "$(dirname "$0")"
python3 psi_ui.py
