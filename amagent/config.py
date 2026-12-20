from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config" / "default.json"
DATA_DIR = ROOT / "data"
# settings adopted by the weekly tuner (amagent/tuner.py); delete the file to undo them all
LEARNED_FILE = DATA_DIR / "learned.json"


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: Optional[str] = None, learned: Optional[bool] = None) -> Dict[str, Any]:
    """Defaults, then the tuner's learned settings, then a user config file if given.

    Learned settings are skipped when learned=False or when the user config sets
    "use_learned": false (the Lana forward test does, so its rules stay as written)."""
    with open(DEFAULT_CONFIG) as fh:
        cfg = json.load(fh)
    user: Dict[str, Any] = {}
    if path:
        with open(path) as fh:
            user = json.load(fh)
    use = user.get("use_learned", cfg.get("use_learned", True)) if learned is None else learned
    if use and LEARNED_FILE.exists():
        cfg = _deep_merge(cfg, json.loads(LEARNED_FILE.read_text()))
    return _deep_merge(cfg, user)
