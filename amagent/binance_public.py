"""Read-only client for Binance's documented public REST endpoints (spot + USDT-M futures)."""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

SPOT_BASE = "https://api.binance.com"
FUTURES_BASE = "https://fapi.binance.com"
USER_AGENT = "attention-momentum-agent/0.1"


class HttpError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def http_json(url: str, method: str = "GET", headers: Optional[Dict[str, str]] = None,
              data: Optional[bytes] = None, timeout: float = 15.0, retries: int = 3) -> Any:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    hdrs.update(headers or {})
    delay = 1.0
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            retryable = exc.code in (418, 429) or exc.code >= 500
            if not retryable or attempt == retries:
                raise HttpError(exc.code, body) from None
            retry_after = exc.headers.get("Retry-After")
            time.sleep(float(retry_after) if retry_after else delay)
        except (OSError, http.client.HTTPException, ValueError):
            # network trouble: URLError, socket.timeout (not a TimeoutError before Python 3.10),
            # connection resets, SSL errors, truncated or garbled bodies. Signed order calls
            # pass retries=0, so an order is never sent twice.
            if attempt == retries:
                raise
            time.sleep(delay)
        delay *= 2
    raise RuntimeError("unreachable")


class PublicClient:
    def __init__(self, delay_seconds: float = 0.15, timeout_seconds: float = 15.0,
                 spot_base: str = SPOT_BASE, futures_base: str = FUTURES_BASE):
        self.delay = delay_seconds
        self.timeout = timeout_seconds
        self.spot_base = spot_base
        self.futures_base = futures_base
        self._last = 0.0

    def _get(self, base: str, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        try:
            return http_json(base + path + query, timeout=self.timeout)
        finally:
            self._last = time.monotonic()

    # --- spot ---
    def spot_tickers(self) -> List[Dict[str, Any]]:
        return self._get(self.spot_base, "/api/v3/ticker/24hr")

    # --- USDT-M futures ---
    def futures_tickers(self) -> List[Dict[str, Any]]:
        return self._get(self.futures_base, "/fapi/v1/ticker/24hr")

    def futures_prices(self) -> Dict[str, float]:
        rows = self._get(self.futures_base, "/fapi/v1/ticker/price")
        return {r["symbol"]: float(r["price"]) for r in rows}

    def premium_index(self) -> List[Dict[str, Any]]:
        """Mark price + last funding rate for every perpetual."""
        return self._get(self.futures_base, "/fapi/v1/premiumIndex")

    def futures_exchange_info(self) -> Dict[str, Any]:
        return self._get(self.futures_base, "/fapi/v1/exchangeInfo")

    def open_interest_hist(self, symbol: str, period: str = "1h", limit: int = 49) -> List[Dict[str, Any]]:
        return self._get(self.futures_base, "/futures/data/openInterestHist",
                         {"symbol": symbol, "period": period, "limit": limit})

    def klines(self, symbol: str, interval: str, limit: int) -> List[List[Any]]:
        return self._get(self.futures_base, "/fapi/v1/klines",
                         {"symbol": symbol, "interval": interval, "limit": limit})
