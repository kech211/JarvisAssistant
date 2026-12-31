"""The only code that talks to WAHA over HTTP.

Two locks live here on purpose:
1. This class has no method that starts, stops, restarts, logs out or
   re-configures a WAHA session or its webhooks. The live session is shared
   with another program, so the connection must not be able to disturb it.
2. Every send names a group, and a group that is not on the allowed list is
   refused before any request is made.

`download_media` keeps both: it is a read (one GET, nothing changes on the
WAHA side), and it can only ask the configured WAHA server for a path under
/api/files/, whatever address it is handed.
"""

from __future__ import annotations

import json
import socket
import time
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


class MediaRefused(WahaRefused):
    """A picture that is not fetched or not kept: its address is not a file
    of this WAHA server, or the file is larger than allowed. Decided here."""


MEDIA_PATH = "/api/files/"
MEDIA_CHUNK = 64 * 1024  # a picture is read in pieces of this size, and the clock is looked at between them
MEDIA_SECONDS = 30.0  # the whole download of one picture, from the request to its last byte


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed: the request carries the WAHA key, and
    a redirect could carry it to another server. It becomes an HTTP error."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Waha:
    def __init__(self, base_url: str, api_key: str, session: str, allowed_groups: Iterable[str],
                 timeout: float = 15.0, media_seconds: float = MEDIA_SECONDS):
        self._base, self._key, self._session = base_url.rstrip("/"), api_key, session
        self._allowed = frozenset(allowed_groups)
        self._timeout = timeout
        self._media_seconds = media_seconds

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

    def download_media(self, url: str, max_bytes: int) -> bytes:
        """The bytes of a picture WAHA received, at most `max_bytes` of them.

        WAHA reports the address with its own idea of its host (often
        http://localhost:3000/api/files/...), which need not be how Jarvis
        reaches it. So only the path and the query of `url` are used, and
        they are asked of the configured WAHA server, with the key. A path
        that does not start with /api/files/ is refused before any request
        (MediaRefused), and so is a file larger than `max_bytes`: reading
        stops there and nothing of it is kept. Nothing is written to disk,
        and no error text holds the address.

        The whole download has a deadline (`media_seconds`, 30). The socket
        timeout alone only limits ONE read, so a server that keeps sending
        a little could hold the worker for minutes: the file is read in
        pieces of 64 KB and the clock is looked at between them. Past the
        deadline it is WahaUnknown and nothing is kept. (One read can still
        wait for the socket timeout, so the worst case is the two together.)"""
        try:
            parts = urllib.parse.urlsplit(url if isinstance(url, str) else "")
            path = parts.path
        except ValueError:
            path, parts = "", None
        plain = urllib.parse.unquote(path)
        if parts is None or not path.startswith(MEDIA_PATH) or len(path) <= len(MEDIA_PATH) \
                or ".." in plain.split("/") or "\\" in plain or any(ord(ch) < 33 for ch in path):
            raise MediaRefused("the address of the picture is not a file of this WAHA server; it was not fetched")
        limit = max(int(max_bytes), 0)
        request = urllib.request.Request(self._base + path + (f"?{parts.query}" if parts.query else ""),
                                         method="GET", headers={"X-Api-Key": self._key, "Accept": "*/*"})
        deadline = time.monotonic() + self._media_seconds
        late = WahaUnknown(f"no clear answer from WAHA to GET media file (it took longer than"
                           f" {self._media_seconds:g} seconds)")
        try:
            with urllib.request.build_opener(_NoRedirects).open(
                    request, timeout=max(min(self._timeout, self._media_seconds), 0.001)) as response:
                said = response.headers.get("Content-Length")
                if said and said.strip().isdigit() and int(said) > limit:
                    raise MediaRefused(f"the picture is larger than the {limit:,} bytes allowed; it was not read")
                pieces, size = [], 0
                while size <= limit:
                    if time.monotonic() > deadline:
                        raise late
                    # read1: what one read of the socket gives, so the clock is looked at again soon.
                    piece = response.read1(min(MEDIA_CHUNK, limit + 1 - size))
                    if not piece:
                        break
                    pieces.append(piece)
                    size += len(piece)
                data = b"".join(pieces)
        except WahaError:
            raise
        except urllib.error.HTTPError as err:
            kind = WahaRefused if 300 <= err.code < 500 else WahaUnknown
            hint = {401: " (the WAHA key is wrong or missing)", 404: " (WAHA no longer has the file)"}.get(err.code, "")
            raise kind(f"WAHA answered {err.code} to GET media file{hint}") from None
        except urllib.error.URLError as err:
            reason = err.reason
            if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
                raise WahaDown("WAHA could not be reached for GET media file") from None
            raise WahaUnknown(f"no clear answer from WAHA to GET media file ({type(reason).__name__})") from None
        except (TimeoutError, ConnectionError, OSError, ValueError) as err:
            raise WahaUnknown(f"no clear answer from WAHA to GET media file ({type(err).__name__})") from None
        if len(data) > limit:
            raise MediaRefused(f"the picture is larger than the {limit:,} bytes allowed; it was not read")
        if not data:
            raise MediaRefused("WAHA answered with an empty file for the picture")
        return data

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
