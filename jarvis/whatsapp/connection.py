"""Ties it together: WAHA events in, `Jarvis.handle`, paced sends out.

Two parts run side by side:
- the listener (its own thread) keeps a WebSocket to WAHA open and writes
  every message of a listed group into wa_inbox at once (`Intake`);
- the worker (`Connection.tick`, about once a second) decides the messages
  whose group has paused, sends at most one thing, and leaves a heartbeat.

Listening never depends on sending: a message is stored and decided even
when nothing may be sent.
"""

from __future__ import annotations

import json
import logging
import random
import threading
from dataclasses import replace
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from jarvis import photo_reader
from jarvis.context import Registry
from jarvis.pipeline import Jarvis
from jarvis.settings import DEFAULT_CAPS
from jarvis.types import ModelError, ModelReply
from jarvis.whatsapp import events, learn, ws
from jarvis.whatsapp.config import Config, ConfigError
from jarvis.whatsapp.sender import Sender
from jarvis.whatsapp.state import State
from jarvis.whatsapp.status import read_status
from jarvis.whatsapp.waha import MediaRefused, WahaError

log = logging.getLogger("jarvis.whatsapp")

PHONE_RETRY_SECONDS = 600.0  # how often the phone match is tried again while somebody still waits
MEMBER_LEARNED = "member_learned"  # the attention kind for a name somebody took with the code words
# What the owner reads on the page about it (their language; the name only, never an id or a number).
MEMBER_LEARNED_NOTE = ("{name} sekarang dikenali Jarvis karena menulis kata perkenalan di grup."
                       " Kalau itu bukan {name} yang sebenarnya, segera beri tahu pengelola Jarvis")
PHOTOS = "photos"  # the feature in business.json that lets Jarvis read photos
PHOTO_UNREAD = "photo_unread"  # the attention kind for a photo that was not read
# Why a photo was not read, as the owner reads it on the page (their language; never an address).
_TYPE_IT = " Kalau itu bukti bayar, tulis jumlahnya di grup supaya tercatat"
PHOTO_NOTES = {
    "no_url": "WhatsApp (WAHA) tidak memberikan berkas fotonya, jadi foto tidak bisa dibaca Jarvis ({day})."
              " Selama ini terjadi, foto di grup ini tidak dibaca." + _TYPE_IT,
    "daily_cap": "Batas baca foto per hari ({cap} foto) sudah tercapai pada {day}. Foto berikutnya tidak dibaca"
                 " sampai besok." + _TYPE_IT,
    "download": "Foto tidak bisa diambil dari WAHA, jadi tidak dibaca." + _TYPE_IT,
    "too_large": "Foto terlalu besar atau alamatnya ditolak, jadi tidak diambil dan tidak dibaca." + _TYPE_IT,
    "unsupported": "Berkas ini bukan gambar yang bisa dibaca (hanya JPEG, PNG, WebP, GIF), jadi tidak dibaca." + _TYPE_IT,
    "budget": "Batas biaya AI sudah tercapai, jadi foto tidak dibaca ({day}). Sampai batasnya dinaikkan, foto"
              " tidak dibaca." + _TYPE_IT,
    "model": "Jarvis gagal membaca foto ini." + _TYPE_IT,
    "interrupted": "Jarvis berhenti di tengah membaca foto ini. Foto tidak dibaca ulang." + _TYPE_IT,
    "error": "Foto tidak bisa dibaca karena ada gangguan di Jarvis." + _TYPE_IT,
}
ONCE_A_DAY = ("no_url", "daily_cap", "budget")  # the same for every photo of that day: one note, not one per photo
# Photos that were not even tried in a round of work: ONE note for all of them, with how many ({n}).
PHOTO_GROUP_NOTES = {
    "after_failure": "Satu foto gagal diambil atau dibaca, jadi {n} foto lain yang dikirim bersamaan tidak dicoba"
                     " dan tidak dibaca." + _TYPE_IT,
    "burst_cap": "Terlalu banyak foto dikirim sekaligus: hanya {cap} foto pertama yang dibaca, {n} foto lainnya"
                 " tidak dibaca." + _TYPE_IT,
}
STOPS_THE_ROUND = ("download", "model", "error")  # a failure that was slow, or will be the same for the next photo


