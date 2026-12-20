"""Historical data for backtests: hourly klines, funding history, open-interest history.

Everything is cached under data/history/ as JSON, keyed by symbol and window, so a
re-run with the same window makes no network calls.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from .binance_public import HttpError, PublicClient

log = logging.getLogger(__name__)
HOUR_MS = 3_600_000


class History:
    def __init__(self, client: PublicClient, cache_dir: Path):
        self.client = client
        self.cache = cache_dir
        self.cache.mkdir(parents=True, exist_ok=True)

    def _cached(self, name: str) -> Optional[Any]:
        p = self.cache / name
        return json.loads(p.read_text()) if p.exists() else None

    def _store(self, name: str, data: Any) -> Any:
        (self.cache / name).write_text(json.dumps(data))
        return data

    def klines_1h(self, symbol: str, start_ms: int, end_ms: int) -> List[List[Any]]:
        """Closed 1h candles with open time in [start_ms, end_ms)."""
        name = f"k1h_{symbol}_{start_ms}_{end_ms}.json"
        hit = self._cached(name)
        if hit is not None:
            return hit
        rows: List[List[Any]] = []
        cursor = start_ms
        while cursor < end_ms:
            batch = self.client._get(self.client.futures_base, "/fapi/v1/klines", {
                "symbol": symbol, "interval": "1h", "startTime": cursor,
                "endTime": end_ms - 1, "limit": 1500})
            if not batch:
                break
            rows.extend(batch)
            nxt = int(batch[-1][0]) + HOUR_MS
            if nxt <= cursor:
                break
            cursor = nxt
        dedup = {int(r[0]): r for r in rows if int(r[0]) < end_ms}
        return self._store(name, [dedup[k] for k in sorted(dedup)])

    def funding(self, symbol: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
        name = f"fund_{symbol}_{start_ms}_{end_ms}.json"
        hit = self._cached(name)
        if hit is not None:
            return hit
        out: List[Dict[str, Any]] = []
        cursor = start_ms
        while cursor < end_ms:
            batch = self.client._get(self.client.futures_base, "/fapi/v1/fundingRate", {
                "symbol": symbol, "startTime": cursor, "endTime": end_ms, "limit": 1000})
            if not batch:
                break
            out.extend({"t": int(b["fundingTime"]), "r": float(b["fundingRate"])} for b in batch)
            nxt = int(batch[-1]["fundingTime"]) + 1
            if nxt <= cursor or len(batch) < 1000:
                break
            cursor = nxt
        dedup = {x["t"]: x for x in out}
        return self._store(name, [dedup[k] for k in sorted(dedup)])

    def open_interest(self, symbol: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
        """Hourly OI value. Binance only serves roughly the last 30 days."""
        name = f"oi_{symbol}_{start_ms}_{end_ms}.json"
        hit = self._cached(name)
        if hit is not None:
            return hit
        out: List[Dict[str, Any]] = []
        cursor = end_ms
        while cursor > start_ms:
            try:
                batch = self.client._get(self.client.futures_base, "/futures/data/openInterestHist", {
                    "symbol": symbol, "period": "1h", "limit": 500,
                    "startTime": max(start_ms, cursor - 500 * HOUR_MS), "endTime": cursor})
            except HttpError as exc:
                log.debug("OI history %s: %s", symbol, exc)
                break
            if not batch:
                break
            out.extend({"t": int(b["timestamp"]), "v": float(b["sumOpenInterestValue"])} for b in batch)
            earliest = min(int(b["timestamp"]) for b in batch)
            if earliest >= cursor:
                break
            cursor = earliest - 1
        dedup = {x["t"]: x for x in out}
        return self._store(name, [dedup[k] for k in sorted(dedup)])
