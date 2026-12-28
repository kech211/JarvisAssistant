"""Settings of the WhatsApp connection.

Where each thing lives:
- local/whatsapp.json (git-ignored): the groups to listen to, the session
  name, dry-run on or off, and any changed limits.
- environment: WAHA_URL and WAHA_API_KEY, and optionally JARVIS_DRY_RUN
  (true/false), which wins over the file. The key is never read from a file
  in this folder and never written down or logged.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping


class ConfigError(Exception):
    """The connection is set up wrongly. Starting stops."""


# A pair [low, high] means: a random number of seconds between the two, so
# that nothing Jarvis does happens at a fixed rhythm.
DEFAULT_LIMITS: dict[str, Any] = {
    "quiet_seconds": 6,  # wait for a pause in the group before deciding
    "max_sends_per_hour": 20,  # replies and reactions together
    "max_sends_per_day": 120,
    "min_gap_seconds": [5, 12],  # between two sends
    "first_delay_seconds": [2, 6],  # before the first try of any send
    "typing_chars_per_second": [10, 18],  # how fast Jarvis "types"
    "typing_seconds": [1.5, 9],  # shortest and longest typing time
    "max_reply_age_seconds": 600,  # older than this, a reply is not sent any more
    "send_attempts": 2,  # tries when WAHA cannot be reached at all
    "retry_after_seconds": [60, 120],
    "heartbeat_stale_seconds": 120,  # no sign of life for this long = not running
}


@dataclass(frozen=True)
class Config:
    waha_url: str
    api_key: str = field(repr=False)  # repr=False: never shows up in a log line
    session: str = "default"
    listen_groups: tuple[str, ...] = ()
    dry_run: bool = True  # listen and decide, but send nothing
    limits: Mapping[str, Any] = field(default_factory=lambda: dict(DEFAULT_LIMITS))


def load_config(root: Path | str, env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    path = Path(root) / "local" / "whatsapp.json"
    if not path.exists():
        raise ConfigError(f"{path} is missing. Copy whatsapp.example.json there and fill it in.")
    data = json.loads(path.read_text(encoding="utf-8"))
    unknown = set(data) - {"session", "listen_groups", "dry_run", "limits"}
    if unknown:
        raise ConfigError(f"local/whatsapp.json has unknown settings: {sorted(unknown)}")
    dry_run = data.get("dry_run", True)
    switch = env.get("JARVIS_DRY_RUN", "").strip().lower()  # lets a server switch sending on without a file edit
    if switch:
        if switch not in ("true", "false"):
            raise ConfigError("JARVIS_DRY_RUN must be true or false")
        dry_run = switch == "true"
    return make_config(
        waha_url=env.get("WAHA_URL", ""), api_key=env.get("WAHA_API_KEY", ""),
        session=data.get("session", "default"), listen_groups=data.get("listen_groups", []),
        dry_run=dry_run, limits=data.get("limits", {}))


def make_config(*, waha_url: str, api_key: str, session: str = "default", listen_groups=(),
                dry_run: bool = True, limits: Mapping[str, Any] | None = None) -> Config:
    """Build a Config and refuse anything that looks wrong."""
    waha_url = (waha_url or "").strip().rstrip("/")
    if not waha_url.startswith(("http://", "https://")):
        raise ConfigError("WAHA_URL must be set in the environment and start with http:// or https://")
    if not (api_key or "").strip():
        raise ConfigError("WAHA_API_KEY must be set in the environment")
    groups = tuple(listen_groups)
    if not groups or not all(isinstance(g, str) and g.strip() for g in groups):
        raise ConfigError("listen_groups must name at least one group id")
    if not isinstance(dry_run, bool):
        raise ConfigError("dry_run must be true or false")
    limits = dict(limits or {})
    unknown = set(limits) - set(DEFAULT_LIMITS)
    if unknown:
        raise ConfigError(f"unknown limits: {sorted(unknown)}")
    merged = {**DEFAULT_LIMITS, **limits}
    for key, default in DEFAULT_LIMITS.items():
        value = merged[key]
        if isinstance(default, list):
            ok = (isinstance(value, (list, tuple)) and len(value) == 2
                  and all(isinstance(v, (int, float)) and v >= 0 for v in value) and value[0] <= value[1])
        else:
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
        if not ok:
            raise ConfigError(f"limit {key} has a wrong value: {value!r}")
    return Config(waha_url=waha_url, api_key=api_key.strip(), session=session, listen_groups=groups,
                  dry_run=dry_run, limits=merged)
