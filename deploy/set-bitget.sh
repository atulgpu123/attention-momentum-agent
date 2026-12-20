#!/usr/bin/env bash
# Save Bitget API keys to ~/.amagent/bitget.env (mode 600) with hidden input.
# Create the keys in Bitget DEMO mode first (Demo Trading -> API Key), with only
# "Futures: Orders + Positions" read/trade permission, no withdrawals, and your IP whitelisted.
set -euo pipefail
umask 077
mkdir -p "$HOME/.amagent"
read_secret() { local v; read -r -s -p "$1: " v; echo >&2; printf '%s' "$v"; }
KEY=$(read_secret "Bitget API key")
SECRET=$(read_secret "Bitget API secret")
PASS=$(read_secret "Bitget API passphrase")
for v in "$KEY" "$SECRET" "$PASS"; do
  if [[ -z "$v" || "$v" =~ [[:space:]] ]]; then echo "empty value or contains spaces; nothing saved" >&2; exit 1; fi
done
OUT="$HOME/.amagent/bitget.env"
printf 'BITGET_API_KEY=%s\nBITGET_API_SECRET=%s\nBITGET_API_PASSPHRASE=%s\n' "$KEY" "$SECRET" "$PASS" > "$OUT"
chmod 600 "$OUT"
echo "saved to $OUT (only your user can read it)"
cd "$(dirname "$0")/.."
echo "checking the keys against Bitget demo (read-only call)..."
python3 - <<'PY'
from amagent.bitget import BitgetBroker
from amagent.state import StateStore
b = BitgetBroker(StateStore(None, 0), demo=True)
print(f"OK: demo futures equity {b.st['balance']:.2f} USDT, open positions: {b.exchange_positions() or 'none'}")
PY
