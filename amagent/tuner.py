"""Self-tuning: re-test the exit/entry settings every week and adopt a change only when a
walk-forward backtest says it is better without making the bad times worse.

How a run works
  1. Download the last `tuning.days` of hourly data (Binance, delisted coins included).
  2. Candidates = the settings in use now, plus each tunable setting moved one step up or
     down (within hard bounds). Risk per trade, leverage and position count are never tuned.
  3. Each candidate is backtested on every quarter separately and on the whole period.
  4. A candidate is adopted only if, against the current settings, it
       - raises the median quarter by at least `tuning.min_gain_pct` points,
       - does not worsen the worst quarter,
       - does not raise the worst drawdown by more than `tuning.max_dd_increase_pct`,
       - does not lower profit without the three best trades, or the whole-period return.
     At most one setting changes per run (the best passing candidate), so the strategy
     drifts slowly and every change has its own backtest behind it.
  5. The change goes into data/learned.json (merged over config/default.json by
     load_config), a line into data/learned_history.jsonl, and a Telegram alert.

Trades feed the run too: the report measures, on the backtest's trades and on the paper
agent's real closed trades, how much of each trade's best profit the exits gave back, and
whether real fills match the backtest. That is reported, not used to decide on its own:
a few weeks of real trades are too few to tell skill from luck.
"""
from __future__ import annotations

import copy
import json
import logging
import multiprocessing as mp
import os
import shutil
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .backtest import DAY_MS, HOUR_MS, Backtester, load_series
from .binance_public import PublicClient
from .config import DATA_DIR, LEARNED_FILE, load_config
from .history import History

log = logging.getLogger(__name__)
HISTORY_FILE = DATA_DIR / "learned_history.jsonl"

# setting -> (low, high, step). Only exit/entry-quality settings; never risk size or leverage.
SEARCH: Dict[str, Tuple[float, float, float]] = {
    "rescan.trail_pct": (5.0, 20.0, 2.5),
    "rescan.stage3_roe_pct": (10.0, 80.0, 10.0),
    "rescan.stage1_roe_pct": (5.0, 20.0, 5.0),
    "risk.atr_stop_mult": (0.3, 1.0, 0.1),
    "scoring.max_chase_24h_pct": (10.0, 40.0, 5.0),
}
TOGGLES = {"rescan.emergency_from_roe_pct": (None, 20.0)}   # half-sell rule off / on
NEVER = ("risk.risk_per_trade_pct", "risk.leverage", "risk.max_concurrent", "risk.max_position_pct")


def _get(cfg: Dict[str, Any], key: str) -> Any:
    d = cfg
    for part in key.split("."):
        d = d[part]
    return d


def _set(cfg: Dict[str, Any], key: str, value: Any) -> None:
    parts = key.split(".")
    d = cfg
    for part in parts[:-1]:
        d = d.setdefault(part, {})
    d[parts[-1]] = value


