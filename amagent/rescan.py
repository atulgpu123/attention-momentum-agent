"""The periodic position rescan: hold winners, scale out gradually when the odds turn.

Every interval, for each open position:
  * if the trend still favours us -> HOLD (and ratchet the stop as profit grows)
  * if it has turned against us while in profit -> sell a small slice (graduated take-profit)
  * a fast give-back of profit -> sell half
  * near liquidation -> close
  * losing but above the stop -> HOLD and let the exchange stop do its job
"""
from __future__ import annotations

from datetime import datetime

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

HOLD, TAKE_PROFIT, CLOSE, ALERT = "HOLD", "TAKE_PROFIT", "CLOSE", "ALERT"


@dataclass
class Decision:
    action: str
    sell_fraction: float = 0.0
    new_stop: Optional[float] = None
    reason: str = ""


def roe_pct(pos: Dict[str, Any], price: float) -> float:
    s = 1 if pos["direction"] == "LONG" else -1
    return s * (price / pos["entry"] - 1) * 100 * pos["leverage"]


def liquidation_price(pos: Dict[str, Any]) -> float:
    """Approximate isolated-margin liquidation price (ignores maintenance margin and fees)."""
    move = 1 / pos["leverage"]
    return pos["entry"] * (1 - move) if pos["direction"] == "LONG" else pos["entry"] * (1 + move)


def _better(direction: str, a: Optional[float], b: float) -> float:
    """Return the tighter (more protective) of two stops."""
    if a is None:
        return b
    return max(a, b) if direction == "LONG" else min(a, b)


def assess(pos: Dict[str, Any], price: float, trend_4h: List[int], cfg: Dict[str, Any],
           now: Optional[datetime] = None) -> Decision:
    c = cfg["rescan"]
    d = pos["direction"]
    s = 1 if d == "LONG" else -1
    roe = roe_pct(pos, price)
    peak = max(pos.get("peak_roe", roe), roe)
    pos["peak_roe"] = peak
    if d == "LONG":
        pos["best_price"] = max(pos.get("best_price", price), price)
    else:
        pos["best_price"] = min(pos.get("best_price", price), price)

    in_favour = sum(1 for x in trend_4h if x * s > 0)
    against = sum(1 for x in trend_4h if x * s < 0)
    favourable = in_favour >= 2  # "P(up) > P(down)" in the simplified model

    # 1. liquidation proximity
    liq = liquidation_price(pos)
    room = abs(pos["entry"] - liq)
    if room and abs(price - liq) / room <= c["liq_alert_frac"]:
        return Decision(CLOSE, 1.0, None, f"within {c['liq_alert_frac']:.0%} of liquidation (~{liq:.6g})")

    # 2. emergency give-back
    if c.get("emergency_from_roe_pct") is not None and peak >= c["emergency_from_roe_pct"] \
            and roe < c["emergency_to_roe_pct"]:
        return Decision(TAKE_PROFIT, c["emergency_sell_frac"], None,
                        f"ROE fell from {peak:.1f}% to {roe:.1f}%: sell {c['emergency_sell_frac']:.0%}")

    # 2b. time stop: a trade that has gone nowhere ties up margin
    ts = c.get("time_stop_hours")
    if ts and now is not None and pos.get("opened"):
        held_h = (now - datetime.fromisoformat(pos["opened"])).total_seconds() / 3600
        if held_h >= ts and peak < c.get("time_stop_min_peak_roe_pct", 0.0):
            return Decision(CLOSE, 1.0, None, f"time stop: {held_h:.0f}h without reaching "
                                              f"{c.get('time_stop_min_peak_roe_pct', 0.0):.0f}% ROE")

    if roe <= 0:
        return Decision(HOLD, reason=f"ROE {roe:.1f}%: trusting the stop")

    # 3. stop ratchet by profit stage
    entry = pos["entry"]
    new_stop = pos.get("stop")
    stage = 0
    if roe >= c["stage1_roe_pct"]:
        stage = 1
        new_stop = _better(d, new_stop, entry)  # breakeven
    if roe >= c["stage2_roe_pct"]:
        stage = 2
        new_stop = _better(d, new_stop, entry * (1 + s * c["stage2_lock_pct"] / 100))
    if roe >= c["stage3_roe_pct"]:
        stage = 3
        trail = pos["best_price"] * (1 - s * c["trail_pct"] / 100)
        new_stop = _better(d, new_stop, trail)
    stop_changed = new_stop is not None and new_stop != pos.get("stop")

    # 4. full trend reversal on a runner -> exit
    if stage == 3 and against == len(trend_4h) == 3:
        return Decision(CLOSE, 1.0, None, "runner: three 4h candles against us")

    if favourable or stage == 0:
        return Decision(HOLD, 0.0, new_stop if stop_changed else None,
                        f"ROE {roe:.1f}%, trend {in_favour}/3 in favour: hold")

    frac = {1: c["stage1_sell_frac"], 2: c["stage2_sell_frac"], 3: c["stage3_sell_frac"]}[stage]
    return Decision(TAKE_PROFIT, frac, new_stop if stop_changed else None,
                    f"ROE {roe:.1f}% (stage {stage}), trend turned: sell {frac:.0%}")
