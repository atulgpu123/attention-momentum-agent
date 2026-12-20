"""Testnet / demo smoke test for the futures broker (Binance testnet or Bitget demo): open -> stop -> move stop -> scale out -> close.

Uses a throwaway state file and the minimum order size. Refuses to run against mainnet.
"""
from __future__ import annotations

import math
import time
from pathlib import Path
from typing import List

from .broker import FuturesBroker
from .state import StateStore


def run_smoke_test(state_path: Path, symbol: str = "BTCUSDT", exchange: str = "binance") -> List[str]:
    log: List[str] = []
    store = StateStore(state_path, 0.0)
    if exchange == "bitget":
        from .bitget import BitgetBroker
        broker = BitgetBroker(store, demo=True)
    else:
        broker = FuturesBroker(store, testnet=True)
    assert broker.testnet, "smoke test only runs on testnet / demo"

    def step(msg: str) -> None:
        log.append(msg)
        print("  ✓", msg)

    if broker.exchange_positions().get(symbol):
        raise RuntimeError(f"{symbol} already has an open test position; close it first")
    f = broker.filters(symbol)
    price = broker.mark_price(symbol)
    qty = max(f["min_qty"], (max(f["min_notional"], 5.0) * 1.1) / price)
    qty = math.ceil(qty / f["step"]) * f["step"]
    step(f"balance synced: {store.data['balance']:.2f} USDT; mark {price:.2f}; qty {qty:.6g}")

    broker.open(symbol, "LONG", qty, price, 2, price * 0.95)
    time.sleep(1)
    amt = broker.exchange_positions().get(symbol, 0.0)
    if amt <= 0:
        raise RuntimeError("market order did not create a long position")
    step(f"opened long {amt}")

    stops = [o for o in broker.open_orders(symbol) if o["type"] == "STOP_MARKET"]
    if len(stops) != 1:
        raise RuntimeError(f"expected 1 stop order, found {len(stops)}")
    step(f"exchange stop at {stops[0]['stopPrice']}")

    broker.update_stop(symbol, price * 0.97)
    stops = [o for o in broker.open_orders(symbol) if o["type"] == "STOP_MARKET"]
    if len(stops) != 1 or abs(float(stops[0]["stopPrice"]) - price * 0.97) > price * 0.001:
        raise RuntimeError("stop was not moved correctly")
    step(f"stop moved to {stops[0]['stopPrice']}")

    if qty / f["step"] >= 2:
        broker.reduce(symbol, 0.5, price, "smoke test partial")
        time.sleep(1)
        step(f"scaled out; exchange position now {broker.exchange_positions().get(symbol, 0.0)}")
    else:
        step("position too small to split; partial sell skipped")

    if symbol in store.data["positions"]:
        broker.close(symbol, price, "smoke test close")
    time.sleep(1)
    if broker.exchange_positions().get(symbol):
        raise RuntimeError("position still open after close")
    if broker.open_orders(symbol):
        raise RuntimeError("orders left behind after close")
    if broker.reconcile():
        raise RuntimeError(f"reconcile problems: {broker.reconcile()}")
    step("closed; no orders left; agent and exchange agree")
    return log
