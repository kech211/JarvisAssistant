"""The expenses tables: writing, changing with history, reading by period,
and an older database file getting them on opening. Invented data only."""

import sqlite3

import pytest

from jarvis.store import Store
from jarvis.types import Expense

AT = "2027-01-05T10:00:00+08:00"


def spent(amount=250000, what="kabel", on="2027-01-05", **more):
    return Expense(id="", spent_on=on, amount=amount, what=what, **more)


@pytest.fixture
def bs():
    return Store(":memory:").for_business("alpha")


def test_an_expense_gets_the_next_id_and_a_history_line(bs):
    first = bs.create_expense(spent(paid_by="Ana", category="bahan", source_message_ids=["m1"], group_id="g"),
                              by="Ana", at=AT, source_message_id="m1")
    second = bs.create_expense(spent(50000, "bensin"), by="Adi", at=AT, source_message_id="m2")
    assert (first.id, second.id) == ("E1", "E2")
    got = bs.get_expense("E1")
    assert (got.amount, got.what, got.spent_on, got.category, got.paid_by, got.status) == (
        250000, "kabel", "2027-01-05", "bahan", "Ana", "ok")
    assert got.source_message_ids == ["m1"] and got.group_id == "g"
    assert got.created_at == got.updated_at == AT and got.recorded_by == "Ana"
    line = bs.expense_history("E1")[0]
    assert (line["action"], line["by"], line["at"], line["before"], line["source_message_id"]) == (
        "new_expense", "Ana", AT, None, "m1")
    assert line["after"]["amount"] == 250000 and bs.get_expense("E9") is None and bs.get_expense(None) is None


def test_a_change_keeps_before_and_after(bs):
    before = bs.create_expense(spent(), by="Ana", at=AT, source_message_id="m1")
    after = bs.get_expense("E1")
    after.amount = 275000
    bs.change_expense(before, after, action="update_expense", by="Adi", at="2027-01-05T11:00:00+08:00",
                      source_message_id="m2")
    line = bs.expense_history("E1")[-1]
    assert (line["before"]["amount"], line["after"]["amount"], line["by"], line["action"], line["source_message_id"]) \
        == (250000, 275000, "Adi", "update_expense", "m2")
    got = bs.get_expense("E1")
    assert got.amount == 275000 and got.updated_at == "2027-01-05T11:00:00+08:00" and got.created_at == AT
    assert got.recorded_by == "Ana"  # who first wrote it down does not change


def test_expenses_are_listed_by_day_then_id_and_filtered(bs):
    for amount, on in ((1000, "2027-01-03"), (2000, "2027-01-01"), (3000, "2027-01-03"), (4000, "2027-02-01")):
        bs.create_expense(spent(amount, on=on), by=None, at=AT, source_message_id=None)
    for n in range(8):  # ids above E9 must sort by number, not as text
        bs.create_expense(spent(10 + n, on="2027-01-03"), by=None, at=AT, source_message_id=None)
    gone = bs.get_expense("E3")
    void = bs.get_expense("E3")
    void.status = "void"
    bs.change_expense(gone, void, action="void_expense", by=None, at=AT, source_message_id=None)
    assert [e.id for e in bs.expenses()][:4] == ["E2", "E1", "E3", "E5"]
    assert [e.id for e in bs.expenses()][-3:] == ["E11", "E12", "E4"]
    assert [e.id for e in bs.expenses(status="void")] == ["E3"]
    assert [e.id for e in bs.expenses(status="ok", start="2027-01-01", end="2027-01-02")] == ["E2"]
    assert [e.id for e in bs.expenses(start="2027-02-01")] == ["E4"]
    # The total counts both ends of the period and leaves out what was voided.
    assert bs.expense_total("2027-01-01", "2027-01-03") == 1000 + 2000 + sum(range(10, 18))
    assert bs.expense_total("2027-03-01", "2027-03-31") == 0
    assert bs.expense_total() == 1000 + 2000 + 4000 + sum(range(10, 18))


