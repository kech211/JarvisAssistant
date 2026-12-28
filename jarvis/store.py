"""All state, in one SQLite file.

Two classes:
- Store: opens the file. Its only job is to hand out BusinessStore objects.
- BusinessStore: everything the rest of Jarvis uses. It is tied to one
  business when it is made, every query it runs filters on that business,
  and none of its methods takes a business key. That is what keeps one
  business's tasks and chat out of another's.

Decided: one business has ONE task list, shared by all its groups. Messages
are kept per group: the same message id may turn up in two groups of one
business, so a message is always looked up by (business, group, message id).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from jarvis.types import Expense, IncomingMessage, Task

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, business TEXT NOT NULL, group_id TEXT NOT NULL, message_id TEXT NOT NULL,
  sender TEXT, sender_name TEXT, sent_at TEXT NOT NULL, kind TEXT, text TEXT, image_shows TEXT,
  reply_to TEXT, mentions_jarvis INTEGER, forwarded INTEGER, handled_note TEXT,
  decided INTEGER NOT NULL DEFAULT 0,
  UNIQUE (business, group_id, message_id));
CREATE TABLE IF NOT EXISTS tasks (
  business TEXT NOT NULL, id TEXT NOT NULL, group_id TEXT, name TEXT NOT NULL, owner TEXT, asked_by TEXT,
  deadline TEXT, deadline_time TEXT, items TEXT, notes TEXT, status TEXT NOT NULL, push_today INTEGER,
  created_at TEXT, updated_at TEXT, source_message_ids TEXT,
  PRIMARY KEY (business, id));
CREATE TABLE IF NOT EXISTS task_history (
  id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, business TEXT NOT NULL, at TEXT, by TEXT, action TEXT,
  before TEXT, after TEXT, source_message_id TEXT);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY, business TEXT NOT NULL, group_id TEXT, at TEXT, kind TEXT, text TEXT,
  in_reply_to TEXT, status TEXT NOT NULL DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS attention (
  id INTEGER PRIMARY KEY, business TEXT NOT NULL, at TEXT, kind TEXT, detail TEXT, message_id TEXT);
CREATE TABLE IF NOT EXISTS model_calls (
  id INTEGER PRIMARY KEY, business TEXT NOT NULL, message_id TEXT, role TEXT, model TEXT,
  input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER, at TEXT,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0, ok INTEGER NOT NULL DEFAULT 1,
  web_searches INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 1, seconds REAL,
  called_at TEXT);
CREATE TABLE IF NOT EXISTS routine_runs (
  business TEXT NOT NULL, routine_key TEXT NOT NULL, due_date TEXT NOT NULL, task_id TEXT NOT NULL,
  created_at TEXT, PRIMARY KEY (business, routine_key, due_date));
CREATE TABLE IF NOT EXISTS box_notes (
  business TEXT NOT NULL, position INTEGER NOT NULL, topic TEXT, text TEXT, updated_at TEXT,
  PRIMARY KEY (business, position));
CREATE TABLE IF NOT EXISTS expenses (
  business TEXT NOT NULL, id TEXT NOT NULL, group_id TEXT, spent_on TEXT NOT NULL, amount INTEGER NOT NULL,
  what TEXT NOT NULL, category TEXT, paid_by TEXT, paid_to TEXT, method TEXT, ref TEXT, note TEXT,
  status TEXT NOT NULL DEFAULT 'ok', source_message_ids TEXT, created_at TEXT, updated_at TEXT,
  recorded_by TEXT, reimburse_to TEXT, reimbursed_at TEXT, PRIMARY KEY (business, id));
CREATE TABLE IF NOT EXISTS expense_history (
  id INTEGER PRIMARY KEY, expense_id TEXT NOT NULL, business TEXT NOT NULL, at TEXT, by TEXT, action TEXT,
  before TEXT, after TEXT, source_message_id TEXT);
"""

