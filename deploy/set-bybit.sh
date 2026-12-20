#!/usr/bin/env bash
# Save Bybit API keys to ~/.amagent/bybit.env (mode 600) with hidden input.
# Create the keys in Bybit DEMO TRADING first (switch to Demo Trading -> API), with
# Contracts "Orders" + "Positions" read/write only, no withdrawals, and your IP whitelisted.
set -euo pipefail
umask 077
mkdir -p "$HOME/.amagent"
read_secret() { local v; read -r -s -p "$1: " v; echo >&2; printf '%s' "$v"; }
KEY=$(read_secret "Bybit API key")
SECRET=$(read_secret "Bybit API secret")
for v in "$KEY" "$SECRET"; do
  if [[ -z "$v" || "$v" =~ [[:space:]] ]]; then echo "empty value or contains spaces; nothing saved" >&2; exit 1; fi
done
OUT="$HOME/.amagent/bybit.env"
printf 'BYBIT_API_KEY=%s\nBYBIT_API_SECRET=%s\n' "$KEY" "$SECRET" > "$OUT"
chmod 600 "$OUT"
echo "saved to $OUT (only your user can read it)"
cd "$(dirname "$0")/.."
echo "checking the keys against Bybit demo (read-only calls)..."
python3 - <<'PY'
from amagent.bybit import BybitBroker
from amagent.state import StateStore
b = BybitBroker(StateStore(None, 0), demo=True)
print(f"OK: demo USDT equity {b.st['balance']:.2f}, open positions: {b.exchange_positions() or 'none'}")
PY
