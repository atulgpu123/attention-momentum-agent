"""Attention watchlist: tokens you (or another tool) flag as trending on social feeds.

The agent does not scrape social sites. You feed it what you see trending
(Binance Square, X, Telegram, news) and each entry expires after `ttl_hours`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

SENTIMENTS = ("bull", "bear", "neutral")


@dataclass
class AttentionEntry:
    symbol: str
    source: str
    sentiment: str = "neutral"
    note: str = ""
    added: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


@dataclass
class AttentionSignal:
    symbol: str
    sources: List[str]
    bull: int
    bear: int

    @property
    def strength(self) -> int:
        return len(set(self.sources))

    @property
    def sentiment(self) -> str:
        if self.bull > self.bear:
            return "bull"
        if self.bear > self.bull:
            return "bear"
        return "neutral"


def normalize_symbol(symbol: str, quote: str = "USDT") -> str:
    s = symbol.upper().strip().lstrip("$#")
    return s if s.endswith(quote) else s + quote


class AttentionStore:
    def __init__(self, path: Path, ttl_hours: float = 24):
        self.path = path
        self.ttl = timedelta(hours=ttl_hours)

    def _load(self) -> List[AttentionEntry]:
        if not self.path.exists():
            return []
        raw = json.loads(self.path.read_text() or "{}")
        return [AttentionEntry(**e) for e in raw.get("entries", [])]

    def _save(self, entries: List[AttentionEntry]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"entries": [e.__dict__ for e in entries]}, indent=2))

    def add(self, symbol: str, source: str, sentiment: str = "neutral", note: str = "",
            quote: str = "USDT") -> AttentionEntry:
        if sentiment not in SENTIMENTS:
            raise ValueError(f"sentiment must be one of {SENTIMENTS}")
        entry = AttentionEntry(normalize_symbol(symbol, quote), source.lower(), sentiment, note)
        entries = self.active() + [entry]
        self._save(entries)
        return entry

    def set_source(self, source: str, symbols: List[str], note: str = "",
                   quote: str = "USDT") -> List[AttentionEntry]:
        """Replace every active entry from `source` with a fresh list (for automatic feeds)."""
        source = source.lower()
        fresh = [AttentionEntry(normalize_symbol(sym, quote), source, "neutral", note) for sym in symbols]
        self._save([e for e in self.active() if e.source != source] + fresh)
        return fresh

    def clear(self) -> None:
        self._save([])

    def active(self, now: Optional[datetime] = None) -> List[AttentionEntry]:
        now = now or datetime.now(timezone.utc)
        return [e for e in self._load() if now - datetime.fromisoformat(e.added) <= self.ttl]

    def signals(self, now: Optional[datetime] = None) -> Dict[str, AttentionSignal]:
        out: Dict[str, AttentionSignal] = {}
        for e in self.active(now):
            sig = out.setdefault(e.symbol, AttentionSignal(e.symbol, [], 0, 0))
            sig.sources.append(e.source)
            if e.sentiment == "bull":
                sig.bull += 1
            elif e.sentiment == "bear":
                sig.bear += 1
        return out
