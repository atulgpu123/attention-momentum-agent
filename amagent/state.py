"""Local JSON state: balance, open positions, journal. Everything the agent needs to resume."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class StateStore:
    def __init__(self, path: Path, starting_balance: float):
        self.path = path
        self.starting_balance = starting_balance
        self.data: Dict[str, Any] = self._load()

    def _load(self) -> Dict[str, Any]:
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {
            "created": utcnow(),
            "balance": self.starting_balance,   # free cash (paper) incl. realized PnL
            "positions": {},
            "closed": [],
            "journal": [],
            "total_trades": 0,
            "killed": False,
            "paused_until": None,
        }

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            json.dump(self.data, fh, indent=2)
        os.replace(tmp, self.path)

    def log(self, event: str, **fields: Any) -> None:
        entry = {"ts": utcnow(), "event": event, **fields}
        self.data["journal"].append(entry)
        self.data["journal"] = self.data["journal"][-2000:]
