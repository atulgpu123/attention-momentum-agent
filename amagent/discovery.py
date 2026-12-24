"""Find candidates (attention list + gainers + OI divergence), then build features and score them."""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from .attention import AttentionSignal
from .binance_public import HttpError, PublicClient
from .features import build_features, oi_change
from .scoring import Scored, score_candidate

log = logging.getLogger(__name__)


def tradable_perpetuals(info: Dict[str, Any], quote: str) -> Dict[str, Optional[int]]:
    """symbol -> onboardDate (ms) for trading USDT-M perpetuals."""
    out: Dict[str, Optional[int]] = {}
    for s in info.get("symbols", []):
        if (s.get("contractType") == "PERPETUAL" and s.get("status") == "TRADING"
                and s.get("quoteAsset") == quote):
            out[s["symbol"]] = s.get("onboardDate")
    return out


def gainers(tickers: List[Dict[str, Any]], universe: Dict[str, Any], min_volume: float,
            top_n: int, losers: bool = False) -> List[str]:
    rows = [t for t in tickers if t["symbol"] in universe and float(t["quoteVolume"]) >= min_volume]
    rows.sort(key=lambda t: float(t["priceChangePercent"]), reverse=not losers)
    return [t["symbol"] for t in rows[:top_n]]


def oi_divergence_scan(client: PublicClient, tickers: List[Dict[str, Any]], universe: Dict[str, Any],
                       min_volume: float, top_n: int, surge_pct: float, flat_pct: float) -> List[str]:
    """Among the most-traded perps, find ones whose OI jumped while price barely moved."""
    liquid = [t for t in tickers if t["symbol"] in universe and float(t["quoteVolume"]) >= min_volume]
    liquid.sort(key=lambda t: float(t["quoteVolume"]), reverse=True)
    hits = []
    for t in liquid[:top_n]:
        try:
            hist = client.open_interest_hist(t["symbol"], "1h", 49)
        except HttpError as exc:
            log.debug("OI history failed for %s: %s", t["symbol"], exc)
            continue
        change = oi_change(hist, 48)
        if change is None or len(hist) < 2:
            continue
        # 24h price change is used as a cheap proxy for 'price has not moved yet'
        if change >= surge_pct and abs(float(t["priceChangePercent"])) <= flat_pct:
            hits.append(t["symbol"])
    return hits


class Scanner:
    def __init__(self, client: PublicClient, cfg: Dict[str, Any]):
        self.client = client
        self.cfg = cfg

    def scan(self, attention: Dict[str, AttentionSignal]) -> List[Scored]:
        u = self.cfg["universe"]
        c = self.cfg["scoring"]
        info = self.client.futures_exchange_info()
        universe = tradable_perpetuals(info, u["quote_asset"])
        tickers = self.client.futures_tickers()
        by_symbol = {t["symbol"]: t for t in tickers}
        funding = {p["symbol"]: float(p.get("lastFundingRate") or 0) for p in self.client.premium_index()}
        try:
            spot_vol = {t["symbol"]: float(t["quoteVolume"]) for t in self.client.spot_tickers()}
        except HttpError:
            spot_vol = {}

        gainer_list = gainers(tickers, universe, u["min_quote_volume_usd"], u["gainers_top_n"])
        gainer_rank = {s: i + 1 for i, s in enumerate(gainer_list)}
        loser_list: List[str] = []
        if (self.cfg.get("lana") or {}).get("short") == "losers":
            loser_list = gainers(tickers, universe, u["min_quote_volume_usd"], u["gainers_top_n"], losers=True)
        loser_rank = {s: i + 1 for i, s in enumerate(loser_list)}
        oi_hits = oi_divergence_scan(self.client, tickers, universe, u["min_quote_volume_usd"],
                                     u["oi_scan_top_n"], c["oi_surge_pct"], c["oi_flat_price_pct"])
        attention_syms = [s for s in attention if s in universe]
        unknown = [s for s in attention if s not in universe]
        if unknown:
            log.warning("attention symbols with no USDT perpetual (ignored): %s", ", ".join(unknown))

        ordered: List[str] = []
        for s in attention_syms + gainer_list + loser_list + oi_hits:
            if s not in ordered:
                ordered.append(s)
        ordered = ordered[: u["max_candidates"]]
        log.info("candidates: %d (attention %d, gainers %d, OI divergence %d)",
                 len(ordered), len(attention_syms), len(gainer_list), len(oi_hits))

        now_ms = int(time.time() * 1000)
        results: List[Scored] = []
        for sym in ordered:
            try:
                f = build_features(
                    sym, by_symbol[sym], spot_vol.get(sym, 0.0), funding.get(sym, 0.0),
                    daily=self.client.klines(sym, "1d", 15),
                    hourly=self.client.klines(sym, "1h", 49),
                    k5m=self.client.klines(sym, "5m", 61),
                    k4h=self.client.klines(sym, "4h", 25),
                    oi_hist=self.client.open_interest_hist(sym, "1h", 49),
                    onboard_ms=universe.get(sym), now_ms=now_ms,
                    k1m=self.client.klines(sym, "1m", 61) if c.get("profile") == "v2" else None,
                )
            except (HttpError, KeyError, ValueError) as exc:
                log.warning("skipping %s: %s", sym, exc)
                continue
            results.append(score_candidate(f, attention.get(sym), gainer_rank.get(sym), self.cfg,
                                           loser_rank.get(sym)))
        results.sort(key=lambda r: r.score, reverse=True)
        return results
