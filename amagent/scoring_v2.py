"""Scoring profile "v2": tiered, momentum-continuation scoring.

Tiers (default points, all in config `scoring_v2`):
  T1 attention        +2 two or more sources / +1 one source
  T2 7d momentum      +3 > 20% / +2 > 5% / +1 > 0% / -2 negative
  T3 volume           +2 heavy / +1 moderate / -1 thin; below the gate the verdict is capped
  T4 futures          +1 heavy open interest; funding +2 squeeze / +1 mild squeeze / -1 crowded
  T5 continuation     macro: +1 when 7d and 24h are both up
                      entry: +2 all / +1 some / -1 none of the entry timeframes moving up
  T7 movers           +3 short-term mover (|1h| or |4h| move over three candles past threshold)
                      +2 on the 24h gainers list; -1 neither (attention without movement = noise)
                      +2 open interest up > 10% in 48h
  T8 velocity         micro (5m/1m): +2 surging / +1 elevated / -2 dead volume; +1 accelerating;
                      +1 explosive range. macro (1d): +1 surging volume; +1 accelerating
Direction: SHORT only when 7d < 0, funding > threshold and attention is bearish; otherwise LONG
when 7d > 0, funding shows a squeeze, or 24h > 5%; else no trade.
Stop: tiered (default / new listing / volatile when |7d| exceeds a threshold).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .attention import AttentionSignal
from .features import Features
from .scoring import CANDIDATE, LONG, NONE, SHORT, STRONG, WATCHLIST, Scored


def stop_pct_for(f: Features, cfg: Dict[str, Any]) -> float:
    t = cfg["scoring_v2"]["stops"]
    if abs(f.chg_7d_pct) > t["volatile_threshold_7d_pct"]:
        return t["volatile_stop_pct"]
    if f.listing_age_days is not None and f.listing_age_days <= cfg["risk"]["new_listing_days"]:
        return t["new_coin_stop_pct"]
    return t["default_stop_pct"]


def score_v2(f: Features, att: Optional[AttentionSignal], gainer_rank: Optional[int],
             cfg: Dict[str, Any]) -> Scored:
    c = cfg["scoring_v2"]
    r = cfg["risk"]
    pts = 0
    why: List[str] = []

    def add(n: int, text: str) -> None:
        nonlocal pts
        pts += n
        why.append(f"{text} {n:+d}")

    # T1 attention
    if att:
        add(2 if att.strength >= 2 else 1, f"T1 attention x{att.strength}")

    # T2 7d momentum
    m = c["momentum_7d"]
    c7 = f.chg_7d_pct
    if c7 > m["explosive_pct"]:
        add(m["explosive_score"], f"T2 7d {c7:+.1f}% explosive")
    elif c7 > m["solid_pct"]:
        add(m["solid_score"], f"T2 7d {c7:+.1f}% solid")
    elif c7 > m["mild_pct"]:
        add(m["mild_score"], f"T2 7d {c7:+.1f}% mild")
    else:
        add(m["negative_score"], f"T2 7d {c7:+.1f}% negative")

    # T3 volume (spot when the coin has a spot market, else futures)
    v = c["volume"]
    vol = f.spot_quote_volume_usd or f.quote_volume_usd
    gated = vol < v["gate_usd"]
    if vol > v["heavy_usd"]:
        add(v["heavy_score"], f"T3 volume ${vol/1e6:.0f}M heavy")
    elif vol > v["moderate_usd"]:
        add(v["moderate_score"], f"T3 volume ${vol/1e6:.0f}M moderate")
    elif vol < v["thin_usd"]:
        add(v["thin_score"], f"T3 volume ${vol/1e6:.1f}M thin")

    # T4 futures positioning
    fu = c["futures"]
    if f.oi_value_usd is not None and f.oi_value_usd > fu["oi_heavy_usd"]:
        add(fu["oi_heavy_score"], f"T4 OI ${f.oi_value_usd/1e6:.0f}M heavy")
    fr = f.funding_rate
    if fr < fu["squeeze_threshold"]:
        add(fu["squeeze_score"], f"T4 funding {fr*100:.4f}% squeeze")
    elif fr < fu["mild_squeeze_threshold"]:
        add(fu["mild_squeeze_score"], f"T4 funding {fr*100:.4f}% mild squeeze")
    elif fr > fu["crowded_threshold"]:
        add(fu["crowded_score"], f"T4 funding {fr*100:.4f}% crowded longs")

    # T5 momentum continuation: macro trend + entry timing
    mc = c["continuation"]
    if c7 > 0 and f.chg_24h_pct > 0:
        add(mc["macro_both_up_score"], f"T5 macro 7d and 24h up")
    if f.entry_changes:
        up = sum(1 for x in f.entry_changes if x >= mc["entry_threshold_pct"])
        if up == len(f.entry_changes):
            add(mc["entry_all_score"], "T5 entry: all short timeframes up")
        elif up:
            add(mc["entry_some_score"], "T5 entry: some short timeframes up")
        else:
            add(mc["entry_none_score"], "T5 entry: not moving now")

    # T7 movers (highest priority), gainers list, OI build-up
    lc = c["movers"]
    mover = any(x is not None and abs(x) >= th for x, th in (
        (f.last3_1h_pct, lc["mover_1h_pct"]), (f.last3_4h_pct, lc["mover_4h_pct"])))
    on_list = gainer_rank is not None
    if mover:
        add(lc["mover_score"], f"T7 short-term mover (1h {f.last3_1h_pct or 0:+.1f}%, 4h {f.last3_4h_pct or 0:+.1f}%)")
    if on_list:
        add(lc["gainers_score"], f"T7 gainers #{gainer_rank}")
    if not mover and not on_list:
        add(lc["not_moving_score"], "T7 not moving")
    if f.oi_change_48h_pct is not None and f.oi_change_48h_pct > lc["oi_48h_pct"]:
        add(lc["oi_48h_score"], f"T7 OI 48h {f.oi_change_48h_pct:+.0f}%")

    # T8 velocity
    ve = c["velocity"]
    mv = f.micro_vol_vs_avg
    if mv is not None:
        if mv >= ve["micro_surging"]:
            add(ve["micro_surging_score"], f"T8 micro volume {mv:.1f}x surging")
        elif mv >= ve["micro_elevated"]:
            add(ve["micro_elevated_score"], f"T8 micro volume {mv:.1f}x elevated")
        elif mv <= ve["micro_dead"]:
            add(ve["micro_dead_score"], f"T8 micro volume {mv:.1f}x dead")
    if f.micro_accel is not None and f.micro_accel >= ve["micro_accel"]:
        add(ve["micro_accel_score"], f"T8 micro accel {f.micro_accel:.1f}x")
    if f.micro_range_vs_avg is not None and f.micro_range_vs_avg >= ve["micro_range"]:
        add(ve["micro_range_score"], f"T8 micro range {f.micro_range_vs_avg:.1f}x")
    if f.macro_vol_vs_avg is not None and f.macro_vol_vs_avg >= ve["macro_surging"]:
        add(ve["macro_surging_score"], f"T8 daily volume {f.macro_vol_vs_avg:.1f}x")
    if f.macro_accel is not None and f.macro_accel >= ve["macro_accel"]:
        add(ve["macro_accel_score"], f"T8 daily accel {f.macro_accel:.1f}x")

    # verdict
    if pts >= c["strong_min"]:
        verdict = STRONG
    elif pts >= c["candidate_min"]:
        verdict = CANDIDATE
    else:
        verdict = WATCHLIST
    if gated and verdict in (STRONG, CANDIDATE):
        verdict = WATCHLIST
        why.append("gated: thin volume caps verdict")

    # direction
    sc = c["short_conditions"]
    bearish = att is not None and att.sentiment == "bear"
    if c7 < 0 and fr > sc["funding_above"] and (bearish or not sc["require_bearish_attention"]):
        direction = SHORT
    elif c7 > 0 or fr < fu["squeeze_threshold"] or f.chg_24h_pct > 5:
        direction = LONG
    else:
        direction = NONE
    if direction == NONE:
        verdict = WATCHLIST

    chase = c.get("max_chase_24h_pct")
    if chase is not None and direction != NONE and (1 if direction == LONG else -1) * f.chg_24h_pct > chase:
        why.append(f"24h {f.chg_24h_pct:+.0f}% already extended: no chase")
        verdict = WATCHLIST

    leverage = {STRONG: r["max_leverage"], CANDIDATE: r["candidate_leverage"]}.get(verdict, 0)
    out = Scored(f.symbol, pts, verdict, direction, leverage, why, gated, f, gainer_rank, att)
    out.stop_pct = stop_pct_for(f, cfg)
    return out
