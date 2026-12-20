"""Market features per symbol, computed from public futures data."""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional, Sequence


@dataclass
class Features:
    symbol: str
    last_price: float
    chg_24h_pct: float
    chg_7d_pct: float
    quote_volume_usd: float          # futures 24h quote volume
    spot_quote_volume_usd: float     # 0 if no spot market
    funding_rate: float              # last funding rate, e.g. 0.0001 = 0.01%
    oi_change_48h_pct: Optional[float]
    price_change_48h_pct: Optional[float]
    velocity_ratio: Optional[float]  # last 15m volume vs typical 15m volume (5m bars)
    chg_1h_pct: Optional[float]
    drawdown_from_7d_high_pct: float
    atr_pct: Optional[float]         # 14d average true range as % of price
    listing_age_days: Optional[float]
    trend_4h: List[int]              # last three 4h candles: +1 up, -1 down, 0 flat
    # --- inputs for the "v2" scoring profile (None when unavailable) ---
    last3_1h_pct: Optional[float] = None     # move over the last three closed 1h candles
    last3_4h_pct: Optional[float] = None     # move over the last three closed 4h candles
    entry_changes: Optional[List[float]] = None  # last3 move on each entry timeframe (5m, 1m)
    micro_vol_vs_avg: Optional[float] = None     # best of 1m/5m: latest volume / prior average
    micro_accel: Optional[float] = None          # best of 1m/5m: last 3 volume / previous 3
    micro_range_vs_avg: Optional[float] = None   # best of 1m/5m: latest range / prior average
    macro_vol_vs_avg: Optional[float] = None     # daily
    macro_accel: Optional[float] = None          # daily
    oi_value_usd: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def pct(a: float, b: float) -> float:
    return (a / b - 1.0) * 100.0 if b else 0.0


def kline_fields(row: Sequence[Any]) -> Dict[str, float]:
    # [openTime, open, high, low, close, volume, closeTime, quoteVolume, ...]
    return {"open": float(row[1]), "high": float(row[2]), "low": float(row[3]),
            "close": float(row[4]), "quote_volume": float(row[7])}


def change_over(klines: List[List[Any]], bars: int) -> Optional[float]:
    if len(klines) < bars + 1:
        return None
    return pct(float(klines[-1][4]), float(klines[-1 - bars][4]))


def atr_pct(daily: List[List[Any]], period: int = 14) -> Optional[float]:
    if len(daily) < period + 1:
        return None
    rows = [kline_fields(r) for r in daily]
    trs = []
    for prev, cur in zip(rows[-period - 1:-1], rows[-period:]):
        trs.append(max(cur["high"] - cur["low"], abs(cur["high"] - prev["close"]),
                       abs(cur["low"] - prev["close"])))
    last = rows[-1]["close"]
    return (sum(trs) / len(trs)) / last * 100.0 if last else None


def velocity_ratio(k5m: List[List[Any]], recent_bars: int = 3) -> Optional[float]:
    """Volume in the most recent 15 minutes relative to the average 15-minute volume before it."""
    if len(k5m) < recent_bars * 4:
        return None
    vols = [float(r[7]) for r in k5m]
    recent = sum(vols[-recent_bars:])
    history = vols[:-recent_bars]
    avg_window = sum(history) / len(history) * recent_bars
    return recent / avg_window if avg_window else None


def tf_stats(klines: List[List[Any]]) -> Dict[str, Optional[float]]:
    """Velocity statistics for one timeframe, from closed candles (oldest first)."""
    out: Dict[str, Optional[float]] = {"vol_vs_avg": None, "accel": None, "range_vs_avg": None,
                                       "last3_pct": None}
    if len(klines) < 4:
        return out
    vols = [float(k[7]) for k in klines]
    ranges = [float(k[2]) - float(k[3]) for k in klines]
    avg_v = sum(vols[:-1]) / (len(vols) - 1)
    avg_r = sum(ranges[:-1]) / (len(ranges) - 1)
    out["vol_vs_avg"] = vols[-1] / avg_v if avg_v > 0 else None
    out["range_vs_avg"] = ranges[-1] / avg_r if avg_r > 0 else None
    if len(vols) >= 6 and sum(vols[-6:-3]) > 0:
        out["accel"] = sum(vols[-3:]) / sum(vols[-6:-3])
    first_open = float(klines[-3][1])
    out["last3_pct"] = pct(float(klines[-1][4]), first_open) if first_open else None
    return out


