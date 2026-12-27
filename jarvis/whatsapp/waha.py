"""The only code that talks to WAHA over HTTP.

Two locks live here on purpose:
1. This class has no method that starts, stops, restarts, logs out or
   re-configures a WAHA session or its webhooks. The live session is shared
   with another program, so the connection must not be able to disturb it.
2. Every send names a group, and a group that is not on the allowed list is
   refused before any request is made.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterable


class WahaError(Exception):
    """Something went wrong talking to WAHA. The text never holds the key."""


class WahaDown(WahaError):
    """WAHA could not be reached at all. Nothing was sent; trying later is safe."""


class WahaRefused(WahaError):
    """WAHA answered with a clear no (4xx). Nothing was sent; trying again will not help."""


class WahaUnknown(WahaError):
    """The request left but no clear answer came back (timeout, 5xx). The
    message may or may not have been delivered, so it is never sent again."""


class NotAllowed(WahaError):
    """A send to a group that is not on the allowed list. Refused locally."""


class Waha:
    def __init__(self, base_url: str, api_key: str, session: str, allowed_groups: Iterable[str],
                 timeout: float = 15.0):
        self._base, self._key, self._session = base_url.rstrip("/"), api_key, session
        self._allowed = frozenset(allowed_groups)
        self._timeout = timeout

    # --- reading (changes nothing) ---------------------------------------
    def session_info(self) -> dict[str, Any]:
        """Status of the session and Jarvis's own WhatsApp id."""
        info = self._call("GET", f"/api/sessions/{urllib.parse.quote(self._session, safe='')}")
        return info if isinstance(info, dict) else {}

    def server_version(self) -> str:
        """WAHA's own version and engine, for the first log line."""
        info = self._call("GET", "/api/server/version")
        info = info if isinstance(info, dict) else {}
        return " ".join(str(info[k]) for k in ("version", "engine", "tier") if info.get(k)) or "unknown"

    def session_status(self) -> str:
        return str(self.session_info().get("status") or "UNKNOWN")

    def store_settings(self, info: dict[str, Any] | None = None) -> dict[str, bool | None]:
        """Does this WAHA session keep the messages it receives, and does it
        fetch the older ones when it connects? Read from the session info
        (`info` when the caller already has it, else one GET), from
        config.noweb.store.enabled and config.noweb.store.fullSync. Each is
        True, False, or None when WAHA does not say. Reading old messages
        after an outage would need both. This only reads: nothing here can
        set them (that would mean re-configuring the session, see the top)."""
        info = self.session_info() if info is None else info
        store: Any = info
        for name in ("config", "noweb", "store"):
            store = store.get(name) if isinstance(store, dict) else None
        store = store if isinstance(store, dict) else {}
        enabled, full_sync = store.get("enabled"), store.get("fullSync")
        return {"enabled": enabled if isinstance(enabled, bool) else None,
                "full_sync": full_sync if isinstance(full_sync, bool) else None}

    def group_participants(self, group_id: str) -> Any:
        """Who is in a listed group, as WAHA reports it (a list of {"id", "role", ...})."""
        session, group = (urllib.parse.quote(v, safe="@") for v in (self._session, self._check(group_id)))
        return self._call("GET", f"/api/{session}/groups/{group}/participants/v2", name="group participants")

    # --- sending (allowed groups only) -----------------------------------
    def send_text(self, group_id: str, text: str, reply_to: str | None = None) -> None:
        body = {"session": self._session, "chatId": self._check(group_id), "text": text, "linkPreview": False}
        if reply_to:
            body["reply_to"] = reply_to
        self._call("POST", "/api/sendText", body)

    def react(self, group_id: str, message_full_id: str, emoji: str) -> None:
        self._check(group_id)
        if group_id not in message_full_id:  # the full id of a group message names its group
            raise NotAllowed("the message to react to is not in that group")
        self._call("PUT", "/api/reaction", {"session": self._session, "messageId": message_full_id,
                                           "reaction": emoji})

    def typing(self, group_id: str, on: bool) -> None:
        self._call("POST", "/api/startTyping" if on else "/api/stopTyping",
                   {"session": self._session, "chatId": self._check(group_id)})

    # --- plumbing ---------------------------------------------------------
    def _check(self, group_id: str) -> str:
        if group_id not in self._allowed:
            raise NotAllowed("this group is not on the list of groups Jarvis may write in")
        return group_id

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None, name: str | None = None) -> Any:
        """`name` stands in for the path in error texts when the path holds an id."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self._base + path, data=data, method=method, headers={
            "X-Api-Key": self._key, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as err:
            kind = WahaRefused if 400 <= err.code < 500 else WahaUnknown
            hint = {401: " (the WAHA key is wrong or missing)", 404: " (no such session or address)"}.get(err.code, "")
            raise kind(f"WAHA answered {err.code} to {method} {name or path.split('/api/')[-1].split('/')[0]}{hint}") from None
        except urllib.error.URLError as err:
            reason = err.reason
            if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
                raise WahaDown(f"WAHA could not be reached for {method} {name or path}") from None
            raise WahaUnknown(f"no clear answer from WAHA to {method} {name or path} ({type(reason).__name__})") from None
        except (TimeoutError, ConnectionError, OSError) as err:
            raise WahaUnknown(f"no clear answer from WAHA to {method} {name or path} ({type(err).__name__})") from None
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None