# Columns added after the first databases were made: an older file gets them on opening.
ADDED_COLUMNS = {"model_calls": {"cache_write_tokens": "INTEGER NOT NULL DEFAULT 0",
                                 "ok": "INTEGER NOT NULL DEFAULT 1",
                                 "web_searches": "INTEGER NOT NULL DEFAULT 0",
                                 # `seconds` has no default: for a call logged before the column
                                 # existed, how long it took is not known, which is not the same as 0.
                                 "attempts": "INTEGER NOT NULL DEFAULT 1", "seconds": "REAL",
                                 # `at` is the time of the MESSAGE the call was made for. `called_at` is the
                                 # moment the call itself was made, on the server's clock, in UTC. Empty for
                                 # calls logged before the column existed.
                                 "called_at": "TEXT"},
                 # Reimbursement. Both empty on every row written before the columns existed: nobody
                 # is owed for those. Only ever added, never renamed, so an older version of the
                 # code (which names the columns it reads and writes) still works on the file.
                 "expenses": {"reimburse_to": "TEXT", "reimbursed_at": "TEXT"}}
DEFAULT_BUSY_TIMEOUT_MS = 5000


CLOSING_ACTIONS = ("done_task", "cancel_task")


def clean(text: Any) -> Any:
    """Chat text can hold half an emoji (a "lone surrogate"), which SQLite
    refuses to store. Swap such a character for "?" so the message is kept."""
    return text.encode("utf-8", "replace").decode("utf-8") if isinstance(text, str) else text


def _utc(moment: datetime) -> str:
    """Times are stored in UTC so that text order is time order."""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _missing_columns(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """(table, column, type) for every column of ADDED_COLUMNS the file does not have yet."""
    missing = []
    for table, columns in ADDED_COLUMNS.items():
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}  # row[1] is the column's name
        missing += [(table, name, kind) for name, kind in columns.items() if name not in have]
    return missing


class Store:
    def __init__(self, db_path: Path | str, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS):
        in_memory = str(db_path) == ":memory:"
        if not in_memory:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: every statement is saved at once, except
        # inside BusinessStore.transaction(), where all of them are saved together.
        # timeout: another program (the WhatsApp connection) writes to the same
        # file; a write that finds the file locked waits this long before failing.
        self._conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=busy_timeout_ms / 1000)
        self._conn.row_factory = sqlite3.Row
        if not in_memory:
            # WAL: readers and the one writer do not block each other. It is a
            # property of the file and stays on. (Memory databases cannot use it.)
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._add_columns()

    def _add_columns(self) -> None:
        """Give an older file the columns of ADDED_COLUMNS.

        Several programs can open the same old file at the same moment (the
        worker, the guard, the cost report). Each would see a column missing
        and add it, and all but the first would stop with "duplicate column
        name". So the columns are added while holding the write lock, after
        looking again once the lock is held: whoever comes second finds them
        there. A file that already has every column is not locked at all."""
        if not _missing_columns(self._conn):
            return
        self._conn.execute("BEGIN IMMEDIATE")  # waits (up to the busy timeout) for another program doing the same
        try:
            for table, name, kind in _missing_columns(self._conn):
                try:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                except sqlite3.OperationalError as err:
                    # "duplicate column name": it is there already, which is all that was wanted.
                    if "duplicate column name" not in str(err):
                        raise
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def for_business(self, key: str) -> "BusinessStore":
        return BusinessStore(self._conn, key)

    def all_model_calls(self) -> list[dict[str, Any]]:
        """Every logged model call of every business. Only for the cost
        report (jarvis/costs.py); Jarvis itself never reads across businesses."""
        return [dict(r) for r in self._conn.execute("SELECT * FROM model_calls ORDER BY id")]

    def incoming_message_times(self) -> list[str]:
        """When each message written by a person arrived (stored UTC text),
        over all businesses. Only for the cost report."""
        return [r["sent_at"] for r in self._conn.execute(
            "SELECT sent_at FROM messages WHERE sender IS NULL OR sender<>'Jarvis'")]

    def cost_detail_rows(self, apology: str) -> dict[str, list[dict[str, Any]]]:
        """What the detailed cost report (jarvis/costs.py, `detail`) needs
        besides the call log, over all businesses: which message is in which
        group, which messages changed a task, and which got a reply. No
        message text, no reply text and no names are read: whether a reply
        is the fixed apology (`apology`) is decided here, in the query."""
        def rows(sql: str, args: tuple = ()) -> list[dict[str, Any]]:
            return [dict(r) for r in self._conn.execute(sql, args)]

        return {
            "messages": rows("SELECT id, business, group_id, message_id, sent_at,"
                             " COALESCE(sender = 'Jarvis', 0) AS from_jarvis,"
                             " COALESCE(handled_note LIKE 'free_route:%', 0) AS free_route FROM messages ORDER BY id"),
            # A written expense is as much an outcome of a call as a written task, so both
            # count as a "task change". A business without expenses has no rows in the second part.
            "task_changes": rows("SELECT business, source_message_id AS message_id, at FROM task_history"
                                 " WHERE source_message_id IS NOT NULL ORDER BY id")
                            + rows("SELECT business, source_message_id AS message_id, at FROM expense_history"
                                   " WHERE source_message_id IS NOT NULL ORDER BY id"),
            "replies": rows("SELECT business, group_id, in_reply_to AS message_id, at FROM outbox"
                            " WHERE in_reply_to IS NOT NULL AND kind IN ('text', 'reaction')"
                            " AND NOT (kind = 'text' AND text = ?) ORDER BY id", (apology,)),
        }

    def close(self) -> None:
        self._conn.close()