def best(values: List[Optional[float]]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return max(vals) if vals else None


def candle_direction(row: Sequence[Any], flat_pct: float = 0.1) -> int:
    o, c = float(row[1]), float(row[4])
    move = pct(c, o)
    if move > flat_pct:
        return 1
    if move < -flat_pct:
        return -1
    return 0


def oi_change(hist: List[Dict[str, Any]], hours: int = 48) -> Optional[float]:
    if len(hist) < 2:
        return None
    vals = [float(h["sumOpenInterestValue"]) for h in hist]
    start = vals[max(0, len(vals) - 1 - hours)]
    return pct(vals[-1], start)


def build_features(symbol: str, ticker: Dict[str, Any], spot_volume: float, funding: float,
                   daily: List[List[Any]], hourly: List[List[Any]], k5m: List[List[Any]],
                   k4h: List[List[Any]], oi_hist: List[Dict[str, Any]],
                   onboard_ms: Optional[int], now_ms: int,
                   k1m: Optional[List[List[Any]]] = None) -> Features:
    last = float(ticker["lastPrice"])
    # the final row of each kline list is still forming: v2 statistics use closed candles only
    s1h, s4h = tf_stats(hourly[:-1]), tf_stats(k4h[:-1])
    s5m, s1m = tf_stats(k5m[:-1]), tf_stats((k1m or [])[:-1])
    s1d = tf_stats(daily[:-1])
    entry = [x["last3_pct"] for x in (s5m, s1m) if x["last3_pct"] is not None]
    oi_val = float(oi_hist[-1]["sumOpenInterestValue"]) if oi_hist else None
    highs = [float(r[2]) for r in daily[-7:]] or [last]
    high_7d = max(highs + [last])
    return Features(
        symbol=symbol,
        last_price=last,
        chg_24h_pct=float(ticker["priceChangePercent"]),
        chg_7d_pct=change_over(daily, 7) if len(daily) >= 8 else (pct(last, float(daily[0][1])) if daily else 0.0),
        quote_volume_usd=float(ticker["quoteVolume"]),
        spot_quote_volume_usd=spot_volume,
        funding_rate=funding,
        oi_change_48h_pct=oi_change(oi_hist, 48),
        price_change_48h_pct=change_over(hourly, 48),
        velocity_ratio=velocity_ratio(k5m),
        chg_1h_pct=change_over(hourly, 1),
        drawdown_from_7d_high_pct=(1 - last / high_7d) * 100.0 if high_7d else 0.0,
        atr_pct=atr_pct(daily),
        listing_age_days=(now_ms - onboard_ms) / 86_400_000 if onboard_ms else None,
        # last three *closed* 4h candles (the final row is still forming)
        trend_4h=[candle_direction(r) for r in (k4h[-4:-1] if len(k4h) >= 4 else k4h)],
        last3_1h_pct=s1h["last3_pct"], last3_4h_pct=s4h["last3_pct"],
        entry_changes=entry or None,
        micro_vol_vs_avg=best([s5m["vol_vs_avg"], s1m["vol_vs_avg"]]),
        micro_accel=best([s5m["accel"], s1m["accel"]]),
        micro_range_vs_avg=best([s5m["range_vs_avg"], s1m["range_vs_avg"]]),
        macro_vol_vs_avg=s1d["vol_vs_avg"], macro_accel=s1d["accel"],
        oi_value_usd=oi_val,
    )