class Intake:
    """What the listener thread does with what it hears. It only writes to
    wa_inbox, wa_gaps and wa_status, through its own State."""

    def __init__(self, cfg: Config, state: State, now: Callable[[], float] = time.time,
                 photo_groups: Any = ()):
        """`photo_groups`: the groups whose business has its photos read.
        Only for those is the address of a picture kept; for every other
        group nothing about a picture is written down at all."""
        self.cfg, self.state, self.now = cfg, state, now
        self.photo_groups = frozenset(photo_groups)

    def on_event(self, event: Any) -> str:
        status = events.session_status(event, self.cfg.session)
        if status:
            self.state.set_status(session_status=status)
            return "status"
        msg = events.parse_message(event, self.cfg.session, self.cfg.listen_groups)
        if msg is None:
            return "ignored"  # other groups, private chats, other sessions: never stored
        now = self.now()
        if not self.state.add_inbox(msg, now, photo=msg.group_id in self.photo_groups):
            return "duplicate"
        self.state.set_status(last_message_at=now)
        return "accepted"

    def connected(self, session_status: str) -> None:
        """Listening (again). Any time spent not listening is written down,
        however short: WAHA does not send again what was missed."""
        now = self.now()
        since = self.state.status().get("deaf_since")
        if since is not None:
            self.state.add_gap(min(since, now), now)
        self.state.set_status(listener="connected", session_status=session_status, deaf_since=None, last_error=None)

    def disconnected(self, why: str, last_heard: float | None = None) -> None:
        """`last_heard`: when the line last showed life. The gap starts there,
        not at the moment the silence was noticed."""
        earlier = self.state.status().get("deaf_since")
        since = earlier if earlier is not None else (last_heard if last_heard is not None else self.now())
        self.state.set_status(listener="disconnected", last_error=why, deaf_since=since)

    def lost_one(self) -> None:
        """One event arrived but could not be kept."""
        now = self.now()
        self.state.add_gap(now, now)


def open_events(cfg: Config, kinds: list[str], connect: Callable[..., Any] = ws.connect, **more: Any) -> Any:
    """Open WAHA's event stream. WAHA takes the key in the address (its
    documented way; with the key in a header alone it accepts the socket
    and closes it at once). The address is therefore never logged or put
    into an error text."""
    query = [("session", cfg.session)] + [("events", k) for k in kinds] + [("x-api-key", cfg.api_key)]
    return connect(cfg.waha_url.replace("http", "ws", 1) + "/ws?" + urllib.parse.urlencode(query),
                   headers={"X-Api-Key": cfg.api_key}, **more)


HELD_LONG_ENOUGH = 30.0  # seconds a line must stay up before the reconnect pause starts small again


def listen(cfg: Config, intake: Intake, waha: Any, stop: threading.Event,
           connect: Callable[..., Any] = ws.connect, rng: Any = random, now: Callable[[], float] = time.time) -> None:
    """Keep listening until `stop` is set. Reconnects with growing, uneven
    pauses. "Connected" is only claimed once the line has proven itself: a
    first event arrived, or it stayed open through one quiet stretch. A
    socket that opens and closes at once never counts as listening."""
    pause = 2.0
    while not stop.is_set():
        sock, proven_at = None, None

        def proven() -> None:
            nonlocal proven_at
            if proven_at is not None:
                return
            proven_at = now()
            try:
                status = waha.session_status()
            except Exception:  # the line itself works; the status will follow as an event
                status = "UNKNOWN"
            try:
                intake.connected(status)
            except Exception:
                log.exception("could not record the connection")
            log.info("listening to WAHA")

        try:
            sock = open_events(cfg, ["message.any", "session.status"], connect, timeout=10, max_idle_timeouts=6)
            sock.on_idle = proven
            while not stop.is_set():
                text = sock.recv()
                if text is None:
                    note = getattr(sock, "close_note", "")
                    raise ws.WsError("WAHA closed the WebSocket" + (f" ({note})" if note else ""))
                try:
                    event = json.loads(text)
                except ValueError:
                    continue  # not JSON: nothing we can use
                if not isinstance(event, dict) or "event" not in event:
                    continue  # not a WAHA event (an error text, for example): proves nothing
                proven()
                try:
                    intake.on_event(event)
                except Exception as err:  # one event that cannot be kept must not cost the others
                    log.error("an event could not be kept (%s)", type(err).__name__)
                    intake.lost_one()
        except Exception as err:  # the listener must never die for good
            if proven_at is not None and now() - proven_at >= HELD_LONG_ENOUGH:
                pause = 2.0  # a line that had held was lost: come back quickly
            why = str(err) if isinstance(err, ws.WsError) else type(err).__name__
            log.warning("not listening to WAHA: %s (next try in about %d seconds)", why, pause)
            try:
                intake.disconnected(why, getattr(sock, "last_heard", None) if proven_at is not None else None)
            except Exception:
                log.exception("could not record the disconnect")
        finally:
            if sock is not None:
                sock.close()
        stop.wait(pause * rng.uniform(0.5, 1.5))
        pause = min(pause * 2, 60.0)


