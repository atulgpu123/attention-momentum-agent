"""Hour-by-hour backtest of the scanner + risk + rescan logic on historical futures data.

Order of events for each hourly bar T (open time T, close time T+1h):
  1. pending entries from the previous scan fill at bar T's open (no look-ahead)
  2. stops are checked against the bar's high/low (gaps fill at the open)
  3. actual historical funding settled inside the bar is applied
  4. at the close: rescan open positions (hold / scale out / close) at the close price
  5. account limits are checked on close-of-bar equity
  6. if a scan is due: score candidates using data up to and including bar T
     -> picks become pending entries for bar T+1

Differences from live trading (all documented in the report):
  * no attention signal (there is no historical attention data)
  * velocity uses 1h bars (last hour vs prior 23h) instead of 5m bars
  * rescan runs hourly instead of every 15 minutes
  * OI divergence only where Binance still serves OI history (~30 days)
  * universe = today's most-traded perps -> survivorship bias (delisted coins are missing)
"""
from __future__ import annotations

import csv
import json
import logging
import math
import time
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .binance_public import HttpError, PublicClient
from .broker import PaperBroker
from .features import Features, candle_direction, pct, tf_stats
from .history import HOUR_MS, History
from .rescan import ALERT, CLOSE, TAKE_PROFIT, assess, roe_pct
from .risk import RiskGuard, regime_allows, size_position, sizing_balance
from .scoring import score_candidate
from .state import StateStore

log = logging.getLogger(__name__)
DAY_MS = 24 * HOUR_MS
WARMUP_HOURS = 8 * 24


def dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


