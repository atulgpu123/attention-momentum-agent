"""Score a candidate, choose a direction and a leverage tier.

Pure functions: no I/O, so they are easy to test and tune.

Signal families (max points):
  attention          +2   flagged on social feeds by 1 / 2+ independent sources
  pump list          +3   rank on the 24h futures gainers list
  OI divergence      +3   open interest surged while price stayed flat (pre-positioning)
  momentum (7d)      +2/-2 in the trade direction
  liquidity          +2/-1 futures 24h quote volume; below the gate caps the verdict
  funding            +2/-1 funding paid by the crowded side in our favour
  velocity           +2/-1 last-15m volume vs typical, moving our way
  coin pool          +1   young listing or historically volatile
  pullback           +1   long in an uptrend that has pulled back
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .attention import AttentionSignal
from .features import Features

LONG, SHORT, NONE = "LONG", "SHORT", "NONE"
STRONG, CANDIDATE, WATCHLIST = "STRONG_CANDIDATE", "CANDIDATE", "WATCHLIST"


@dataclass
class Scored:
    symbol: str
    score: int
    verdict: str
    direction: str
    leverage: int
    reasons: List[str] = field(default_factory=list)
    gated: bool = False
    features: Optional[Features] = None
    gainer_rank: Optional[int] = None
    attention: Optional[AttentionSignal] = None
    stop_pct: Optional[float] = None   # set by profiles with their own stop tiers

    def summary(self) -> Dict[str, Any]:
        f = self.features
        return {
            "symbol": self.symbol, "score": self.score, "verdict": self.verdict,
            "direction": self.direction, "leverage": self.leverage,
            "chg_7d_pct": round(f.chg_7d_pct, 1) if f else None,
            "funding_pct": round(f.funding_rate * 100, 4) if f else None,
            "oi_48h_pct": round(f.oi_change_48h_pct, 1) if f and f.oi_change_48h_pct is not None else None,
            "velocity": round(f.velocity_ratio, 2) if f and f.velocity_ratio is not None else None,
            "gainer_rank": self.gainer_rank,
            "attention": self.attention.sources if self.attention else [],
            "reasons": self.reasons,
        }


def choose_direction(f: Features, att: Optional[AttentionSignal], c: Dict[str, Any]) -> str:
    if f.funding_rate <= c["funding_squeeze"]:
        return LONG  # shorts are paying: squeeze fuel
    bearish_att = att is not None and att.sentiment == "bear"
    if f.chg_7d_pct <= c["momentum_negative_pct"] and f.funding_rate >= c["funding_crowded"]:
        return SHORT  # falling and longs still crowded
    if f.chg_7d_pct < 0 and bearish_att:
        return SHORT
    if f.chg_7d_pct >= 0:
        return LONG
    return NONE


def score_candidate(f: Features, att: Optional[AttentionSignal], gainer_rank: Optional[int],
                    cfg: Dict[str, Any], loser_rank: Optional[int] = None) -> Scored:
    if cfg["scoring"].get("profile") == "v2":
        from .scoring_v2 import score_v2
        return score_v2(f, att, gainer_rank, cfg)
    if cfg["scoring"].get("profile") == "lana":
        from .scoring_lana import score_lana
        return score_lana(f, att, gainer_rank, cfg, loser_rank)
    c = cfg["scoring"]
    r = cfg["risk"]
    reasons: List[str] = []
    pts = 0
    direction = choose_direction(f, att, c)
    s = 1 if direction == LONG else -1

    if att:
        add = 2 if att.strength >= 2 else 1
        pts += add
        reasons.append(f"attention x{att.strength} ({att.sentiment}) +{add}")

    if gainer_rank is not None:
        add = 3 if gainer_rank <= c["gainer_top_rank"] else 2
        pts += add
        reasons.append(f"gainers #{gainer_rank} +{add}")

    oi, p48 = f.oi_change_48h_pct, f.price_change_48h_pct
    if oi is not None and p48 is not None:
        if oi >= c["oi_surge_pct"] and abs(p48) <= c["oi_flat_price_pct"]:
            pts += 3
            reasons.append(f"OI divergence {oi:+.0f}% vs price {p48:+.1f}% +3")
        elif oi >= c["oi_mild_pct"] and s * p48 > 0:
            pts += 1
            reasons.append(f"OI rising {oi:+.0f}% with price +1")

    m = s * f.chg_7d_pct
    if m >= c["momentum_strong_pct"]:
        pts += 2; reasons.append(f"7d {f.chg_7d_pct:+.0f}% strong +2")
    elif m >= c["momentum_solid_pct"]:
        pts += 1; reasons.append(f"7d {f.chg_7d_pct:+.0f}% solid +1")
    elif m <= c["momentum_negative_pct"]:
        pts -= 2; reasons.append(f"7d {f.chg_7d_pct:+.0f}% against -2")

    gated = f.quote_volume_usd < c["volume_gate_usd"]
    if f.quote_volume_usd >= c["volume_heavy_usd"]:
        pts += 2; reasons.append("heavy volume +2")
    elif not gated:
        pts += 1; reasons.append("adequate volume +1")
    else:
        pts -= 1; reasons.append(f"thin volume ${f.quote_volume_usd/1e6:.1f}M -1 (gated)")

    fr = s * f.funding_rate  # negative = the other side pays us
    if fr <= -c["funding_extreme"]:
        pts += 2; reasons.append(f"funding {f.funding_rate*100:+.3f}% in our favour +2")
    elif fr < 0:
        pts += 1; reasons.append(f"funding {f.funding_rate*100:+.3f}% in our favour +1")
    elif fr >= c["funding_extreme"]:
        pts -= 1; reasons.append(f"funding {f.funding_rate*100:+.3f}% against -1")

    v, h1 = f.velocity_ratio, f.chg_1h_pct
    if v is not None:
        moving_our_way = h1 is not None and s * h1 > 0
        if v >= c["velocity_hot"] and moving_our_way:
            pts += 2; reasons.append(f"velocity {v:.1f}x hot +2")
        elif v >= c["velocity_ok"] and moving_our_way:
            pts += 1; reasons.append(f"velocity {v:.1f}x +1")
        elif v < c["velocity_dead"]:
            pts -= 1; reasons.append(f"velocity {v:.2f}x dead -1")

    young = f.listing_age_days is not None and f.listing_age_days <= c["young_listing_days"]
    volatile = f.atr_pct is not None and f.atr_pct >= c["high_atr_pct"]
    if young or volatile:
        pts += 1; reasons.append("young/volatile coin pool +1")

    if (direction == LONG and f.chg_7d_pct >= c["momentum_solid_pct"]
            and c["pullback_min_pct"] <= f.drawdown_from_7d_high_pct <= c["pullback_max_pct"]):
        pts += 1; reasons.append(f"pullback {f.drawdown_from_7d_high_pct:.0f}% in uptrend +1")

    if pts >= c["strong_score"]:
        verdict = STRONG
    elif pts >= c["candidate_score"]:
        verdict = CANDIDATE
    else:
        verdict = WATCHLIST
    chase = c.get("max_chase_24h_pct")
    if chase is not None and s * f.chg_24h_pct > chase:
        reasons.append(f"24h {f.chg_24h_pct:+.0f}% already extended: no chase")
        verdict = WATCHLIST
    if gated or direction == NONE:
        verdict = WATCHLIST

    leverage = {STRONG: r["max_leverage"], CANDIDATE: r["candidate_leverage"]}.get(verdict, 0)
    return Scored(f.symbol, pts, verdict, direction, leverage, reasons, gated, f, gainer_rank, att)
