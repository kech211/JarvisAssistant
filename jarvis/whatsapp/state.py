"""The connection's own bookkeeping, in the same SQLite file as the brain.

Tables (all start with wa_ so they never clash with the brain's tables):
- wa_inbox: every accepted message, written the moment it arrives and before
  anything else happens, so a crash or a slow model cannot lose it.
- wa_sends: one row per outbox row, with what happened to it.
- wa_status: small key/value notes behind the "is Jarvis connected?" signal.
- wa_gaps: stretches of time in which Jarvis was not listening, until they
  have been reported to the owner.
- wa_photos: one row per photo message of a group whose business has its
  photos read (no other group ever gets a row): where WAHA says its picture
  can be fetched, until the photo was looked at, and what became of reading it. Kept apart from wa_inbox so that
  the stored message keeps the shape every version of this code can read.
  The picture itself is never stored, here or anywhere.

The listener thread and the worker each open their own State.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from jarvis.whatsapp.events import WaMessage

SCHEMA = """
CREATE TABLE IF NOT EXISTS wa_inbox (
  id INTEGER PRIMARY KEY, group_id TEXT NOT NULL, short_id TEXT NOT NULL, full_id TEXT NOT NULL,
  received_at REAL NOT NULL, message TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'new',
  attempts INTEGER NOT NULL DEFAULT 0,
  UNIQUE (group_id, short_id));
CREATE TABLE IF NOT EXISTS wa_sends (
  outbox_id INTEGER PRIMARY KEY, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  not_before REAL NOT NULL, sent_at REAL, closed_at REAL, note TEXT);
CREATE TABLE IF NOT EXISTS wa_status (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS wa_gaps (id INTEGER PRIMARY KEY, started REAL NOT NULL, ended REAL NOT NULL);
CREATE TABLE IF NOT EXISTS wa_photos (
  group_id TEXT NOT NULL, short_id TEXT NOT NULL, url TEXT, mime TEXT,
  state TEXT NOT NULL DEFAULT 'new', shows TEXT, tried_at REAL,
  PRIMARY KEY (group_id, short_id));
"""

# What can become of a photo (wa_photos.state). A photo is tried ONCE: every state but "new" is final.
#   new      not looked at yet
#   trying   being fetched or read this very moment (found after a restart: the program stopped in the middle)
#   receipt  read: a proof of payment; `shows` holds the description
#   other    read: something else; `shows` holds a few words
#   unread   not read (no address, too large, a failure, a limit); it stays history only
PHOTO_READ = ("receipt", "other")
# The fields of a message that live in wa_photos, not in the stored message.
PHOTO_FIELDS = ("media_url", "media_mime", "image_shows", "photo_kind")

# The brain creates its outbox itself; this copy of its definition only makes
# the status check work when it is asked before the brain ever ran.
BRAIN_OUTBOX = """
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY, business TEXT NOT NULL, group_id TEXT, at TEXT, kind TEXT, text TEXT,
  in_reply_to TEXT, status TEXT NOT NULL DEFAULT 'pending');
