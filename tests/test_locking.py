"""Another program (the WhatsApp connection) writes to the same database
file. Jarvis waits for it instead of failing with "database is locked"."""

import sqlite3
import threading
import time
from contextlib import contextmanager

import pytest

from jarvis.models import ScriptedClient
from jarvis.pipeline import Jarvis
from jarvis.settings import load_settings
from jarvis.store import BusinessStore, Store
from tests.conftest import msg, new_task, reply

MENTION = dict(text="@Jarvis catat kirim barang", mentions_jarvis=True)


def jarvis_on_file(root, tmp_path, brain, busy_timeout_ms=5000):
    settings = load_settings(root)
    settings.caps["sqlite_busy_timeout_ms"] = busy_timeout_ms
    path = tmp_path / "data" / "jarvis.db"
    return Jarvis(root=root, db_path=path, model=ScriptedClient(brain), settings=settings), path


def test_handle_waits_for_another_writer_and_saves_the_task(root, tmp_path):
    locked, hold_seconds = threading.Event(), 0.3

    def other_program(path):
        other = sqlite3.connect(str(path), isolation_level=None)
        other.execute("BEGIN IMMEDIATE")  # takes the write lock, as a program in the middle of saving does
        other.execute("INSERT INTO outbox (business, status) VALUES ('other', 'sending')")
        locked.set()
        time.sleep(hold_seconds)
        other.execute("COMMIT")
        other.close()

    def brain(role, system, user, schema):
        # While the model "thinks", the other program starts writing: the
        # call log and the decide step both find the database locked.
        writer.start()
        assert locked.wait(5)
        return reply([new_task()])

    j, path = jarvis_on_file(root, tmp_path, brain)
    writer = threading.Thread(target=other_program, args=(path,))
    started = time.monotonic()
    res = j.handle(msg(**MENTION))
    writer.join()
    bs = j.store.for_business("alpha")
    assert time.monotonic() - started >= hold_seconds  # it really waited
    assert (res.status, res.error) == ("handled", None)
    assert [t.name for t in bs.tasks()] == ["Kirim barang"] and bs.attention() == []
    assert bs.message("sim:alpha-group", "m1")["decided"] == 1 and len(bs.model_calls()) == 1


def test_when_the_wait_runs_out_the_message_stays_undecided_with_a_note(root, tmp_path, monkeypatch):
    j, path = jarvis_on_file(root, tmp_path, lambda *a: reply([new_task()]), busy_timeout_ms=20)
    other = sqlite3.connect(str(path), isolation_level=None)
    real = BusinessStore.transaction

    @contextmanager
    def while_another_program_writes(self):
        other.execute("BEGIN IMMEDIATE")  # holds the write lock for the whole decide step
        try:
            with real(self):
                yield
        finally:
            other.execute("ROLLBACK")

    monkeypatch.setattr(BusinessStore, "transaction", while_another_program_writes)
    res = j.handle(msg(**MENTION))
    bs = j.store.for_business("alpha")
    assert res.status == "error" and "locked" in res.error
    assert bs.tasks() == [] and not bs.message("sim:alpha-group", "m1")["decided"]
    assert [n["kind"] for n in bs.attention()] == ["internal_error"]

    monkeypatch.undo()  # the other program is done: delivering the message again works
    assert j.handle(msg(**MENTION)).status == "handled" and len(bs.tasks()) == 1


def test_the_outermost_transaction_takes_the_write_lock_at_once(tmp_path):
    path = tmp_path / "j.db"
    bs = Store(path).for_business("alpha")
    other = sqlite3.connect(str(path), isolation_level=None, timeout=0)
    with bs.transaction():
        bs.tasks()  # only a read so far, and still nobody else can start writing
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
    other.execute("BEGIN IMMEDIATE")  # free again afterwards
    other.execute("ROLLBACK")


def test_nested_blocks_still_undo_only_their_own_writes():
    bs = Store(":memory:").for_business("alpha")
    with bs.transaction():
        bs.seed_task(name="kept")
        with pytest.raises(RuntimeError):
            with bs.transaction():
                bs.seed_task(name="undone")
                raise RuntimeError("inner")
    assert [t.name for t in bs.tasks()] == ["kept"]
    with pytest.raises(RuntimeError):
        with bs.transaction():
            bs.seed_task(name="all undone")
            raise RuntimeError("outer")
    assert [t.name for t in bs.tasks()] == ["kept"]