def candidates(cfg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The current settings plus every one-step move of one setting, inside the bounds."""
    out: Dict[str, Dict[str, Any]] = {"current": {}}
    for key, (lo, hi, step) in SEARCH.items():
        cur = float(_get(cfg, key))
        for v in (round(cur - step, 4), round(cur + step, 4)):
            if lo - 1e-9 <= v <= hi + 1e-9:
                if key == "rescan.stage1_roe_pct" and v > float(cfg["rescan"]["stage2_roe_pct"]):
                    continue   # breakeven must come before the profit lock
                out[f"{key} {cur:g} -> {v:g}"] = {key: v}
    for key, (off, on) in TOGGLES.items():
        cur = _get(cfg, key)
        new = on if cur is None else off
        out[f"{key} {cur} -> {new}"] = {key: new}
    for name, over in out.items():
        assert not any(k in NEVER for k in over), name
    return out


# ---- evaluation (fork-based pool shares the loaded data without copying it) -------------
_SERIES: Dict[str, Any] = {}
_BASE: Dict[str, Any] = {}
# each window: (quarters, whole period); the same window shifted by a day or two gives
# noticeably different quarter results, so candidates are judged on several shifts
_WINDOWS: List[Tuple[List[Tuple[int, int]], Tuple[int, int]]] = []


def _run(cfg: Dict[str, Any], a: int, b: int) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    bt = Backtester(cfg, _SERIES, a, b)
    report = bt.run()
    return report["result"], bt.store.data["closed"]


def giveback(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """How much of each winning trade's best ROE the exits handed back."""
    rows = []
    for t in trades:
        peak = float(t.get("peak_roe") or 0.0)
        if peak <= 5.0 or not t.get("exit"):
            continue
        side = 1 if t["direction"] == "LONG" else -1
        exit_roe = side * (t["exit"] / t["entry"] - 1) * 100 * t["leverage"]
        rows.append((peak, exit_roe))
    if not rows:
        return {"trades": 0}
    kept = [e / p for p, e in rows]
    return {"trades": len(rows), "median_peak_roe": round(statistics.median(p for p, _ in rows), 1),
            "median_exit_roe": round(statistics.median(e for _, e in rows), 1),
            "median_share_kept": round(statistics.median(kept), 2)}


def _evaluate(item: Tuple[str, Dict[str, Any]]) -> Dict[str, Any]:
    name, over = item
    cfg = copy.deepcopy(_BASE)
    for k, v in over.items():
        _set(cfg, k, v)
    bal = cfg["paper"]["starting_balance"]
    windows = []
    for periods, whole_span in _WINDOWS:
        quarters = [_run(cfg, a, b)[0]["return_pct"] for a, b in periods]
        whole, trades = _run(cfg, *whole_span)
        pnl = sorted(t["realized"] for t in trades)
        windows.append({"quarters": quarters,
                        "median_q": statistics.median(quarters), "worst_q": min(quarters),
                        "total": whole["return_pct"], "max_dd": whole["max_drawdown_pct"],
                        "trades": whole["trades"],
                        "ex_best3": round(sum(pnl[:-3]) / bal * 100, 1) if len(pnl) > 3 else 0.0,
                        "giveback": giveback(trades)})
    return {"name": name, "over": over, **windows[0], "windows": windows}


def passes(c: Dict[str, Any], cur: Dict[str, Any], t: Dict[str, Any]) -> List[str]:
    """Reasons a candidate fails the adoption rule (empty list = adopt)."""
    why = []
    if c["median_q"] < cur["median_q"] + t["min_gain_pct"]:
        why.append(f"median quarter {c['median_q']:.1f} < {cur['median_q']:.1f} + {t['min_gain_pct']}")
    if c["worst_q"] < cur["worst_q"]:
        why.append(f"worst quarter {c['worst_q']:.1f} < {cur['worst_q']:.1f}")
    if c["max_dd"] > cur["max_dd"] + t["max_dd_increase_pct"]:
        why.append(f"drawdown {c['max_dd']:.0f} > {cur['max_dd']:.0f} + {t['max_dd_increase_pct']}")
    if c["ex_best3"] < cur["ex_best3"]:
        why.append(f"without best 3 {c['ex_best3']:.0f} < {cur['ex_best3']:.0f}")
    if c["total"] < cur["total"]:
        why.append(f"total {c['total']:.0f} < {cur['total']:.0f}")
    return why


def passes_all(c: Dict[str, Any], cur: Dict[str, Any], t: Dict[str, Any]) -> List[str]:
    """The adoption rule must hold on every shifted window."""
    why = []
    for k, (cw, uw) in enumerate(zip(c["windows"], cur["windows"])):
        why += [f"window {k + 1}: {w}" for w in passes(cw, uw, t)]
    return why


def real_trades(cfg: Dict[str, Any], since_days: int) -> List[Dict[str, Any]]:
    path = DATA_DIR / "paper" / "state.json"
    if not path.exists():
        return []
    cutoff = time.time() - since_days * 86400
    out = []
    for t in json.loads(path.read_text()).get("closed", []):
        try:
            if datetime.fromisoformat(t["closed"]).timestamp() >= cutoff:
                out.append(t)
        except (KeyError, ValueError):
            continue
    return out


def _windows(end: int, days: int, quarters: int, shifts: List[int]):
    """One (quarters, whole) window per shift, each ending `shift` hours before `end`."""
    out = []
    for sh in shifts:
        e = end - sh * HOUR_MS
        start = e - days * DAY_MS
        span = (e - start) // quarters
        out.append(([(start + k * span, start + (k + 1) * span if k < quarters - 1 else e)
                     for k in range(quarters)], (start, e)))
    return out


def _load(cfg: Dict[str, Any], exchange: str, days: int, end: int, cache: Path, extra_h: int = 0) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Series for the window ending at `end`, and the config to backtest them with."""
    bcfg = copy.deepcopy(cfg)
    bcfg["backtest"]["universe_top_n"] = cfg["tuning"]["universe_top_n"]
    if exchange == "bybit":
        from .bybit import BybitHistory, BybitPublicClient
        client = BybitPublicClient(max(0.1, cfg["backtest"]["delay_seconds"]), cfg["http"]["timeout_seconds"])
        history: Any = BybitHistory(client, cache / "bybit")
        bcfg["paper"]["taker_fee"] = cfg["bybit"]["taker_fee"]
    else:
        client = PublicClient(cfg["backtest"]["delay_seconds"], cfg["http"]["timeout_seconds"])
        history = History(client, cache / "binance")
    return load_series(bcfg, history, client, end - days * DAY_MS - extra_h * HOUR_MS, end), bcfg


def _evaluate_all(series: Dict[str, Any], base: Dict[str, Any], windows: List[Any],
                  cands: Dict[str, Dict[str, Any]], workers: int) -> List[Dict[str, Any]]:
    global _SERIES, _BASE, _WINDOWS
    _SERIES, _BASE, _WINDOWS = series, base, windows
    with mp.get_context("fork").Pool(workers) as pool:
        return pool.map(_evaluate, list(cands.items()))


def tune(cfg: Dict[str, Any], dry_run: bool = False, workers: Optional[int] = None) -> Dict[str, Any]:
    """Screen one-step changes on the latest year; confirm the best on longer / other data."""
    t = cfg["tuning"]
    end = (int(time.time() * 1000) // HOUR_MS) * HOUR_MS
    workers = workers or max(1, min(6, (os.cpu_count() or 2) - 2))
    # fresh cache per run: the window moves weekly, so old files would only pile up
    cache = DATA_DIR / "history-tune"
    if not (cache / f"window_{end}").exists():
        shutil.rmtree(cache, ignore_errors=True)
        (cache / f"window_{end}").mkdir(parents=True)

    # 1. screening on the latest year
    shifts = list(t.get("shifts_hours") or [0])
    series, bcfg = _load(cfg, "binance", t["days"], end, cache, max(shifts))
    windows = _windows(end, t["days"], t["quarters"], shifts)
    cands = candidates(cfg)
    log.info("tuning: %d candidates on %d symbols, %d quarters", len(cands), len(series), t["quarters"])
    results = _evaluate_all(series, bcfg, windows, cands, workers)
    symbols = len(series)
    del series
    cur = next(r for r in results if r["name"] == "current")
    for r in results:
        r["fails"] = [] if r is cur else passes_all(r, cur, t)
    screened = sorted((r for r in results if r is not cur and not r["fails"]),
                      key=lambda r: (r["median_q"], r["worst_q"]), reverse=True)[:t["max_confirm"]]

    # 2. confirmation: a winner must also be no worse on every check on each confirm window
    #    (a change that only shines in the latest year is usually noise)
    confirmations: List[Dict[str, Any]] = []
    winners: List[Dict[str, Any]] = []
    if screened:
        survivors = {r["name"]: r for r in screened}
        loose = dict(t, min_gain_pct=0.0)
        for w in t["confirm"]:
            if not survivors:
                break
            log.info("confirming %d candidate(s) on %s %dd", len(survivors), w["exchange"], w["days"])
            series, ccfg = _load(cfg, w["exchange"], w["days"], end, cache, max(shifts))
            w2 = _windows(end, w["days"], w["quarters"], shifts)
            sub = {"current": {}} | {n: r["over"] for n, r in survivors.items()}
            res = _evaluate_all(series, ccfg, w2, sub, workers)
            del series
            ccur = next(r for r in res if r["name"] == "current")
            for r in res:
                if r is ccur:
                    continue
                r["fails"] = passes_all(r, ccur, loose)
                confirmations.append({"window": w, "current": ccur, "candidate": r})
                if r["fails"]:
                    survivors.pop(r["name"], None)
        winners = [r for r in screened if r["name"] in survivors]

    real = real_trades(cfg, t["days_real_trades"])
    report = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "window_days": t["days"], "symbols": symbols, "current": cur,
              "results": results, "confirmations": confirmations, "adopted": None,
              "real_trades": {"count": len(real), "giveback": giveback(real),
                              "realized_usd": round(sum(x["realized"] for x in real), 2)}}
    if winners and not dry_run:
        win = winners[0]
        learned = json.loads(LEARNED_FILE.read_text()) if LEARNED_FILE.exists() else {}
        for k, v in win["over"].items():
            _set(learned, k, v)
        LEARNED_FILE.write_text(json.dumps(learned, indent=2) + "\n")
        report["adopted"] = win["name"]
    elif winners:
        report["adopted"] = f"(dry run) would adopt: {winners[0]['name']}"
    if not dry_run:
        with open(HISTORY_FILE, "a") as fh:
            fh.write(json.dumps({k: report[k] for k in ("time", "window_days", "symbols", "adopted", "real_trades")}
                                | {"current": {k: cur[k] for k in ("median_q", "worst_q", "total", "max_dd", "ex_best3")},
                                   "winner": winners[0] if winners else None}) + "\n")
    return report


def summary(report: Dict[str, Any]) -> str:
    cur = report["current"]
    lines = [f"Weekly strategy check ({report['window_days']} days, {report['symbols']} coins)",
             f"Current: median quarter {cur['median_q']:+.1f}%, worst {cur['worst_q']:+.1f}%, "
             f"total {cur['total']:+.0f}%, drawdown {cur['max_dd']:.0f}%, without best 3 {cur['ex_best3']:+.0f}%"]
    if report["adopted"]:
        w = next(r for r in report["results"] if report["adopted"].endswith(r["name"]))
        lines.append(f"ADOPTED {w['name']}: median {w['median_q']:+.1f}%, worst {w['worst_q']:+.1f}%, "
                     f"total {w['total']:+.0f}%, drawdown {w['max_dd']:.0f}%")
    else:
        lines.append("No change: nothing beat the current settings on every check.")
    for c in report.get("confirmations", []):
        w, r = c["window"], c["candidate"]
        lines.append(f"  confirm {r['name']} on {w['exchange']} {w['days']}d: "
                     + ("passed" if not r["fails"] else "rejected (" + r["fails"][0] + ")"))
    g = cur["giveback"]
    if g.get("trades"):
        lines.append(f"Backtest winners kept {g['median_share_kept']:.0%} of their best profit "
                     f"(median peak {g['median_peak_roe']:+.0f}% ROE, exit {g['median_exit_roe']:+.0f}%)")
    rt = report["real_trades"]
    lines.append(f"Paper trades this period: {rt['count']}, realized ${rt['realized_usd']:+.2f}"
                 + (f", kept {rt['giveback']['median_share_kept']:.0%} of best profit"
                    if rt["giveback"].get("trades") else ""))
    return "\n".join(lines)