"""

# What can happen to something Jarvis wanted to say:
#   queued        waiting for its turn
#   sending       handed to WAHA this very moment
#   sent          WAHA accepted it
#   dry_run       sending is switched off; nothing was sent
#   skipped_late  it waited too long (limit, WhatsApp offline) and was dropped, with a note for the owner
#   failed        WAHA said no, or could not be reached after the allowed tries
#   unknown       no clear answer from WAHA; maybe delivered, never sent again
COUNTS_AS_SENT = ("sent", "unknown")


class State:
    def __init__(self, db_path: Path | str):
        self._path, self._opened = str(db_path), None

    @property
    def _conn(self) -> sqlite3.Connection:
        """Opened on first use, so a State handed to the listener thread
        belongs to that thread (SQLite wants one thread per connection)."""
        if self._opened is None:
            if self._path != ":memory:":
                Path(self._path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._path, isolation_level=None, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")  # the listener can write while the worker reads
            conn.executescript(SCHEMA + BRAIN_OUTBOX)
            self._opened = conn
        return self._opened

    def close(self) -> None:
        if self._opened is not None:
            self._opened.close()
            self._opened = None

    def _rows(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(sql, tuple(args)).fetchall()]

    # --- inbox -------------------------------------------------------------
    def add_inbox(self, msg: WaMessage, now: float, photo: bool = False) -> bool:
        """Keep a message. False when it was already here (WAHA delivered it twice).
        `photo`: this group's business has its photos read, so the address
        of a picture is kept (wa_photos) until the photo was looked at.
        Without it nothing about the picture is written anywhere."""
        stored = {key: value for key, value in msg.as_dict().items() if key not in PHOTO_FIELDS}
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")  # the message and the note about its picture are kept together
        try:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO wa_inbox (group_id, short_id, full_id, received_at, message) VALUES (?,?,?,?,?)",
                (msg.group_id, msg.short_id, msg.full_id, now, json.dumps(stored, ensure_ascii=True)))
            new = cursor.rowcount == 1
            if new and photo and msg.kind == "photo":
                conn.execute("INSERT OR IGNORE INTO wa_photos (group_id, short_id, url, mime) VALUES (?,?,?,?)",
                             (msg.group_id, msg.short_id, msg.media_url, msg.media_mime))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return new

    def due_inbox(self, now: float, quiet: float) -> list[dict[str, Any]]:
        """Messages ready to be decided: the group has paused for `quiet`
        seconds, or the message has waited five times that long anyway."""
        rows = self._rows(
            "SELECT i.* FROM wa_inbox i WHERE i.state='new' AND ("
            " (SELECT MAX(received_at) FROM wa_inbox WHERE group_id=i.group_id) <= ? OR i.received_at <= ?)"
            " ORDER BY i.id", (now - quiet, now - 5 * quiet))
        for row in rows:
            msg = WaMessage.from_dict(json.loads(row["message"]))
            # A photo of a group whose photos are not read, or one kept by an older version, has no
            # wa_photos row: `photo` is None and it is left alone.
            row["photo"] = photo = self.photo(msg.group_id, msg.short_id) if msg.kind == "photo" else None
            if photo is not None:
                read = photo["state"] in PHOTO_READ
                msg = replace(msg, media_url=photo["url"], media_mime=photo["mime"],
                              image_shows=photo["shows"] if read else None,
                              photo_kind=photo["state"] if read else "")
            row["message"] = msg
        return rows

    # --- photos ------------------------------------------------------------
    def photo(self, group_id: str, short_id: str) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM wa_photos WHERE group_id=? AND short_id=?", (group_id, short_id))
        return rows[0] if rows else None

    def photo_trying(self, group_id: str, short_id: str, now: float) -> None:
        """Written BEFORE the picture is fetched, so that a crash in the
        middle can never lead to the same photo being read (and paid for) twice."""
        self._conn.execute("UPDATE wa_photos SET state='trying', tried_at=? WHERE group_id=? AND short_id=?",
                           (now, group_id, short_id))

    def photo_done(self, group_id: str, short_id: str, state: str, shows: str | None = None) -> None:
        """The final word on a photo. The address is dropped: it is never needed again."""
        self._conn.execute("UPDATE wa_photos SET state=?, shows=?, url=NULL WHERE group_id=? AND short_id=?",
                           (state, shows, group_id, short_id))

    def forget_photo_addresses(self, keep_groups: Iterable[str]) -> int:
        """Drop every stored address of a picture outside `keep_groups` (the
        groups whose photos are read). An earlier version kept the address
        for every photo of every group; nobody will ever fetch those."""
        keep = list(keep_groups)
        marks = ",".join("?" * len(keep))
        return self._conn.execute(
            f"UPDATE wa_photos SET url=NULL WHERE url IS NOT NULL AND group_id NOT IN ({marks})", keep).rowcount

    def photo_reads_between(self, business: str, start: datetime, end: datetime) -> int:
        """How many photo reads this business made from `start` up to, not
        including, `end`: the "photo_reader" rows of the brain's call log,
        by the moment each call was made. A failed read counts too."""
        try:
            return self._rows("SELECT COUNT(*) AS n FROM model_calls WHERE business=? AND role='photo_reader'"
                              " AND datetime(called_at)>=datetime(?) AND datetime(called_at)<datetime(?)",
                              (business, _utc(start), _utc(end)))[0]["n"]
        except sqlite3.OperationalError as err:
            if "no such table" not in str(err):
                raise
            return 0  # the brain has not made its call log yet: nothing was read

    def finish_inbox(self, inbox_id: int, state: str = "done") -> None:
        self._conn.execute("UPDATE wa_inbox SET state=? WHERE id=?", (state, inbox_id))

    def bump_inbox(self, inbox_id: int) -> int:
        self._conn.execute("UPDATE wa_inbox SET attempts=attempts+1 WHERE id=?", (inbox_id,))
        return self._rows("SELECT attempts FROM wa_inbox WHERE id=?", (inbox_id,))[0]["attempts"]

    def full_id(self, group_id: str, short_id: str | None) -> str | None:
        rows = self._rows("SELECT full_id FROM wa_inbox WHERE group_id=? AND short_id=?", (group_id, short_id))
        return rows[0]["full_id"] if rows else None

    def answered(self, group_id: str, short_id: str) -> bool:
        """Has the brain already written something to say about this message?"""
        return bool(self._rows("SELECT 1 FROM outbox WHERE group_id=? AND in_reply_to=? LIMIT 1",
                               (group_id, short_id)))

    def waiting_inbox(self) -> int:
        return self._rows("SELECT COUNT(*) AS n FROM wa_inbox WHERE state='new'")[0]["n"]

    # --- sends -------------------------------------------------------------
    def adopt_outbox(self, groups: Iterable[str], not_before) -> int:
        """Give every new pending outbox row of a listed group a wa_sends row.
        `not_before(row)` says when it may first be tried."""
        groups = list(groups)
        marks = ",".join("?" * len(groups))
        new = self._rows(
            f"SELECT o.* FROM outbox o LEFT JOIN wa_sends s ON s.outbox_id=o.id"
            f" WHERE s.outbox_id IS NULL AND o.status='pending' AND o.group_id IN ({marks}) ORDER BY o.id", groups)
        for row in new:
            self._conn.execute("INSERT OR IGNORE INTO wa_sends (outbox_id, state, not_before) VALUES (?,?,?)",
                               (row["id"], "queued", not_before(row)))
        return len(new)

    def next_send(self) -> dict[str, Any] | None:
        """The oldest thing still waiting to be said (order is kept)."""
        rows = self._rows(
            "SELECT o.id, o.business, o.group_id, o.at, o.kind, o.text, o.in_reply_to,"
            " s.attempts, s.not_before, s.note FROM wa_sends s JOIN outbox o ON o.id=s.outbox_id"
            " WHERE s.state='queued' ORDER BY o.id LIMIT 1")
        return rows[0] if rows else None

    def defer_send(self, outbox_id: int, not_before: float, note: str, attempts: int | None = None,
                   requeue: bool = False) -> None:
        """Try again later. `requeue` puts a send that never left back in line."""
        self._conn.execute("UPDATE wa_sends SET not_before=?, note=?, attempts=COALESCE(?, attempts),"
                           " state=CASE WHEN ? THEN 'queued' ELSE state END WHERE outbox_id=?",
                           (not_before, note, attempts, int(requeue), outbox_id))

    def finish_send(self, outbox_id: int, state: str, now: float, note: str | None = None) -> None:
        """Close a send, in our table and in the brain's outbox, together."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute("UPDATE wa_sends SET state=?, sent_at=?, closed_at=?, note=COALESCE(?, note)"
                               " WHERE outbox_id=?",
                               (state, now if state in COUNTS_AS_SENT else None, now, note, outbox_id))
            self._conn.execute("UPDATE outbox SET status=? WHERE id=?", (state, outbox_id))
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def sent_times(self, since: float) -> list[float]:
        marks = ",".join("?" * len(COUNTS_AS_SENT))
        return [r["sent_at"] for r in self._rows(
            f"SELECT sent_at FROM wa_sends WHERE state IN ({marks}) AND sent_at>? ORDER BY sent_at",
            (*COUNTS_AS_SENT, since))]

    def mark_sending(self, outbox_id: int) -> None:
        """Written just before the request leaves, so that a crash in the
        middle can never lead to the same thing being sent twice."""
        self._conn.execute("UPDATE wa_sends SET state='sending' WHERE outbox_id=?", (outbox_id,))

    def interrupted_sends(self) -> list[dict[str, Any]]:
        """Sends that were in the air when the program last stopped."""
        return self._rows("SELECT o.id, o.business, o.kind, o.in_reply_to FROM wa_sends s"
                          " JOIN outbox o ON o.id=s.outbox_id WHERE s.state='sending' ORDER BY o.id")

    def count_sends(self, state: str, since: float = 0.0) -> int:
        if state == "queued":
            return self._rows("SELECT COUNT(*) AS n FROM wa_sends WHERE state IN ('queued','sending')")[0]["n"]
        return self._rows("SELECT COUNT(*) AS n FROM wa_sends WHERE state=? AND closed_at>=?",
                          (state, since))[0]["n"]

    # --- gaps --------------------------------------------------------------
    def add_gap(self, started: float, ended: float) -> None:
        self._conn.execute("INSERT INTO wa_gaps (started, ended) VALUES (?,?)", (started, ended))

    def gaps(self) -> list[dict[str, Any]]:
        """The gaps not yet reported to the owner."""
        return self._rows("SELECT * FROM wa_gaps ORDER BY id")

    def drop_gap(self, gap_id: int) -> None:
        self._conn.execute("DELETE FROM wa_gaps WHERE id=?", (gap_id,))

    # --- status ------------------------------------------------------------
    def set_status(self, **notes: Any) -> None:
        """Write the given notes. All of them are saved together or not at
        all: notes that belong together (the overall spending and the
        spending per business) can never be left half-written by a crash."""
        # Turned into text first: a value that cannot be stored stops the call before anything is written.
        rows = [(key, None if value is None else json.dumps(value)) for key, value in notes.items()]
        if not rows:
            return
        conn = self._conn
        own = not conn.in_transaction  # inside someone else's transaction the notes are saved with it
        if own:
            conn.execute("BEGIN IMMEDIATE")
        try:
            for row in rows:
                conn.execute("INSERT INTO wa_status (key, value) VALUES (?,?)"
                             " ON CONFLICT(key) DO UPDATE SET value=excluded.value", row)
            if own:
                conn.execute("COMMIT")
        except BaseException:
            if own:
                conn.execute("ROLLBACK")
            raise

    def status(self) -> dict[str, Any]:
        return {r["key"]: (None if r["value"] is None else json.loads(r["value"]))
                for r in self._rows("SELECT key, value FROM wa_status")}


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_time(text: str | None) -> float | None:
    """An ISO time from the brain's tables -> seconds since 1970."""
    try:
        return datetime.fromisoformat(text).timestamp() if text else None
    except (TypeError, ValueError):
        return None
