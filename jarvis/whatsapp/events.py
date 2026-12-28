"""Turns a WAHA event into something the brain understands.

WAHA wraps different WhatsApp engines, and the raw part of an event differs
per engine, so everything here reads defensively: a field that is missing or
has an odd shape makes the event "not a message for us", never a crash.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from typing import Any, Iterable

from jarvis.context import Business, phone_digits
from jarvis.types import IncomingMessage

MESSAGE_EVENTS = ("message", "message.any")
MAX_TEXT_CHARS = 20000


@dataclass(frozen=True)
class WaMessage:
    group_id: str
    full_id: str  # WAHA's long id, needed to quote or react
    short_id: str  # WhatsApp's own id; a quoted reply names this one
    sender_id: str
    sender_name: str
    sent_at: float  # seconds since 1970
    text: str
    kind: str  # "text" | "photo" | "voice"
    reply_to: str | None
    from_me: bool
    forwarded: bool
    mentioned: tuple[str, ...]  # ids WhatsApp says were tagged
    # Where WAHA says the picture of a photo message can be fetched, and its kind of file. None when
    # WAHA did not say (see "Photos" in DESIGN.md). The address is never logged or shown to a model.
    media_url: str | None = None
    media_mime: str | None = None
    # Filled in by the connection after the photo was read (never by WAHA): what it shows, and
    # whether that is a proof of payment ("receipt"), something else ("other"), or "" when not read.
    image_shows: str | None = None
    photo_kind: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WaMessage":
        """Also reads a row stored by an older version (fewer fields) or a
        newer one (fields this version does not know, which are left out)."""
        known = {f.name for f in fields(cls)}
        kept = {key: value for key, value in data.items() if key in known}
        return cls(**{**kept, "mentioned": tuple(data.get("mentioned", ()))})


def session_status(event: Any, session: str) -> str | None:
    """The new status when this is a session.status event of our session."""
    if not isinstance(event, dict) or event.get("event") != "session.status" or event.get("session") != session:
        return None
    payload = event.get("payload")
    status = payload.get("status") if isinstance(payload, dict) else None
    return status if isinstance(status, str) and status else None


def parse_message(event: Any, session: str, listen_groups: Iterable[str]) -> WaMessage | None:
    """A message in one of the listed groups, or None for everything else."""
    if not isinstance(event, dict) or event.get("event") not in MESSAGE_EVENTS or event.get("session") != session:
        return None
    p = event.get("payload")
    if not isinstance(p, dict):
        return None
    full_id, stamp = p.get("id"), p.get("timestamp")
    if not isinstance(full_id, str) or not full_id.strip() or isinstance(stamp, bool) \
            or not isinstance(stamp, (int, float)):
        return None
    stamp = float(stamp) / 1000 if stamp > 1e11 else float(stamp)  # some engines count milliseconds
    if not 1e9 < stamp < 1e11:
        return None  # not a believable time
    from_me = p.get("fromMe") is True
    # A message Jarvis sent itself can carry the group in "to" instead of "from".
    group = next((g for g in (p.get("from"), p.get("to")) if isinstance(g, str) and g.endswith("@g.us")), None)
    if group is None or group not in set(listen_groups):
        return None
    sender = p.get("participant")
    if not isinstance(sender, str) or not sender.strip():
        if not from_me:
            return None
        me = event.get("me")
        sender = me.get("id") if isinstance(me, dict) and isinstance(me.get("id"), str) else "me"
    body = p.get("body")
    text = body[:MAX_TEXT_CHARS] if isinstance(body, str) else ""
    kind = _kind(p)
    raw = p.get("_data") if isinstance(p.get("_data"), dict) else {}
    if not text.strip() and kind == "text":
        return None  # joins, leaves, stickers, polls: nothing to read
    media_url, media_mime = _media(p, raw) if kind == "photo" else (None, None)
    quoted = p.get("replyTo")
    reply_to = quoted.get("id") if isinstance(quoted, dict) and isinstance(quoted.get("id"), str) else None
    return WaMessage(
        group_id=group, full_id=full_id, short_id=short_id(full_id), sender_id=sender,
        sender_name=_first_text(raw, ("notifyName", "pushName", "PushName")) or "",
        sent_at=float(stamp), text=text, kind=kind, reply_to=short_id(reply_to) if reply_to else None,
        from_me=from_me, forwarded=bool(_find(raw, ("isforwarded",))),
        mentioned=tuple(_ids(_find(raw, ("mentionedidlist", "mentionedjid")))),
        media_url=media_url, media_mime=media_mime)


def short_id(full_id: str) -> str:
    """WAHA's id looks like `false_<chat>_<id>_<sender>`; the third part is
    WhatsApp's own id. An id without that shape is used as it is."""
    parts = full_id.split("_")
    return parts[2] if len(parts) >= 3 and parts[0] in ("true", "false") and parts[2] else full_id


def local_part(wa_id: str) -> str:
    """`628123:4@s.whatsapp.net` -> `628123`. Lets ids be compared across engines."""
    return wa_id.split("@")[0].split(":")[0]


