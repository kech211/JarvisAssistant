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
    "max_search_calls_per_message": 1,  # web lookups, counted apart from the calls above
    "max_web_searches_per_lookup": 1,  # how often the search model may search the web in one lookup (1 to 3)
    "max_web_lookups_per_day": 10,  # per business, counted from its local midnight; 0 switches lookups off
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
    "max_box_row_chars": 600,  # one row of the knowledge box on the page; a longer row is not used
    "max_box_chars": 4000,  # all used rows of one business's knowledge box; rows past this are not used
    "max_search_results": 4,  # web results shown to the Researcher
    "max_search_result_chars": 300,  # each of them is cut at this length
    "free_route": True,  # clear questions about the task list are answered by fixed code, no model call
    "sqlite_busy_timeout_ms": 5000,  # how long a write waits when another program holds the database
}
CACHE_TTLS = ("5m", "1h", "off")
# How long Jarvis waits for the model API, used when settings.json leaves "api" (or a part of it) out.
# One request that hangs would otherwise hold up every message behind it.
DEFAULT_API = {
    "timeout_seconds": 90,  # one request; after this it counts as failed
    "max_attempts": 2,  # the first try and at most one more, only for trouble that passes (see anthropic_client.py)
    "retry_wait_seconds": 2,  # the pause before the second try
    "total_seconds": 200,  # the whole call, with every try and pause: never longer than this
}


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
    # USD for each web search the search step makes ("web_search_per_use" in the prices table), on top of its tokens.
    web_search_per_use: float = 0.0
    # The time limits for one model call: see DEFAULT_API.
    api: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_API))


def load_settings(root: Path | str) -> Settings:
    """Read <root>/settings.json. A missing file gives the defaults (no models)."""
    path = Path(root) / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    cache_ttl = dict(data.get("cache_ttl", {}))
    for role, ttl in cache_ttl.items():
        if ttl not in CACHE_TTLS:
            raise ValueError(f"settings.json: cache_ttl for '{role}' is {ttl!r}; use one of {', '.join(CACHE_TTLS)}")
    caps = {**DEFAULT_CAPS, **data.get("caps", {})}
    _check_whole_number(caps, "max_web_searches_per_lookup", 1, 3)
    _check_whole_number(caps, "max_web_lookups_per_day", 0, None)
    prices = dict(data.get("prices", {}))
    api = {**DEFAULT_API, **data.get("api", {})}
    _check_api(api)
    return Settings(
        api=api,
        cache_ttl=cache_ttl,
        web_search_per_use=float(prices.pop("web_search_per_use", 0)),  # a fee per search, not a model
        prices={model: dict(price) for model, price in prices.items()},
        models=dict(data.get("models", {})),
        effort=dict(data.get("effort", {})),
        max_output_tokens=dict(data.get("max_output_tokens", {})),
        caps=caps,
    )


def _check_whole_number(caps: dict[str, Any], name: str, lowest: int, highest: int | None) -> None:
    value = caps[name]
    if type(value) is not int or value < lowest or (highest is not None and value > highest):
        allowed = f"{lowest} to {highest}" if highest is not None else f"{lowest} or more"
        raise ValueError(f"settings.json: caps.{name} is {value!r}; use a whole number, {allowed}")


def _check_api(api: dict[str, Any]) -> None:
    """A wrong time limit is said at the start, not found out on the first slow request."""
    def number(value: Any) -> bool:
        return type(value) in (int, float)

    wrong = None
    if not number(api["timeout_seconds"]) or api["timeout_seconds"] <= 0:
        wrong = ("timeout_seconds", "a number of seconds above 0")
    elif type(api["max_attempts"]) is not int or api["max_attempts"] < 1:
        wrong = ("max_attempts", "a whole number, 1 or more")
    elif not number(api["retry_wait_seconds"]) or api["retry_wait_seconds"] < 0:
        wrong = ("retry_wait_seconds", "a number of seconds, 0 or more")
    elif not number(api["total_seconds"]) or api["total_seconds"] <= 0:
        wrong = ("total_seconds", "a number of seconds above 0")
    if wrong:
        raise ValueError(f"settings.json: api.{wrong[0]} is {api[wrong[0]]!r}; use {wrong[1]}")
