"""Bitget USDT-M futures: public market data, history for backtests, and a broker.

BitgetPublicClient returns data in the same shapes as the Binance PublicClient, so the
scanner, scoring, risk and rescan code are exchange-independent.

Differences from Binance handled here:
  * open-interest history is not public: we record a snapshot of every contract's open
    interest on each ticker fetch (data/bitget_oi.json) and serve hourly history from it,
    so the OI signal starts working after ~48h of running
  * daily/weekly candles use Bitget's UTC-aligned granularities (1Dutc / 1Wutc)
  * Bitget lists no delisted contracts, so Bitget backtests carry survivorship bias
  * stock/ETF/commodity perps (isRwa=YES, about half of Bitget's list) are excluded

Request signing (from Bitget's official SDK): base64(HMAC-SHA256(secret,
timestamp + METHOD + path[?sorted raw query] + body)), headers ACCESS-KEY / ACCESS-SIGN /
ACCESS-TIMESTAMP / ACCESS-PASSPHRASE. Demo trading adds the header PAPTRADING: 1 and needs
API keys created in Bitget's demo mode.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

from .binance_public import HttpError, http_json
from .broker import PaperBroker
from .state import StateStore

log = logging.getLogger(__name__)

BASE = "https://api.bitget.com"
PRODUCT = "USDT-FUTURES"
HOUR_MS = 3_600_000
GRANULARITY = {"1m": "1m", "5m": "5m", "15m": "15m", "1h": "1H", "4h": "4H",
               "1d": "1Dutc", "1w": "1Wutc"}
INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": HOUR_MS, "4h": 4 * HOUR_MS,
               "1d": 24 * HOUR_MS, "1w": 7 * 24 * HOUR_MS}


class BitgetError(RuntimeError):
    pass


def _data(resp: Any) -> Any:
    if not isinstance(resp, dict) or resp.get("code") != "00000":
        raise BitgetError(f"Bitget error: {resp}")
    return resp.get("data")


def to_binance_kline(row: List[Any], interval_ms: int) -> List[Any]:
    """Bitget [ts, o, h, l, c, baseVol, quoteVol] -> Binance-shaped kline."""
    ts = int(row[0])
    return [ts, row[1], row[2], row[3], row[4], row[5], ts + interval_ms - 1, row[6]]


def round_down(value: float, step: float) -> str:
    """Floor value to a multiple of step, formatted without float noise."""
    from decimal import Decimal, ROUND_DOWN
    st = Decimal(repr(step))
    return str((Decimal(repr(value)) / st).to_integral_value(rounding=ROUND_DOWN) * st)


def sign(secret: str, prehash: str) -> str:
    return base64.b64encode(hmac.new(secret.encode(), prehash.encode(), hashlib.sha256).digest()).decode()


class OISnapshots:
    """Open-interest value history recorded locally (Bitget has no public OI history)."""

    def __init__(self, path: Path, keep_hours: int = 96):
        self.path = path
        self.keep_ms = keep_hours * HOUR_MS
        self._data: Optional[Dict[str, List[List[float]]]] = None

    def _load(self) -> Dict[str, List[List[float]]]:
        if self._data is None:
            try:
                self._data = json.loads(self.path.read_text())
            except (OSError, ValueError):
                self._data = {}
        return self._data

    def record(self, values: Dict[str, float], now_ms: Optional[int] = None) -> None:
        now_ms = now_ms or int(time.time() * 1000)
        data = self._load()
        for sym, v in values.items():
            rows = [r for r in data.get(sym, []) if now_ms - r[0] <= self.keep_ms]
            rows.append([now_ms, v])
            data[sym] = rows
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.path)

    def hourly(self, symbol: str, limit: int) -> List[Dict[str, Any]]:
        """Latest snapshot per hour, oldest first, in Binance openInterestHist shape."""
        buckets: Dict[int, List[float]] = {}
        for ts, v in self._load().get(symbol, []):
            buckets[int(ts) // HOUR_MS] = [ts, v]
        rows = [buckets[k] for k in sorted(buckets)][-limit:]
        return [{"timestamp": int(ts), "sumOpenInterestValue": str(v)} for ts, v in rows]


class BitgetPublicClient:
    """Duck-types amagent.binance_public.PublicClient for Bitget USDT-M futures."""

    def __init__(self, delay_seconds: float = 0.12, timeout_seconds: float = 15.0,
                 oi_path: Optional[Path] = None):
        self.delay = delay_seconds
        self.timeout = timeout_seconds
        self._last = 0.0
        self.oi = OISnapshots(oi_path) if oi_path else None

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        try:
            return _data(http_json(BASE + path + query, timeout=self.timeout))
        finally:
            self._last = time.monotonic()

    def futures_exchange_info(self) -> Dict[str, Any]:
        rows = self._get("/api/v2/mix/market/contracts", {"productType": PRODUCT})
        out = []
        for c in rows:
            out.append({
                "symbol": c["symbol"],
                "contractType": "PERPETUAL" if c.get("symbolType") == "perpetual" else c.get("symbolType"),
                # isRwa=YES marks stock/ETF/commodity perps: not part of this crypto strategy
                "status": ("RWA" if c.get("isRwa") == "YES" else
                           "TRADING" if c.get("symbolStatus") == "normal" else c.get("symbolStatus")),
                "quoteAsset": c.get("quoteCoin"),
                "onboardDate": int(c["launchTime"]) if c.get("launchTime") else None,
            })
        return {"symbols": out}

    def _tickers_raw(self) -> List[Dict[str, Any]]:
        return self._get("/api/v2/mix/market/tickers", {"productType": PRODUCT})

    def futures_tickers(self) -> List[Dict[str, Any]]:
        raw = self._tickers_raw()
        if self.oi is not None:
            self.oi.record({t["symbol"]: float(t.get("holdingAmount") or 0) * float(t.get("lastPr") or 0)
                            for t in raw if t.get("holdingAmount")})
        return [{"symbol": t["symbol"], "lastPrice": t["lastPr"],
                 "priceChangePercent": str(float(t.get("change24h") or 0) * 100),
                 "quoteVolume": t.get("quoteVolume") or t.get("usdtVolume") or "0"} for t in raw]

    def futures_prices(self) -> Dict[str, float]:
        return {t["symbol"]: float(t["lastPr"]) for t in self._tickers_raw()}

    def premium_index(self) -> List[Dict[str, Any]]:
        return [{"symbol": t["symbol"], "lastFundingRate": t.get("fundingRate") or "0",
                 "markPrice": t.get("markPrice")} for t in self._tickers_raw()]

    def spot_tickers(self) -> List[Dict[str, Any]]:
        rows = self._get("/api/v2/spot/market/tickers")
        return [{"symbol": t["symbol"], "quoteVolume": t.get("quoteVolume") or "0"} for t in rows]

    def open_interest_hist(self, symbol: str, period: str = "1h", limit: int = 49) -> List[Dict[str, Any]]:
        return self.oi.hourly(symbol, limit) if self.oi is not None else []

    def klines(self, symbol: str, interval: str, limit: int) -> List[List[Any]]:
        rows = self._get("/api/v2/mix/market/candles", {
            "symbol": symbol, "productType": PRODUCT, "granularity": GRANULARITY[interval],
            "limit": min(limit, 1000)})
        return [to_binance_kline(r, INTERVAL_MS[interval]) for r in rows]


class BitgetHistory:
    """Backtest history from Bitget (same interface as amagent.history.History)."""

    def __init__(self, client: BitgetPublicClient, cache_dir: Path):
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
            rows: Dict[int, List[Any]] = {}
            cursor = end_ms
            while cursor > start_ms:
                try:
                    batch = self.client._get("/api/v2/mix/market/history-candles", {
                        "symbol": symbol, "productType": PRODUCT, "granularity": "1H",
                        "endTime": cursor, "limit": 200})
                except (HttpError, BitgetError) as exc:
                    log.debug("history candles %s: %s", symbol, exc)
                    break
                if not batch:
                    break
                for r in batch:
                    ts = int(r[0])
                    if start_ms <= ts < end_ms:
                        rows[ts] = to_binance_kline(r, HOUR_MS)
                earliest = min(int(r[0]) for r in batch)
                if earliest >= cursor:
                    break
                cursor = earliest
            return [rows[k] for k in sorted(rows)]
        return self._cached(f"bg_k1h_{symbol}_{start_ms}_{end_ms}.json", fetch)

    def funding(self, symbol: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
        def fetch() -> List[Dict[str, Any]]:
            out: Dict[int, float] = {}
            for page in range(1, 50):
                try:
                    batch = self.client._get("/api/v2/mix/market/history-fund-rate", {
                        "symbol": symbol, "productType": PRODUCT, "pageSize": 100, "pageNo": page})
                except (HttpError, BitgetError):
                    break
                if not batch:
                    break
                for b in batch:
                    t = int(b["fundingTime"])
                    if start_ms <= t <= end_ms:
                        out[t] = float(b["fundingRate"])
                if min(int(b["fundingTime"]) for b in batch) < start_ms:
                    break
            return [{"t": t, "r": out[t]} for t in sorted(out)]
        return self._cached(f"bg_fund_{symbol}_{start_ms}_{end_ms}.json", fetch)

    def open_interest(self, symbol: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
        return []  # not available publicly on Bitget


def _saved_keys() -> Dict[str, str]:
    path = os.path.expanduser("~/.amagent/bitget.env")
    out: Dict[str, str] = {}
    try:
        with open(path) as fh:
            for line in fh:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    out[k] = v
    except OSError:
        pass
    return out


class BitgetBroker(PaperBroker):
    """Signed Bitget USDT-M futures orders (one-way mode, cross margin).

    Demo trading unless demo=False AND AMAGENT_ALLOW_MAINNET=1. Each position gets an
    exchange-side position stop loss (planType pos_loss on mark price) right after entry,
    so stops survive this process dying.
    """

    name = "bitget"

    def __init__(self, store: StateStore, demo: bool = True, taker_fee: float = 0.0006):
        super().__init__(store, taker_fee, 0.0)
        if not demo and os.environ.get("AMAGENT_ALLOW_MAINNET") != "1":
            raise RuntimeError("Bitget mainnet trading needs AMAGENT_ALLOW_MAINNET=1 in the environment")
        saved = _saved_keys()
        self.key = os.environ.get("BITGET_API_KEY") or saved.get("BITGET_API_KEY", "")
        self.secret = os.environ.get("BITGET_API_SECRET") or saved.get("BITGET_API_SECRET", "")
        self.passphrase = os.environ.get("BITGET_API_PASSPHRASE") or saved.get("BITGET_API_PASSPHRASE", "")
        if not (self.key and self.secret and self.passphrase):
            raise RuntimeError("set BITGET_API_KEY, BITGET_API_SECRET and BITGET_API_PASSPHRASE "
                               "(or run deploy/set-bitget.sh)")
        self.demo = demo
        self.testnet = demo  # for code that checks broker.testnet
        self._filters: Dict[str, Dict[str, float]] = {}
        self._mode_set = False
        self.sync_balance()

    # --- transport ---
    def _signed(self, method: str, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        params = params or {}
        ts = str(int(time.time() * 1000))
        body = ""
        request_path = path
        if method == "GET" and params:
            request_path += "?" + "&".join(f"{k}={params[k]}" for k in sorted(params))
        elif method == "POST":
            body = json.dumps(params, separators=(",", ":"))
        prehash = ts + method + request_path + body
        headers = {"ACCESS-KEY": self.key, "ACCESS-SIGN": sign(self.secret, prehash), "ACCESS-TIMESTAMP": ts,
                   "ACCESS-PASSPHRASE": self.passphrase, "Content-Type": "application/json",
                   "locale": "en-US"}
        if self.demo:
            headers["PAPTRADING"] = "1"
        resp = http_json(BASE + request_path, method=method, headers=headers,
                         data=body.encode() if body else None, retries=0)
        return _data(resp)

    def _ensure_one_way(self) -> None:
        if self._mode_set:
            return
        self._mode_set = True
        try:
            self._signed("POST", "/api/v2/mix/account/set-position-mode",
                         {"productType": PRODUCT, "posMode": "one_way_mode"})
        except Exception as exc:  # fails harmlessly if positions are open or already set
            log.info("position mode not changed: %s", exc)

    def sync_balance(self) -> None:
        if self.st["positions"]:
            return
        for row in self._signed("GET", "/api/v2/mix/account/accounts", {"productType": PRODUCT}):
            if row.get("marginCoin") == "USDT":
                self.st["balance"] = float(row.get("accountEquity") or row.get("usdtEquity") or 0)
                self.store.save()

    def exchange_positions(self) -> Dict[str, float]:
        rows = self._signed("GET", "/api/v2/mix/position/all-position",
                            {"productType": PRODUCT, "marginCoin": "USDT"}) or []
        out: Dict[str, float] = {}
        for r in rows:
            size = float(r.get("total") or 0)
            if size > 0:
                out[r["symbol"]] = size if r.get("holdSide") == "long" else -size
        return out

    def reconcile(self) -> List[str]:
        live = self.exchange_positions()
        problems = []
        for sym, amt in live.items():
            pos = self.st["positions"].get(sym)
            if pos is None:
                problems.append(f"{sym}: open on Bitget ({amt}) but unknown to the agent")
                continue
            side_ok = (amt > 0) == (pos["direction"] == "LONG")
            if not side_ok or abs(abs(amt) - pos["qty"]) > max(pos["qty"] * 0.02, self.step(sym)):
                problems.append(f"{sym}: Bitget {amt} vs agent {pos['direction']} {pos['qty']:.6g}")
        for sym in self.st["positions"]:
            if sym not in live:
                problems.append(f"{sym}: agent thinks it is open, Bitget has no position")
        return problems

    # --- contract rules ---
    def _load_filters(self) -> None:
        rows = _data(http_json(f"{BASE}/api/v2/mix/market/contracts?productType={PRODUCT}"))
        for c in rows:
            price_place = int(c.get("pricePlace") or 0)
            self._filters[c["symbol"]] = {
                "step": float(c.get("sizeMultiplier") or 1),
                "min_qty": float(c.get("minTradeNum") or 0),
                "tick": float(c.get("priceEndStep") or 1) * 10 ** -price_place,
                "min_notional": float(c.get("minTradeUSDT") or 5),
            }

    def filters(self, symbol: str) -> Dict[str, float]:
        if not self._filters:
            self._load_filters()
        return self._filters[symbol]

    def step(self, symbol: str) -> float:
        return self.filters(symbol)["step"]

    def _round(self, symbol: str, value: float, kind: str) -> str:
        return round_down(value, self.filters(symbol)[kind])

    # --- orders ---
    def _market(self, symbol: str, side: str, size: str, reduce_only: bool) -> Dict[str, float]:
        params = {"symbol": symbol, "productType": PRODUCT, "marginMode": "crossed",
                  "marginCoin": "USDT", "size": size, "side": side, "orderType": "market"}
        if reduce_only:
            params["reduceOnly"] = "YES"
        order_id = self._signed("POST", "/api/v2/mix/order/place-order", params)["orderId"]
        for _ in range(10):  # market orders fill at once; poll briefly for the average price
            d = self._signed("GET", "/api/v2/mix/order/detail",
                             {"symbol": symbol, "productType": PRODUCT, "orderId": order_id})
            if d.get("state") == "filled" or float(d.get("baseVolume") or 0) > 0:
                return {"price": float(d.get("priceAvg") or 0), "qty": float(d.get("baseVolume") or 0)}
            time.sleep(0.5)
        raise BitgetError(f"order {order_id} on {symbol} did not report a fill")

    def _place_stop(self, pos: Dict[str, Any]) -> None:
        res = self._signed("POST", "/api/v2/mix/order/place-tpsl-order", {
            "marginCoin": "USDT", "productType": PRODUCT, "symbol": pos["symbol"],
            "planType": "pos_loss", "triggerPrice": self._round(pos["symbol"], pos["stop"], "tick"),
            "triggerType": "mark_price",
            # one-way mode: holdSide names the position's side
            "holdSide": "buy" if pos["direction"] == "LONG" else "sell"})
        pos["stop_order_id"] = res.get("orderId")

    def _cancel_stop(self, pos: Dict[str, Any]) -> None:
        oid = pos.get("stop_order_id")
        if not oid:
            return
        base = {"symbol": pos["symbol"], "productType": PRODUCT, "marginCoin": "USDT",
                "orderIdList": [{"orderId": oid}]}
        # the endpoint defaults to normal_plan, so name the stop's type; profit_loss is the group name
        try:
            self._signed("POST", "/api/v2/mix/order/cancel-plan-order", dict(base, planType="pos_loss"))
        except (HttpError, BitgetError):
            self._signed("POST", "/api/v2/mix/order/cancel-plan-order", dict(base, planType="profit_loss"))
        pos["stop_order_id"] = None

    def mark_price(self, symbol: str) -> float:
        rows = _data(http_json(f"{BASE}/api/v2/mix/market/ticker?symbol={symbol}&productType={PRODUCT}"))
        return float(rows[0]["markPrice"])

    def open_orders(self, symbol: str) -> List[Dict[str, Any]]:
        d = self._signed("GET", "/api/v2/mix/order/orders-plan-pending",
                         {"productType": PRODUCT, "symbol": symbol, "planType": "profit_loss"}) or {}
        return [dict(o, type="STOP_MARKET", stopPrice=o.get("triggerPrice"))
                for o in (d.get("entrustedList") or [])]

    def open(self, symbol: str, direction: str, qty: float, price: float, leverage: int,
             stop: float, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._signed("POST", "/api/v2/mix/account/set-leverage", {
            "symbol": symbol, "productType": PRODUCT, "marginCoin": "USDT", "leverage": str(leverage)})
        self._ensure_one_way()
        fill = self._market(symbol, "buy" if direction == "LONG" else "sell",
                            self._round(symbol, qty, "step"), reduce_only=False)
        pos = self._record_open(symbol, direction, fill["qty"] or qty, fill["price"] or price,
                                leverage, stop, meta)
        try:
            self._place_stop(pos)
        except Exception:
            self.reduce(symbol, 1.0, pos["entry"], "stop placement failed")
            raise
        return pos

    def reduce(self, symbol: str, fraction: float, price: float, reason: str) -> float:
        pos = self.st["positions"][symbol]
        qty = pos["qty"] if fraction >= 1.0 else pos["qty"] * fraction
        q = self._round(symbol, qty, "step")
        if float(q) <= 0:
            return 0.0
        fill = self._market(symbol, "sell" if pos["direction"] == "LONG" else "buy", q, reduce_only=True)
        frac = 1.0 if fraction >= 1.0 else min(float(q) / pos["qty"], 1.0)
        if frac >= 1.0:
            try:
                self._cancel_stop(pos)
            except Exception as exc:  # position is flat; a leftover pos_loss order cannot fire
                log.warning("could not cancel stop for %s: %s", symbol, exc)
        return self._record_reduce(symbol, frac, fill["price"] or price, reason)

    def update_stop(self, symbol: str, stop: float) -> None:
        pos = self.st["positions"][symbol]
        self._cancel_stop(pos)
        PaperBroker.update_stop(self, symbol, stop)
        self._place_stop(pos)

    def check_stops(self, prices: Dict[str, float]) -> None:
        live = self.exchange_positions()
        for sym in list(self.st["positions"]):
            if sym not in live:
                pos = self.st["positions"][sym]
                self._record_reduce(sym, 1.0, pos["stop"], "exchange stop (reconciled)")

    def apply_funding(self, rates: Dict[str, float], prices: Dict[str, float]) -> None:
        pass  # Bitget settles funding into the account
