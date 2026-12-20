from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config" / "default.json"
DATA_DIR = ROOT / "data"


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: Optional[str] = None) -> Dict[str, Any]:
    """Load the default config, then overlay a user config file if given."""
    with open(DEFAULT_CONFIG) as fh:
        cfg = json.load(fh)
    if path:
        with open(path) as fh:
            cfg = _deep_merge(cfg, json.load(fh))
    return cfg
