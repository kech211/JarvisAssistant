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

from jarvis.pipeline import Jarvis
from jarvis.whatsapp import events, ws
from jarvis.whatsapp.config import Config, ConfigError
from jarvis.whatsapp.sender import Sender
from jarvis.whatsapp.state import State
from jarvis.whatsapp.status import read_status

log = logging.getLogger("jarvis.whatsapp")

GAP_WORTH_A_NOTE = 60  # seconds without listening before the owner is told


class Intake:
    """What the listener thread does with what it hears. It only writes to
    wa_inbox and wa_status, through its own State."""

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
        now = self.now()
        since = self.state.status().get("deaf_since")
        if since is not None and now - since >= GAP_WORTH_A_NOTE:
            self.state.add_gap(since, now)
        self.state.set_status(listener="connected", session_status=session_status, deaf_since=None, last_error=None)

    def disconnected(self, why: str) -> None:
        notes = self.state.status()
        self.state.set_status(listener="disconnected", last_error=why,
                              deaf_since=notes.get("deaf_since") or self.now())


def listen(cfg: Config, intake: Intake, waha: Any, stop: threading.Event,
           connect: Callable[..., Any] = ws.connect, rng: Any = random) -> None:
    """Keep listening until `stop` is set. Reconnects with growing, uneven pauses."""
    base = cfg.waha_url.replace("http", "ws", 1) + "/ws?"
    url = base + urllib.parse.urlencode([("session", cfg.session), ("events", "message.any"),
                                         ("events", "session.status"), ("x-api-key", cfg.api_key)])
    pause = 2.0
    while not stop.is_set():
        sock = None
        try:
            sock = connect(url, headers={"X-Api-Key": cfg.api_key})
            intake.connected(waha.session_status())
            log.info("listening to WAHA")
            pause = 2.0
            while not stop.is_set():
                text = sock.recv()
                if text is None:
                    raise ws.WsError("WAHA closed the WebSocket")
                try:
                    intake.on_event(json.loads(text))
                except ValueError:
                    continue  # not JSON: nothing we can use
        except Exception as err:  # the listener must never die for good
            why = str(err) if isinstance(err, (ws.WsError,)) else type(err).__name__
            log.warning("not listening to WAHA: %s", why)
            try:
                intake.disconnected(why)
            except Exception:
                log.exception("could not record the disconnect")
        finally:
            if sock is not None:
                sock.close()
        stop.wait(pause * rng.uniform(0.5, 1.5))
        pause = min(pause * 2, 60.0)


class Connection:
    def __init__(self, jarvis: Jarvis, cfg: Config, waha: Any, db_path: Any, now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, rng: Any = None):
        """`db_path` is the same SQLite file the brain uses (a real file, not ":memory:")."""
        self.jarvis, self.cfg, self.waha, self.db_path, self.now = jarvis, cfg, waha, db_path, now
        self.state = state = State(db_path)
        self.rng = rng or random.Random()
        self._business = {}
        for group in cfg.listen_groups:
            found = jarvis.registry.resolve(group, "")
            if found is None:
                raise ConfigError("a group in listen_groups belongs to no business. Add its id to local/ids.json.")
            self._business[group] = found.business
        self.sender = Sender(cfg, state, waha, self._attention, sleep, self.rng)
        self._signal_written = float("-inf")
        started = self.now()
        notes = state.status()
        beat = notes.get("heartbeat_at")
        for row in state.interrupted_sends():
            detail = f"a {row['kind']} may or may not have arrived: the program stopped while sending. It will not be sent again"
            state.finish_send(row["id"], "unknown", started, note=detail)
            self._attention(row["business"], "send_failed", detail, row["in_reply_to"])
        # Not listening since the last sign of life (the program was off), or since now.
        state.set_status(dry_run=cfg.dry_run, started_at=started, heartbeat_at=started, listener="starting",
                         deaf_since=notes.get("deaf_since") or beat or started)

    def tick(self) -> None:
        """One round of work. Safe to call as often as you like."""
        now = self.now()
        self._report_gaps()
        bursts: dict[str, list[dict[str, Any]]] = {}
        for row in self.state.due_inbox(now, self.cfg.limits["quiet_seconds"]):
            bursts.setdefault(row["message"].group_id, []).append(row)
        for rows in bursts.values():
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
        own = lambda m: m.from_me or m.sender_id in business.jarvis_ids
        human = [r for r in rows if not own(r["message"])]
        worded = [r for r in human if r["message"].text.strip()]
        trigger = worded[-1]["id"] if worded else None
        spoken_to = any(events.is_mention(r["message"], business.jarvis_ids, business.jarvis_names) for r in human)
        for row in rows:
            msg: events.WaMessage = row["message"]
            if own(msg):
                # Jarvis's own message, echoed by WAHA. Stored so that a quoted
                # reply to it counts as speaking to Jarvis; never decided.
                sender = business.jarvis_ids[0] if business.jarvis_ids else msg.sender_id
                incoming, call = events.to_incoming(msg, sender_id=sender, mentions_jarvis=False), self.jarvis.handle
            elif row["id"] == trigger:
                # Spoken to anywhere in the burst = the burst is spoken to.
                incoming, call = events.to_incoming(msg, sender_id=msg.sender_id, mentions_jarvis=spoken_to), self.jarvis.handle
            else:
                # Earlier bubbles, and photos or voice notes without words: history only.
                mentioned = events.is_mention(msg, business.jarvis_ids, business.jarvis_names)
                incoming, call = events.to_incoming(msg, sender_id=msg.sender_id, mentions_jarvis=mentioned), self.jarvis.store_only
            result = call(incoming)
            if result.status == "error" and result.business is None:
                # The brain could not even store it. Try again on later rounds.
                if self.state.bump_inbox(row["id"]) >= 3:
                    self.state.finish_inbox(row["id"], "failed")
                    self._attention(business.key, "message_not_stored",
                                    "a message could not be stored after three tries", msg.short_id)
                return  # keep the order: nothing later in this burst jumps ahead
            self.state.finish_inbox(row["id"], "done")

    def _report_gaps(self) -> None:
        for start, end in self.state.take_gaps():
            detail = (f"Jarvis was not listening from {_clock(start)} to {_clock(end)} UTC."
                      " Messages written in that time were not read")
            for key in {b.key for b in self._business.values()}:
                self._attention(key, "connection_gap", detail, None)

    def _attention(self, business: str, kind: str, detail: str, message_id: str | None) -> None:
        at = datetime.fromtimestamp(self.now(), tz=timezone.utc).isoformat(timespec="seconds")
        self.jarvis.store.for_business(business).add_attention(kind=kind, detail=detail, message_id=message_id, at=at)


def _clock(moment: float) -> str:
    return datetime.fromtimestamp(moment, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
