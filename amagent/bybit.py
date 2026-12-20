"""Bybit USDT perpetuals (API v5): public market data, history for backtests, and a broker.

BybitPublicClient returns data in the same shapes as the Binance PublicClient, so the
scanner, scoring, risk and rescan code are exchange-independent.

Bybit specifics handled here:
  * open-interest history is public (hourly, about a year back); converted to USD value
  * closed (delisted) perps are listed with their delivery time, so backtests can include
    them like the Binance ones (status mapped to SETTLING / deliveryDate)
  * stock, ETF, commodity and forex perps (symbolType) are excluded
  * klines come newest first and are re-sorted oldest first

Request signing (Bybit v5, as implemented by CCXT): hex(HMAC-SHA256(secret,
timestamp + apiKey + recvWindow + (JSON body | query string))), headers X-BAPI-API-KEY,
X-BAPI-SIGN, X-BAPI-TIMESTAMP, X-BAPI-RECV-WINDOW. Demo trading uses the host
api-demo.bybit.com with API keys created in Bybit's Demo Trading mode.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.parse
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

from .binance_public import HttpError, http_json
from .broker import PaperBroker
from .state import StateStore

log = logging.getLogger(__name__)

PUBLIC = "https://api.bybit.com"
DEMO = "https://api-demo.bybit.com"
CATEGORY = "linear"
HOUR_MS = 3_600_000
INTERVAL = {"1m": "1", "5m": "5", "15m": "15", "1h": "60", "4h": "240", "1d": "D", "1w": "W"}
INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": HOUR_MS, "4h": 4 * HOUR_MS,
               "1d": 24 * HOUR_MS, "1w": 7 * 24 * HOUR_MS}
NON_CRYPTO = {"stock", "ETF", "commodity", "forex"}
RECV_WINDOW = "5000"
RATE_LIMITED = 10006


class BybitError(RuntimeError):
    pass


def _result(resp: Any) -> Any:
    if not isinstance(resp, dict) or resp.get("retCode") != 0:
        raise BybitError(f"Bybit error: {resp}")
    return resp.get("result")


def to_binance_kline(row: List[Any], interval_ms: int) -> List[Any]:
    """Bybit [start, o, h, l, c, volume, turnover] -> Binance-shaped kline."""
    ts = int(row[0])
    return [ts, row[1], row[2], row[3], row[4], row[5], ts + interval_ms - 1, row[6]]


def round_down(value: float, step: float) -> str:
    """Floor value to a multiple of step, formatted without float noise."""
    st = Decimal(repr(step))
    return str((Decimal(repr(value)) / st).to_integral_value(rounding=ROUND_DOWN) * st)


def sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


class BybitPublicClient:
    """Duck-types amagent.binance_public.PublicClient for Bybit USDT perpetuals."""

    def __init__(self, delay_seconds: float = 0.1, timeout_seconds: float = 15.0):
        self.delay = delay_seconds
        self.timeout = timeout_seconds
        self._last = 0.0

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """Public GET. Waits and retries when Bybit rate-limits (retCode 10006); any other
        error is raised as HttpError, which callers already treat as 'skip this symbol'."""
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        backoff = 1.0
        for attempt in range(6):
            wait = self.delay - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            try:
                resp = http_json(PUBLIC + path + query, timeout=self.timeout)
            finally:
                self._last = time.monotonic()
            code = resp.get("retCode") if isinstance(resp, dict) else None
            if code == 0:
                return resp.get("result")
            if code == RATE_LIMITED and attempt < 5:
                time.sleep(backoff)
                backoff *= 2
                continue
            raise HttpError(int(code) if isinstance(code, int) else 0, f"Bybit {path}: {resp}")
        raise HttpError(RATE_LIMITED, f"Bybit {path}: still rate-limited")

    def _instruments(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        cursor = ""
        for _ in range(50):
            params: Dict[str, Any] = {"category": CATEGORY, "limit": 1000}
            if status:
                params["status"] = status
            if cursor:
                params["cursor"] = cursor
            res = self._get("/v5/market/instruments-info", params)
            rows.extend(res.get("list") or [])
            cursor = res.get("nextPageCursor") or ""
            if not cursor:
                break
        return rows

    def futures_exchange_info(self) -> Dict[str, Any]:
        out = []
        for status in (None, "Closed"):
            for c in self._instruments(status):
                if c.get("contractType") != "LinearPerpetual" or c.get("symbolType") in NON_CRYPTO:
                    continue
                st = c.get("status")
                out.append({
                    "symbol": c["symbol"],
                    "contractType": "PERPETUAL",
                    "status": "TRADING" if st == "Trading" else "SETTLING" if st == "Closed" else st,
                    "quoteAsset": c.get("quoteCoin"),
                    "onboardDate": int(c["launchTime"]) if c.get("launchTime") else None,
                    "deliveryDate": int(c.get("deliveryTime") or 0),
                })
        return {"symbols": out}

    def _tickers_raw(self) -> List[Dict[str, Any]]:
        return self._get("/v5/market/tickers", {"category": CATEGORY}).get("list") or []

    def futures_tickers(self) -> List[Dict[str, Any]]:
        return [{"symbol": t["symbol"], "lastPrice": t["lastPrice"],
                 "priceChangePercent": str(float(t.get("price24hPcnt") or 0) * 100),
                 "quoteVolume": t.get("turnover24h") or "0"} for t in self._tickers_raw()]

    def futures_prices(self) -> Dict[str, float]:
        return {t["symbol"]: float(t["lastPrice"]) for t in self._tickers_raw()}

    def premium_index(self) -> List[Dict[str, Any]]:
        return [{"symbol": t["symbol"], "lastFundingRate": t.get("fundingRate") or "0",
                 "markPrice": t.get("markPrice")} for t in self._tickers_raw()]

    def spot_tickers(self) -> List[Dict[str, Any]]:
        rows = self._get("/v5/market/tickers", {"category": "spot"}).get("list") or []
        return [{"symbol": t["symbol"], "quoteVolume": t.get("turnover24h") or "0"} for t in rows]

    def open_interest_hist(self, symbol: str, period: str = "1h", limit: int = 49) -> List[Dict[str, Any]]:
        rows = self._get("/v5/market/open-interest", {
            "category": CATEGORY, "symbol": symbol, "intervalTime": "1h", "limit": min(limit, 200)}).get("list") or []
        rows = sorted(rows, key=lambda r: int(r["timestamp"]))
        if not rows:
            return []
        # OI comes in coins; value it at the latest price (only relative change is used)
        price = float(self.klines(symbol, "1h", 1)[-1][4])
        return [{"timestamp": int(r["timestamp"]),
                 "sumOpenInterestValue": str(float(r["openInterest"]) * price)} for r in rows]

    def klines(self, symbol: str, interval: str, limit: int) -> List[List[Any]]:
        rows = self._get("/v5/market/kline", {
            "category": CATEGORY, "symbol": symbol, "interval": INTERVAL[interval],
            "limit": min(limit, 1000)}).get("list") or []
        return [to_binance_kline(r, INTERVAL_MS[interval]) for r in sorted(rows, key=lambda r: int(r[0]))]


class BybitHistory:
    """Backtest history from Bybit (same interface as amagent.history.History).

    Errors propagate instead of truncating: a partial download is never cached."""

    def __init__(self, client: BybitPublicClient, cache_dir: Path):
        self.client = client
        self.cache = cache_dir
        self.cache.mkdir(parents=True, exist_ok=True)

    def _cached(self, name: str, fetch) -> Any:
        p = self.cache / name
        if p.exists():
            return json.loads(p.read_text())
        data = fetch()
        p.write_text(json.dumps(data))
        return data

    def klines_1h(self, symbol: str, start_ms: int, end_ms: int) -> List[List[Any]]:
        def fetch() -> List[List[Any]]:
            # Bybit returns the NEWEST `limit` candles inside [start, end], so page backwards
            rows: Dict[int, List[Any]] = {}
            cursor = end_ms - 1
            while cursor >= start_ms:
                batch = self.client._get("/v5/market/kline", {
                    "category": CATEGORY, "symbol": symbol, "interval": "60",
                    "start": start_ms, "end": cursor, "limit": 1000}).get("list") or []
                if not batch:
                    break
                for r in batch:
                    ts = int(r[0])
                    if start_ms <= ts < end_ms:
                        rows[ts] = to_binance_kline(r, HOUR_MS)
                earliest = min(int(r[0]) for r in batch)
                if earliest > cursor or len(batch) < 1000:
                    break
                cursor = earliest - 1
            return [rows[k] for k in sorted(rows)]
        return self._cached(f"by_k1h_{symbol}_{start_ms}_{end_ms}.json", fetch)

    def funding(self, symbol: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
        def fetch() -> List[Dict[str, Any]]:
            out: Dict[int, float] = {}
            cursor = end_ms
            while cursor > start_ms:
                batch = self.client._get("/v5/market/funding/history", {
                    "category": CATEGORY, "symbol": symbol, "startTime": start_ms,
                    "endTime": cursor, "limit": 200}).get("list") or []
                if not batch:
                    break
                for b in batch:
                    out[int(b["fundingRateTimestamp"])] = float(b["fundingRate"])
                earliest = min(int(b["fundingRateTimestamp"]) for b in batch)
                if earliest >= cursor or len(batch) < 200:
                    break
                cursor = earliest - 1
            return [{"t": t, "r": out[t]} for t in sorted(out) if start_ms <= t <= end_ms]
        return self._cached(f"by_fund_{symbol}_{start_ms}_{end_ms}.json", fetch)

    def open_interest(self, symbol: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
        def fetch() -> List[Dict[str, Any]]:
            coins: Dict[int, float] = {}
            cursor = end_ms
            while cursor > start_ms:
                batch = self.client._get("/v5/market/open-interest", {
                    "category": CATEGORY, "symbol": symbol, "intervalTime": "1h",
                    "startTime": start_ms, "endTime": cursor, "limit": 200}).get("list") or []
                if not batch:
                    break
                for b in batch:
                    coins[int(b["timestamp"])] = float(b["openInterest"])
                earliest = min(int(b["timestamp"]) for b in batch)
                if earliest >= cursor or len(batch) < 200:
                    break
                cursor = earliest - 1
            closes = {int(k[0]): float(k[4]) for k in self.klines_1h(symbol, start_ms, end_ms)}
            return [{"t": t, "v": coins[t] * closes[t]} for t in sorted(coins) if t in closes]
        return self._cached(f"by_oi_{symbol}_{start_ms}_{end_ms}.json", fetch)


def _saved_keys() -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        with open(os.path.expanduser("~/.amagent/bybit.env")) as fh:
            for line in fh:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    out[k] = v
    except OSError:
        pass
    return out


class BybitBroker(PaperBroker):
    """Signed Bybit USDT-perpetual orders (one-way mode, unified account).

    Demo trading unless demo=False AND AMAGENT_ALLOW_MAINNET=1. The stop loss is attached
    to the entry order itself (position-level, mark price), so a position never exists
    without an exchange-side stop, and it survives this process dying.
    """

    name = "bybit"

    def __init__(self, store: StateStore, demo: bool = True, taker_fee: float = 0.00055):
        super().__init__(store, taker_fee, 0.0)
        if not demo and os.environ.get("AMAGENT_ALLOW_MAINNET") != "1":
            raise RuntimeError("Bybit mainnet trading needs AMAGENT_ALLOW_MAINNET=1 in the environment")
        saved = _saved_keys()
        self.key = os.environ.get("BYBIT_API_KEY") or saved.get("BYBIT_API_KEY", "")
        self.secret = os.environ.get("BYBIT_API_SECRET") or saved.get("BYBIT_API_SECRET", "")
        if not (self.key and self.secret):
            raise RuntimeError("set BYBIT_API_KEY and BYBIT_API_SECRET (or run deploy/set-bybit.sh)")
        self.demo = demo
        self.testnet = demo  # for code that checks broker.testnet
        self.base = DEMO if demo else PUBLIC
        self._filters: Dict[str, Dict[str, float]] = {}
        self.sync_balance()

    # --- transport ---
    def _signed(self, method: str, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        params = params or {}
        ts = str(int(time.time() * 1000))
        if method == "GET":
            payload = urllib.parse.urlencode(params)
            url, body = self.base + path + ("?" + payload if payload else ""), None
        else:
            payload = json.dumps(params, separators=(",", ":"))
            url, body = self.base + path, payload.encode()
        headers = {"X-BAPI-API-KEY": self.key, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": RECV_WINDOW,
                   "X-BAPI-SIGN": sign(self.secret, ts + self.key + RECV_WINDOW + payload),
                   "Content-Type": "application/json"}
        return _result(http_json(url, method=method, headers=headers, data=body, retries=0))

    def sync_balance(self) -> None:
        if self.st["positions"]:
            return
        res = self._signed("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        for acct in res.get("list") or []:
            usdt = [c for c in acct.get("coin") or [] if c.get("coin") == "USDT"]
            equity = float(usdt[0].get("equity") or 0) if usdt else float(acct.get("totalEquity") or 0)
            self.st["balance"] = equity
            self.store.save()

    def exchange_positions(self) -> Dict[str, float]:
        res = self._signed("GET", "/v5/position/list", {"category": CATEGORY, "settleCoin": "USDT"})
        out: Dict[str, float] = {}
        for r in res.get("list") or []:
            size = float(r.get("size") or 0)
            if size > 0:
                out[r["symbol"]] = size if r.get("side") == "Buy" else -size
        return out

    def position_stop(self, symbol: str) -> Optional[float]:
        res = self._signed("GET", "/v5/position/list", {"category": CATEGORY, "symbol": symbol})
        for r in res.get("list") or []:
            if float(r.get("size") or 0) > 0:
                sl = float(r.get("stopLoss") or 0)
                return sl or None
        return None

    def reconcile(self) -> List[str]:
        live = self.exchange_positions()
        problems = []
        for sym, amt in live.items():
            pos = self.st["positions"].get(sym)
            if pos is None:
                problems.append(f"{sym}: open on Bybit ({amt}) but unknown to the agent")
                continue
            side_ok = (amt > 0) == (pos["direction"] == "LONG")
            if not side_ok or abs(abs(amt) - pos["qty"]) > max(pos["qty"] * 0.02, self.filters(sym)["step"]):
                problems.append(f"{sym}: Bybit {amt} vs agent {pos['direction']} {pos['qty']:.6g}")
        for sym in self.st["positions"]:
            if sym not in live:
                problems.append(f"{sym}: agent thinks it is open, Bybit has no position")
        return problems

    # --- contract rules ---
    def filters(self, symbol: str) -> Dict[str, float]:
        if symbol not in self._filters:
            res = _result(http_json(f"{PUBLIC}/v5/market/instruments-info?category={CATEGORY}&symbol={symbol}"))
            c = res["list"][0]
            lot, pf = c.get("lotSizeFilter") or {}, c.get("priceFilter") or {}
            self._filters[symbol] = {"step": float(lot.get("qtyStep") or 1), "min_qty": float(lot.get("minOrderQty") or 0),
                                     "tick": float(pf.get("tickSize") or 0.0001),
                                     "min_notional": float(lot.get("minNotionalValue") or 5)}
        return self._filters[symbol]

    def mark_price(self, symbol: str) -> float:
        res = _result(http_json(f"{PUBLIC}/v5/market/tickers?category={CATEGORY}&symbol={symbol}"))
        return float(res["list"][0]["markPrice"])

    def _px(self, symbol: str, price: float) -> str:
        return round_down(price, self.filters(symbol)["tick"])

    # --- orders ---
    def _market(self, symbol: str, side: str, qty: str, reduce_only: bool,
                stop: Optional[float] = None) -> Dict[str, float]:
        params: Dict[str, Any] = {"category": CATEGORY, "symbol": symbol, "side": side, "orderType": "Market",
                                  "qty": qty, "positionIdx": 0}
        if reduce_only:
            params["reduceOnly"] = True
        if stop is not None:
            params.update(stopLoss=self._px(symbol, stop), slTriggerBy="MarkPrice", tpslMode="Full")
        order_id = self._signed("POST", "/v5/order/create", params)["orderId"]
        for _ in range(10):  # market orders fill at once; poll briefly for the average price
            for path in ("/v5/order/realtime", "/v5/order/history"):
                rows = self._signed("GET", path, {"category": CATEGORY, "symbol": symbol,
                                                  "orderId": order_id}).get("list") or []
                if rows and float(rows[0].get("cumExecQty") or 0) > 0 and rows[0].get("orderStatus") in (
                        "Filled", "PartiallyFilledCanceled"):
                    return {"price": float(rows[0].get("avgPrice") or 0), "qty": float(rows[0]["cumExecQty"])}
            time.sleep(0.5)
        raise BybitError(f"order {order_id} on {symbol} did not report a fill")

    def _set_stop(self, symbol: str, stop: float) -> None:
        self._signed("POST", "/v5/position/trading-stop", {
            "category": CATEGORY, "symbol": symbol, "positionIdx": 0, "tpslMode": "Full",
            "stopLoss": self._px(symbol, stop), "slTriggerBy": "MarkPrice"})

    def open_orders(self, symbol: str) -> List[Dict[str, Any]]:
        """The position's stop, shaped like a Binance STOP_MARKET order (for the smoke test)."""
        sl = self.position_stop(symbol)
        return [{"type": "STOP_MARKET", "stopPrice": sl}] if sl else []

    def open(self, symbol: str, direction: str, qty: float, price: float, leverage: int,
             stop: float, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            self._signed("POST", "/v5/position/set-leverage", {
                "category": CATEGORY, "symbol": symbol, "buyLeverage": str(leverage), "sellLeverage": str(leverage)})
        except BybitError as exc:
            if "110043" not in str(exc):  # 110043 = leverage not modified (already set)
                raise
        fill = self._market(symbol, "Buy" if direction == "LONG" else "Sell",
                            round_down(qty, self.filters(symbol)["step"]), reduce_only=False, stop=stop)
        pos = self._record_open(symbol, direction, fill["qty"] or qty, fill["price"] or price, leverage, stop, meta)
        if self.position_stop(symbol) is None:  # attached stop missing: set it, or get out
            try:
                self._set_stop(symbol, stop)
            except Exception:
                self.reduce(symbol, 1.0, pos["entry"], "stop placement failed")
                raise
        return pos

    def reduce(self, symbol: str, fraction: float, price: float, reason: str) -> float:
        pos = self.st["positions"][symbol]
        qty = pos["qty"] if fraction >= 1.0 else pos["qty"] * fraction
        q = round_down(qty, self.filters(symbol)["step"])
        if float(q) <= 0:
            return 0.0
        fill = self._market(symbol, "Sell" if pos["direction"] == "LONG" else "Buy", q, reduce_only=True)
        frac = 1.0 if fraction >= 1.0 else min(float(q) / pos["qty"], 1.0)
        return self._record_reduce(symbol, frac, fill["price"] or price, reason)

    def update_stop(self, symbol: str, stop: float) -> None:
        self._set_stop(symbol, stop)
        PaperBroker.update_stop(self, symbol, stop)

    def exit_price(self, symbol: str, since_ms: int) -> Optional[float]:
        """Actual average exit price of the latest close of `symbol` after since_ms (Bybit's
        closed-P&L record), or None if Bybit has no such record yet."""
        res = self._signed("GET", "/v5/position/closed-pnl", {"category": CATEGORY, "symbol": symbol, "limit": 10})
        rows = [r for r in res.get("list") or [] if int(r.get("updatedTime") or 0) >= since_ms]
        if not rows:
            return None
        latest = max(rows, key=lambda r: int(r["updatedTime"]))
        return float(latest["avgExitPrice"]) or None

    def check_stops(self, prices: Dict[str, float]) -> None:
        live = self.exchange_positions()
        for sym in list(self.st["positions"]):
            if sym not in live:
                pos = self.st["positions"][sym]
                fill = None
                try:
                    opened = datetime.fromisoformat(pos["opened"]) if pos.get("opened") else None
                    fill = self.exit_price(sym, int(opened.timestamp() * 1000) if opened else 0)
                except Exception as exc:  # fall back to the stop price, but say so
                    log.warning("%s: could not read the exit price from Bybit: %s", sym, exc)
                self._record_reduce(sym, 1.0, fill or pos["stop"],
                                    "exchange stop" if fill else "exchange stop (stop price, fill unknown)")

    def apply_funding(self, rates: Dict[str, float], prices: Dict[str, float]) -> None:
        pass  # Bybit settles funding into the account
