"""Position sizing and account-level guardrails."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class Sizing:
    qty: float
    notional: float
    margin: float
    stop_price: float
    risk_usd: float
    leverage: int


def sizing_balance(balance: float, risk: Dict[str, Any]) -> float:
    """Balance used for sizing: never more than `max_capital_usd` if that is set."""
    cap = risk.get("max_capital_usd")
    return min(balance, float(cap)) if cap else balance


def stop_price(entry: float, direction: str, stop_pct: float) -> float:
    return entry * (1 - stop_pct / 100) if direction == "LONG" else entry * (1 + stop_pct / 100)


def size_position(balance: float, entry: float, direction: str, leverage: int, risk: Dict[str, Any],
                  new_listing: bool = False, atr_pct: Optional[float] = None,
                  stop_pct_override: Optional[float] = None) -> Optional[Sizing]:
    """Size a trade.

    percent mode: margin = max_position_pct of balance, stop at stop_pct from entry.
    fixed mode:   quantity chosen so hitting the stop loses fixed_loss_usd; margin capped
                  at max_position_pct (risk shrinks if the cap binds).
    atr mode:     stop distance = atr_stop_mult x daily ATR%, clamped to
                  [stop_pct, max_stop_pct]; quantity chosen so hitting the stop loses
                  risk_per_trade_pct of balance; margin capped at max_position_pct.
    New listings get a wider stop (stop_pct x new_listing_stop_mult).
    """
    if entry <= 0 or leverage <= 0 or balance <= 0:
        return None
    pct_dist = risk["stop_pct"]
    if risk["stop_mode"] == "atr" and atr_pct:
        pct_dist = min(max(risk["atr_stop_mult"] * atr_pct, risk["stop_pct"]), risk["max_stop_pct"])
    pct_dist *= risk["new_listing_stop_mult"] if new_listing else 1.0
    if stop_pct_override:
        pct_dist = stop_pct_override  # the scoring profile already chose a stop tier
    stop = stop_price(entry, direction, pct_dist)
    per_unit_loss = abs(entry - stop)
    max_margin = balance * risk["max_position_pct"] / 100

    if risk["stop_mode"] == "fixed":
        qty = risk["fixed_loss_usd"] / per_unit_loss
        margin = qty * entry / leverage
        if margin > max_margin:
            qty *= max_margin / margin
    elif risk["stop_mode"] == "atr":
        qty = balance * risk["risk_per_trade_pct"] / 100 / per_unit_loss
        margin = qty * entry / leverage
        if margin > max_margin:
            qty *= max_margin / margin
    elif risk["stop_mode"] == "percent":
        qty = max_margin * leverage / entry
    else:
        raise ValueError(f"unknown stop_mode {risk['stop_mode']!r}")

    notional = qty * entry
    if notional < risk["min_notional_usd"]:
        return None
    return Sizing(qty, notional, notional / leverage, stop, qty * per_unit_loss, leverage)


class RiskGuard:
    """Decides whether a new trade is allowed, and pauses trading when limits are hit."""

    def __init__(self, risk: Dict[str, Any]):
        self.r = risk

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def roll_periods(self, st: Dict[str, Any], equity: float, now: Optional[datetime] = None) -> None:
        now = now or self._now()
        today = now.date().isoformat()
        if st.get("day") != today:
            st["day"] = today
            st["day_start_equity"] = equity
            st["trades_today"] = 0
        week = f"{now.isocalendar()[0]}-W{now.isocalendar()[1]:02d}"
        if st.get("week") != week:
            st["week"] = week
            st["week_peak_equity"] = equity
        st["week_peak_equity"] = max(st.get("week_peak_equity", equity), equity)

    def check_limits(self, st: Dict[str, Any], equity: float, now: Optional[datetime] = None) -> Optional[str]:
        """Return a pause reason if a daily/weekly limit is breached (and set the pause)."""
        now = now or self._now()
        self.roll_periods(st, equity, now)
        paused = st.get("paused_until")
        if paused and now < datetime.fromisoformat(paused):
            return None  # already paused: never extend an existing pause
        day_loss = (st["day_start_equity"] - equity) / st["day_start_equity"] * 100 if st["day_start_equity"] else 0
        if day_loss >= self.r["max_daily_loss_pct"]:
            tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            st["paused_until"] = tomorrow.isoformat()
            return f"daily loss {day_loss:.1f}% >= {self.r['max_daily_loss_pct']}%"
        dd = (st["week_peak_equity"] - equity) / st["week_peak_equity"] * 100 if st["week_peak_equity"] else 0
        if dd >= self.r["max_weekly_drawdown_pct"]:
            st["paused_until"] = (now + timedelta(days=7)).isoformat()
            st["needs_review"] = True
            return f"weekly drawdown {dd:.1f}% >= {self.r['max_weekly_drawdown_pct']}%"
        return None

    def can_open(self, st: Dict[str, Any], symbol: str, equity: float,
                 now: Optional[datetime] = None) -> Tuple[bool, str]:
        now = now or self._now()
        if st.get("killed"):
            return False, "kill switch active (run `resume` to re-enable)"
        paused = st.get("paused_until")
        if paused and now < datetime.fromisoformat(paused):
            return False, f"paused until {paused}"
        reason = self.check_limits(st, equity, now)
        if reason:
            return False, f"paused: {reason}"
        positions = st.get("positions", {})
        if symbol in positions:
            return False, "already holding"
        if len(positions) >= self.r["max_concurrent"]:
            return False, f"max concurrent positions ({self.r['max_concurrent']})"
        if st.get("trades_today", 0) >= self.r["max_trades_per_day"]:
            return False, f"max trades per day ({self.r['max_trades_per_day']})"
        return True, "ok"

    def leverage_for(self, st: Dict[str, Any], proposed: int) -> int:
        lev = min(proposed, self.r["max_leverage"])
        if st.get("total_trades", 0) == 0:
            lev = min(lev, self.r["first_trade_leverage"])
        return max(lev, 1)


def regime_allows(direction: str, daily_closes: List[float], cfg: Dict[str, Any]) -> bool:
    """Market regime gate: longs only while the reference coin (BTC) is above its moving
    average, shorts only while below. Always true when the filter is off or data is short."""
    rf = cfg.get("regime_filter") or {}
    n = rf.get("sma_days", 20)
    if not rf.get("enabled") or len(daily_closes) < n:
        return True
    sma = sum(daily_closes[-n:]) / n
    above = daily_closes[-1] > sma
    return above if direction == "LONG" else not above