def test_an_expense_is_found_by_its_bank_reference_only_while_it_counts(bs):
    made = bs.create_expense(spent(ref="TRX-00991"), by=None, at=AT, source_message_id=None)
    assert bs.expense_with_ref("trx-00991").id == "E1" and bs.expense_with_ref("TRX-1") is None
    assert bs.expense_with_ref("") is None and bs.expense_with_ref(None) is None
    void = bs.get_expense("E1")
    void.status = "void"
    bs.change_expense(made, void, action="void_expense", by=None, at=AT, source_message_id=None)
    assert bs.expense_with_ref("TRX-00991") is None


def test_expenses_of_one_business_are_invisible_to_another():
    store = Store(":memory:")
    a, b = store.for_business("alpha"), store.for_business("beta")
    a.create_expense(spent(), by=None, at=AT, source_message_id=None)
    assert b.expenses() == [] and b.get_expense("E1") is None and b.expense_total() == 0 and b.expense_history() == []
    assert b.create_expense(spent(1), by=None, at=AT, source_message_id=None).id == "E1"  # ids are per business


def test_a_database_from_before_expenses_gets_the_tables_and_keeps_its_data(tmp_path):
    """The file is made with the table definitions of the version before
    expenses (as they stood in store.py at bffbae7), then opened by this one."""
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
CREATE TABLE messages (
  id INTEGER PRIMARY KEY, business TEXT NOT NULL, group_id TEXT NOT NULL, message_id TEXT NOT NULL,
  sender TEXT, sender_name TEXT, sent_at TEXT NOT NULL, kind TEXT, text TEXT, image_shows TEXT,
  reply_to TEXT, mentions_jarvis INTEGER, forwarded INTEGER, handled_note TEXT,
  decided INTEGER NOT NULL DEFAULT 0, UNIQUE (business, group_id, message_id));
CREATE TABLE tasks (
  business TEXT NOT NULL, id TEXT NOT NULL, group_id TEXT, name TEXT NOT NULL, owner TEXT, asked_by TEXT,
  deadline TEXT, deadline_time TEXT, items TEXT, notes TEXT, status TEXT NOT NULL, push_today INTEGER,
  created_at TEXT, updated_at TEXT, source_message_ids TEXT, PRIMARY KEY (business, id));
CREATE TABLE task_history (
  id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, business TEXT NOT NULL, at TEXT, by TEXT, action TEXT,
  before TEXT, after TEXT, source_message_id TEXT);
INSERT INTO tasks (business, id, name, status) VALUES ('alpha', 'T1', 'Antar cat', 'open');
""")
    old.commit()
    old.close()
    store = Store(path)
    bs = store.for_business("alpha")
    assert [t.name for t in bs.tasks()] == ["Antar cat"] and bs.expenses() == []
    assert bs.create_expense(spent(), by=None, at=AT, source_message_id=None).id == "E1"
    store.close()
    again = Store(path)  # opening twice changes nothing
    assert again.for_business("alpha").expense_total() == 250000
    again.close()


def test_code_from_before_expenses_still_opens_a_database_that_has_them(tmp_path):
    """Going back a version must be possible: the old code only ever makes
    its own tables "if not exists" and names its columns, so the two new
    tables are simply not looked at. Shown here with the old statements."""
    path = tmp_path / "new.db"
    store = Store(path)
    store.for_business("alpha").create_expense(spent(), by=None, at=AT, source_message_id=None)
    store.for_business("alpha").seed_task(name="Antar cat")
    store.close()
    old = sqlite3.connect(path)
    old.executescript("CREATE TABLE IF NOT EXISTS tasks (business TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL,"
                      " status TEXT NOT NULL, PRIMARY KEY (business, id));")
    assert old.execute("SELECT name FROM tasks WHERE business='alpha'").fetchall() == [("Antar cat",)]
    # No older table was given a new column, which is what could have tripped an old INSERT.
    assert {r[1] for r in old.execute("PRAGMA table_info(tasks)")} == {
        "business", "id", "group_id", "name", "owner", "asked_by", "deadline", "deadline_time", "items", "notes",
        "status", "push_today", "created_at", "updated_at", "source_message_ids"}
    old.close()