@dataclass
class Series:
    symbol: str
    t: List[int]
    o: List[float]
    h: List[float]
    l: List[float]
    c: List[float]
    qv: List[float]
    onboard_ms: Optional[int]
    funding_t: List[int] = field(default_factory=list)
    funding_r: List[float] = field(default_factory=list)
    oi: Dict[int, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.idx = {t: i for i, t in enumerate(self.t)}
        self.cum = [0.0]
        for v in self.qv:
            self.cum.append(self.cum[-1] + v)

    @classmethod
    def from_raw(cls, symbol: str, klines: List[List[Any]], onboard_ms: Optional[int],
                 funding: List[Dict[str, Any]], oi: List[Dict[str, Any]]) -> "Series":
        s = cls(symbol, [int(k[0]) for k in klines], [float(k[1]) for k in klines],
                [float(k[2]) for k in klines], [float(k[3]) for k in klines],
                [float(k[4]) for k in klines], [float(k[7]) for k in klines], onboard_ms)
        s.funding_t = [f["t"] for f in funding]
        s.funding_r = [f["r"] for f in funding]
        # OI timestamps snapped to the hour
        s.oi = {(x["t"] // HOUR_MS) * HOUR_MS: x["v"] for x in oi}
        return s

    def vol(self, i: int, n: int) -> float:
        return self.cum[i + 1] - self.cum[max(0, i + 1 - n)]

    def funding_at(self, ms: int) -> float:
        k = bisect_right(self.funding_t, ms)
        return self.funding_r[k - 1] if k else 0.0

    def funding_between(self, a: int, b: int) -> List[float]:
        """Funding events with a < t <= b."""
        lo, hi = bisect_right(self.funding_t, a), bisect_right(self.funding_t, b)
        return self.funding_r[lo:hi]

    def daily_closes(self, close_ms: int, n: int) -> List[float]:
        """Closes of the last n closed UTC daily candles before close_ms (like live 1d klines)."""
        day_end = (close_ms // DAY_MS) * DAY_MS
        out = []
        for d in range(n, 0, -1):
            i = self.idx.get(day_end - (d - 1) * DAY_MS - HOUR_MS)
            if i is not None:
                out.append(self.c[i])
        return out

    def trend_4h(self, close_ms: int) -> List[int]:
        """Direction of the three most recent closed, UTC-aligned 4h candles at close_ms."""
        end = (close_ms // (4 * HOUR_MS)) * 4 * HOUR_MS
        out = []
        for b in (end - 12 * HOUR_MS, end - 8 * HOUR_MS, end - 4 * HOUR_MS):
            i0, i3 = self.idx.get(b), self.idx.get(b + 3 * HOUR_MS)
            if i0 is None or i3 is None:
                out.append(0)
                continue
            out.append(candle_direction([0, self.o[i0], 0, 0, self.c[i3]]))
        return out

    def features(self, i: int) -> Optional[Features]:
        if i < 24:
            return None
        close_ms = self.t[i] + HOUR_MS
        c = self.c
        w7 = min(168, i)
        highs = self.h[i - w7 + 1:i + 1]
        oi_now = self.oi.get(close_ms) or self.oi.get(self.t[i])
        oi_then = self.oi.get(close_ms - 48 * HOUR_MS) or self.oi.get(self.t[i] - 48 * HOUR_MS)
        prev = self.qv[max(0, i - 23):i]
        vel = (self.qv[i] / (sum(prev) / len(prev))) if prev and sum(prev) > 0 else None
        atr = None
        if i >= 15 * 24:
            trs = []
            for d in range(14):
                e = i - d * 24
                s = e - 23
                hi, lo = max(self.h[s:e + 1]), min(self.l[s:e + 1])
                pc = c[s - 1]
                trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
            atr = sum(trs) / len(trs) / c[i] * 100 if c[i] else None
        # v2 inputs. Only hourly history exists, so: "micro" velocity and entry timing use
        # 1h candles (live uses 5m/1m), and "macro" velocity uses 24h blocks.
        def rows(a: int, b: int) -> List[List[Any]]:
            return [[0, self.o[k], self.h[k], self.l[k], self.c[k], 0, 0, self.qv[k]] for k in range(a, b + 1)]
        s1h = tf_stats(rows(max(0, i - 59), i))
        end4 = (close_ms // (4 * HOUR_MS)) * 4 * HOUR_MS
        i4a, i4b = self.idx.get(end4 - 12 * HOUR_MS), self.idx.get(end4 - HOUR_MS)
        last3_4h = pct(c[i4b], self.o[i4a]) if i4a is not None and i4b is not None else None
        days = []
        for d in range(min(14, (i + 1) // 24), 0, -1):
            a, b = i - d * 24 + 1, i - (d - 1) * 24
            days.append([0, self.o[a], max(self.h[a:b + 1]), min(self.l[a:b + 1]), c[b], 0, 0,
                         self.cum[b + 1] - self.cum[a]])
        s1d = tf_stats(days)
        return Features(
            last3_1h_pct=pct(c[i], self.o[i - 2]), last3_4h_pct=last3_4h,
            entry_changes=[pct(c[i], self.o[i])],
            micro_vol_vs_avg=s1h["vol_vs_avg"], micro_accel=s1h["accel"],
            micro_range_vs_avg=s1h["range_vs_avg"],
            macro_vol_vs_avg=s1d["vol_vs_avg"], macro_accel=s1d["accel"],
            oi_value_usd=oi_now,
            symbol=self.symbol, last_price=c[i], chg_24h_pct=pct(c[i], c[i - 24]),
            chg_7d_pct=pct(c[i], c[i - w7]), quote_volume_usd=self.vol(i, 24),
            spot_quote_volume_usd=0.0, funding_rate=self.funding_at(close_ms),
            oi_change_48h_pct=pct(oi_now, oi_then) if oi_now and oi_then else None,
            price_change_48h_pct=pct(c[i], c[i - 48]) if i >= 48 else None,
            velocity_ratio=vel, chg_1h_pct=pct(c[i], c[i - 1]),
            drawdown_from_7d_high_pct=(1 - c[i] / max(highs)) * 100 if highs else 0.0,
            atr_pct=atr,
            listing_age_days=(close_ms - self.onboard_ms) / DAY_MS if self.onboard_ms else None,
            trend_4h=self.trend_4h(close_ms),
        )


class Backtester:
    def __init__(self, cfg: Dict[str, Any], series: Dict[str, Series], start_ms: int, end_ms: int):
        self.cfg = cfg
        self.series = series
        self.start_ms = start_ms
        self.end_ms = end_ms
        self.now_ms = start_ms
        self.store = StateStore(None, cfg["paper"]["starting_balance"], clock=lambda: dt(self.now_ms))
        self.broker = PaperBroker(self.store, cfg["paper"]["taker_fee"], cfg["paper"]["slippage_bps"])
        self.guard = RiskGuard(cfg["risk"])
        self.equity_curve: List[Tuple[int, float]] = []
        self.signals: List[Dict[str, Any]] = []
        self.entry_log: List[Dict[str, Any]] = []

    def _close_prices(self, T: int) -> Dict[str, float]:
        out = {}
        for sym, pos in self.store.data["positions"].items():
            s = self.series[sym]
            i = s.idx.get(T)
            out[sym] = s.c[i] if i is not None else pos.get("last_mark", pos["entry"])
            pos["last_mark"] = out[sym]
        return out

    def scan(self, T: int) -> List[Dict[str, Any]]:
        u, c = self.cfg["universe"], self.cfg["scoring"]
        rows = []
        for sym, s in self.series.items():
            i = s.idx.get(T)
            if i is None or i < 24:
                continue
            rows.append((sym, i, pct(s.c[i], s.c[i - 24]), s.vol(i, 24)))
        liquid = [r for r in rows if r[3] >= u["min_quote_volume_usd"]]
        gainers = sorted(liquid, key=lambda r: r[2], reverse=True)[: u["gainers_top_n"]]
        rank = {r[0]: k + 1 for k, r in enumerate(gainers)}
        losers = []
        if (self.cfg.get("lana") or {}).get("short") == "losers":
            losers = sorted(liquid, key=lambda r: r[2])[: u["gainers_top_n"]]
        lrank = {r[0]: k + 1 for k, r in enumerate(losers)}
        oi_hits = []
        for sym, i, chg24, _ in sorted(liquid, key=lambda r: r[3], reverse=True)[: u["oi_scan_top_n"]]:
            f = self.series[sym]
            close_ms = T + HOUR_MS
            now_v = f.oi.get(close_ms) or f.oi.get(T)
            then_v = f.oi.get(close_ms - 48 * HOUR_MS) or f.oi.get(T - 48 * HOUR_MS)
            if now_v and then_v and pct(now_v, then_v) >= c["oi_surge_pct"] and abs(chg24) <= c["oi_flat_price_pct"]:
                oi_hits.append(sym)
        ordered: List[str] = []
        for sym in [r[0] for r in gainers] + [r[0] for r in losers] + oi_hits:
            if sym not in ordered:
                ordered.append(sym)
        picks = []
        for sym in ordered[: u["max_candidates"]]:
            s = self.series[sym]
            f = s.features(s.idx[T])
            if f is None:
                continue
            sc = score_candidate(f, None, rank.get(sym), self.cfg, lrank.get(sym))
            if sc.verdict in self.cfg["risk"]["trade_verdicts"] and sc.direction in ("LONG", "SHORT") and sc.leverage > 0:
                picks.append({"symbol": sym, "signal_ms": T + HOUR_MS, "score": sc.score,
                              "direction": sc.direction, "leverage": sc.leverage,
                              "new_listing": f.listing_age_days is not None
                              and f.listing_age_days <= self.cfg["risk"]["new_listing_days"],
                              "atr_pct": f.atr_pct, "stop_pct": sc.stop_pct,
                              "reasons": sc.reasons})
        rf = self.cfg.get("regime_filter") or {}
        ref = self.series.get(rf.get("symbol", "BTCUSDT"))
        if rf.get("enabled") and ref is not None:
            closes = ref.daily_closes(T + HOUR_MS, rf["sma_days"] + 1)
            picks = [p for p in picks if regime_allows(p["direction"], closes, self.cfg)]
        picks.sort(key=lambda p: p["score"], reverse=True)
        self.signals.extend(picks)
        return picks

    def _enter(self, T: int, pending: List[Dict[str, Any]], equity: float) -> None:
        st = self.store.data
        for p in pending:
            s = self.series[p["symbol"]]
            i = s.idx.get(T)
            if i is None:
                continue
            ok, why = self.guard.can_open(st, p["symbol"], equity, dt(T))
            if not ok:
                if why.startswith(("paused", "kill")):
                    break
                continue
            lev = self.guard.leverage_for(st, p["leverage"])
            price = s.o[i]
            sizing = size_position(sizing_balance(st["balance"], self.cfg["risk"]), price,
                                   p["direction"], lev, self.cfg["risk"], p["new_listing"],
                                   p.get("atr_pct"), p.get("stop_pct"))
            if not sizing:
                continue
            assert T >= p["signal_ms"], "look-ahead: entry before signal"
            self.broker.open(p["symbol"], p["direction"], sizing.qty, price, lev, sizing.stop_price,
                             meta={"score": p["score"], "signal_ms": p["signal_ms"], "entry_ms": T})
            self.entry_log.append({"symbol": p["symbol"], "signal_ms": p["signal_ms"], "entry_ms": T})

    def _bar(self, T: int) -> None:
        st = self.store.data
        for sym, pos in list(st["positions"].items()):
            s = self.series[sym]
            i = s.idx.get(T)
            if i is None:
                if s.t and T > s.t[-1] + 24 * HOUR_MS:
                    # no data for a day after the last candle: delisted, settle at the last close
                    self.broker.close(sym, s.c[-1], "delisted")
                continue
            # 2. stops (gap through the stop fills at the open)
            if self.broker.stop_hit(pos, s.l[i], s.h[i]):
                gap = (s.o[i] <= pos["stop"]) if pos["direction"] == "LONG" else (s.o[i] >= pos["stop"])
                self.broker.close(sym, s.o[i] if gap else pos["stop"], "stop hit")
                continue
            # 3. funding settled inside this bar
            for rate in s.funding_between(T, T + HOUR_MS):
                self.broker.apply_funding({sym: rate}, {sym: s.c[i]})
        # 4. rescan at the close
        for sym, pos in list(st["positions"].items()):
            s = self.series[sym]
            i = s.idx.get(T)
            if i is None:
                continue
            price = s.c[i]
            d = assess(pos, price, s.trend_4h(T + HOUR_MS), self.cfg, dt(T + HOUR_MS))
            if d.new_stop is not None:
                self.broker.update_stop(sym, d.new_stop)
            if d.action == TAKE_PROFIT:
                self.broker.reduce(sym, d.sell_fraction, price, d.reason)
            elif d.action == CLOSE:
                self.broker.close(sym, price, d.reason)

    def run(self) -> Dict[str, Any]:
        every = self.cfg["backtest"]["scan_every_hours"] * HOUR_MS
        pending: List[Dict[str, Any]] = []
        T = self.start_ms
        while T < self.end_ms:
            self.now_ms = T
            prices_open = self._close_prices(T - HOUR_MS) if self.store.data["positions"] else {}
            equity = self.broker.equity(prices_open)
            self._enter(T, pending, equity)
            pending = []
            self._bar(T)
            self.now_ms = T + HOUR_MS
            prices = self._close_prices(T)
            equity = self.broker.equity(prices)
            self.guard.check_limits(self.store.data, equity, dt(T + HOUR_MS))
            self.equity_curve.append((T + HOUR_MS, equity))
            if (T + HOUR_MS) % every == 0:
                pending = self.scan(T)
            T += HOUR_MS
        # close what is left at the last close
        final = self._close_prices(self.end_ms - HOUR_MS)
        self.broker.close_all(final, "end of test")
        return self.report()

    # --- reporting ---
    def report(self) -> Dict[str, Any]:
        st = self.store.data
        start_bal = self.cfg["paper"]["starting_balance"]
        closed = st["closed"]
        pnl = [p["realized"] for p in closed]
        wins = [x for x in pnl if x > 0]
        losses = [x for x in pnl if x <= 0]
        eq = [e for _, e in self.equity_curve]
        peak, mdd = -math.inf, 0.0
        for e in eq:
            peak = max(peak, e)
            mdd = max(mdd, (peak - e) / peak * 100 if peak > 0 else 0)
        daily: Dict[str, float] = {}
        for ts, e in self.equity_curve:
            daily[dt(ts).date().isoformat()] = e
        dvals = list(daily.values())
        rets = [dvals[k] / dvals[k - 1] - 1 for k in range(1, len(dvals)) if dvals[k - 1] > 0]
        sharpe = None
        if len(rets) > 2:
            m = sum(rets) / len(rets)
            sd = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
            sharpe = m / sd * math.sqrt(365) if sd > 0 else None
        monthly: Dict[str, float] = {}
        prev = start_bal
        for d in sorted(daily):
            monthly.setdefault(d[:7], 0.0)
        for month in sorted(monthly):
            month_end = [daily[d] for d in sorted(daily) if d.startswith(month)][-1]
            monthly[month] = round((month_end / prev - 1) * 100, 2)
            prev = month_end

        def group(key: str) -> Dict[str, Dict[str, float]]:
            out: Dict[str, Dict[str, float]] = {}
            for p in closed:
                g = out.setdefault(str(p.get(key)), {"trades": 0, "pnl": 0.0, "wins": 0})
                g["trades"] += 1
                g["pnl"] = round(g["pnl"] + p["realized"], 2)
                g["wins"] += p["realized"] > 0
            return out

        hold_h = []
        for p in closed:
            a, b = datetime.fromisoformat(p["opened"]), datetime.fromisoformat(p["closed"])
            hold_h.append((b - a).total_seconds() / 3600)
        funding = sum(p.get("funding", 0.0) for p in closed)
        identity_gap = st["balance"] - (start_bal + sum(pnl))
        lookahead = sum(1 for e in self.entry_log if e["entry_ms"] < e["signal_ms"])
        return {
            "window": {"start": dt(self.start_ms).isoformat(), "end": dt(self.end_ms).isoformat(),
                       "hours": len(self.equity_curve), "symbols": len(self.series)},
            "result": {
                "start_balance": start_bal, "end_balance": round(st["balance"], 2),
                "return_pct": round((st["balance"] / start_bal - 1) * 100, 2),
                "max_drawdown_pct": round(mdd, 2), "sharpe_daily_annualized": round(sharpe, 2) if sharpe else None,
                "trades": len(closed), "signals": len(self.signals),
                "win_rate_pct": round(len(wins) / len(pnl) * 100, 1) if pnl else None,
                "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
                "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
                "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
                "expectancy_per_trade": round(sum(pnl) / len(pnl), 2) if pnl else None,
                "best_trade": round(max(pnl), 2) if pnl else None,
                "worst_trade": round(min(pnl), 2) if pnl else None,
                "avg_hold_hours": round(sum(hold_h) / len(hold_h), 1) if hold_h else None,
                "funding_total": round(funding, 2),
            },
            "by_direction": group("direction"),
            "by_close_reason": group("close_reason"),
            "monthly_return_pct": monthly,
            "checks": {
                "balance_identity_gap": round(identity_gap, 8),
                "entries_before_signal": lookahead,
                "open_positions_left": len(st["positions"]),
            },
        }

    def write(self, out_dir: Path, report: Dict[str, Any]) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "report.json").write_text(json.dumps(report, indent=2))
        with open(out_dir / "trades.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["symbol", "direction", "leverage", "opened", "closed", "entry", "exit",
                        "initial_qty", "realized", "funding", "score", "close_reason"])
            for p in self.store.data["closed"]:
                w.writerow([p["symbol"], p["direction"], p["leverage"], p["opened"], p["closed"],
                            p["entry"], p["exit"], p["initial_qty"], round(p["realized"], 4),
                            round(p.get("funding", 0.0), 4), p["meta"].get("score"), p["close_reason"]])
        with open(out_dir / "equity.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["time", "equity"])
            for ts, e in self.equity_curve:
                w.writerow([dt(ts).isoformat(), round(e, 4)])


def universe_symbols(cfg: Dict[str, Any], client: PublicClient, start_ms: int) -> Tuple[List[str], Dict[str, Any]]:
    """Today's most-traded perps plus perps delisted after start_ms (reduces survivorship bias)."""
    bt, u = cfg["backtest"], cfg["universe"]
    info = client.futures_exchange_info()
    perps = [s for s in info["symbols"] if s.get("contractType") == "PERPETUAL"
             and s.get("quoteAsset") == u["quote_asset"]]
    onboard = {s["symbol"]: s.get("onboardDate") for s in perps}
    live = {s["symbol"] for s in perps if s.get("status") == "TRADING"}
    tickers = [t for t in client.futures_tickers() if t["symbol"] in live]
    tickers.sort(key=lambda t: float(t["quoteVolume"]), reverse=True)
    symbols = [t["symbol"] for t in tickers[: bt["universe_top_n"]]]
    if bt.get("include_delisted", True):
        symbols += [s["symbol"] for s in perps if s.get("status") == "SETTLING"
                    and int(s.get("deliveryDate") or 0) > start_ms]
    return symbols, onboard


def load_series(cfg: Dict[str, Any], history: History, client: PublicClient,
                start_ms: int, end_ms: int, symbols: Optional[List[str]] = None) -> Dict[str, Series]:
    bt = cfg["backtest"]
    auto, perps = universe_symbols(cfg, client, start_ms)
    if symbols is None:
        symbols = auto
    fetch_start = start_ms - WARMUP_HOURS * HOUR_MS
    oi_start = max(fetch_start, end_ms - bt["oi_days"] * DAY_MS)
    out: Dict[str, Series] = {}
    skipped: List[str] = []
    t0 = time.monotonic()
    for n, sym in enumerate(symbols, 1):
        try:
            k = history.klines_1h(sym, fetch_start, end_ms)
            if len(k) < 48:
                continue
            f = history.funding(sym, fetch_start, end_ms)
        except (HttpError, OSError, ValueError) as exc:  # nothing cached; next run retries it
            log.warning("skipping %s: %s", sym, exc)
            skipped.append(sym)
            continue
        try:
            oi = history.open_interest(sym, oi_start, end_ms)
        except (HttpError, OSError, ValueError) as exc:
            log.warning("%s: no open-interest history (%s)", sym, exc)
            oi = []
        out[sym] = Series.from_raw(sym, k, perps.get(sym), f, oi)
        if n % 10 == 0:
            log.info("loaded %d/%d symbols (%.0fs)", n, len(symbols), time.monotonic() - t0)
    if skipped:
        log.warning("%d symbols skipped after errors: %s", len(skipped), ", ".join(skipped))
    return out


def buy_and_hold(series: Series, start_ms: int, end_ms: int) -> Optional[float]:
    i0 = series.idx.get(start_ms)
    i1 = series.idx.get(end_ms - HOUR_MS)
    if i0 is None or i1 is None:
        return None
    return round(pct(series.c[i1], series.o[i0]), 2)
