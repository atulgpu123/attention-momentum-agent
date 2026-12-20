"""Orchestrator: scan -> (optional Claude veto) -> risk checks -> open; rescan open positions."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from . import llm_review
from .attention import AttentionStore
from .binance_public import HttpError, PublicClient
from .broker import PaperBroker
from .discovery import Scanner
from .rescan import ALERT, CLOSE, TAKE_PROFIT, assess
from .risk import RiskGuard, regime_allows, size_position, sizing_balance
from .scoring import Scored
from .features import candle_direction

log = logging.getLogger(__name__)


class Agent:
    def __init__(self, cfg: Dict[str, Any], client: PublicClient, broker: PaperBroker,
                 attention: AttentionStore, reports_dir: Path, use_llm: bool = False):
        self.cfg = cfg
        self.client = client
        self.broker = broker
        self.store = broker.store
        self.attention = attention
        self.guard = RiskGuard(cfg["risk"])
        self.scanner = Scanner(client, cfg)
        self.reports_dir = reports_dir
        self.use_llm = use_llm or cfg["llm"]["enabled"]

    # --- scanning ---
    def refresh_attention(self) -> None:
        """Pull automatic attention feeds; a failing feed never blocks the scan."""
        if "coingecko_trending" in self.cfg["attention"].get("auto_sources", []):
            from .trending import coingecko_trending
            try:
                syms = coingecko_trending(self.cfg["http"]["timeout_seconds"])
                self.attention.set_source("coingecko_trending", syms, note="CoinGecko trending searches")
                log.info("attention: %d trending coins from CoinGecko", len(syms))
            except Exception as exc:
                log.warning("CoinGecko trending unavailable: %s", exc)

    def scan(self) -> List[Scored]:
        self.refresh_attention()
        results = self.scanner.scan(self.attention.signals())
        self._write_report(results)
        return results

    def _write_report(self, results: List[Scored]) -> Path:
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = self.reports_dir / f"scan-{stamp}.json"
        path.write_text(json.dumps([r.summary() for r in results], indent=2))
        return path

    def act(self, results: List[Scored], dry_run: bool = False) -> List[str]:
        picks = [r for r in results if r.verdict in self.cfg["risk"]["trade_verdicts"]
                 and r.direction in ("LONG", "SHORT") and r.leverage > 0]
        if not picks:
            return []
        rf = self.cfg.get("regime_filter") or {}
        if rf.get("enabled"):
            # closed daily candles of the reference coin (the last row is still forming)
            k = self.client.klines(rf["symbol"], "1d", rf["sma_days"] + 2)[:-1]
            closes = [float(x[4]) for x in k]
            kept = [r for r in picks if regime_allows(r.direction, closes, self.cfg)]
            for r in picks:
                if r not in kept:
                    log.info("%s %s blocked by market regime filter", r.direction, r.symbol)
            picks = kept
            if not picks:
                return []
        reviews = llm_review.review(picks, self.cfg) if self.use_llm else {}
        prices = self.client.futures_prices()
        equity = self.broker.equity(prices)
        opened: List[str] = []
        for r in picks:
            rv = reviews.get(r.symbol)
            if rv and rv["decision"] == "skip":
                self.store.log("llm_skip", symbol=r.symbol, reason=rv["reason"])
                log.info("%s skipped by review: %s", r.symbol, rv["reason"])
                continue
            ok, why = self.guard.can_open(self.store.data, r.symbol, equity)
            if not ok:
                log.info("%s not opened: %s", r.symbol, why)
                if why.startswith("paused") or why.startswith("kill"):
                    break
                continue
            price = prices.get(r.symbol) or (r.features.last_price if r.features else 0)
            lev = self.guard.leverage_for(self.store.data, r.leverage)
            new_listing = bool(r.features and r.features.listing_age_days is not None
                               and r.features.listing_age_days <= self.cfg["risk"]["new_listing_days"])
            sizing = size_position(sizing_balance(self.store.data["balance"], self.cfg["risk"]),
                                   price, r.direction, lev,
                                   self.cfg["risk"], new_listing,
                                   r.features.atr_pct if r.features else None, r.stop_pct)
            if not sizing:
                log.info("%s: position too small, skipped", r.symbol)
                continue
            if dry_run:
                log.info("[dry-run] would open %s %s qty=%.6g @ %.6g lev=%dx stop=%.6g risk=$%.2f",
                         r.direction, r.symbol, sizing.qty, price, lev, sizing.stop_price, sizing.risk_usd)
                continue
            self.broker.open(r.symbol, r.direction, sizing.qty, price, lev, sizing.stop_price,
                             meta={"score": r.score, "reasons": r.reasons,
                                   "review": rv["reason"] if rv else None})
            opened.append(r.symbol)
        self.store.save()
        return opened

    # --- position management ---
    def rescan(self) -> List[Dict[str, Any]]:
        out = []
        prices = self.client.futures_prices()
        self.broker.check_stops(prices)
        for sym, pos in list(self.store.data["positions"].items()):
            price = prices.get(sym)
            if price is None:
                continue
            try:
                k4h = self.client.klines(sym, "4h", 4)
            except HttpError as exc:
                log.warning("rescan %s: %s", sym, exc)
                continue
            trend = [candle_direction(k) for k in k4h[-4:-1]]
            d = assess(pos, price, trend, self.cfg, datetime.now(timezone.utc))
            if d.new_stop is not None:
                self.broker.update_stop(sym, d.new_stop)
            if d.action == TAKE_PROFIT:
                self.broker.reduce(sym, d.sell_fraction, price, d.reason)
            elif d.action == CLOSE:
                self.broker.close(sym, price, d.reason)
            elif d.action == ALERT:
                self.store.log("alert", symbol=sym, reason=d.reason)
            self.store.log("rescan", symbol=sym, action=d.action, price=price, reason=d.reason)
            out.append({"symbol": sym, "action": d.action, "reason": d.reason})
        equity = self.broker.equity(prices)
        reason = self.guard.check_limits(self.store.data, equity)
        if reason:
            self.store.log("paused", reason=reason)
            log.warning("trading paused: %s", reason)
        self.store.save()
        return out

    def kill(self) -> None:
        prices = self.client.futures_prices()
        self.broker.close_all(prices, "kill switch")
        self.store.data["killed"] = True
        self.store.log("kill")
        self.store.save()

    def resume(self) -> None:
        self.store.data.update(killed=False, paused_until=None, needs_review=False)
        self.store.log("resume")
        self.store.save()

    def settle_funding(self) -> None:
        """Paper mode: apply funding at each 8-hourly settlement (00/08/16 UTC)."""
        slot = int(time.time() // (8 * 3600))
        last = self.store.data.get("funding_slot")
        if last is None:
            self.store.data["funding_slot"] = slot
            return
        if slot > last and self.store.data["positions"]:
            rates = {p["symbol"]: float(p.get("lastFundingRate") or 0) for p in self.client.premium_index()}
            self.broker.apply_funding(rates, self.client.futures_prices())
        self.store.data["funding_slot"] = slot

    def check_consistency(self) -> None:
        problems = self.broker.reconcile()
        if problems:
            for p in problems:
                self.store.log("reconcile", problem=p)
            self.store.save()
            raise RuntimeError("exchange and agent records disagree; refusing to start:\n  "
                               + "\n  ".join(problems))

    # --- loop ---
    def run_forever(self, dry_run: bool = False) -> None:
        self.check_consistency()
        loop = self.cfg["loop"]
        scan_every = loop["scan_interval_minutes"] * 60
        rescan_every = self.cfg["rescan"]["interval_minutes"] * 60
        # Wall-clock time, not time.monotonic(): on macOS monotonic time stops while the Mac
        # sleeps, so after a wake the next rescan would wait out a full interval. With wall
        # time, a wake after a long sleep triggers an immediate rescan and scan.
        last_scan = last_rescan = float("-inf")
        log.info("agent running (%s broker, scan every %dm, rescan every %dm)", self.broker.name,
                 loop["scan_interval_minutes"], self.cfg["rescan"]["interval_minutes"])
        stop_at = self.cfg["loop"].get("stop_at")
        last_tick = 0.0
        while True:
            if stop_at and datetime.now(timezone.utc) >= datetime.fromisoformat(stop_at):
                self.finish(f"scheduled end of run ({stop_at})")
                return
            now = time.time()
            if now - last_tick > 3 * loop["tick_seconds"] + 60 and last_tick > 0:
                log.info("resumed after %.0f min without running (sleep?): checking positions now",
                         (now - last_tick) / 60)
            last_tick = now
            try:
                if now - last_rescan >= rescan_every:
                    for row in self.rescan():
                        log.info("rescan %s: %s (%s)", row["symbol"], row["action"], row["reason"])
                    last_rescan = now
                else:
                    self.broker.check_stops(self.client.futures_prices())
                self.settle_funding()
                self.store.save()
                if now - last_scan >= scan_every:
                    results = self.scan()
                    opened = self.act(results, dry_run=dry_run)
                    log.info("scan: %d scored, opened %s", len(results), opened or "none")
                    last_scan = now
            except (HttpError, OSError) as exc:
                log.error("loop error: %s", exc)
                self.store.log("error", error=str(exc)[:300])
            except Exception as exc:  # e.g. an order the exchange rejected
                log.exception("unexpected error")
                self.store.log("error", error=f"{type(exc).__name__}: {str(exc)[:300]}")
                self._safety_check()
            time.sleep(loop["tick_seconds"])

    def _safety_check(self) -> None:
        """After an unexpected error: if agent and exchange disagree, stop opening trades."""
        try:
            problems = self.broker.reconcile()
        except Exception as exc:  # exchange unreachable: retry on the next tick
            log.error("reconcile after error failed: %s", exc)
            return
        if problems:
            for prob in problems:
                self.store.log("reconcile", problem=prob)
            self.store.data["killed"] = True
            self.store.log("kill", reason="records disagree with the exchange after an error; "
                                          "no new trades until checked and resumed")
        self.store.save()

    def finish(self, reason: str) -> None:
        """Close everything at market and write a final summary (used by loop.stop_at)."""
        prices = self.client.futures_prices()
        if self.store.data["positions"]:
            self.broker.close_all(prices, reason)
        st = self.store.data
        closed = st.get("closed", [])
        wins = [c for c in closed if c.get("realized", 0) > 0]
        total = sum(c.get("realized", 0) for c in closed)
        self.store.log("alert", message=(f"{reason}: {len(closed)} trades, {len(wins)} winners, "
                                         f"realized P&L {total:+.2f} USDT"))
        self.store.save()
