"""Optional "thinking layer": Claude reviews the scored candidates before any trade.

Rules stay in charge: Claude can only veto (skip) a candidate the rules already picked,
never add one or raise leverage. Off unless `llm.enabled` is true or `--llm` is passed.
Requires `pip install anthropic` and credentials (`ant auth login`, or ANTHROPIC_API_KEY).
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List

from .scoring import Scored

log = logging.getLogger(__name__)

SYSTEM = (
    "You review crypto perpetual-futures trade candidates produced by a rules-based scanner. "
    "For each candidate decide 'take' or 'skip'. Skip when the data looks like a late, exhausted "
    "move, a thin or manipulated market, conflicting signals, or when the stated direction "
    "disagrees with funding and momentum. Be terse and concrete in reasons. You are a filter, "
    "not an advisor: never suggest new symbols or larger size."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "reviews": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "decision": {"type": "string", "enum": ["take", "skip"]},
                    "confidence": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["symbol", "decision", "confidence", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["reviews"],
    "additionalProperties": False,
}


def review(candidates: List[Scored], cfg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Return symbol -> {decision, confidence, reason}. Empty dict means 'no opinion'."""
    if not candidates:
        return {}
    try:
        import anthropic
    except ImportError:
        log.error("llm review requested but the `anthropic` package is not installed")
        return {}

    llm = cfg["llm"]
    payload = [dict(c.summary(), features=c.features.to_dict() if c.features else None)
               for c in candidates[: llm["max_candidates"]]]
    client = anthropic.Anthropic()
    try:
        response = client.beta.messages.create(
            model=llm["model"],
            max_tokens=4000,
            system=SYSTEM,
            output_config={"effort": llm["effort"],
                           "format": {"type": "json_schema", "schema": SCHEMA}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": "Candidates:\n" + json.dumps(payload, default=str)}],
        )
    except anthropic.APIConnectionError as exc:
        log.error("llm review: connection failed: %s", exc)
        return {}
    except anthropic.APIStatusError as exc:
        log.error("llm review: API error %s: %s", exc.status_code, exc.message)
        return {}

    if response.stop_reason == "refusal":
        log.warning("llm review declined; continuing on rules only")
        return {}
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        log.error("llm review returned unparseable output (stop_reason=%s)", response.stop_reason)
        return {}
    return {r["symbol"]: r for r in data.get("reviews", [])}