def is_mention(msg: WaMessage, jarvis_ids: Iterable[str], jarvis_names: Iterable[str]) -> bool:
    """Was Jarvis spoken to? Decided here in code, never by the model.

    Yes when WhatsApp says Jarvis was tagged, when the text holds @<Jarvis's
    number> or @<name>, or when the text starts with Jarvis's name.
    """
    mine = {local_part(i) for i in jarvis_ids if i}
    if mine & {local_part(m) for m in msg.mentioned}:
        return True
    text = msg.text.lower()
    if any(tag in mine for tag in re.findall(r"(?<!\w)@(\d{5,})", text)):
        return True
    for name in (n.lower() for n in jarvis_names if n):
        if re.search(rf"@{re.escape(name)}\b", text) or re.match(rf"\W*{re.escape(name)}\b", text):
            return True
    return False


_TAG = re.compile(r"(?<!\w)@(\d{5,})(?!\w)")  # a tag as WhatsApp writes it into the text: "@" and a number


def name_tags(text: str, business: Business) -> str:
    """The text with every tagged person written by name.

    When somebody is tagged, WhatsApp does not write their name into the
    text: it writes "@" and their phone number, or "@" and the number of
    their "lid" id. No prompt ever holds a member's number, so the model
    could not tell who was meant, and a long number may be taken for an
    amount. So a number that belongs to exactly one member (it is the first
    part of one of their ids, or one of their phone numbers in
    business.json) becomes "@<their name>", and a number of Jarvis becomes
    "@<Jarvis's first name>".

    A number nobody has, or one that two people have, stays as it was: a
    wrong name would be worse than none. Text without such a tag is given
    back unchanged. Nothing here is logged.
    """
    if "@" not in text:
        return text
    who: dict[str, set[str]] = {}
    for member in business.members:
        numbers = {local_part(i) for i in member.ids if i} | {phone_digits(p) for p in member.phones}
        for number in numbers:
            if number:
                who.setdefault(number, set()).add("member:" + member.name)
    if business.jarvis_names:
        for wa_id in business.jarvis_ids:
            if wa_id:
                who.setdefault(local_part(wa_id), set()).add("jarvis")

    def named(tag: re.Match) -> str:
        found = who.get(tag.group(1), ())
        if len(found) != 1:
            return tag.group(0)
        one = next(iter(found))
        return "@" + (business.jarvis_names[0] if one == "jarvis" else one.split(":", 1)[1])
    return _TAG.sub(named, text)


def to_incoming(msg: WaMessage, *, sender_id: str, mentions_jarvis: bool,
                business: Business | None = None) -> IncomingMessage:
    """What the brain is given, and what is stored as history. With a
    `business`, tagged people are written by name (see name_tags); the
    WaMessage itself keeps the text as WhatsApp sent it, and whether Jarvis
    was spoken to is decided from that, before this is called."""
    return IncomingMessage(
        group_id=msg.group_id, sender_id=sender_id, sender_name=msg.sender_name,
        sent_at=datetime.fromtimestamp(msg.sent_at, tz=timezone.utc), message_id=msg.short_id,
        kind=msg.kind, text=name_tags(msg.text, business) if business else msg.text,
        image_shows=msg.image_shows or None, reply_to=msg.reply_to,
        mentions_jarvis=mentions_jarvis, forwarded=msg.forwarded)


# --- reading the engine's raw data, carefully ------------------------------
def _kind(payload: dict[str, Any]) -> str:
    if payload.get("hasMedia") is not True:
        return "text"
    media = payload.get("media")
    mime = media.get("mimetype") if isinstance(media, dict) else ""
    mime = mime if isinstance(mime, str) else ""
    return "voice" if mime.startswith("audio/") else "photo"


MAX_MEDIA_URL_CHARS = 2000
STICKER = "sticker"  # stands in for the kind of file of a sticker: a picture that is never read


def _media(payload: dict[str, Any], raw: dict[str, Any]) -> tuple[str | None, str | None]:
    """(address, kind of file) of the picture of a media message, each None
    when WAHA did not give it. Only the documented shape is believed:
    payload["media"] = {"url": "...", "mimetype": "..."}. Anything else (no
    "media", a list, a url that is not text) is "no address". A sticker is a
    picture too, but never one worth reading: it gets no address and the
    kind STICKER, so that nobody takes the missing address for a fault of WAHA."""
    if _find(raw, ("stickermessage",)):
        return None, STICKER
    media = payload.get("media")
    if not isinstance(media, dict):
        return None, None
    mime = media.get("mimetype")
    mime = mime.split(";")[0].strip().lower()[:100] if isinstance(mime, str) and mime.strip() else None
    url = media.get("url")
    if not isinstance(url, str) or not url.strip() or len(url) > MAX_MEDIA_URL_CHARS:
        return None, mime
    return url.strip(), mime


def _find(data: Any, wanted: tuple[str, ...], depth: int = 6) -> Any:
    """The first value stored under one of the wanted keys (compared in lower case)."""
    if depth < 0:
        return None
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(key, str) and key.lower() in wanted and value:
                return value
        for key, value in data.items():
            if isinstance(key, str) and key.lower().startswith("quoted"):
                continue  # tags inside the message being quoted are not tags in this one
            hit = _find(value, wanted, depth - 1)
            if hit:
                return hit
    elif isinstance(data, list):
        for value in data[:50]:
            hit = _find(value, wanted, depth - 1)
            if hit:
                return hit
    return None


def _first_text(data: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        if isinstance(data.get(key), str) and data[key].strip():
            return data[key].strip()[:100]
    return None


def _ids(value: Any) -> list[str]:
    out = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, dict):
            item = item.get("_serialized") or item.get("user")
        if isinstance(item, str) and item:
            out.append(item)
    return out
