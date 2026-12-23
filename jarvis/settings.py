"""Loads settings.json: which model each role uses, and the cost caps.

Model ids and caps live in that one file so they can be changed without
touching code.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Used when settings.json leaves a cap out, so a short file still works.
DEFAULT_CAPS = {
    "max_model_calls_per_message": 3,  # the router plus up to 2 (the Researcher needs 2)
    "max_search_calls_per_message": 1,  # web searches, counted apart from the calls above
    "max_recent_messages": 30,
    "recent_window_hours": 12,
    "max_open_tasks": 60,
    "max_reply_chars": 600,
    # How much the model is shown (stored data is never cut):
    "max_message_chars": 1500,  # one chat message; longer ones are shown cut
    "max_items_shown_per_task": 30,
    "max_notes_shown_per_task": 3,  # the latest ones
    "max_user_prompt_chars": 24000,  # over this, the oldest chat lines are left out
    "max_knowledge_chars": 60000,  # knowledge documents in a prompt; over this, later documents are left out whole
    "max_search_results": 5,  # web results shown to the Researcher
    "max_search_result_chars": 500,  # each of them is cut at this length
    "sqlite_busy_timeout_ms": 5000,  # how long a write waits when another program holds the database
}
CACHE_TTLS = ("5m", "1h", "off")


@dataclass
class Settings:
    models: dict[str, str] = field(default_factory=dict)  # role -> model id
    effort: dict[str, str] = field(default_factory=dict)  # role -> "low" | "medium" | ...
    max_output_tokens: dict[str, int] = field(default_factory=dict)  # role -> ceiling per call
    caps: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_CAPS))
    # role -> how long the system prompt stays cached: "5m" (when left out), "1h", or "off"
    cache_ttl: dict[str, str] = field(default_factory=dict)
    # model id -> USD per million tokens: input, output, cache_read, cache_write. Only the cost report reads it.
    prices: dict[str, dict[str, float]] = field(default_factory=dict)


def load_settings(root: Path | str) -> Settings:
    """Read <root>/settings.json. A missing file gives the defaults (no models)."""
    path = Path(root) / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    cache_ttl = dict(data.get("cache_ttl", {}))
    for role, ttl in cache_ttl.items():
        if ttl not in CACHE_TTLS:
            raise ValueError(f"settings.json: cache_ttl for '{role}' is {ttl!r}; use one of {', '.join(CACHE_TTLS)}")
    return Settings(
        cache_ttl=cache_ttl,
        prices={model: dict(price) for model, price in data.get("prices", {}).items()},
        models=dict(data.get("models", {})),
        effort=dict(data.get("effort", {})),
        max_output_tokens=dict(data.get("max_output_tokens", {})),
        caps={**DEFAULT_CAPS, **data.get("caps", {})},
    )
