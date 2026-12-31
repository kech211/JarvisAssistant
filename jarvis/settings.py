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
    "max_expenses_shown": 12,  # the latest recorded expenses the model is shown (only with the "expenses" feature)
    "max_user_prompt_chars": 24000,  # over this, the oldest chat lines are left out
    "max_knowledge_chars": 60000,  # knowledge documents in a prompt; over this, later documents are left out whole
    "max_box_row_chars": 600,  # one row of the knowledge box on the page; a longer row is not used
    "max_box_chars": 4000,  # all used rows of one business's knowledge box; rows past this are not used
    "max_search_results": 4,  # web results shown to the Researcher
    "max_search_result_chars": 300,  # each of them is cut at this length
    "free_route": True,  # clear questions about the task list are answered by fixed code, no model call
    "sqlite_busy_timeout_ms": 5000,  # how long a write waits when another program holds the database
    # Photos (only for a business with the "photos" feature; see "Photos" in DESIGN.md):
    "max_photo_reads_per_day": 40,  # per business, counted from its local midnight; 0 switches reading off
    # A larger picture is not fetched whole and not read. A picture is sent to the model as base64, which
    # makes it a third larger, and the API's limit of 5 MB per picture may be counted on that encoded
    # size: 3.7 MB stays under it either way. A precaution; which size the API counts is NOT verified.
    "max_photo_bytes": 3_700_000,
    # How many photos are read in one round of the worker; the rest of that round stay history, with one
    # note. Every read holds up the one worker, so a burst of photos must not become minutes of waiting.
    "max_photo_reads_per_burst": 5,
    "max_image_shows_chars": 400,  # the stored description of a photo is cut at this length
}
CACHE_TTLS = ("5m", "1h", "off")
# How long Jarvis waits for the model API, used when settings.json leaves "api" (or a part of it) out.
# One request that hangs would otherwise hold up every message behind it.
DEFAULT_API = {
    # One request; after this it counts as failed and is NOT tried again (the same long answer would
    # time out again and may be billed twice). Generous on purpose: how long the calls really take
    # is only measured from this version on (python -m jarvis.costs --detail, "Retries and speed").
    "timeout_seconds": 240,
    "max_attempts": 3,  # the first try and at most two more, only for trouble that passes (see anthropic_client.py)
    "retry_wait_seconds": 2,  # the pause before the second try; it doubles for the third (2 s, then 4 s)
    "total_seconds": 500,  # the whole call, with every try and pause: no new try or pause starts past this
}
# Roles that get limits of their own ("api_overrides" in settings.json: role -> the parts of "api"
# that differ). The photo reader runs inside the WhatsApp worker, before a burst is decided, and a
# burst can hold many photos: one read may hold the worker for a minute at most and is tried once.
# Every other role has the limits above, unchanged.
DEFAULT_API_OVERRIDES: dict[str, dict[str, Any]] = {
    "photo_reader": {"timeout_seconds": 45, "max_attempts": 1, "total_seconds": 60},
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
    # role -> the limits that differ for that role: see DEFAULT_API_OVERRIDES. None unless load_settings read them.
    api_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)

    def api_for(self, role: str) -> dict[str, Any]:
        """The time limits for one call of `role`: "api", with that role's
        own numbers on top when it has some. A role without any gets "api" itself."""
        own = self.api_overrides.get(role)
        return {**self.api, **own} if own else self.api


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
    _check_whole_number(caps, "max_photo_reads_per_day", 0, None)
    _check_whole_number(caps, "max_photo_bytes", 1, None)
    _check_whole_number(caps, "max_photo_reads_per_burst", 1, None)
    _check_whole_number(caps, "max_image_shows_chars", 1, None)
    prices = dict(data.get("prices", {}))
    api = {**DEFAULT_API, **data.get("api", {})}
    _check_api(api)
    written = data.get("api_overrides", {})
    if not isinstance(written, dict) or not all(isinstance(own, dict) for own in written.values()):
        raise ValueError("settings.json: api_overrides must be a table: role -> the parts of \"api\" that differ")
    overrides = {role: {**DEFAULT_API_OVERRIDES.get(role, {}), **written.get(role, {})}
                 for role in {*DEFAULT_API_OVERRIDES, *written}}
    for role, own in overrides.items():
        unknown = sorted(set(own) - set(DEFAULT_API))
        if unknown:
            raise ValueError(f"settings.json: api_overrides.{role} has unknown settings: {unknown}")
        _check_api({**api, **own}, f"api_overrides.{role}")
    return Settings(
        api=api,
        api_overrides=overrides,
        cache_ttl=cache_ttl,
        web_search_per_use=float(prices.pop("web_search_per_use", 0)),  # a fee per search, not a model
        # An entry that is not a table of prices is kept as written: it is never used as a price
        # (costs.py), so that model counts as one without a price instead of stopping the start.
        prices={model: dict(price) if isinstance(price, dict) else price for model, price in prices.items()},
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


def _check_api(api: dict[str, Any], where: str = "api") -> None:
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
        raise ValueError(f"settings.json: {where}.{wrong[0]} is {api[wrong[0]]!r}; use {wrong[1]}")