class Connection:
    def __init__(self, jarvis: Jarvis, cfg: Config, waha: Any, db_path: Any, now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, rng: Any = None, learn_names: Any = (),
                 photo_reader: Any = None):
        """`db_path` is the same SQLite file the brain uses (a real file, not ":memory:").
        `learn_names`: people who may still be learned from the code words
        while Jarvis runs, as long as they have no id yet.
        `photo_reader`: what reads a photo, `read(model, data, mime)`. Left
        out, the real one (jarvis/photo_reader.py) is made when a photo first
        needs it. Tests and the simulator pass a fake."""
        self._photo_reader = photo_reader
        self._learn_names = {str(n).strip().lower() for n in learn_names if str(n).strip()}
        self.jarvis, self.cfg, self.waha, self.db_path, self.now = jarvis, cfg, waha, db_path, now
        self.state = state = State(db_path)
        self.rng = rng or random.Random()
        self._map_groups()
        self.sender = Sender(cfg, state, waha, self._attention, sleep, self.rng, self.now)
        self._signal_written = float("-inf")
        self._new_round()
        self._phone_retry_at: float | None = self.now() + PHONE_RETRY_SECONDS
        reading = sorted({b.key for b in self._business.values() if PHOTOS in b.features})
        if reading:
            log.info("Photos are read for: %s (at most %s a day each).", ", ".join(reading),
                     jarvis.settings.caps.get("max_photo_reads_per_day", DEFAULT_CAPS["max_photo_reads_per_day"]))
        try:  # an address the version before kept for a group whose photos are never read
            state.forget_photo_addresses(self.photo_groups())
        except Exception as err:
            log.warning("old addresses of pictures could not be dropped (%s)", type(err).__name__)
        started = self.now()
        notes = state.status()
        beat = notes.get("heartbeat_at")
        for row in state.interrupted_sends():
            detail = f"a {row['kind']} may or may not have arrived: the program stopped while sending. It will not be sent again"
            state.finish_send(row["id"], "unknown", started, note=detail)
            self._attention(row["business"], "send_failed", detail, row["in_reply_to"])
        # Not listening since the last sign of life (the program was off).
        # On the very first start there is no such moment and no gap.
        deaf = notes.get("deaf_since")
        state.set_status(dry_run=cfg.dry_run, started_at=started, heartbeat_at=started, listener="starting",
                         deaf_since=deaf if deaf is not None else beat)

    def photo_groups(self) -> frozenset[str]:
        """The groups whose business has its photos read (for the listener)."""
        return frozenset(group for group, business in self._business.items() if PHOTOS in business.features)

    def _new_round(self) -> None:
        """What one round of work remembers about photos: how many were
        read, whether one failed, and the ones that were therefore not tried."""
        self._photos_tried, self._photo_failed = 0, False
        self._photos_skipped: dict[tuple[str, str], list[str]] = {}

    def _map_groups(self) -> None:
        self._business = {}
        for group in self.cfg.listen_groups:
            found = self.jarvis.registry.resolve(group, "")
            if found is None:
                raise ConfigError("a group in listen_groups belongs to no business. Add its id to local/ids.json.")
            self._business[group] = found.business

    def _claim(self, business: Any, msg: events.WaMessage) -> str | None:
        """The name a message claims with the code words, when that is
        allowed: the sender is nobody yet, and the name is open. Open is a
        name that is asked for and has no id at all (or only a guessed one),
        and a name whose ids all came from the phone number in the business
        file: WhatsApp may call that person something the member list did
        not show. A name the person took with the code words is never taken
        over, and somebody who is known (under any form of their id) cannot
        become a second person."""
        if msg.from_me or not msg.text.lower().strip().startswith(learn.CODE + " "):
            return None
        root = self.jarvis.root
        # Open: no id at all, or an id that was only worked out by elimination...
        guessed = learn.guessed_names(root, business.key)
        open_names = {m.name.lower(): m.name for m in business.members
                      if (not learn.real_ids(m.ids) or m.name in guessed) and m.name.lower() in self._learn_names}
        # ...or ids that all came from the phone number, whether the name was asked for or not.
        phoned = learn.phone_names(root, business.key)
        open_names.update({m.name.lower(): m.name for m in business.members
                           if m.name in phoned and learn.real_ids(m.ids)})
        name = learn.claimed_name(msg.text, open_names)
        if name is None:
            return None
        # Another form of the claimed person's own id is that person, not somebody else.
        known = {events.local_part(i) for i in learn.real_ids(business.jarvis_ids)} | {
            events.local_part(i) for m in business.members if m.name != name for i in learn.real_ids(m.ids)}
        if business.member_by_sender(msg.sender_id) is not None or msg.sender_id in business.jarvis_ids:
            return None
        return None if events.local_part(msg.sender_id) in known else name

    def _reload_people(self, business: Any) -> None:
        self.jarvis.registry = Registry.load(self.jarvis.root, business.folder.parent)
        self._map_groups()

    def _learn_late(self, business: Any, name: str, sender_id: str, message_id: str | None = None) -> None:
        """Write the person down and read the people again, so the brain
        knows this sender from the next message on. The owner's page gets a
        note: a name was taken on somebody's word, and the owner should see it."""
        try:
            # False: on disk already, the reload still matters
            fresh = learn.add_member_id(self.jarvis.root, business.key, name, sender_id)
            self._reload_people(business)
        except Exception as err:  # a full disk, a broken file: Jarvis goes on as before
            log.warning("could not learn %s from the code words (%s)", name, type(err).__name__)
            return
        log.info("learned %s from the code words (late); nobody else changed", name)
        if fresh:
            try:
                self._attention(business.key, MEMBER_LEARNED, MEMBER_LEARNED_NOTE.format(name=name), message_id)
            except Exception as err:
                log.warning("could not note that %s was learned (%s)", name, type(err).__name__)

    def _learn_by_phone(self, business: Any, msg: events.WaMessage) -> str | None:
        """An unknown sender whose id IS a phone number (the first part of
        "...@c.us" / "...@s.whatsapp.net") that the business file gives to
        exactly one member: that is this member, under a form of their id
        nobody wrote down yet. The id is added to theirs and the people are
        read again, so this very message is handled as theirs. Returns the
        member's name, or None when nothing was learned."""
        sender = msg.sender_id
        if msg.from_me or sender.rpartition("@")[2] not in learn.PHONE_DOMAINS or sender in business.jarvis_ids \
                or business.member_by_sender(sender) is not None:
            return None
        digits = events.local_part(sender)
        owners = [m for m in business.members if digits in learn.member_phones(m)]
        if len(owners) != 1:
            return None  # nobody's number, or a number two members carry: nothing is taken on a guess
        taken = {events.local_part(i) for i in learn.real_ids(business.jarvis_ids)} | {
            events.local_part(i) for m in business.members if m is not owners[0] for i in learn.real_ids(m.ids)}
        if digits in taken:
            return None
        name = owners[0].name
        try:
            learn.add_member_id(self.jarvis.root, business.key, name, [sender, *learn.phone_forms(digits)],
                                by_phone=True)
            self._reload_people(business)
        except Exception as err:
            log.warning("could not learn %s from the phone number (%s)", name, type(err).__name__)
            return None
        log.info("learned %s from the phone number in the business file (late); nobody else changed", name)
        return name

    def _retry_phones(self) -> None:
        """Look once more for the members who wait to be found by their
        phone number, when the member list could not be read before. At
        most every PHONE_RETRY_SECONDS, one short request per group, every
        fault swallowed; it stops for good once nobody waits. A member who
        was looked for in a list that was read and not found may use the
        code words from then on."""
        if self._phone_retry_at is None or self.now() < self._phone_retry_at:
            return
        self._phone_retry_at = None
        try:
            businesses = {b.key: b for b in self._business.values()}
            waiting = {m.name.lower() for b in businesses.values() for m in learn.waiting_for_phone(b)}
            if not waiting - self._learn_names:
                return  # nobody waits: WAHA is never asked again
            self._phone_retry_at = self.now() + PHONE_RETRY_SECONDS
            first = next(iter(businesses.values()))
            opened = learn.label_by_phone(self.jarvis.root, first.folder.parent, self.cfg.listen_groups, self.waha)
            if opened:
                log.info("These names may be claimed with the code words: %s.", ", ".join(sorted(opened)))
            self._learn_names |= {name.lower() for name in opened}
            self._reload_people(first)
        except Exception as err:
            log.warning("the phone numbers could not be matched again (%s)", type(err).__name__)

    def tick(self) -> None:
        """One round of work. Safe to call as often as you like."""
        now = self.now()
        self._report_gaps()
        # One burst = what ONE person wrote in one group since the group's
        # last pause. Bursts are decided in the order of their last bubble.
        bursts: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in self.state.due_inbox(now, self.cfg.limits["quiet_seconds"]):
            bursts.setdefault((row["message"].group_id, row["message"].sender_id), []).append(row)
        self._new_round()
        try:
            for rows in sorted(bursts.values(), key=lambda rows: rows[-1]["id"]):
                self._decide_burst(rows)
        finally:
            self._note_skipped_photos()
        self.sender.tick(self.now())
        self._retry_phones()
        self.state.set_status(heartbeat_at=self.now())
        if self.now() - self._signal_written >= 60:
            self._write_signal()

    def _write_signal(self) -> None:
        """Keep a small file fresh for the owner's page: connected or not, and when.
        A file older than five minutes means Jarvis is not running."""
        now = self.now()
        self._signal_written = now
        status = read_status(self.db_path, now)
        text = json.dumps({"connected": status["ok"], "state": status["state"], "line": status["line"],
                           "at": datetime.fromtimestamp(now, tz=timezone.utc).astimezone().isoformat(timespec="seconds")})
        target = Path(self.db_path).parent / "connection.json"
        try:
            scratch = target.with_suffix(".tmp")
            scratch.write_text(text, encoding="utf-8")
            scratch.replace(target)  # swapped in one step: the page never reads half a file
        except OSError:
            log.exception("could not write the connection file")

    def run_forever(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        intake = Intake(self.cfg, State(self.db_path), self.now, photo_groups=self.photo_groups())
        threading.Thread(target=listen, args=(self.cfg, intake, self.waha, stop), daemon=True,
                         name="waha-listener").start()
        while not stop.is_set():
            try:
                self.tick()
            except Exception:  # one bad round must not stop Jarvis
                log.exception("a round of work failed")
            stop.wait(1.0)

    # --- steps ---------------------------------------------------------------
    def _decide_burst(self, rows: list[dict[str, Any]]) -> None:
        """One group's messages since its last pause are read as ONE chat
        (a list in one bubble, "ak belikan nanti" in the next). The last
        bubble with words is the trigger and gets the decision; the ones
        before it are stored as history first, so the brain sees them all."""
        business = self._business.get(rows[0]["message"].group_id)
        if business is None:  # the list changed since the messages were kept
            for row in rows:
                self._forget_photo(row)
                self.state.finish_inbox(row["id"], "ignored")
            return
        # Code words of a person who was away when the ids were learned are
        # taken out first: they are not chat, and must not wake or silence the rest.
        for row in list(rows):
            msg = row["message"]
            # Somebody unknown whose number the business file gives to one member is known from here on:
            # the number is the better proof, so it is asked before the code words.
            name, by_number = None, self._learn_by_phone(business, msg)
            business = self._business.get(msg.group_id, business)
            if by_number:
                if learn.claimed_name(msg.text, {by_number.lower(): by_number}) is None:
                    continue  # an ordinary message of theirs: decided below, as theirs
            else:
                name = self._claim(business, msg)
                if name:
                    self._learn_late(business, name, msg.sender_id, msg.short_id)
            if name or by_number:
                self.state.finish_inbox(row["id"], "done")
                rows.remove(row)
                business = self._business.get(msg.group_id, business)
        if not rows:
            return
        own = lambda m: m.from_me or m.sender_id in business.jarvis_ids
        human = [r for r in rows if not own(r["message"])]
        if PHOTOS in business.features:
            # Before anything is decided: a photo nobody described yet is read, once.
            for row in rows:
                if own(row["message"]):
                    self._forget_photo(row)  # Jarvis's own picture: never read, so its address is not kept
                else:
                    self._read_photo(business, row)
        # A bubble "with words": typed text, or (only where photos are read) a photo that
        # turned out to be a proof of payment. Its description stands in for the words.
        worded = [r for r in human if r["message"].text.strip() or r["message"].photo_kind == "receipt"]
        trigger = worded[-1]["id"] if worded else None
        spoken_to = any(events.is_mention(r["message"], business.jarvis_ids, business.jarvis_names) for r in human)
        for row in rows:
            msg: events.WaMessage = row["message"]
            try:
                if own(msg):
                    # Jarvis's own message, echoed by WAHA. Stored so that a quoted
                    # reply to it counts as speaking to Jarvis; never decided.
                    sender = business.jarvis_ids[0] if business.jarvis_ids else msg.sender_id
                    incoming = events.to_incoming(msg, sender_id=sender, mentions_jarvis=False, business=business)
                    call = self.jarvis.handle
                elif row["id"] == trigger and not self.state.answered(msg.group_id, msg.short_id):
                    # Spoken to anywhere in the burst = the burst is spoken to.
                    incoming = events.to_incoming(msg, sender_id=msg.sender_id, mentions_jarvis=spoken_to,
                                                  business=business)
                    call = self.jarvis.handle
                else:
                    # Earlier bubbles, photos or voice notes without words, and a
                    # trigger that already got its answer before a restart: history only.
                    mentioned = events.is_mention(msg, business.jarvis_ids, business.jarvis_names)
                    incoming = events.to_incoming(msg, sender_id=msg.sender_id, mentions_jarvis=mentioned,
                                                  business=business)
                    call = self.jarvis.store_only
                result = call(incoming)
                stored = not (result.status == "error" and result.business is None)
            except Exception:  # one message that breaks must never block the ones after it
                log.exception("a message could not be handled")
                stored = False
            if not stored:
                # The brain could not even store it. Try again on later rounds, three times.
                if self.state.bump_inbox(row["id"]) < 3:
                    return  # keep the order: nothing later in this burst jumps ahead
                self.state.finish_inbox(row["id"], "failed")
                self._attention(business.key, "message_not_stored",
                                "a message could not be stored after three tries", msg.short_id)
                continue
            self.state.finish_inbox(row["id"], "done")

    # --- photos ---------------------------------------------------------------
    def _forget_photo(self, row: dict[str, Any]) -> None:
        """A picture that will never be read: its address is dropped now,
        not kept for a day that never comes. Nothing is reported."""
        photo, msg = row.get("photo"), row["message"]
        if msg.kind != "photo" or photo is None or photo["state"] != "new":
            return
        try:
            self.state.photo_done(msg.group_id, msg.short_id, "unread")
            row["photo"] = {**photo, "state": "unread", "url": None}
        except Exception as err:
            log.error("could not drop the address of a picture (%s)", type(err).__name__)

    def _read_photo(self, business: Any, row: dict[str, Any]) -> None:
        """Read the photo of one stored message, when there is one to read,
        and put what it shows on the message (`image_shows`, `photo_kind`).

        Whatever happens here, the message goes on as it always did: a
        photo that is not read stays history only, with one note for the
        owner. A photo is tried once and the outcome is kept (wa_photos),
        so neither a later round nor a restart reads it again."""
        msg: events.WaMessage = row["message"]
        photo = row.get("photo")
        if msg.kind != "photo" or photo is None or photo["state"] not in ("new", "trying"):
            return  # not a photo, kept by an older version, or already read or given up on
        if photo["state"] == "new" and (
                business.member_by_sender(msg.sender_id) is None  # off the roster: stored with a note as always, never paid for
                or msg.media_mime == events.STICKER  # a sticker: never read, and no address is no fault of WAHA
                or (msg.media_mime and not msg.media_mime.startswith("image/"))):  # a video or a document
            self._forget_photo(row)  # nothing new to report
            return
        key = (msg.group_id, msg.short_id)
        try:
            if photo["state"] == "trying":
                why = "interrupted"  # the program stopped in the middle; it may have been paid for already
            else:
                why = self._try_photo(business, row)
        except Exception as err:  # a photo must never cost the message
            log.error("a photo could not be read (%s)", type(err).__name__)  # the name only: a text could hold the address
            why = "error"
        if why is None:
            return
        if why in STOPS_THE_ROUND:
            self._photo_failed = True  # the photos after this one are not tried in this round
        try:
            self.state.photo_done(*key, "unread")
            if why in PHOTO_GROUP_NOTES:
                self._photos_skipped.setdefault((business.key, why), []).append(msg.short_id)  # one note, at the end
            elif why != "off":  # reading is switched off in settings: nothing to tell anyone
                self._photo_note(business, why, msg)
        except Exception as err:
            log.error("could not record that a photo was not read (%s)", type(err).__name__)

    def _note_skipped_photos(self) -> None:
        """ONE note per business and reason for the photos of this round
        that were not tried, however many they are."""
        skipped, self._photos_skipped = self._photos_skipped, {}
        for (business, why), ids in skipped.items():
            try:
                detail = PHOTO_GROUP_NOTES[why].format(n=len(ids), cap=self._photo_cap("max_photo_reads_per_burst"))
                self._attention(business, PHOTO_UNREAD, detail, ids[0])
                log.warning("%d photo(s) were not tried in this round (%s)", len(ids), why)
            except Exception as err:
                log.error("could not record that photos were not read (%s)", type(err).__name__)

    def _photo_cap(self, name: str) -> int:
        return int(self.jarvis.settings.caps.get(name, DEFAULT_CAPS[name]))

    def _try_photo(self, business: Any, row: dict[str, Any]) -> str | None:
        """Fetch and read. None when the photo was read (the row then holds
        the description), else the reason it was not (a key of PHOTO_NOTES
        or PHOTO_GROUP_NOTES, or "off"). Everything that can say no without
        fetching the picture is asked first, the spending limit included."""
        msg: events.WaMessage = row["message"]
        key = (msg.group_id, msg.short_id)
        cap = self._photo_cap("max_photo_reads_per_day")
        if cap <= 0:
            return "off"
        if not msg.media_url:
            return "no_url"
        start, end = self._local_day(business)
        if self.state.photo_reads_between(business.key, start, end) >= cap:
            return "daily_cap"
        model = self.jarvis.model
        # The same spending limits as every other call of this business (see budget.py).
        model = model.for_business(business.key) if hasattr(model, "for_business") else model
        if hasattr(model, "check_budget"):
            try:
                model.check_budget("photo read")  # at the limit nothing is fetched and no call is logged
            except ModelError:
                return "budget"
        if self._photo_failed:
            return "after_failure"
        if self._photos_tried >= self._photo_cap("max_photo_reads_per_burst"):
            return "burst_cap"
        self._photos_tried += 1
        self.state.photo_trying(*key, self.now())  # from here on it is never tried again
        # A fetch and a read can take a minute together: the worker is alive, and says so before and after.
        self.state.set_status(heartbeat_at=self.now())
        try:
            return self._fetch_and_read(business, row, model)
        finally:
            self.state.set_status(heartbeat_at=self.now())

    def _fetch_and_read(self, business: Any, row: dict[str, Any], model: Any) -> str | None:
        msg: events.WaMessage = row["message"]
        key = (msg.group_id, msg.short_id)
        try:
            data = self.waha.download_media(msg.media_url, self._photo_cap("max_photo_bytes"))
        except MediaRefused as err:
            log.warning("a photo was not fetched: %s", err)
            return "too_large"
        except WahaError as err:
            log.warning("a photo could not be fetched: %s", err)
            return "download"
        if self._photo_reader is None:
            self._photo_reader = photo_reader.PhotoReader(self.jarvis.root, self.jarvis.settings)
        bs = self.jarvis.store.for_business(business.key)
        called = datetime.fromtimestamp(self.now(), tz=timezone.utc)
        started = time.monotonic()
        used, ok, why, reading = None, False, None, None
        attempts = seconds = None
        try:
            reading = self._photo_reader.read(model, data, msg.media_mime)
            used, ok = reading.reply, True
        except photo_reader.Unreadable as err:
            log.warning("a photo was not read: %s", err)
            return "unsupported"  # no call was made: nothing to log or count
        except ModelError as err:
            log.warning("a photo could not be read: %s", err)
            if "spending limit" in str(err):
                return "budget"  # the limit was reached between the check and the call: no call, no row
            used, attempts, seconds = getattr(err, "usage", None), getattr(err, "attempts", None), getattr(err, "seconds", None)
            why = "model"
        finally:
            del data  # the picture is gone from memory as soon as the request is over
        if used is not None or why is not None:  # a fake reader makes no call and logs none
            used = used if isinstance(used, ModelReply) else ModelReply(data={})
            bs.log_model_call(
                message_id=msg.short_id, role=photo_reader.ROLE,
                model=used.model or self.jarvis.settings.models.get(photo_reader.ROLE, ""),
                input_tokens=used.input_tokens, output_tokens=used.output_tokens, cached_tokens=used.cached_tokens,
                cache_write_tokens=used.cache_write_tokens, ok=ok,
                at=datetime.fromtimestamp(msg.sent_at, tz=timezone.utc).isoformat(timespec="seconds"),
                attempts=attempts or used.attempts or 1,
                seconds=seconds or used.seconds or round(time.monotonic() - started, 3),
                called_at=called.isoformat(timespec="seconds"))
        if reading is None:
            return why
        self.state.photo_done(*key, reading.kind, reading.text)
        row["message"] = replace(msg, image_shows=reading.text, photo_kind=reading.kind, media_url=None)
        log.info("a photo was read (%s)", reading.kind)
        return None

    def _local_day(self, business: Any) -> tuple[datetime, datetime]:
        """Today in the business's own time zone, from its midnight to the next."""
        start = datetime.fromtimestamp(self.now(), tz=business.tz).replace(hour=0, minute=0, second=0, microsecond=0)
        return start, start + timedelta(days=1)

    def _photo_note(self, business: Any, why: str, msg: events.WaMessage) -> None:
        """One note for the owner's page about a photo that was not read."""
        day = self._local_day(business)[0]
        cap = int(self.jarvis.settings.caps.get("max_photo_reads_per_day", DEFAULT_CAPS["max_photo_reads_per_day"]))
        detail = PHOTO_NOTES[why].format(day=f"{day:%d-%m-%Y}", cap=cap)
        bs = self.jarvis.store.for_business(business.key)
        if why in ONCE_A_DAY and bs.has_attention(PHOTO_UNREAD, detail):
            return
        if why not in ONCE_A_DAY and bs.has_attention_for(PHOTO_UNREAD, msg.short_id):
            return
        self._attention(business.key, PHOTO_UNREAD, detail, msg.short_id)

    def _report_gaps(self) -> None:
        for gap in self.state.gaps():
            seconds = max(0, round(gap["ended"] - gap["started"]))
            # The owner reads this on the page: their language, their clock.
            for business in sorted({b.key: b for b in self._business.values()}.values(), key=lambda b: b.key):
                start, end = (datetime.fromtimestamp(gap[k], tz=business.tz) for k in ("started", "ended"))
                detail = (f"Jarvis tidak mendengarkan selama {seconds} detik, {start:%d-%m-%Y %H:%M:%S} sampai"
                          f" {end:%d-%m-%Y %H:%M:%S} {end:%Z}. Pesan yang ditulis saat itu tidak terbaca")
                self._attention(business.key, "connection_gap", detail, None)
            self.state.drop_gap(gap["id"])  # only after the note is written

    def _attention(self, business: str, kind: str, detail: str, message_id: str | None) -> None:
        at = datetime.fromtimestamp(self.now(), tz=timezone.utc).isoformat(timespec="seconds")
        self.jarvis.store.for_business(business).add_attention(kind=kind, detail=detail, message_id=message_id, at=at)