class BusinessStore:
    def __init__(self, conn: sqlite3.Connection, business_key: str):
        self._conn = conn
        self._business = business_key

    # --- small helpers -------------------------------------------------
    def _run(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, tuple(args))

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Everything written inside is saved together, or not at all: an
        error inside undoes every write made inside. May be nested; an inner
        block that fails undoes only its own writes."""
        if not self._conn.in_transaction:
            # The outermost block takes the write lock at once (waiting up to
            # the busy timeout for another writer). Starting with a read and
            # asking for the lock later is what fails with "database is locked".
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
            return
        # An inner block. SQLite savepoints nest; "block" always means the innermost open one.
        self._conn.execute("SAVEPOINT block")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK TO block")
            self._conn.execute("RELEASE block")
            raise
        self._conn.execute("RELEASE block")

    def _rows(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(sql, tuple(args)).fetchall()]

    # --- messages ------------------------------------------------------
    def save_message(self, msg: IncomingMessage, sender: str | None) -> bool:
        """Store one message. False when this message id was already stored."""
        cursor = self._run(
            "INSERT OR IGNORE INTO messages (business, group_id, message_id, sender, sender_name, sent_at,"
            " kind, text, image_shows, reply_to, mentions_jarvis, forwarded) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (self._business, msg.group_id, msg.message_id, sender, clean(msg.sender_name), _utc(msg.sent_at),
             clean(msg.kind), clean(msg.text), clean(msg.image_shows), msg.reply_to, int(msg.mentions_jarvis),
             int(msg.forwarded)))
        return cursor.rowcount == 1

    def message(self, group_id: str, message_id: str) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM messages WHERE business=? AND group_id=? AND message_id=?",
                          (self._business, group_id, message_id))
        return rows[0] if rows else None

    def recent_messages(self, group_id: str, until: datetime | None, hours: float | None,
                        limit: int) -> list[dict[str, Any]]:
        """The newest `limit` messages of one group, oldest first.

        `until` and `hours` bound the window in time; None leaves that side open.
        """
        sql, args = "SELECT * FROM messages WHERE business=? AND group_id=?", [self._business, group_id]
        if until is not None:
            sql, args = sql + " AND sent_at<=?", args + [_utc(until)]
            if hours is not None:
                sql, args = sql + " AND sent_at>=?", args + [_utc(until - timedelta(hours=hours))]
        rows = self._rows(sql + " ORDER BY sent_at DESC, id DESC LIMIT ?", args + [int(limit)])
        return rows[::-1]

    def message_count(self, group_id: str) -> int:
        return self._rows("SELECT COUNT(*) AS n FROM messages WHERE business=? AND group_id=?",
                          (self._business, group_id))[0]["n"]

    def set_handled_note(self, group_id: str, message_id: str, note: str) -> None:
        """Mark a message as dealt with ("saved as T12") so it is not saved twice."""
        row = self.message(group_id, message_id)
        if row is None:
            return
        old = row["handled_note"]
        if old and note in old.split("; "):
            return
        self._run("UPDATE messages SET handled_note=? WHERE business=? AND group_id=? AND message_id=?",
                  (f"{old}; {note}" if old else note, self._business, group_id, message_id))

    def latest_message_at(self) -> str | None:
        """When the newest message of this business arrived (any group), as
        the stored UTC text, or None when there is none. Jarvis's own
        messages are not counted: this says when a person last wrote."""
        row = self._rows("SELECT MAX(sent_at) AS at FROM messages WHERE business=? AND"
                         " (sender IS NULL OR sender<>'Jarvis')", (self._business,))[0]
        return row["at"]

    def waiting_before(self, group_id: str, message_id: str, since: datetime | None = None) -> list[dict[str, Any]]:
        """The earlier bubbles of a burst: messages of this group that
        arrived before `message_id` and after the last decided message, and
        were stored without being decided. Only messages of known members
        (not Jarvis, not an outsider), and only those sent at or after `since`."""
        sql = ("SELECT * FROM messages WHERE business=? AND group_id=? AND decided=0"
               " AND sender IS NOT NULL AND sender<>'Jarvis'"
               " AND id < (SELECT id FROM messages WHERE business=? AND group_id=? AND message_id=?)"
               " AND id > COALESCE((SELECT MAX(id) FROM messages WHERE business=? AND group_id=? AND decided=1), 0)")
        args: list[Any] = [self._business, group_id] * 3
        args.insert(4, message_id)
        if since is not None:
            sql, args = sql + " AND sent_at>=?", args + [_utc(since)]
        return self._rows(sql + " ORDER BY id", args)

    def mark_decided(self, group_id: str, message_id: str) -> None:
        """This message is dealt with, and so is everything that arrived in
        the group before it (the earlier bubbles of its burst): none of them
        is decided again when it is delivered a second time."""
        self._run("UPDATE messages SET decided=1 WHERE business=? AND group_id=? AND decided=0 AND id <="
                  " (SELECT id FROM messages WHERE business=? AND group_id=? AND message_id=?)",
                  (self._business, group_id, self._business, group_id, message_id))

    # --- tasks ---------------------------------------------------------
    def tasks(self, status: str | list[str] | None = None) -> list[Task]:
        rows = self._rows("SELECT * FROM tasks WHERE business=?", (self._business,))
        wanted = None if status is None else ({status} if isinstance(status, str) else set(status))
        found = [_task(r) for r in rows if wanted is None or r["status"] in wanted]
        return sorted(found, key=lambda t: _id_number(t.id))

    def get_task(self, task_id: str | None) -> Task | None:
        rows = self._rows("SELECT * FROM tasks WHERE business=? AND id=?", (self._business, task_id))
        return _task(rows[0]) if rows else None

    def next_task_id(self) -> str:
        rows = self._rows("SELECT id FROM tasks WHERE business=?", (self._business,))
        return f"T{max((_id_number(r['id']) for r in rows), default=0) + 1}"

    def seed_task(self, *, id: str | None = None, name: str, owner: str | None = None,
                  deadline: str | None = None, items: list[dict[str, Any]] | None = None,
                  status: str = "open", **more: Any) -> Task:
        """Put a task straight in, without history. For tests, evals and imports."""
        task = Task(id=id or self.next_task_id(), name=name, owner=owner, asked_by=more.pop("asked_by", None),
                    deadline=deadline, deadline_time=more.pop("deadline_time", None), items=list(items or []),
                    notes=list(more.pop("notes", [])), status=status, **more)
        self._write_task(task, insert=True)
        return task

    def create_task(self, task: Task, *, by: str | None, at: str, source_message_id: str | None) -> Task:
        with self.transaction():  # the task and its history line are saved together
            task.id = self.next_task_id()
            task.created_at = task.updated_at = at
            self._write_task(task, insert=True)
            self._history(task.id, at, by, "new_task", None, task, source_message_id)
        return task

    def change_task(self, before: Task, after: Task, *, action: str, by: str | None, at: str,
                    source_message_id: str | None) -> Task:
        """Save a changed task and keep before/after, so any change can be undone."""
        with self.transaction():
            after.updated_at = at
            self._write_task(after, insert=False)
            self._history(after.id, at, by, action, before, after, source_message_id)
        return after

    def status_before_closing(self, task_id: str) -> str | None:
        """The status a done or cancelled task had before it was closed, so
        that reopening puts it back ("maybe" stays "maybe"). None: not known."""
        closings = [h for h in self.task_history(task_id) if h["action"] in CLOSING_ACTIONS and h["before"]]
        return closings[-1]["before"].get("status") if closings else None

    def _write_task(self, t: Task, insert: bool) -> None:
        values = (t.group_id, t.name, t.owner, t.asked_by, t.deadline, t.deadline_time,
                  json.dumps(t.items, ensure_ascii=False), json.dumps(t.notes, ensure_ascii=False), t.status,
                  int(t.push_today), t.created_at, t.updated_at, json.dumps(t.source_message_ids))
        if insert:
            self._run("INSERT INTO tasks (group_id, name, owner, asked_by, deadline, deadline_time, items, notes,"
                      " status, push_today, created_at, updated_at, source_message_ids, business, id)"
                      " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values + (self._business, t.id))
        else:
            self._run("UPDATE tasks SET group_id=?, name=?, owner=?, asked_by=?, deadline=?, deadline_time=?,"
                      " items=?, notes=?, status=?, push_today=?, created_at=?, updated_at=?, source_message_ids=?"
                      " WHERE business=? AND id=?", values + (self._business, t.id))

    def _history(self, task_id: str, at: str, by: str | None, action: str, before: Task | None, after: Task,
                 source_message_id: str | None) -> None:
        self._run("INSERT INTO task_history (task_id, business, at, by, action, before, after, source_message_id)"
                  " VALUES (?,?,?,?,?,?,?,?)",
                  (task_id, self._business, at, by, action,
                   json.dumps(asdict(before), ensure_ascii=False) if before else None,
                   json.dumps(asdict(after), ensure_ascii=False), source_message_id))

    def task_history(self, task_id: str | None = None) -> list[dict[str, Any]]:
        rows = self._rows("SELECT * FROM task_history WHERE business=? ORDER BY id", (self._business,))
        for r in rows:
            r["before"] = json.loads(r["before"]) if r["before"] else None
            r["after"] = json.loads(r["after"]) if r["after"] else None
        return [r for r in rows if task_id is None or r["task_id"] == task_id]

    # --- things done once per business -------------------------------------
    # Table `done_once` (business, key, at). It is made the first time something is remembered
    # in it, never on opening: a data file whose businesses have nothing to remember stays as
    # it was, and a version of the code that does not know the table is not in its way.
    def was_done(self, key: str) -> bool:
        """Was `key` remembered as done for this business? Reads only."""
        if not self._rows("SELECT 1 FROM sqlite_master WHERE type='table' AND name='done_once'"):
            return False
        return bool(self._rows("SELECT 1 FROM done_once WHERE business=? AND key=?", (self._business, key)))

    def mark_done(self, key: str, at: str) -> bool:
        """Remember `key` as done for this business. False when it was
        remembered before (another program got there first). Call it inside
        the transaction that does the work, so both are saved together."""
        self._run("CREATE TABLE IF NOT EXISTS done_once (business TEXT NOT NULL, key TEXT NOT NULL, at TEXT, "
                  "PRIMARY KEY (business, key))")
        return self._run("INSERT OR IGNORE INTO done_once (business, key, at) VALUES (?,?,?)",
                         (self._business, key, at)).rowcount == 1

    # --- expenses (only written for a business with the "expenses" feature) ----
    def next_expense_id(self) -> str:
        rows = self._rows("SELECT id FROM expenses WHERE business=?", (self._business,))
        return f"E{max((_id_number(r['id']) for r in rows), default=0) + 1}"

    def create_expense(self, expense: Expense, *, by: str | None, at: str,
                       source_message_id: str | None) -> Expense:
        """Write a new expense. It gets the next id ("E1", "E2", ...), `at`
        as its created and updated time and `by` as `recorded_by`, and one
        history line, all saved together. Returns the same object, filled in."""
        with self.transaction():
            expense.id = self.next_expense_id()
            expense.created_at = expense.updated_at = at
            expense.recorded_by = by
            self._write_expense(expense, insert=True)
            self._expense_history(expense.id, at, by, "new_expense", None, expense, source_message_id)
        return expense

    def change_expense(self, before: Expense, after: Expense, *, action: str, by: str | None, at: str,
                       source_message_id: str | None) -> Expense:
        """Save a changed expense (`after`) and keep before/after in
        `expense_history` with who (`by`), when (`at`), the `action`
        ("update_expense", "void_expense", "reimburse_expense", "backfill_reimburse") and the message that caused it,
        so a wrong amount or a wrong cancel can always be traced and put back."""
        with self.transaction():
            after.updated_at = at
            self._write_expense(after, insert=False)
            self._expense_history(after.id, at, by, action, before, after, source_message_id)
        return after

    def get_expense(self, expense_id: str | None) -> Expense | None:
        rows = self._rows("SELECT * FROM expenses WHERE business=? AND id=?", (self._business, expense_id))
        return _expense(rows[0]) if rows else None

    def expenses(self, status: str | None = None, start: str | None = None, end: str | None = None) -> list[Expense]:
        """This business's expenses, oldest day first and by id within a day.
        `status` keeps only "ok" or only "void"; `start` and `end` are days
        ("YYYY-MM-DD") and both count: start <= spent_on <= end. None leaves that side open."""
        sql, args = "SELECT * FROM expenses WHERE business=?", [self._business]
        for clause, value in ((" AND status=?", status), (" AND spent_on>=?", start), (" AND spent_on<=?", end)):
            if value is not None:
                sql, args = sql + clause, args + [value]
        return sorted((_expense(r) for r in self._rows(sql, args)), key=lambda e: (e.spent_on, _id_number(e.id)))

    def expense_total(self, start: str | None = None, end: str | None = None) -> int:
        """The sum in whole Rupiah of the expenses that count (status "ok")
        from day `start` to day `end`, both included. Voided ones are left out."""
        sql, args = "SELECT COALESCE(SUM(amount), 0) AS total FROM expenses WHERE business=? AND status='ok'", \
            [self._business]
        for clause, value in ((" AND spent_on>=?", start), (" AND spent_on<=?", end)):
            if value is not None:
                sql, args = sql + clause, args + [value]
        return int(self._rows(sql, args)[0]["total"])

    def expenses_owed(self, to: str | None = None) -> list[Expense]:
        """The expenses somebody still has to be paid back for, oldest day
        first: they count (status "ok"), name who is owed (`reimburse_to`)
        and were not paid back yet. A void expense is owed to nobody.
        `to` keeps only what is owed to that one member."""
        return [e for e in self.expenses(status="ok")
                if e.reimburse_to and not e.reimbursed_at and (to is None or e.reimburse_to == to)]

    def owed_totals(self) -> list[tuple[str, int, int]]:
        """(member, Rupiah still owed, number of entries) for everyone who
        is still owed something, the largest sum first (then by name)."""
        sums: dict[str, list[int]] = {}
        for e in self.expenses_owed():
            pair = sums.setdefault(e.reimburse_to, [0, 0])
            pair[0], pair[1] = pair[0] + e.amount, pair[1] + 1
        return sorted(((name, total, count) for name, (total, count) in sums.items()),
                      key=lambda row: (-row[1], row[0]))

    def expense_with_ref(self, ref: str | None) -> Expense | None:
        """The expense that counts (status "ok") and carries this bank
        reference, in any letter case, or None. Used to see that the same
        receipt was sent twice."""
        if not ref or not ref.strip():
            return None
        rows = self._rows("SELECT * FROM expenses WHERE business=? AND status='ok' AND lower(ref)=lower(?)",
                          (self._business, ref.strip()))
        return min((_expense(r) for r in rows), key=lambda e: _id_number(e.id), default=None)

    def expense_history(self, expense_id: str | None = None) -> list[dict[str, Any]]:
        """Every change to an expense (or to all of them), oldest first, with `before` and `after` as dicts."""
        rows = self._rows("SELECT * FROM expense_history WHERE business=? ORDER BY id", (self._business,))
        for r in rows:
            r["before"] = json.loads(r["before"]) if r["before"] else None
            r["after"] = json.loads(r["after"]) if r["after"] else None
        return [r for r in rows if expense_id is None or r["expense_id"] == expense_id]

    def _write_expense(self, e: Expense, insert: bool) -> None:
        values = (e.group_id, e.spent_on, int(e.amount), e.what, e.category, e.paid_by, e.paid_to, e.method, e.ref,
                  e.note, e.status, json.dumps(e.source_message_ids), e.created_at, e.updated_at, e.recorded_by,
                  e.reimburse_to, e.reimbursed_at)
        if insert:
            self._run("INSERT INTO expenses (group_id, spent_on, amount, what, category, paid_by, paid_to, method,"
                      " ref, note, status, source_message_ids, created_at, updated_at, recorded_by, reimburse_to,"
                      " reimbursed_at, business, id)"
                      " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values + (self._business, e.id))
        else:
            self._run("UPDATE expenses SET group_id=?, spent_on=?, amount=?, what=?, category=?, paid_by=?,"
                      " paid_to=?, method=?, ref=?, note=?, status=?, source_message_ids=?, created_at=?,"
                      " updated_at=?, recorded_by=?, reimburse_to=?, reimbursed_at=? WHERE business=? AND id=?",
                      values + (self._business, e.id))

    def _expense_history(self, expense_id: str, at: str, by: str | None, action: str, before: Expense | None,
                         after: Expense, source_message_id: str | None) -> None:
        self._run("INSERT INTO expense_history (expense_id, business, at, by, action, before, after,"
                  " source_message_id) VALUES (?,?,?,?,?,?,?,?)",
                  (expense_id, self._business, at, by, action,
                   json.dumps(asdict(before), ensure_ascii=False) if before else None,
                   json.dumps(asdict(after), ensure_ascii=False), source_message_id))

    # --- routine duties (jarvis/routines.py) ----------------------------
    def routine_runs(self, routine_key: str | None = None) -> list[dict[str, Any]]:
        """Which duty was turned into which task on which day, oldest due date first."""
        sql, args = "SELECT * FROM routine_runs WHERE business=?", [self._business]
        if routine_key is not None:
            sql, args = sql + " AND routine_key=?", args + [routine_key]
        return self._rows(sql + " ORDER BY due_date, routine_key", args)

    def add_routine_run(self, *, routine_key: str, due_date: str, task_id: str, at: str) -> None:
        """One row per duty per day. A second row for the same duty and day
        fails (sqlite3.IntegrityError): the task was already made."""
        self._run("INSERT INTO routine_runs (business, routine_key, due_date, task_id, created_at)"
                  " VALUES (?,?,?,?,?)", (self._business, routine_key, due_date, task_id, at))

    def routine_task_ids(self) -> set[str]:
        """The ids of the tasks that were made from a routine duty."""
        return {r["task_id"] for r in self._rows("SELECT task_id FROM routine_runs WHERE business=?",
                                                 (self._business,))}

    # --- the knowledge box ----------------------------------------------
    def box_notes(self) -> list[tuple[str, str]]:
        """What the owner typed into the knowledge box of the page, as
        (topic, text), in the order of the page."""
        return [(r["topic"] or "", r["text"] or "") for r in self._rows(
            "SELECT topic, text FROM box_notes WHERE business=? ORDER BY position", (self._business,))]

    def replace_box_notes(self, notes: list[tuple[str, str]], now: datetime | str) -> bool:
        """This business's box becomes exactly `notes`. Nothing is written
        when it already is. True when something changed."""
        wanted = [(clean(str(topic)), clean(str(text))) for topic, text in notes]
        if wanted == self.box_notes():
            return False
        at = _utc(now) if isinstance(now, datetime) else now
        with self.transaction():
            self._run("DELETE FROM box_notes WHERE business=?", (self._business,))
            for position, (topic, text) in enumerate(wanted):
                self._run("INSERT INTO box_notes (business, position, topic, text, updated_at) VALUES (?,?,?,?,?)",
                          (self._business, position, topic, text, at))
        return True

    # --- outbox, attention, model calls --------------------------------
    def add_outbox(self, *, group_id: str, kind: str, text: str, in_reply_to: str | None, at: str) -> None:
        self._run("INSERT INTO outbox (business, group_id, at, kind, text, in_reply_to) VALUES (?,?,?,?,?,?)",
                  (self._business, group_id, at, kind, text, in_reply_to))

    def outbox(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM outbox WHERE business=? ORDER BY id", (self._business,))

    def add_attention(self, *, kind: str, detail: str, message_id: str | None, at: str) -> None:
        """Something Jarvis could not do. The owner's page will list these."""
        self._run("INSERT INTO attention (business, at, kind, detail, message_id) VALUES (?,?,?,?,?)",
                  (self._business, at, kind, detail, message_id))

    def has_attention(self, kind: str, detail: str) -> bool:
        """Is this very note already on the list? (For notes that would
        otherwise be written again on every message.)"""
        return bool(self._rows("SELECT 1 FROM attention WHERE business=? AND kind=? AND detail=? LIMIT 1",
                               (self._business, kind, detail)))

    def has_attention_for(self, kind: str, message_id: str) -> bool:
        """Is there already a note of this kind about this message? (A
        message that fails is handed to Jarvis again; one note is enough.)"""
        return bool(self._rows("SELECT 1 FROM attention WHERE business=? AND kind=? AND message_id=? LIMIT 1",
                               (self._business, kind, message_id)))

    def attention(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM attention WHERE business=? ORDER BY id", (self._business,))

    def log_model_call(self, *, message_id: str, role: str, model: str, input_tokens: int, output_tokens: int,
                       cached_tokens: int, at: str, cache_write_tokens: int = 0, ok: bool = True,
                       web_searches: int = 0, attempts: int = 1, seconds: float | None = None,
                       called_at: str | None = None) -> None:
        """One model call, for the cost report. `input_tokens` is the whole
        prompt; `cached_tokens` (read from the cache) and `cache_write_tokens`
        (written to it) are parts of it. `ok` is False for a call that failed.
        `web_searches` is how many web searches the server ran for the call.
        `attempts` is how many requests the call took, `seconds` how long it
        took in all (None: not measured). `at` is the time of the message
        the call was made for; `called_at` the moment the call was made, on
        the real clock, as UTC text (None: not recorded)."""
        self._run("INSERT INTO model_calls (business, message_id, role, model, input_tokens, output_tokens,"
                  " cached_tokens, at, cache_write_tokens, ok, web_searches, attempts, seconds, called_at)"
                  " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (self._business, message_id, role, model, input_tokens, output_tokens, cached_tokens, at,
                   cache_write_tokens, int(ok), web_searches, int(attempts or 1), seconds, called_at))

    def web_lookups_between(self, start: datetime, end: datetime) -> int:
        """How many web lookups this business made from `start` up to, not
        including, `end`: the "searcher" rows of the call log. Every request
        counts, so a lookup the server paused and resumed counts as 2, a
        message that is searched for again after a failure counts again,
        and a failed lookup counts too, because it was paid for."""
        return self._rows("SELECT COUNT(*) AS n FROM model_calls WHERE business=? AND role='searcher'"
                          " AND datetime(at)>=datetime(?) AND datetime(at)<datetime(?)",
                          (self._business, _utc(start), _utc(end)))[0]["n"]

    def model_calls(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM model_calls WHERE business=? ORDER BY id", (self._business,))


def _id_number(task_id: str) -> int:
    digits = "".join(ch for ch in task_id if ch.isdigit())
    return int(digits) if digits else 0


def _task(row: dict[str, Any]) -> Task:
    return Task(
        id=row["id"], name=row["name"], owner=row["owner"], asked_by=row["asked_by"], deadline=row["deadline"],
        deadline_time=row["deadline_time"], items=json.loads(row["items"] or "[]"),
        notes=json.loads(row["notes"] or "[]"), status=row["status"], group_id=row["group_id"],
        push_today=bool(row["push_today"]), created_at=row["created_at"], updated_at=row["updated_at"],
        source_message_ids=json.loads(row["source_message_ids"] or "[]"),
    )


def _expense(row: dict[str, Any]) -> Expense:
    return Expense(
        id=row["id"], spent_on=row["spent_on"], amount=int(row["amount"]), what=row["what"],
        category=row["category"], paid_by=row["paid_by"], paid_to=row["paid_to"], method=row["method"],
        ref=row["ref"], note=row["note"], status=row["status"], group_id=row["group_id"],
        source_message_ids=json.loads(row["source_message_ids"] or "[]"), created_at=row["created_at"],
        updated_at=row["updated_at"], recorded_by=row["recorded_by"],
        reimburse_to=row["reimburse_to"], reimbursed_at=row["reimbursed_at"],
    )
