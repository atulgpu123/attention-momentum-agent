"""'Lana' profile: her v1 selection rules as documented in the photographed repo.

  * buy the biggest movers on the futures gainers list (top `top_gainers`)
  * long only ("only follow the trend in one direction")
  * stop loss a fixed `stop_pct` below entry (v1: 20%)
  * attention (Square heat in her setup; here CoinGecko trending + manual entries)
    only ranks candidates: gainers that are also hot go first

Exits come from the normal 15-minute rescan; config/lana.json sets her staged
take-profit spec there. No technical filters, by design: she did not use any.

Short extension (research, off in her v1): lana.short = "losers" also shorts the biggest
24h losers (her rule mirrored: follow the trend down), "fade" shorts the top gainers instead
of buying them. lana.long = false drops the long side.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .attention import AttentionSignal
from .features import Features
from .scoring import LONG, NONE, SHORT, STRONG, WATCHLIST, Scored


def score_lana(f: Features, att: Optional[AttentionSignal], gainer_rank: Optional[int],
               cfg: Dict[str, Any], loser_rank: Optional[int] = None) -> Scored:
    lc = cfg["lana"]
    short = lc.get("short", "off")
    if short == "losers" and loser_rank is not None and loser_rank <= lc["top_gainers"] \
            and f.chg_24h_pct < 0 and (gainer_rank is None or not lc.get("long", True)):
        bear = att is not None and att.sentiment == "bear"
        return Scored(f.symbol, 100 - loser_rank + (50 if bear else 0), STRONG, SHORT, lc["leverage"],
                      [f"losers #{loser_rank} ({f.chg_24h_pct:.0f}% in 24h)",
                       f"short {lc['leverage']}x, stop {lc['stop_pct']:.0f}% above entry"],
                      features=f, gainer_rank=gainer_rank, attention=att, stop_pct=lc["stop_pct"])
    if not lc.get("long", True) and short != "fade":
        return Scored(f.symbol, 0, WATCHLIST, NONE, 0, ["long side off"], features=f,
                      gainer_rank=gainer_rank, attention=att)
    hot = att is not None and att.sentiment != "bear"
    if gainer_rank is None or gainer_rank > lc["top_gainers"]:
        why = "not on the gainers list" if gainer_rank is None else f"gainers #{gainer_rank}: outside top {lc['top_gainers']}"
        return Scored(f.symbol, 0, WATCHLIST, NONE, 0, [why], features=f, gainer_rank=gainer_rank, attention=att)
    if f.chg_24h_pct <= 0:
        return Scored(f.symbol, 0, WATCHLIST, NONE, 0, ["24h change not positive"],
                      features=f, gainer_rank=gainer_rank, attention=att)
    cap = lc.get("max_24h_pct")
    if cap is not None and f.chg_24h_pct > cap:
        return Scored(f.symbol, 0, WATCHLIST, NONE, 0, [f"already +{f.chg_24h_pct:.0f}% in 24h (cap {cap:.0f}%)"],
                      features=f, gainer_rank=gainer_rank, attention=att)
    score = 100 - gainer_rank + (50 if hot else 0)
    reasons = [f"gainers #{gainer_rank} (+{f.chg_24h_pct:.0f}% in 24h)"]
    if hot:
        reasons.append("also hot on attention feeds: " + ",".join(att.sources))
    side = SHORT if short == "fade" else LONG
    stop = lc.get("stop_pct") or None   # None/0: the risk section sizes the stop (e.g. by volatility)
    reasons.append(f"{side.lower()} {lc['leverage']}x, " + (
        f"stop {stop:.0f}% " + ("above" if side == SHORT else "below") + " entry" if stop
        else "stop set by volatility"))
    return Scored(f.symbol, score, STRONG, side, lc["leverage"], reasons, features=f,
                  gainer_rank=gainer_rank, attention=att, stop_pct=stop)
