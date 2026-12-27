"""The simple signal: is Jarvis connected?

The owner's page (or anyone) calls `read_status(db_path)` and gets one clear
state and one sentence. It only reads; it works while Jarvis is running and
also when Jarvis is not running at all (that is then the answer).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from jarvis.whatsapp.config import DEFAULT_LIMITS
from jarvis.whatsapp.state import State

LINES = {
    "never_started": "Jarvis has never been connected to WhatsApp from here.",
    "not_running": "Jarvis is not running. The program on the server has stopped.",
    "no_connection": "Jarvis is running but cannot reach WAHA.",
    "whatsapp_offline": "Jarvis reaches WAHA, but the WhatsApp number is not connected there.",
    "listening_only": "Jarvis is connected and reading, but sending is switched off (dry run).",
    "connected": "Jarvis is connected.",
}


def read_status(db_path: Path | str, now: float | None = None,
                stale_after: float = DEFAULT_LIMITS["heartbeat_stale_seconds"]) -> dict[str, Any]:
    """{"ok": bool, "state": one of LINES, "line": sentence, plus details}."""
    now = time.time() if now is None else now
    if str(db_path) != ":memory:" and not Path(db_path).exists():
        return {"ok": False, "state": "never_started", "line": LINES["never_started"]}
    state = State(db_path)
    try:
        notes = state.status()
        day_ago = now - 86400
        details = {
            "session_status": notes.get("session_status"),
            "last_message_at": notes.get("last_message_at"),
            "last_send_at": notes.get("last_send_at"),
            "last_error": notes.get("last_error"),
            "spent_usd": notes.get("spent_usd"),
            "spend_limit_usd": notes.get("spend_limit_usd"),
            "waiting_to_decide": state.waiting_inbox(),
            "waiting_to_send": state.count_sends("queued"),
            "not_sent_last_24h": sum(state.count_sends(s, day_ago) for s in ("failed", "skipped_late", "unknown")),
        }
    finally:
        state.close()
    beat = notes.get("heartbeat_at")
    if beat is None:
        name = "never_started"
    elif now - beat > stale_after:
        name = "not_running"
    elif notes.get("listener") != "connected":
        name = "no_connection"
    elif notes.get("session_status") != "WORKING":
        name = "whatsapp_offline"
    elif notes.get("dry_run"):
        name = "listening_only"
    else:
        name = "connected"
    return {"ok": name in ("connected", "listening_only"), "state": name, "line": LINES[name],
            "checked_at": now, "heartbeat_at": beat, **details}
