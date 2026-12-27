"""Is everything all right? One read-only look, for anyone who asks.

`read_health(db_path, data_dir, now)` looks at four things and returns a
`Health` with a list of problems:

- the connection to WhatsApp, and since when it is down. The state is
  worked out here from the notes in the data file, by the same five rules
  as `jarvis.whatsapp.status.read_status` (a test holds the two together).
  That call is not used: it opens the data file for writing;
- model spending against its limits, overall and per business;
- the backups, from the small note `<data_dir>/backup.json` that the backup
  step leaves behind;
- messages that were received but have been waiting too long to be decided.

The owner's page draws its alarm rows from it and the guard
(`jarvis/guard.py`) decides from it when to send a mail. It only reads: the
data file is opened read-only, so a look can never change it, add a table
to it or switch its journal mode (it is also used on restored files). It
never calls a model and never sends anything.

It never raises. A data file or a note that cannot be read is itself a
problem in the list. A Health holds only fixed words, times and numbers,
never text that came out of the data file, so it is safe to log and mail.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from jarvis.whatsapp.config import DEFAULT_LIMITS as CONNECTION_LIMITS

WIB = timezone(timedelta(hours=7), "WIB")  # Jakarta has no summer time, so a fixed offset is exact

DEFAULT_LIMITS: dict[str, float] = {
    "spend_warning_share": 0.8,  # of a spending limit: from here on a warning
    "stuck_seconds": 600,  # a received message still undecided after this long: the worker is stuck
    "backup_missing_hours": 26,  # the guard has run this long and there is still no backup at all
    "backup_overdue_hours": 36,  # the last good backup is older than this
}
# A "last good backup" stamped later than now plus this: the clock jumped, the stamp is not believed.
CLOCK_SLACK = timedelta(minutes=5)

WARNING, PROBLEM = "warning", "problem"
# What read_status calls it -> what a problem of that kind is called here.
DOWN = {"not_running": "not_running", "no_connection": "connection", "whatsapp_offline": "whatsapp_offline"}
BUSINESS_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")  # anything else in the data file is not a business key


@dataclass(frozen=True)
class Problem:
    """One thing that is wrong. `kind` is one of: connection, whatsapp_offline,
    not_running, worker_stuck, spend_warning, spend_reached, backup_overdue,
    backup_failed, backup_offsite, unreadable."""

    kind: str
    severity: str  # "warning" or "problem"
    since: datetime | None = None  # None: not known
    business: str | None = None  # for spending per business: the business key
    numbers: Mapping[str, float] = field(default_factory=dict)  # what is needed to word it


@dataclass(frozen=True)
class Spend:
    business: str | None  # None: all businesses together
    spent: float
    limit: float | None  # None: no limit set

    @property
    def share(self) -> float | None:
        """How much of the limit is used (1.0 = all of it). None without a limit."""
        return self.spent / self.limit if self.limit and self.limit > 0 else None


@dataclass(frozen=True)
class Backup:
    state: str = "missing"  # ok | missing (no backup was ever made) | overdue | failed | unreadable
    last_ok_at: datetime | None = None
    at: datetime | None = None  # the last run, good or bad
    offsite_ok: bool | None = None  # None: no copy elsewhere is asked for


@dataclass(frozen=True)
class Health:
    at: datetime
    state: str = "connected"  # a state of read_status, or "unknown" when the data file cannot be read
    since: datetime | None = None  # not connected since then (None: connected, or not known)
    spend: Spend | None = None
    businesses: tuple[Spend, ...] = ()
    backup: Backup = Backup()
    waiting: int = 0  # messages received and not yet decided
    problems: tuple[Problem, ...] = ()
    unknown: frozenset[str] = frozenset()  # what could not be looked at this time: "database", "backup"


def as_moment(value: Any) -> datetime | None:
    """A time from a note (ISO text) or from the data file (seconds since 1970)."""
    try:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc)
        found = datetime.fromisoformat(value)
        return found if found.tzinfo else found.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _amount(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value == value or value < 0:
        return None
    return float(value)


def read_notes(path: Path) -> dict[str, Any]:
    """A small JSON note as a dict. {} when it is missing, broken or not an object."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def connection_state(notes: Mapping[str, Any], now_ts: float,
                     stale_after: float = CONNECTION_LIMITS["heartbeat_stale_seconds"]) -> str:
    """One of the six states of `jarvis.whatsapp.status.read_status`, by the
    same five rules in the same order."""
    beat = notes.get("heartbeat_at")
    if beat is None:
        return "never_started"
    if now_ts - beat > stale_after:
        return "not_running"
    if notes.get("listener") != "connected":
        return "no_connection"
    if notes.get("session_status") != "WORKING":
        return "whatsapp_offline"
    if notes.get("dry_run"):
        return "listening_only"
    return "connected"


