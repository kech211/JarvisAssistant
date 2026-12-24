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
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from jarvis.context import Registry
from jarvis.pipeline import Jarvis
from jarvis.whatsapp import events, learn, ws
from jarvis.whatsapp.config import Config, ConfigError
from jarvis.whatsapp.sender import Sender
from jarvis.whatsapp.state import State
from jarvis.whatsapp.status import read_status

log = logging.getLogger("jarvis.whatsapp")



class Intake:
    """What the listener thread does with what it hears. It only writes to
    wa_inbox, wa_gaps and wa_status, through its own State."""

    def __init__(self, cfg: Config, state: State, now: Callable[[], float] = time.time):
        self.cfg, self.state, self.now = cfg, state, now

    def on_event(self, event: Any) -> str:
        status = events.session_status(event, self.cfg.session)
        if status:
            self.state.set_status(session_status=status)
            return "status"
        msg = events.parse_message(event, self.cfg.session, self.cfg.listen_groups)
        if msg is None:
            return "ignored"  # other groups, private chats, other sessions: never stored
        now = self.now()
        if not self.state.add_inbox(msg, now):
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
                 sleep: Callable[[float], None] = time.sleep, rng: Any = None, learn_names: Any = ()):
        """`db_path` is the same SQLite file the brain uses (a real file, not ":memory:").
        `learn_names`: people who may still be learned from the code words
        while Jarvis runs, as long as they have no id yet."""
        self._learn_names = {str(n).strip().lower() for n in learn_names if str(n).strip()}
        self.jarvis, self.cfg, self.waha, self.db_path, self.now = jarvis, cfg, waha, db_path, now
        self.state = state = State(db_path)
        self.rng = rng or random.Random()
        self._map_groups()
        self.sender = Sender(cfg, state, waha, self._attention, sleep, self.rng, self.now)
        self._signal_written = float("-inf")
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

    def _map_groups(self) -> None:
        self._business = {}
        for group in self.cfg.listen_groups:
            found = self.jarvis.registry.resolve(group, "")
            if found is None:
                raise ConfigError("a group in listen_groups belongs to no business. Add its id to local/ids.json.")
            self._business[group] = found.business

    def _claim(self, business: Any, msg: events.WaMessage) -> str | None:
        """The name a message claims with the code words, when that is
        allowed: the name is asked for and has no id at all, and the sender
        is nobody yet. A taken name is never taken over, and somebody who is
        known (under any form of their id) cannot become a second person."""
        if not self._learn_names or msg.from_me:
            return None
        # Open: no id at all, or an id that was only worked out by elimination.
        guessed = learn.guessed_names(self.jarvis.root, business.key)
        open_names = {m.name.lower(): m.name for m in business.members
                      if (not learn.real_ids(m.ids) or m.name in guessed) and m.name.lower() in self._learn_names}
        name = learn.claimed_name(msg.text, open_names)
        if name is None:
            return None
        known = {events.local_part(i) for i in learn.real_ids(business.jarvis_ids)} | {
            events.local_part(i) for m in business.members for i in learn.real_ids(m.ids)}
        if business.member_by_sender(msg.sender_id) is not None or msg.sender_id in business.jarvis_ids:
            return None
        return None if events.local_part(msg.sender_id) in known else name

    def _learn_late(self, business: Any, name: str, sender_id: str) -> None:
        """Write the person down and read the people again, so the brain
        knows this sender from the next message on."""
        root = self.jarvis.root
        try:
            learn.add_member_id(root, business.key, name, sender_id)  # False: on disk already, the reload still matters
            self.jarvis.registry = Registry.load(root, business.folder.parent)
            self._map_groups()
        except Exception as err:  # a full disk, a broken file: Jarvis goes on as before
            log.warning("could not learn %s from the code words (%s)", name, type(err).__name__)
            return
        log.info("learned %s from the code words (late); nobody else changed", name)

    def tick(self) -> None:
        """One round of work. Safe to call as often as you like."""
        now = self.now()
        self._report_gaps()
        # One burst = what ONE person wrote in one group since the group's
        # last pause. Bursts are decided in the order of their last bubble.
        bursts: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in self.state.due_inbox(now, self.cfg.limits["quiet_seconds"]):
            bursts.setdefault((row["message"].group_id, row["message"].sender_id), []).append(row)
        for rows in sorted(bursts.values(), key=lambda rows: rows[-1]["id"]):
            self._decide_burst(rows)
        self.sender.tick(self.now())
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
        intake = Intake(self.cfg, State(self.db_path), self.now)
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
                self.state.finish_inbox(row["id"], "ignored")
            return
        # Code words of a person who was away when the ids were learned are
        # taken out first: they are not chat, and must not wake or silence the rest.
        for row in list(rows):
            name = self._claim(business, row["message"])
            if name:
                self._learn_late(business, name, row["message"].sender_id)
                self.state.finish_inbox(row["id"], "done")
                rows.remove(row)
                business = self._business.get(row["message"].group_id, business)
        if not rows:
            return
        own = lambda m: m.from_me or m.sender_id in business.jarvis_ids
        human = [r for r in rows if not own(r["message"])]
        worded = [r for r in human if r["message"].text.strip()]
        trigger = worded[-1]["id"] if worded else None
        spoken_to = any(events.is_mention(r["message"], business.jarvis_ids, business.jarvis_names) for r in human)
        for row in rows:
            msg: events.WaMessage = row["message"]
            try:
                if own(msg):
                    # Jarvis's own message, echoed by WAHA. Stored so that a quoted
                    # reply to it counts as speaking to Jarvis; never decided.
                    sender = business.jarvis_ids[0] if business.jarvis_ids else msg.sender_id
                    incoming, call = events.to_incoming(msg, sender_id=sender, mentions_jarvis=False), self.jarvis.handle
                elif row["id"] == trigger and not self.state.answered(msg.group_id, msg.short_id):
                    # Spoken to anywhere in the burst = the burst is spoken to.
                    incoming = events.to_incoming(msg, sender_id=msg.sender_id, mentions_jarvis=spoken_to)
                    call = self.jarvis.handle
                else:
                    # Earlier bubbles, photos or voice notes without words, and a
                    # trigger that already got its answer before a restart: history only.
                    mentioned = events.is_mention(msg, business.jarvis_ids, business.jarvis_names)
                    incoming = events.to_incoming(msg, sender_id=msg.sender_id, mentions_jarvis=mentioned)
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

