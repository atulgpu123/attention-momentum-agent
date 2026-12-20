"""Brokers: a paper broker (default) and a USDT-M futures broker (testnet by default).

Both mutate the same position records in the state store, so the rescan logic is identical.
Position record: symbol, direction, qty, entry, leverage, stop, opened, peak_roe, best_price.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import time
import urllib.parse
from typing import Any, Dict, Optional

from .binance_public import http_json
from .state import StateStore, utcnow


def _pnl(direction: str, entry: float, exit_price: float, qty: float) -> float:
    return (exit_price - entry) * qty if direction == "LONG" else (entry - exit_price) * qty


class PaperBroker:
    """Simulated fills at the last price with taker fees. Stops are checked on every tick."""

    name = "paper"

    def __init__(self, store: StateStore, taker_fee: float = 0.0005):
        self.store = store
        self.fee = taker_fee

    @property
    def st(self) -> Dict[str, Any]:
        return self.store.data

    def equity(self, prices: Dict[str, float]) -> float:
        eq = self.st["balance"]
        for p in self.st["positions"].values():
            eq += _pnl(p["direction"], p["entry"], prices.get(p["symbol"], p["entry"]), p["qty"])
        return eq

    def open(self, symbol: str, direction: str, qty: float, price: float, leverage: int,
             stop: float, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.st["balance"] -= qty * price * self.fee
        pos = {"symbol": symbol, "direction": direction, "qty": qty, "initial_qty": qty,
               "entry": price, "leverage": leverage, "stop": stop, "opened": utcnow(),
               "peak_roe": 0.0, "best_price": price, "realized": 0.0, "meta": meta or {}}
        self.st["positions"][symbol] = pos
        self.st["total_trades"] = self.st.get("total_trades", 0) + 1
        self.st["trades_today"] = self.st.get("trades_today", 0) + 1
        self.store.log("open", symbol=symbol, direction=direction, qty=qty, price=price,
                       leverage=leverage, stop=stop)
        return pos

    def reduce(self, symbol: str, fraction: float, price: float, reason: str) -> float:
        pos = self.st["positions"][symbol]
        qty = pos["qty"] * min(max(fraction, 0.0), 1.0)
        pnl = _pnl(pos["direction"], pos["entry"], price, qty) - qty * price * self.fee
        self.st["balance"] += pnl
        pos["qty"] -= qty
        pos["realized"] += pnl
        self.store.log("reduce", symbol=symbol, qty=qty, price=price, pnl=round(pnl, 4), reason=reason)
        if pos["qty"] <= pos["initial_qty"] * 1e-6:
            self._finish(symbol, price, reason)
        return pnl

    def close(self, symbol: str, price: float, reason: str) -> float:
        return self.reduce(symbol, 1.0, price, reason)

    def update_stop(self, symbol: str, stop: float) -> None:
        self.st["positions"][symbol]["stop"] = stop
        self.store.log("stop", symbol=symbol, stop=stop)

    def check_stops(self, prices: Dict[str, float]) -> None:
        for sym, pos in list(self.st["positions"].items()):
            price = prices.get(sym)
            if price is None:
                continue
            hit = price <= pos["stop"] if pos["direction"] == "LONG" else price >= pos["stop"]
            if hit:
                self.close(sym, pos["stop"], "stop hit")

    def close_all(self, prices: Dict[str, float], reason: str) -> None:
        for sym in list(self.st["positions"]):
            self.close(sym, prices.get(sym, self.st["positions"][sym]["entry"]), reason)

    def _finish(self, symbol: str, price: float, reason: str) -> None:
        pos = self.st["positions"].pop(symbol)
        pos.update(closed=utcnow(), exit=price, close_reason=reason)
        self.st["closed"].append(pos)
        self.store.log("closed", symbol=symbol, realized=round(pos["realized"], 4), reason=reason)


class FuturesBroker(PaperBroker):
    """Signed USDT-M futures orders. Testnet unless `testnet=False` AND AMAGENT_ALLOW_MAINNET=1.

    Stops are placed on the exchange as STOP_MARKET closePosition orders at entry,
    so they survive this process dying. Balance/PnL bookkeeping in the state store
    mirrors fills using the order's average price.
    """

    name = "futures"

    def __init__(self, store: StateStore, testnet: bool = True, taker_fee: float = 0.0005):
        super().__init__(store, taker_fee)
        if not testnet and os.environ.get("AMAGENT_ALLOW_MAINNET") != "1":
            raise RuntimeError("mainnet trading needs AMAGENT_ALLOW_MAINNET=1 in the environment")
        self.base = "https://testnet.binancefuture.com" if testnet else "https://fapi.binance.com"
        self.key = os.environ.get("BINANCE_API_KEY", "")
        self.secret = os.environ.get("BINANCE_API_SECRET", "")
        if not self.key or not self.secret:
            raise RuntimeError("set BINANCE_API_KEY and BINANCE_API_SECRET")
        self._filters: Dict[str, Dict[str, float]] = {}
        self.sync_balance()

    def sync_balance(self) -> None:
        """Adopt the exchange USDT wallet balance when we hold nothing locally."""
        if self.st["positions"]:
            return
        for row in self._signed("GET", "/fapi/v2/balance", {}):
            if row["asset"] == "USDT":
                self.st["balance"] = float(row["balance"])
                self.store.save()

    # --- transport ---
    def _signed(self, method: str, path: str, params: Dict[str, Any]) -> Any:
        params = dict(params, timestamp=int(time.time() * 1000), recvWindow=5000)
        query = urllib.parse.urlencode(params)
        sig = hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        url = f"{self.base}{path}?{query}&signature={sig}"
        return http_json(url, method=method, headers={"X-MBX-APIKEY": self.key}, retries=0)

    def _load_filters(self) -> None:
        info = http_json(self.base + "/fapi/v1/exchangeInfo")
        for s in info["symbols"]:
            f = {x["filterType"]: x for x in s["filters"]}
            self._filters[s["symbol"]] = {"step": float(f["LOT_SIZE"]["stepSize"]),
                                          "tick": float(f["PRICE_FILTER"]["tickSize"])}

    def _round(self, symbol: str, value: float, kind: str) -> str:
        if not self._filters:
            self._load_filters()
        step = self._filters[symbol][kind]
        decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
        return f"{math.floor(value / step + 1e-9) * step:.{decimals}f}"

    def _side(self, direction: str, closing: bool) -> str:
        buy = direction == "LONG"
        return ("SELL" if buy else "BUY") if closing else ("BUY" if buy else "SELL")

    def _place_stop(self, pos: Dict[str, Any]) -> None:
        self._signed("POST", "/fapi/v1/order", {
            "symbol": pos["symbol"], "side": self._side(pos["direction"], True), "type": "STOP_MARKET",
            "stopPrice": self._round(pos["symbol"], pos["stop"], "tick"), "closePosition": "true",
            "workingType": "MARK_PRICE"})

    # --- broker interface ---
    def open(self, symbol: str, direction: str, qty: float, price: float, leverage: int,
             stop: float, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._signed("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage})
        order = self._signed("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": self._side(direction, False), "type": "MARKET",
            "quantity": self._round(symbol, qty, "step"), "newOrderRespType": "RESULT"})
        fill = float(order.get("avgPrice") or price)
        filled = float(order.get("executedQty") or qty)
        pos = super().open(symbol, direction, filled, fill, leverage, stop, meta)
        self._place_stop(pos)
        return pos

    def reduce(self, symbol: str, fraction: float, price: float, reason: str) -> float:
        pos = self.st["positions"][symbol]
        qty = pos["qty"] if fraction >= 1.0 else pos["qty"] * fraction
        q = self._round(symbol, qty, "step")
        if float(q) <= 0:
            return 0.0
        order = self._signed("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": self._side(pos["direction"], True), "type": "MARKET",
            "quantity": q, "reduceOnly": "true", "newOrderRespType": "RESULT"})
        fill = float(order.get("avgPrice") or price)
        frac = 1.0 if fraction >= 1.0 else float(q) / pos["qty"]
        if frac >= 1.0:
            self._signed("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol})
        return super().reduce(symbol, frac, fill, reason)

    def update_stop(self, symbol: str, stop: float) -> None:
        self._signed("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol})
        super().update_stop(symbol, stop)
        self._place_stop(self.st["positions"][symbol])

    def check_stops(self, prices: Dict[str, float]) -> None:
        """Exchange stops close positions; reconcile any that are gone."""
        risk = self._signed("GET", "/fapi/v2/positionRisk", {})
        live = {r["symbol"] for r in risk if abs(float(r["positionAmt"])) > 0}
        for sym in list(self.st["positions"]):
            if sym not in live:
                pos = self.st["positions"][sym]
                PaperBroker.reduce(self, sym, 1.0, pos["stop"], "exchange stop (reconciled)")
