#!/bin/bash
# Weekly self-tuning job (macOS LaunchAgent com.amagent.tune): every Sunday 04:00 local time
# it re-tests the paper agent's exit/entry settings on the last year of data and adopts a
# change only if the walk-forward backtest proves it (see amagent/tuner.py). When it adopts
# one it restarts the paper agent. A Mac asleep at 04:00 runs the job when it wakes.
#   ./deploy/install-tuner-macos.sh          # install (also syncs the code like install-macos.sh)
#   ./deploy/install-tuner-macos.sh --now    # install and run once right away
# Undo learned settings: cd ~/.amagent/app && python3 -m amagent tune --revert
# Remove the job: launchctl bootout gui/$(id -u)/com.amagent.tune; rm ~/Library/LaunchAgents/com.amagent.tune.plist
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$HOME/.amagent/app"
mkdir -p "$REPO" "$HOME/Library/LaunchAgents"
rsync -a --delete --exclude data --exclude .git "$SRC/" "$REPO/"
mkdir -p "$REPO/data/logs"
LABEL="com.amagent.tune"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
PY="$(command -v python3)"
UID_="$(id -u)"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>/bin/bash</string><string>-c</string>
    <string>date; /usr/bin/caffeinate -i ${PY} -m amagent tune; rc=\$?; if [ \$rc -eq 3 ]; then echo "change adopted: restarting the paper agent"; launchctl kickstart -k gui/${UID_}/com.amagent.paper; elif [ \$rc -ne 0 ]; then echo "tune failed (exit \$rc): settings unchanged"; fi</string>
  </array>
  <key>WorkingDirectory</key><string>${REPO}</string>
  <key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key><string>1</string></dict>
  <key>StartCalendarInterval</key><dict><key>Weekday</key><integer>0</integer><key>Hour</key><integer>4</integer><key>Minute</key><integer>0</integer></dict>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>${REPO}/data/logs/tune.log</string>
  <key>StandardErrorPath</key><string>${REPO}/data/logs/tune.log</string>
</dict></plist>
PL
launchctl bootout "gui/${UID_}/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_}" "$PLIST"
echo "installed ${LABEL}: weekly self-test, Sundays 04:00 (log ${REPO}/data/logs/tune.log)"
if [[ "${1:-}" == "--now" ]]; then launchctl kickstart "gui/${UID_}/${LABEL}"; echo "running once now"; fi
