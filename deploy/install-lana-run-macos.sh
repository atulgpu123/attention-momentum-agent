#!/bin/bash
# Schedule one Lana forward-test run as its own background service.
#   ./deploy/install-lana-run-macos.sh NAME CONFIG MODE DAYS [START_UTC]
#     NAME       short id: service com.amagent.NAME, state data/NAME, log data/logs/NAME.log
#     CONFIG     config file in the repo, e.g. config/lana-v2.json
#     MODE       demo (Bybit demo orders; needs ./deploy/set-bybit.sh) or paper (simulated)
#     DAYS       length of the run; it ends by itself, closes its positions and stays stopped
#     START_UTC  optional ISO time to start at, e.g. 2026-12-30T18:20:00Z (default: now)
# A demo run also waits until no other Lana demo service (com.amagent.lana) is running,
# because the agent stops itself when it finds positions it did not open.
# Stop early: launchctl bootout gui/$(id -u)/com.amagent.NAME
set -euo pipefail
NAME="$1"; CONFIG="$2"; MODE="$3"; DAYS="$4"; START="${5:-}"
[[ "$MODE" == demo || "$MODE" == paper ]] || { echo "MODE must be demo or paper" >&2; exit 1; }
SRC="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$HOME/.amagent/app"
if [[ "$MODE" == demo && ! -f "$HOME/.amagent/bybit.env" ]]; then
  echo "no Bybit keys: run ./deploy/set-bybit.sh first" >&2; exit 1
fi
mkdir -p "$REPO"
rsync -a --delete --exclude data --exclude .git "$SRC/" "$REPO/"
mkdir -p "$REPO/data/logs"
RUNCFG="$HOME/.amagent/${NAME}-run.json"
START_EPOCH="$(python3 - "$REPO/$CONFIG" "$RUNCFG" "$DAYS" "$START" "$NAME" "$MODE" <<'PY'
import json, sys
from datetime import datetime, timedelta, timezone
src, dst, days, start, name, mode = sys.argv[1:7]
cfg = json.load(open(src))
t0 = datetime.fromisoformat(start.replace("Z", "+00:00")) if start else datetime.now(timezone.utc)
cfg["instance"] = name
cfg["exchange"] = "bybit"
cfg.setdefault("bybit", {})["demo"] = True
cfg.setdefault("loop", {})["stop_at"] = (t0 + timedelta(days=float(days))).replace(microsecond=0).isoformat()
json.dump(cfg, open(dst, "w"), indent=2)
print(int(t0.timestamp()))
print(f"{name}: {mode}, starts {t0.isoformat()}, ends {cfg['loop']['stop_at']}", file=sys.stderr)
PY
)"
LIVE=""; WAIT_V1=""
if [[ "$MODE" == demo ]]; then
  LIVE="--live"
  WAIT_V1='while launchctl list | grep -q "^[0-9][0-9]*[[:space:]].*com.amagent.lana$"; do sleep 60; done; '
fi
LABEL="com.amagent.${NAME}"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
PY="$(command -v python3)"
CMD="while [ \$(date +%s) -lt ${START_EPOCH} ]; do sleep 60; done; ${WAIT_V1}exec /usr/bin/caffeinate -i -s ${PY} -m amagent --config ${RUNCFG} ${LIVE} run"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>/bin/bash</string><string>-c</string><string>${CMD}</string>
  </array>
  <key>WorkingDirectory</key><string>${REPO}</string>
  <key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key><string>1</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>${REPO}/data/logs/${NAME}.log</string>
  <key>StandardErrorPath</key><string>${REPO}/data/logs/${NAME}.log</string>
</dict></plist>
PL
chmod 600 "$PLIST"
launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed ${LABEL}; log: ${REPO}/data/logs/${NAME}.log"
