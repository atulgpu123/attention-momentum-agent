#!/bin/bash
# Run the 'Lana v1' forward test on Bybit DEMO money as its own background service.
#   ./deploy/install-lana-macos.sh [days]     (default 10)
# It ends by itself after N days: closes its positions, sends a summary, and stays stopped.
# Needs Bybit demo keys (./deploy/set-bybit.sh). Stop early: ./deploy/uninstall-lana-macos.sh
set -euo pipefail
DAYS="${1:-10}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$HOME/.amagent/app"
[[ -f "$HOME/.amagent/bybit.env" ]] || { echo "no Bybit keys: run ./deploy/set-bybit.sh first" >&2; exit 1; }
mkdir -p "$REPO"
rsync -a --delete --exclude data --exclude .git "$SRC/" "$REPO/"
mkdir -p "$REPO/data/logs"
# run config = config/lana.json + an end time; kept outside the app copy so updates don't remove it
RUNCFG="$HOME/.amagent/lana-run.json"
python3 - "$REPO/config/lana.json" "$RUNCFG" "$DAYS" <<'PY'
import json, sys
from datetime import datetime, timedelta, timezone
src, dst, days = sys.argv[1], sys.argv[2], float(sys.argv[3])
cfg = json.load(open(src))
cfg.setdefault("loop", {})["stop_at"] = (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat()
json.dump(cfg, open(dst, "w"), indent=2)
print("ends at", cfg["loop"]["stop_at"], "UTC")
PY
LABEL="com.amagent.lana"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
PY="$(command -v python3)"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/caffeinate</string><string>-i</string><string>-s</string>
    <string>${PY}</string><string>-m</string><string>amagent</string>
    <string>--config</string><string>${RUNCFG}</string><string>--live</string><string>run</string>
  </array>
  <key>WorkingDirectory</key><string>${REPO}</string>
  <key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key><string>1</string></dict>
  <key>RunAtLoad</key><true/>
  <!-- restart after a crash, but not after the scheduled clean exit -->
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>${REPO}/data/logs/lana.log</string>
  <key>StandardErrorPath</key><string>${REPO}/data/logs/lana.log</string>
</dict></plist>
PL
chmod 600 "$PLIST"
launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed ${LABEL}: Lana v1 on Bybit demo for ${DAYS} days"
echo "logs:   ${REPO}/data/logs/lana.log"
echo "status: cd ${REPO} && python3 -m amagent --config ${RUNCFG} --live status"
