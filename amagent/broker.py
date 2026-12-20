"""Brokers: a paper broker (default) and a USDT-M futures broker (testnet by default).

Both keep the same position records in the state store, so the rescan logic is identical.
Position record: symbol, direction, qty, entry, leverage, stop, opened, peak_roe, best_price.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import time
import urllib.parse
from typing import Any, Dict, List, Optional

from .binance_public import http_json
from .state import StateStore


def _pnl(direction: str, entry: float, exit_price: float, qty: float) -> float:
    return (exit_price - entry) * qty if direction == "LONG" else (entry - exit_price) * qty


class PaperBroker:
    """Simulated fills at the last price, with taker fees, slippage and funding payments."""

    name = "paper"

    def __init__(self, store: StateStore, taker_fee: float = 0.0005, slippage_bps: float = 0.0):
        self.store = store
        self.fee = taker_fee
        self.slip = slippage_bps / 10_000

    @property
    def st(self) -> Dict[str, Any]:
        return self.store.data

    def equity(self, prices: Dict[str, float]) -> float:
        eq = self.st["balance"]
        for p in self.st["positions"].values():
            eq += _pnl(p["direction"], p["entry"], prices.get(p["symbol"], p["entry"]), p["qty"])
        return eq

    def _fill(self, price: float, buying: bool) -> float:
        return price * (1 + self.slip) if buying else price * (1 - self.slip)

    # --- bookkeeping shared by every broker ---
    def _record_open(self, symbol: str, direction: str, qty: float, fill: float, leverage: int,
                     stop: float, meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        open_fee = qty * fill * self.fee
        self.st["balance"] -= open_fee
        pos = {"symbol": symbol, "direction": direction, "qty": qty, "initial_qty": qty,
               "entry": fill, "leverage": leverage, "stop": stop, "opened": self.store.now().isoformat(),
               "peak_roe": 0.0, "best_price": fill, "realized": -open_fee, "funding": 0.0,
               "fees": open_fee,
               "meta": meta or {}}
        self.st["positions"][symbol] = pos
        self.st["total_trades"] = self.st.get("total_trades", 0) + 1
        self.st["trades_today"] = self.st.get("trades_today", 0) + 1
        self.store.log("open", symbol=symbol, direction=direction, qty=qty, price=fill,
                       leverage=leverage, stop=stop)
        return pos

    def _record_reduce(self, symbol: str, fraction: float, fill: float, reason: str) -> float:
        pos = self.st["positions"][symbol]
        qty = pos["qty"] * min(max(fraction, 0.0), 1.0)
        fee = qty * fill * self.fee
        pnl = _pnl(pos["direction"], pos["entry"], fill, qty) - fee
        pos["fees"] = pos.get("fees", 0.0) + fee
        self.st["balance"] += pnl
        pos["qty"] -= qty
        pos["realized"] += pnl
        self.store.log("reduce", symbol=symbol, qty=qty, price=fill, pnl=round(pnl, 4), reason=reason)
        if pos["qty"] <= pos["initial_qty"] * 1e-6:
            self._finish(symbol, fill, reason)
        return pnl

    def _finish(self, symbol: str, price: float, reason: str) -> None:
        pos = self.st["positions"].pop(symbol)
        pos.update(closed=self.store.now().isoformat(), exit=price, close_reason=reason)
        self.st["closed"].append(pos)
        self.store.log("closed", symbol=symbol, direction=pos["direction"],
                       realized=round(pos["realized"], 4), reason=reason)

    # --- broker interface ---
    def open(self, symbol: str, direction: str, qty: float, price: float, leverage: int,
             stop: float, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._record_open(symbol, direction, qty, self._fill(price, direction == "LONG"),
                                 leverage, stop, meta)

    def reduce(self, symbol: str, fraction: float, price: float, reason: str) -> float:
        selling = self.st["positions"][symbol]["direction"] == "LONG"
        return self._record_reduce(symbol, fraction, self._fill(price, not selling), reason)

    def close(self, symbol: str, price: float, reason: str) -> float:
        return self.reduce(symbol, 1.0, price, reason)

    def update_stop(self, symbol: str, stop: float) -> None:
        self.st["positions"][symbol]["stop"] = stop
        self.store.log("stop", symbol=symbol, stop=stop)

    def stop_hit(self, pos: Dict[str, Any], low: float, high: float) -> bool:
        return low <= pos["stop"] if pos["direction"] == "LONG" else high >= pos["stop"]

    def check_stops(self, prices: Dict[str, float]) -> None:
        for sym, pos in list(self.st["positions"].items()):
            price = prices.get(sym)
            if price is not None and self.stop_hit(pos, price, price):
                # a gap through the stop fills at the worse of stop and market
                worse = min(price, pos["stop"]) if pos["direction"] == "LONG" else max(price, pos["stop"])
                self.close(sym, worse, "stop hit")

    def apply_funding(self, rates: Dict[str, float], prices: Dict[str, float]) -> None:
        """Longs pay shorts when the rate is positive (and vice versa)."""
        for sym, pos in self.st["positions"].items():
            rate = rates.get(sym)
            if rate is None:
                continue
            notional = pos["qty"] * prices.get(sym, pos["entry"])
            payment = -rate * notional if pos["direction"] == "LONG" else rate * notional
            self.st["balance"] += payment
            pos["realized"] += payment
            pos["funding"] = pos.get("funding", 0.0) + payment
            self.store.log("funding", symbol=sym, rate=rate, payment=round(payment, 4))

    def close_all(self, prices: Dict[str, float], reason: str) -> None:
        for sym in list(self.st["positions"]):
            self.close(sym, prices.get(sym, self.st["positions"][sym]["entry"]), reason)

    def reconcile(self) -> List[str]:
        return []


class FuturesBroker(PaperBroker):
    """Signed USDT-M futures orders. Testnet unless `testnet=False` AND AMAGENT_ALLOW_MAINNET=1.

    Stops are placed on the exchange as STOP_MARKET closePosition orders at entry,
    so they survive this process dying. Local bookkeeping uses the real fill prices.
    """

    name = "futures"

    def __init__(self, store: StateStore, testnet: bool = True, taker_fee: float = 0.0005):
        super().__init__(store, taker_fee, 0.0)
        if not testnet and os.environ.get("AMAGENT_ALLOW_MAINNET") != "1":
            raise RuntimeError("mainnet trading needs AMAGENT_ALLOW_MAINNET=1 in the environment")
        self.testnet = testnet
        self.base = "https://testnet.binancefuture.com" if testnet else "https://fapi.binance.com"
        self.key = os.environ.get("BINANCE_API_KEY", "")
        self.secret = os.environ.get("BINANCE_API_SECRET", "")
        if not self.key or not self.secret:
            raise RuntimeError("set BINANCE_API_KEY and BINANCE_API_SECRET")
        self._filters: Dict[str, Dict[str, float]] = {}
        self.sync_balance()

    # --- transport ---
    def _signed(self, method: str, path: str, params: Dict[str, Any]) -> Any:
        params = dict(params, timestamp=int(time.time() * 1000), recvWindow=5000)
        query = urllib.parse.urlencode(params)
        sig = hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        url = f"{self.base}{path}?{query}&signature={sig}"
        return http_json(url, method=method, headers={"X-MBX-APIKEY": self.key}, retries=0)

    def sync_balance(self) -> None:
        """Adopt the exchange USDT wallet balance when we hold nothing locally."""
        if self.st["positions"]:
            return
        for row in self._signed("GET", "/fapi/v2/balance", {}):
            if row["asset"] == "USDT":
                self.st["balance"] = float(row["balance"])
                self.store.save()

    def exchange_positions(self) -> Dict[str, float]:
        risk = self._signed("GET", "/fapi/v2/positionRisk", {})
        return {r["symbol"]: float(r["positionAmt"]) for r in risk if abs(float(r["positionAmt"])) > 0}

    def reconcile(self) -> List[str]:
        """Differences between exchange positions and local records (empty list = consistent)."""
        live = self.exchange_positions()
        problems = []
        for sym, amt in live.items():
            pos = self.st["positions"].get(sym)
            if pos is None:
                problems.append(f"{sym}: open on exchange ({amt}) but unknown to the agent")
                continue
            side_ok = (amt > 0) == (pos["direction"] == "LONG")
            if not side_ok or abs(abs(amt) - pos["qty"]) > max(pos["qty"] * 0.02, self.step(sym)):
                problems.append(f"{sym}: exchange {amt} vs agent {pos['direction']} {pos['qty']:.6g}")
        for sym in self.st["positions"]:
            if sym not in live:
                problems.append(f"{sym}: agent thinks it is open, exchange has no position")
        return problems

    def _load_filters(self) -> None:
        info = http_json(self.base + "/fapi/v1/exchangeInfo")
        for s in info["symbols"]:
            f = {x["filterType"]: x for x in s["filters"]}
            self._filters[s["symbol"]] = {
                "step": float(f["LOT_SIZE"]["stepSize"]),
                "min_qty": float(f["LOT_SIZE"]["minQty"]),
                "tick": float(f["PRICE_FILTER"]["tickSize"]),
                "min_notional": float(f.get("MIN_NOTIONAL", {}).get("notional", 0) or 0),
            }

    def filters(self, symbol: str) -> Dict[str, float]:
        if not self._filters:
            self._load_filters()
        return self._filters[symbol]

    def step(self, symbol: str) -> float:
        return self.filters(symbol)["step"]

    def _round(self, symbol: str, value: float, kind: str) -> str:
        step = self.filters(symbol)[kind]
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

    def mark_price(self, symbol: str) -> float:
        return float(self._signed("GET", "/fapi/v2/positionRisk", {"symbol": symbol})[0]["markPrice"])

    def open_orders(self, symbol: str) -> List[Dict[str, Any]]:
        return self._signed("GET", "/fapi/v1/openOrders", {"symbol": symbol})

    # --- broker interface ---
    def open(self, symbol: str, direction: str, qty: float, price: float, leverage: int,
             stop: float, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._signed("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage})
        order = self._signed("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": self._side(direction, False), "type": "MARKET",
            "quantity": self._round(symbol, qty, "step"), "newOrderRespType": "RESULT"})
        fill = float(order.get("avgPrice") or price)
        filled = float(order.get("executedQty") or qty)
        pos = self._record_open(symbol, direction, filled, fill, leverage, stop, meta)
        try:
            self._place_stop(pos)
        except Exception:
            # never leave a naked position: undo it if the stop cannot be placed
            self.reduce(symbol, 1.0, fill, "stop placement failed")
            raise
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
        frac = 1.0 if fraction >= 1.0 else min(float(q) / pos["qty"], 1.0)
        if frac >= 1.0:
            self._signed("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol})
        return self._record_reduce(symbol, frac, fill, reason)

    def update_stop(self, symbol: str, stop: float) -> None:
        self._signed("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol})
        PaperBroker.update_stop(self, symbol, stop)
        self._place_stop(self.st["positions"][symbol])

    def check_stops(self, prices: Dict[str, float]) -> None:
        """Exchange stops close positions; mirror any that have gone."""
        live = self.exchange_positions()
        for sym in list(self.st["positions"]):
            if sym not in live:
                pos = self.st["positions"][sym]
                self._record_reduce(sym, 1.0, pos["stop"], "exchange stop (reconciled)")

    def apply_funding(self, rates: Dict[str, float], prices: Dict[str, float]) -> None:
        pass  # the exchange settles funding into the wallet