def _look_inside(db_path: Path) -> tuple[dict[str, Any], int, float | None] | None:
    """The status notes, how many messages wait, and since when the oldest waits.
    Opened read-only, so this look can never change the data file. None: a
    data file without the notes table (the WhatsApp side never used it)."""
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "wa_status" not in tables:
            return None
        notes = {}
        for key, value in conn.execute("SELECT key, value FROM wa_status").fetchall():
            try:
                notes[key] = None if value is None else json.loads(value)
            except ValueError:
                pass  # one note that cannot be read does not spoil the others
        waiting, oldest = 0, None
        if "wa_inbox" in tables:  # a file that lacks it has nothing waiting; the table is not added
            waiting, oldest = conn.execute(
                "SELECT COUNT(*), MIN(received_at) FROM wa_inbox WHERE state='new'").fetchone()
        return notes, int(waiting or 0), oldest
    finally:
        conn.close()


def _spending(notes: Mapping[str, Any], share: float) -> tuple[Spend | None, tuple[Spend, ...], list[Problem]]:
    spent, limit = _amount(notes.get("spent_usd")), _amount(notes.get("spend_limit_usd"))
    overall = None if spent is None else Spend(None, spent, limit)
    per_business = []
    raw = notes.get("business_spend")
    for key in sorted(raw) if isinstance(raw, dict) else ():
        entry = raw[key]
        amount = _amount(entry.get("spent")) if isinstance(entry, dict) else None
        if amount is None or not BUSINESS_KEY.fullmatch(key):
            continue  # older data, or something that is not ours: left out
        per_business.append(Spend(key, amount, _amount(entry.get("limit"))))
    problems = []
    for spend in ([overall] if overall else []) + per_business:
        used = spend.share
        if used is None or used < share:
            continue
        kind, severity = ("spend_reached", PROBLEM) if used >= 1 else ("spend_warning", WARNING)
        problems.append(Problem(kind, severity, business=spend.business,
                                numbers={"spent": spend.spent, "limit": spend.limit}))
    return overall, tuple(per_business), problems


