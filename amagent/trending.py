"""Automatic attention sources from public, documented APIs.

coingecko_trending: CoinGecko's public "trending search" list (top coins people are
searching for in the last 24h). Free endpoint, no key, rate-limited: one call per scan.
"""
from __future__ import annotations

import logging
from typing import List

from .binance_public import http_json

log = logging.getLogger(__name__)
COINGECKO_TRENDING = "https://api.coingecko.com/api/v3/search/trending"


def coingecko_trending(timeout: float = 15.0) -> List[str]:
    data = http_json(COINGECKO_TRENDING, timeout=timeout, retries=1)
    return [c["item"]["symbol"].upper() for c in data.get("coins", []) if c.get("item", {}).get("symbol")]
