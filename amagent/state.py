"""Local JSON state: balance, open positions, journal. Everything the agent needs to resume."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


Notifier = Callable[[str, Dict[str, Any]], None]


class StateStore:
    def __init__(self, path: Optional[Path], starting_balance: float,
                 clock: Optional[Callable[[], datetime]] = None, notifier: Optional[Notifier] = None):
        self.path = path
        self.starting_balance = starting_balance
        self.clock = clock
        self.notifier = notifier
        self.data: Dict[str, Any] = self._load()

    def now(self) -> datetime:
        return self.clock() if self.clock else datetime.now(timezone.utc)

    def _load(self) -> Dict[str, Any]:
        if self.path is not None and self.path.exists():
            return json.loads(self.path.read_text())
        return {
            "created": self.now().isoformat(),
            "balance": self.starting_balance,   # cash incl. realized PnL, fees and funding
            "positions": {},
            "closed": [],
            "journal": [],
            "total_trades": 0,
            "killed": False,
            "paused_until": None,
        }

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            json.dump(self.data, fh, indent=2)
        os.replace(tmp, self.path)

    def log(self, event: str, **fields: Any) -> None:
        entry = {"ts": self.now().isoformat(), "event": event, **fields}
        self.data["journal"].append(entry)
        self.data["journal"] = self.data["journal"][-2000:]
        if self.notifier:
            self.notifier(event, fields)