def test_a_file_database_uses_wal_and_the_busy_timeout_and_memory_does_not_use_wal(tmp_path):
    on_file = Store(tmp_path / "j.db", busy_timeout_ms=1234)
    assert on_file._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert on_file._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
    in_memory = Store(":memory:")
    assert in_memory._conn.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
    assert in_memory._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_a_single_write_outside_a_transaction_waits_too(tmp_path):
    path = tmp_path / "j.db"
    bs = Store(path).for_business("alpha")
    other = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")

    def release():
        time.sleep(0.2)
        other.execute("COMMIT")

    thread = threading.Thread(target=release)
    thread.start()
    bs.add_attention(kind="model_error", detail="x", message_id=None, at="2027-01-05T10:00:00+07:00")
    thread.join()
    assert len(bs.attention()) == 1


def test_an_older_database_gets_the_new_cost_columns(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(str(path))
    old.execute("CREATE TABLE model_calls (id INTEGER PRIMARY KEY, business TEXT NOT NULL, message_id TEXT,"
                " role TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER, at TEXT)")
    old.execute("INSERT INTO model_calls (business, role, input_tokens) VALUES ('alpha', 'router', 10)")
    old.commit()
    old.close()
    bs = Store(path).for_business("alpha")
    bs.log_model_call(message_id="m1", role="router", model="m", input_tokens=100, output_tokens=5,
                      cached_tokens=60, cache_write_tokens=30, ok=False, at="2027-01-05T10:00:00+07:00")
    rows = Store(path).for_business("alpha").model_calls()  # opening twice adds nothing twice
    assert [(r["input_tokens"], r["cache_write_tokens"], r["ok"]) for r in rows] == [(10, 0, 1), (100, 30, 0)]


# --- an old file opened by several programs at the same moment ----------------
OLD_CALL_LOG = ("CREATE TABLE model_calls (id INTEGER PRIMARY KEY, business TEXT NOT NULL, message_id TEXT, role TEXT,"
                " model TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER, at TEXT)")


def old_file(path):
    """A database as the first version made it: a call log without the later columns."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")  # as the live file is
    conn.execute(OLD_CALL_LOG)
    conn.execute("INSERT INTO model_calls (business, message_id, role, model, input_tokens, output_tokens,"
                 " cached_tokens, at) VALUES ('alpha', 'm1', 'router', 'm', 1, 1, 0, '2027-01-05T10:00:00+07:00')")
    conn.commit()
    conn.close()


def test_an_old_file_opened_by_several_programs_at_once_gets_each_column_once(tmp_path):
    """The worker, the guard and the cost report may all open the file right
    after an update. Each finds the new columns missing; only one may add them."""
    from jarvis.store import ADDED_COLUMNS

    for round_number in range(40):
        path = tmp_path / f"old-{round_number}.db"
        old_file(path)
        together, problems = threading.Barrier(6), []

        def open_it():
            try:
                together.wait(5)
                store = Store(path)
                store.for_business("alpha").log_model_call(message_id="m2", role="router", model="m", input_tokens=1,
                                                           output_tokens=1, cached_tokens=0, at="x", attempts=2)
                store.close()
            except Exception as err:  # collected, so the failure is shown by the test and not lost in a thread
                problems.append(f"{type(err).__name__}: {err}")

        threads = [threading.Thread(target=open_it) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert problems == []
        conn = sqlite3.connect(path)
        names = [row[1] for row in conn.execute("PRAGMA table_info(model_calls)")]
        assert set(ADDED_COLUMNS["model_calls"]) <= set(names) and len(names) == len(set(names))
        assert conn.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 7  # the old row and one per program
        conn.close()


def test_a_column_another_program_added_a_moment_ago_is_not_an_error(tmp_path, monkeypatch):
    """The other half of the same race, made certain: this program still
    believes the column is missing when it asks for it to be added."""
    from jarvis import store as stores

    path = tmp_path / "old.db"
    old_file(path)
    Store(path).close()  # every column is there now
    monkeypatch.setattr(stores, "_missing_columns", lambda conn: [("model_calls", "attempts", "INTEGER NOT NULL DEFAULT 1")])
    store = Store(path)  # asks for a column that exists: "duplicate column name" is swallowed
    assert len(store.for_business("alpha").model_calls()) == 1
    store.close()


def test_another_fault_while_adding_a_column_is_not_swallowed(tmp_path, monkeypatch):
    from jarvis import store as stores

    path = tmp_path / "old.db"
    old_file(path)
    monkeypatch.setattr(stores, "_missing_columns", lambda conn: [("no_such_table", "x", "TEXT")])
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        Store(path)
    monkeypatch.undo()
    Store(path).close()  # the failed try left no lock and nothing half-done behind
