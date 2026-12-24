"""Says what the brain put in the outbox, slowly and within a limit.

Rules, all enforced here in code:
- Jarvis only replies. Everything in the outbox answers a message, and a
  reply that has waited too long is dropped (with a note), never sent late
  out of the blue.
- One send at a time, with a random pause between sends, a "typing" pause
  before a text, and a cap per hour and per day.
- Nothing disappears silently. Whatever is not sent ends as `skipped_late`,
  `failed` or `unknown`, and the owner's page gets an attention note.
- A send that may have gone out is never repeated. The only retry is when
  WAHA could not be reached at all.
Saving tasks never depends on any of this: the brain has already saved its
work before anything reaches the outbox.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from jarvis.whatsapp.config import Config
from jarvis.whatsapp.state import State, parse_time
from jarvis.whatsapp.waha import NotAllowed, WahaDown, WahaError, WahaRefused, WahaUnknown

log = logging.getLogger("jarvis.whatsapp")

Attention = Callable[[str, str, str, str | None], None]  # business, kind, detail, message id


class Sender:
    def __init__(self, cfg: Config, state: State, waha: Any, attention: Attention, sleep: Callable[[float], None],
                 rng: Any, clock: Callable[[], float]):
        self.cfg, self.state, self.waha, self.attention, self.sleep, self.rng = cfg, state, waha, attention, sleep, rng
        self.clock = clock

    def _between(self, key: str) -> float:
        low, high = self.cfg.limits[key]
        return self.rng.uniform(low, high)

    def tick(self, now: float) -> str:
        """Do at most one thing. Returns what happened (for logs and tests)."""
        limits = self.cfg.limits
        self.state.adopt_outbox(self.cfg.listen_groups, lambda row: now + self._between("first_delay_seconds"))
        row = self.state.next_send()
        if row is None:
            return "idle"
        if self.cfg.dry_run:
            self.state.finish_send(row["id"], "dry_run", now)
            return "dry_run"
        asked_at = parse_time(row["at"])
        if asked_at is None or now - asked_at > limits["max_reply_age_seconds"]:
            return self._give_up(row, now, "skipped_late", "reply_not_sent",
                                 f"a {row['kind']} was not sent because it had waited too long"
                                 f" ({row['note'] or 'it was already old when it was written'})")
        if row["not_before"] > now:
            return "waiting"
        notes = self.state.status()
        if notes.get("listener") != "connected" or notes.get("session_status") != "WORKING":
            self.state.defer_send(row["id"], now + 15, "WhatsApp was not connected")
            return "offline"
        day = self.state.sent_times(now - 86400)
        hour = [t for t in day if t > now - 3600]
        if len(hour) >= limits["max_sends_per_hour"]:
            self.state.defer_send(row["id"], hour[0] + 3600 + self.rng.uniform(5, 30), "the hourly send limit was reached")
            return "limited"
        if len(day) >= limits["max_sends_per_day"]:
            self.state.defer_send(row["id"], day[0] + 86400 + self.rng.uniform(5, 30), "the daily send limit was reached")
            return "limited"
        if day and now - day[-1] < limits["min_gap_seconds"][0]:
            self.state.defer_send(row["id"], day[-1] + self._between("min_gap_seconds"), row["note"] or "")
            return "pacing"
        return self._send(row, now)

    def _send(self, row: dict[str, Any], now: float) -> str:
        group, quoted = row["group_id"], self.state.full_id(row["group_id"], row["in_reply_to"])
        if not quoted:
            # Reply only: without a real received message to answer, nothing
            # goes out. This also stops rows written by a simulator or a test
            # into the same data file from ever reaching a real group.
            return self._give_up(row, now, "failed", "send_failed",
                                 f"a {row['kind']} was not sent: it answers no message received from WhatsApp")
        if row["kind"] != "reaction":
            self._type(group, row["text"])
        self.state.mark_sending(row["id"])
        try:
            if row["kind"] == "reaction":
                self.waha.react(group, quoted, row["text"])
            else:
                self.waha.send_text(group, row["text"], reply_to=quoted)
        except WahaDown:
            tries = row["attempts"] + 1
            if tries < self.cfg.limits["send_attempts"]:
                self.state.defer_send(row["id"], now + self._between("retry_after_seconds"),
                                      "WAHA could not be reached", attempts=tries, requeue=True)
                return "retry_later"
            return self._give_up(row, now, "failed", "send_failed",
                                 f"a {row['kind']} was not sent: WAHA could not be reached")
        except (WahaRefused, NotAllowed) as err:
            return self._give_up(row, now, "failed", "send_failed", f"a {row['kind']} was not sent: {err}")
        except WahaUnknown as err:
            return self._give_up(row, self.clock(), "unknown", "send_failed",
                                 f"a {row['kind']} may or may not have arrived: {err}. It will not be sent again")
        done = self.clock()  # typing took real time: the gap to the next send counts from now
        self.state.finish_send(row["id"], "sent", done)
        self.state.set_status(last_send_at=done)
        return "sent"

    def _type(self, group: str, text: str) -> None:
        """Show "typing…" for about as long as a person would need."""
        low, high = self.cfg.limits["typing_seconds"]
        seconds = min(high, max(low, len(text) / max(1.0, self._between("typing_chars_per_second"))))
        try:
            self.waha.typing(group, True)
            self.sleep(seconds)
            self.waha.typing(group, False)
        except WahaError:
            pass  # typing is decoration; the send itself decides what happens

    def _give_up(self, row: dict[str, Any], now: float, state: str, kind: str, detail: str) -> str:
        log.warning("outbox %s: %s", row["id"], detail)
        self.state.finish_send(row["id"], state, now, note=detail)
        try:
            self.attention(row["business"], kind, detail, row["in_reply_to"])
        except Exception:
            log.exception("could not write the attention note for outbox %s", row["id"])
        return state
