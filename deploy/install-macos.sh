#!/bin/bash
# Install the agent as a macOS LaunchAgent (paper mode by default).
#   ./deploy/install-macos.sh            # paper
#   ./deploy/install-macos.sh --live     # testnet/live: export BINANCE_API_KEY/SECRET first
# Stop/remove: ./deploy/uninstall-macos.sh
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
# macOS blocks background services from reading ~/Downloads, ~/Documents and ~/Desktop,
# so the agent runs from a copy in ~/.amagent/app. Re-run this script after code changes.
REPO="$HOME/.amagent/app"
mkdir -p "$REPO"
rsync -a --delete --exclude data --exclude .git "$SRC/" "$REPO/"
mkdir -p "$REPO/data"
[[ -f "$SRC/data/attention.json" && ! -f "$REPO/data/attention.json" ]] && cp "$SRC/data/attention.json" "$REPO/data/"
MODE="paper"; EXTRA=""
if [[ "${1:-}" == "--live" ]]; then MODE="live"; EXTRA="<string>--live</string>"; fi
LABEL="com.amagent.${MODE}"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
PY="$(command -v python3)"
mkdir -p "$REPO/data/logs" "$HOME/Library/LaunchAgents"

ENV_XML=""
for var in BINANCE_API_KEY BINANCE_API_SECRET AMAGENT_ALLOW_MAINNET TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID ANTHROPIC_API_KEY; do
  if [[ -n "${!var:-}" ]]; then ENV_XML+="<key>${var}</key><string>${!var}</string>"; fi
done

cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/caffeinate</string><string>-i</string><string>-s</string>
    <string>${PY}</string><string>-m</string><string>amagent</string>${EXTRA}<string>run</string>
  </array>
  <key>WorkingDirectory</key><string>${REPO}</string>
  <key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key><string>1</string>${ENV_XML}</dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>${REPO}/data/logs/${MODE}.log</string>
  <key>StandardErrorPath</key><string>${REPO}/data/logs/${MODE}.log</string>
</dict></plist>
PL
chmod 600 "$PLIST"   # may contain API keys
launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed ${LABEL} (running from ${REPO})"
echo "logs:   ${REPO}/data/logs/${MODE}.log"
echo "status: cd ${REPO} && python3 -m amagent status"
echo "the service keeps the Mac from idle-sleeping while it runs (and from system sleep on power);"
echo "closing the lid on battery still sleeps the Mac."
