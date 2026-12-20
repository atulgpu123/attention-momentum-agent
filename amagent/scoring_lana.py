"""'Lana' profile: her v1 selection rules as documented in the photographed repo.

  * buy the biggest movers on the futures gainers list (top `top_gainers`)
  * long only ("only follow the trend in one direction")
  * stop loss a fixed `stop_pct` below entry (v1: 20%)
  * attention (Square heat in her setup; here CoinGecko trending + manual entries)
    only ranks candidates: gainers that are also hot go first

Exits come from the normal 15-minute rescan; config/lana.json sets her staged
take-profit spec there. No technical filters, by design: she did not use any.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .attention import AttentionSignal
from .features import Features
from .scoring import LONG, NONE, STRONG, WATCHLIST, Scored


def score_lana(f: Features, att: Optional[AttentionSignal], gainer_rank: Optional[int],
               cfg: Dict[str, Any]) -> Scored:
    lc = cfg["lana"]
    hot = att is not None and att.sentiment != "bear"
    if gainer_rank is None or gainer_rank > lc["top_gainers"]:
        why = "not on the gainers list" if gainer_rank is None else f"gainers #{gainer_rank}: outside top {lc['top_gainers']}"
        return Scored(f.symbol, 0, WATCHLIST, NONE, 0, [why], features=f, gainer_rank=gainer_rank, attention=att)
    if f.chg_24h_pct <= 0:
        return Scored(f.symbol, 0, WATCHLIST, NONE, 0, ["24h change not positive"],
                      features=f, gainer_rank=gainer_rank, attention=att)
    score = 100 - gainer_rank + (50 if hot else 0)
    reasons = [f"gainers #{gainer_rank} (+{f.chg_24h_pct:.0f}% in 24h)"]
    if hot:
        reasons.append("also hot on attention feeds: " + ",".join(att.sources))
    reasons.append(f"long {lc['leverage']}x, stop {lc['stop_pct']:.0f}% below entry")
    return Scored(f.symbol, score, STRONG, LONG, lc["leverage"], reasons, features=f,
                  gainer_rank=gainer_rank, attention=att, stop_pct=lc["stop_pct"])