def read_backup(data_dir: Path, now: datetime, watching_since: datetime | None,
                limits: Mapping[str, float]) -> tuple[Backup, list[Problem]]:
    """What the note of the backup step says, and what is wrong with it."""
    path = Path(data_dir) / "backup.json"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        # No backup was ever made. Fine on the first day; after that the guard should have made one.
        late = watching_since is not None and now - watching_since >= timedelta(hours=limits["backup_missing_hours"])
        return Backup("missing"), [Problem("backup_overdue", PROBLEM, since=watching_since)] if late else []
    except OSError:
        return Backup("unreadable"), [Problem("backup_failed", PROBLEM)]
    try:
        note = json.loads(text)
        ok, last_text, offsite = note["ok"], note.get("last_ok_at"), note.get("offsite")
        last_ok, at = as_moment(last_text), as_moment(note.get("at"))
        if not isinstance(ok, bool) or isinstance(last_text, (int, float)) or (last_text and last_ok is None):
            raise ValueError("not the shape the backup step writes")
        if ok and last_ok is None:
            raise ValueError("a good run always says when")
    except (ValueError, KeyError, TypeError, AttributeError):
        return Backup("unreadable"), [Problem("backup_failed", PROBLEM)]
    offsite_ok = bool(offsite.get("ok")) if isinstance(offsite, dict) else None
    problems = []
    state = "ok"
    hours = None if last_ok is None else (now - last_ok) / timedelta(hours=1)
    if last_ok is not None and last_ok > now + CLOCK_SLACK:
        # Stamped in the future: the clock jumped. When the last good backup
        # really was is not known, so it counts as overdue until the next good one.
        state, last_ok = "overdue", None
        problems.append(Problem("backup_overdue", PROBLEM))
    elif hours is not None and hours > limits["backup_overdue_hours"]:
        state = "overdue"
        problems.append(Problem("backup_overdue", PROBLEM, since=last_ok, numbers={"hours": int(hours)}))
    if not ok:
        state = "failed"
        problems.append(Problem("backup_failed", PROBLEM, since=at))
    if offsite_ok is False:
        problems.append(Problem("backup_offsite", WARNING, since=as_moment(offsite.get("at"))))
    return Backup(state, last_ok, at, offsite_ok), problems


def _read(db_path: Path, data_dir: Path, now: datetime, limits: Mapping[str, float]) -> Health:
    data_dir = Path(data_dir)
    guard_notes = read_notes(data_dir / "alerts.json")  # kept by the guard's Watch
    backup, backup_problems = read_backup(data_dir, now, as_moment(guard_notes.get("watching_since")), limits)
    unknown = {"backup"} if backup.state == "unreadable" else set()
    try:
        name, notes, waiting, oldest = "never_started", {}, 0, None
        if Path(db_path).exists():
            inside = _look_inside(db_path)
            if inside is not None:
                notes, waiting, oldest = inside
                name = connection_state(notes, now.timestamp())
    except Exception:  # locked, damaged, half written: said as a problem, never raised
        return Health(at=now, state="unknown", backup=backup, unknown=frozenset(unknown | {"database"}),
                      problems=(Problem("unreadable", PROBLEM), *backup_problems))

    problems: list[Problem] = []
    since = None
    if name in DOWN:
        since = as_moment(notes.get("heartbeat_at") if name == "not_running" else notes.get("deaf_since"))
        if since is None:
            # The data file does not say since when (WhatsApp offline, for one).
            # The guard wrote down when it first saw this outage.
            incident = (guard_notes.get("incidents") or {}).get("connection")
            since = as_moment(incident.get("first_seen")) if isinstance(incident, dict) else None
        if since is not None and since > now:
            since = now
        problems.append(Problem(DOWN[name], PROBLEM, since=since))
    oldest_at = as_moment(oldest)
    if (oldest_at is not None and name != "not_running"  # a stopped program is one problem, not two
            and (now - oldest_at).total_seconds() > limits["stuck_seconds"]):
        problems.append(Problem("worker_stuck", PROBLEM, since=oldest_at, numbers={"waiting": waiting}))
    spend, businesses, spend_problems = _spending(notes, limits["spend_warning_share"])
    return Health(at=now, state=name, since=since, spend=spend, businesses=businesses, backup=backup,
                  waiting=waiting, problems=tuple(problems + spend_problems + backup_problems),
                  unknown=frozenset(unknown))


def read_health(db_path: Path | str, data_dir: Path | str, now: datetime,
                limits: Mapping[str, float] | None = None) -> Health:
    """Everything at one look. `now` must carry a time zone. Never raises."""
    try:
        return _read(Path(db_path), Path(data_dir), now, {**DEFAULT_LIMITS, **(limits or {})})
    except Exception:  # whatever was not foreseen is still an answer, not a crash
        return Health(at=now, state="unknown", backup=Backup("unreadable"),
                      unknown=frozenset({"database", "backup"}), problems=(Problem("unreadable", PROBLEM),))
