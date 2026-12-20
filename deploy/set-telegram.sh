#!/bin/bash
# Store Telegram alert settings locally (never in the repo) and send a test message.
#   ./deploy/set-telegram.sh
# Paste the bot token when asked (input is hidden), or copy it and pass --from-clipboard.
# Press Start in your bot's chat first.
set -euo pipefail
DIR="$HOME/.amagent"; FILE="$DIR/telegram.env"
mkdir -p "$DIR"
if [[ "${1:-}" == "--from-clipboard" ]]; then
  TOKEN="$(pbpaste | tr -d '[:space:]')"
else
  read -r -s -p "Paste the bot token from @BotFather (hidden): " TOKEN; echo
fi
[[ "$TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]{20,}$ ]] || { echo "that does not look like a bot token"; exit 1; }
CHAT=$(curl -fsS "https://api.telegram.org/bot${TOKEN}/getUpdates" | python3 -c '
import json,sys
r=json.load(sys.stdin).get("result",[])
ids=[u[k]["chat"]["id"] for u in r for k in ("message","edited_message") if k in u]
print(ids[-1] if ids else "")')
if [[ -z "$CHAT" ]]; then echo "no messages found: open your bot in Telegram, press Start, send 'hi', then re-run"; exit 1; fi
umask 077
printf 'TELEGRAM_BOT_TOKEN=%s\nTELEGRAM_CHAT_ID=%s\n' "$TOKEN" "$CHAT" > "$FILE"
curl -fsS -o /dev/null --data-urlencode "chat_id=${CHAT}" \
  --data-urlencode "text=Trading agent alerts are connected. You will get opens, closes, pauses and errors here." \
  "https://api.telegram.org/bot${TOKEN}/sendMessage"
echo "saved to $FILE (only you can read it); a test message was sent to your Telegram."
[[ "${1:-}" == "--from-clipboard" ]] && printf '' | pbcopy && echo "clipboard cleared"
launchctl kickstart -k "gui/$(id -u)/com.amagent.paper" 2>/dev/null && echo "paper agent restarted with alerts on" || true
