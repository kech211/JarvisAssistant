"""Reimbursement: people pay business costs with their own money and are
paid back later. The owner's rule: "by default, sender is payer. otherwise,
reimburse to mentioned." Who is owed is decided by fixed code; the model
only reads who paid and what was paid back.

The business is demo-teknik (invented; expenses on). Bayu is the owner,
Rini does the purchasing, and Joko is the finance person: he is on the
"pays_from_business" list, so what he pays is owed to nobody.
"""

import json
import sqlite3

import pytest

from jarvis import actions, reply_policy
from jarvis.context import Registry, RegistryError
from jarvis.specialists import base
from jarvis.store import Store
from jarvis.types import AppliedAction, Expense
from tests.conftest import (ALPHA, REPO, TEKNIK, TEKNIK_GROUP, make, make_teknik, msg, new_expense, reply,
                            teknik_msg, write_business)

HAND_OVER = {"route": "assistant", "reason": "money"}
TRIGGER_AT = "2027-01-05T10:00:00+07:00"  # when the test message m1 was sent
PAID_BACK_AT = "2027-01-04T17:00:00+08:00"


def teknik():
    return Registry.load(REPO, TEKNIK).get("demo-teknik")


def seed(bs, **fields):
    fields = {"spent_on": "2027-01-05", "amount": 250000, "what": "kabel", "paid_by": "Rini", **fields}
    return bs.create_expense(Expense(id="", **fields), by="Rini", at="2027-01-05T09:00:00+08:00",
                             source_message_id=None)


def run(root, proposed, seeds=(), sender="sim:rini", mentioned=True, text="@Jarvis catat ya"):
    """One message answered with `proposed`, after `seeds` were put in the book."""
    j, client = make_teknik(root, [reply(proposed, "ack", "sip")] if mentioned else [HAND_OVER, reply(proposed)])
    bs = j.store.for_business("demo-teknik")
    for fields in seeds:
        seed(bs, **fields)
    return j.handle(teknik_msg(text, sender=sender, mentions_jarvis=mentioned)), bs


def notes(bs):
    return [(a["kind"], a["detail"]) for a in bs.attention()]


def sent(bs):
    return [(o["kind"], o["text"], o["in_reply_to"]) for o in bs.outbox()]


OWED = {"reimburse_to": "Rini"}
REPAID = {"reimburse_to": "Rini", "reimbursed_at": PAID_BACK_AT}


# --- the business names who pays from the business's own money -------------------
def test_the_list_of_people_who_pay_from_the_business_is_read_and_checked(root):
    assert teknik().pays_from_business == ("Joko",)
    assert Registry.load(root).get("alpha").pays_from_business == ()  # not named: nobody
    write_business(root, dict(ALPHA, key="gamma", name="Gamma", groups=[{"id": "g", "name": "G"}],
                              pays_from_business=["adi", "Adi"]), "x")
    assert Registry.load(root).get("gamma").pays_from_business == ("Adi",)  # the roster's spelling, once


@pytest.mark.parametrize("wrong, word", [(["Tono"], "Tono"), ("Adi", "must be a list"), ([7], "must be a list")])
def test_a_name_on_that_list_that_is_no_member_stops_loading(root, wrong, word):
    write_business(root, dict(ALPHA, key="gamma", name="Gamma", groups=[{"id": "g", "name": "G"}],
                              pays_from_business=wrong), "x")
    with pytest.raises(RegistryError, match=word):
        Registry.load(root)


# --- the rule ----------------------------------------------------------------------
@pytest.mark.parametrize("paid_by, whose, owed", [
    ("Rini", "", "Rini"),  # an ordinary member paid: owed back to them
    ("Bayu", "", "Bayu"),  # the owner too: his pocket is not the business's
    ("Joko", "", None),  # the finance person pays from the business's money
    ("Joko", "yes", "Joko"),  # ... unless the message says it was his own
    ("Rini", "no", None),  # "pakai uang toko"
    ("Rini", "yes", "Rini"),
    (None, "", None), (None, "yes", None),  # nobody paid: nobody is owed
])
def test_who_is_owed_is_one_rule_in_code(paid_by, whose, owed):
    assert actions.owed_to(teknik(), paid_by, whose) == owed


@pytest.mark.parametrize("sender, fields, paid_by, owed", [
    ("sim:rini", {}, "Rini", "Rini"),  # by default the sender is the payer
    ("sim:rini", {"paid_by": "Bayu"}, "Bayu", "Bayu"),  # otherwise: reimburse to mentioned
    ("sim:rini", {"paid_by": "pak bayu"}, "Bayu", "Bayu"),
    ("sim:rini", {"paid_by": "Joko"}, "Joko", None),
    ("sim:joko", {}, "Joko", None),
    ("sim:joko", {"reimburse": "yes"}, "Joko", "Joko"),
    ("sim:joko", {"paid_by": "Rini"}, "Rini", "Rini"),
    ("sim:rini", {"reimburse": "no"}, "Rini", None),
    ("sim:rini", {"reimburse": " YES "}, "Rini", "Rini"),
    ("sim:rini", {"paid_by": "Tono"}, "Rini", "Rini"),  # not a member: the sender paid, and is owed
])
def test_a_new_expense_is_owed_to_its_payer_by_the_rule(root, sender, fields, paid_by, owed):
    res, bs = run(root, [new_expense(**fields)], sender=sender)
    e = bs.expenses()[0]
    assert (e.paid_by, e.reimburse_to, e.reimbursed_at) == (paid_by, owed, None) and res.rejected == []
    assert res.actions[0].expense.reimburse_to == owed


@pytest.mark.parametrize("value", ["maybe", "Rini", True, 1])
def test_a_reimburse_wish_that_is_not_understood_rejects_the_expense(root, value):
    res, bs = run(root, [new_expense(reimburse=value)])
    assert bs.expenses() == [] and "reimburse" in res.rejected[0]["reason"]


# --- update_expense ------------------------------------------------------------------
def update(**changes):
    return {"type": "update_expense", "expense_id": "E1", **changes}


@pytest.mark.parametrize("before, change, paid_by, owed", [
    ({"paid_by": "Joko"}, {"paid_by": "Bayu"}, "Bayu", "Bayu"),  # corrected from the finance person to the owner
    ({"paid_by": "Rini", **OWED}, {"paid_by": "Joko"}, "Joko", None),
    ({"paid_by": "Rini", **OWED}, {"paid_by": "Bayu"}, "Bayu", "Bayu"),
    ({"paid_by": "Rini", **OWED}, {"paid_by": "none"}, None, None),
    ({"paid_by": "Rini", **OWED}, {"reimburse": "no"}, "Rini", None),
    ({"paid_by": "Joko"}, {"reimburse": "yes"}, "Joko", "Joko"),
    ({"paid_by": "Joko", "reimburse_to": "Joko"}, {"paid_by": "Bayu", "reimburse": "no"}, "Bayu", None),
    ({"paid_by": "Rini"}, {"paid_by": "Tono", "amount": 1}, "Rini", None),  # no member: payer and debt stay
    ({"paid_by": "Rini"}, {"amount": 275000}, "Rini", None),  # an old entry stays owed to nobody
])
def test_correcting_the_payer_before_it_was_paid_back_applies_the_rule_again(root, before, change, paid_by, owed):
    res, bs = run(root, [update(**change)], seeds=[before])
    e = bs.get_expense("E1")
    assert (e.paid_by, e.reimburse_to, e.reimbursed_at) == (paid_by, owed, None) and res.rejected == []
    assert [k for k, _ in notes(bs) if k == "expense_reimbursed_changed"] == []


def test_the_changes_of_an_update_name_who_is_owed_now(root):
    res, _ = run(root, [update(paid_by="Bayu")], seeds=[{"paid_by": "Joko"}])
    assert res.actions[0].changes == {"paid_by": "Bayu", "reimburse_to": "Bayu"}


def test_correcting_the_payer_after_it_was_paid_back_leaves_the_debt_and_tells_the_owner(root):
    res, bs = run(root, [update(paid_by="Bayu")], seeds=[REPAID])
    e = bs.get_expense("E1")
    assert (e.paid_by, e.reimburse_to, e.reimbursed_at) == ("Bayu", "Rini", PAID_BACK_AT) and res.rejected == []
    kind, detail = notes(bs)[0]
    assert kind == "expense_reimbursed_changed" and "E1" in detail and "Rini" in detail and "Bayu" in detail


def test_changing_the_amount_after_it_was_paid_back_is_allowed_with_a_note(root):
    res, bs = run(root, [update(amount=275000)], seeds=[REPAID])
    e = bs.get_expense("E1")
    assert (e.amount, e.reimburse_to, e.reimbursed_at) == (275000, "Rini", PAID_BACK_AT) and res.rejected == []
    assert notes(bs) == [("expense_reimbursed_changed",
                          "E1 (kabel) sudah ditandai diganti ke Rini, lalu jumlahnya diubah dari Rp250.000 jadi "
                          "Rp275.000. Cek apakah yang diganti sudah pas.")]
    # The same change before it was paid back needs no note.
    _, other = run(root, [update(amount=275000)], seeds=[OWED])
    assert notes(other) == []


def test_whose_money_it_was_cannot_change_once_it_was_paid_back(root):
    res, bs = run(root, [update(reimburse="no")], seeds=[REPAID])
    assert "already marked as paid back" in res.rejected[0]["reason"]
    assert (bs.get_expense("E1").reimburse_to, bs.get_expense("E1").reimbursed_at) == ("Rini", PAID_BACK_AT)
    # Saying what is already so is no change at all.
    same, bs = run(root, [update(reimburse="yes")], seeds=[REPAID])
    assert same.rejected == [] and same.actions == [] and len(bs.expense_history("E1")) == 1


# --- reimburse_expense: every outcome ------------------------------------------------
def repay(expense_id="E1"):
    return {"type": "reimburse_expense", "expense_id": expense_id}


def test_an_owed_expense_is_marked_as_paid_back_at_the_time_of_the_message(root):
    res, bs = run(root, [repay()], seeds=[OWED])
    e = bs.get_expense("E1")
    assert (e.reimburse_to, e.reimbursed_at, e.status, e.amount) == ("Rini", TRIGGER_AT, "ok", 250000)
    done = res.actions[0]
    assert (done.type, done.expense_id, done.expense.reimbursed_at, done.task) == (
        "reimburse_expense", "E1", TRIGGER_AT, None)
    last = bs.expense_history("E1")[-1]
    assert (last["action"], last["by"], last["source_message_id"]) == ("reimburse_expense", "Rini", "m1")
    assert last["before"]["reimbursed_at"] is None and last["after"]["reimbursed_at"] == TRIGGER_AT
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "reimbursed E1"
    assert res.rejected == [] and bs.attention() == []


def test_marking_it_twice_is_ignored(root):
    res, bs = run(root, [repay(), repay()], seeds=[OWED])
    assert [a.type for a in res.actions] == ["reimburse_expense"] and res.rejected == []
    assert len(bs.expense_history("E1")) == 2 and bs.attention() == []
    again, bs = run(root, [repay()], seeds=[REPAID])
    assert again.actions == [] and again.rejected == [] and bs.get_expense("E1").reimbursed_at == PAID_BACK_AT
    assert [e.id for e in again.actions.already_reimbursed] == ["E1"]


def test_an_expense_nobody_is_owed_for_cannot_be_paid_back(root):
    res, bs = run(root, [repay()], seeds=[{"paid_by": "Joko"}])
    assert res.actions == [] and "nobody is owed for E1" in res.rejected[0]["reason"]
    assert bs.get_expense("E1").reimbursed_at is None and len(bs.expense_history("E1")) == 1
    assert notes(bs)[0][0] == "rejected_action" and [e.id for e in res.actions.not_owed] == ["E1"]


def test_a_void_or_unknown_expense_cannot_be_paid_back(root):
    res, bs = run(root, [repay(), repay("E9"), repay("T1"), {"type": "reimburse_expense"}],
                  seeds=[{"status": "void", **OWED}])
    assert res.actions == [] and len(res.rejected) == 4
    assert "void" in res.rejected[0]["reason"] and "no expense 'E9'" in res.rejected[1]["reason"]
    assert bs.get_expense("E1").reimbursed_at is None


def test_a_business_without_the_feature_cannot_mark_anything(root):
    j, _ = make(root, [reply([repay()], "ack", "sip")])
    bs = j.store.for_business("alpha")
    seed(bs, paid_by="Adi", reimburse_to="Adi")
    res = j.handle(msg("@Jarvis sudah diganti", mentions_jarvis=True))
    assert res.actions == [] and "not switched on" in res.rejected[0]["reason"]
    assert bs.get_expense("E1").reimbursed_at is None


# --- the undo ------------------------------------------------------------------------
def test_reimbursed_none_in_an_update_takes_the_mark_off_and_nothing_else(root):
    res, bs = run(root, [update(reimbursed="none")], seeds=[REPAID])
    e = bs.get_expense("E1")
    assert (e.reimburse_to, e.reimbursed_at, e.amount, e.paid_by) == ("Rini", None, 250000, "Rini")
    assert res.actions[0].changes == {"reimbursed_at": None} and res.rejected == []
    assert bs.expense_history("E1")[-1]["action"] == "update_expense"
    # It can be marked again afterwards.
    assert bs.expenses_owed() == [e]


def test_the_undo_field_marks_nothing_and_an_undo_of_nothing_is_ignored(root):
    res, bs = run(root, [update(reimbursed="yes")], seeds=[OWED])
    assert "reimburse_expense" in res.rejected[0]["reason"] and bs.get_expense("E1").reimbursed_at is None
    res, bs = run(root, [update(reimbursed="none")], seeds=[OWED])
    assert res.actions == [] and res.rejected == [] and len(bs.expense_history("E1")) == 1


def test_an_undo_and_a_new_answer_about_whose_money_it_was_go_together(root):
    res, bs = run(root, [update(reimbursed="none", reimburse="no")], seeds=[REPAID])
    e = bs.get_expense("E1")
    assert (e.reimburse_to, e.reimbursed_at) == (None, None) and res.rejected == []


# --- totals ----------------------------------------------------------------------------
def test_what_is_owed_leaves_out_void_and_paid_back_entries():
    bs = Store(":memory:").for_business("demo-teknik")
    seed(bs, amount=100000, what="bensin", spent_on="2026-11-02", **OWED)
    seed(bs, amount=250000, what="kabel", **OWED)
    seed(bs, amount=900000, what="freon", **REPAID)
    seed(bs, amount=400000, what="salah catat", status="void", **OWED)
    seed(bs, amount=60000, what="makan", paid_by="Joko")
    seed(bs, amount=75000, what="parkir", paid_by="Bayu", reimburse_to="Bayu")
    seed(bs, amount=275000, what="pipa", paid_by="Bayu", reimburse_to="Bayu")
    assert [e.id for e in bs.expenses_owed()] == ["E1", "E2", "E6", "E7"]  # oldest day first
    assert [e.id for e in bs.expenses_owed(to="Rini")] == ["E1", "E2"] and bs.expenses_owed(to="Joko") == []
    assert bs.owed_totals() == [("Bayu", 350000, 2), ("Rini", 350000, 2)]  # largest first, then by name
    assert bs.expense_total() == 100000 + 250000 + 900000 + 60000 + 75000 + 275000  # what was spent is unchanged
    assert Store(":memory:").for_business("demo-teknik").owed_totals() == []


# --- a database made by the code before this feature -------------------------------------
# The CREATE TABLE text of the two expense tables as that code had it (jarvis/store.py at 433a994),
# and the statements that code runs on them.
OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS expenses (
  business TEXT NOT NULL, id TEXT NOT NULL, group_id TEXT, spent_on TEXT NOT NULL, amount INTEGER NOT NULL,
  what TEXT NOT NULL, category TEXT, paid_by TEXT, paid_to TEXT, method TEXT, ref TEXT, note TEXT,
  status TEXT NOT NULL DEFAULT 'ok', source_message_ids TEXT, created_at TEXT, updated_at TEXT,
  recorded_by TEXT, PRIMARY KEY (business, id));
CREATE TABLE IF NOT EXISTS expense_history (
  id INTEGER PRIMARY KEY, expense_id TEXT NOT NULL, business TEXT NOT NULL, at TEXT, by TEXT, action TEXT,
  before TEXT, after TEXT, source_message_id TEXT);
"""
OLD_INSERT = ("INSERT INTO expenses (group_id, spent_on, amount, what, category, paid_by, paid_to, method,"
              " ref, note, status, source_message_ids, created_at, updated_at, recorded_by, business, id)"
              " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
OLD_UPDATE = ("UPDATE expenses SET group_id=?, spent_on=?, amount=?, what=?, category=?, paid_by=?,"
              " paid_to=?, method=?, ref=?, note=?, status=?, source_message_ids=?, created_at=?,"
              " updated_at=?, recorded_by=? WHERE business=? AND id=?")
OLD_COLUMNS = ("id", "spent_on", "amount", "what", "category", "paid_by", "paid_to", "method", "ref", "note",
               "status", "group_id", "source_message_ids", "created_at", "updated_at", "recorded_by")
OLD_ROW = ("g1", "2026-12-28", 701000, "tiket kapal", "transport", "Bayu", "Pelni", "transfer", "REF-88", "pp",
           "ok", '["m7"]', "2026-12-28T09:00:00+09:00", "2026-12-28T09:05:00+09:00", "Rini", "demo-teknik", "E1")


def old_file(path):
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.execute(OLD_INSERT, OLD_ROW)
    conn.execute("INSERT INTO expense_history (expense_id, business, at, by, action, before, after,"
                 " source_message_id) VALUES ('E1', 'demo-teknik', 'x', 'Rini', 'new_expense', NULL, ?, 'm7')",
                 (json.dumps({"id": "E1", "amount": 701000}),))
    conn.commit()
    conn.close()


def test_a_file_from_before_the_feature_is_upgraded_in_place_and_loses_nothing(tmp_path):
    path = tmp_path / "jarvis.db"
    old_file(path)
    store = Store(path)
    bs = store.for_business("demo-teknik")
    e = bs.get_expense("E1")
    assert (e.spent_on, e.amount, e.what, e.category, e.paid_by, e.paid_to, e.method, e.ref, e.note, e.status) == (
        "2026-12-28", 701000, "tiket kapal", "transport", "Bayu", "Pelni", "transfer", "REF-88", "pp", "ok")
    assert (e.group_id, e.source_message_ids, e.created_at, e.updated_at, e.recorded_by) == (
        "g1", ["m7"], "2026-12-28T09:00:00+09:00", "2026-12-28T09:05:00+09:00", "Rini")
    # A row from before: nobody is owed, and it is in no total of what is owed.
    assert (e.reimburse_to, e.reimbursed_at) == (None, None) and bs.expenses_owed() == []
    assert bs.expense_history("E1")[0]["after"] == {"id": "E1", "amount": 701000} and bs.expense_total() == 701000
    # The new code writes on it.
    new = seed(bs, **OWED)
    assert (new.id, bs.get_expense("E2").reimburse_to) == ("E2", "Rini")
    store.close()
    Store(path).close()  # opening a second time finds the columns there and adds nothing
    columns = [row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(expenses)")]
    assert columns[-2:] == ["reimburse_to", "reimbursed_at"] and len(columns) == len(set(columns)) == 19


def test_the_code_from_before_still_works_on_a_file_this_code_touched(tmp_path):
    path = tmp_path / "jarvis.db"
    old_file(path)
    store = Store(path)
    bs = store.for_business("demo-teknik")
    seed(bs, **OWED)
    store.close()

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(OLD_SCHEMA)  # what the old code runs on opening: changes nothing, fails on nothing
    # It reads every row by the column names it knows.
    rows = [dict(r) for r in conn.execute("SELECT * FROM expenses WHERE business=? ORDER BY id", ("demo-teknik",))]
    assert [[r[name] for name in ("id", "amount", "what")] for r in rows] == [["E1", 701000, "tiket kapal"],
                                                                             ["E2", 250000, "kabel"]]
    assert all(name in rows[0] for name in OLD_COLUMNS)
    # It changes a row this code wrote (its UPDATE names its own columns), and what it does
    # not know about stays as it was.
    changed = list(OLD_ROW)
    changed[2], changed[3], changed[-1] = 275000, "kabel NYM", "E2"
    conn.execute(OLD_UPDATE, changed)
    # It writes a new row.
    third = list(OLD_ROW)
    third[-1] = "E3"
    conn.execute(OLD_INSERT, third)
    assert conn.execute("SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE business=? AND status='ok'",
                        ("demo-teknik",)).fetchone()[0] == 701000 + 275000 + 701000
    conn.commit()
    conn.close()

    bs = Store(path).for_business("demo-teknik")
    assert (bs.get_expense("E2").amount, bs.get_expense("E2").what, bs.get_expense("E2").reimburse_to) == (
        275000, "kabel NYM", "Rini")
    assert (bs.get_expense("E3").reimburse_to, bs.get_expense("E3").reimbursed_at) == (None, None)
    assert [e.id for e in bs.expenses_owed()] == ["E2"]


# --- what the model is sent ----------------------------------------------------------------
def test_with_the_feature_the_prompt_teaches_payers_and_paying_back(root):
    j, client = make_teknik(root, [HAND_OVER, reply()])
    j.handle(teknik_msg("uang kabel sudah aku ganti ya"))
    router, assistant = client.calls
    assert "was paid back for what they paid" in router["system"]
    for taught in ("### Who paid, and paying people back", "dibayar oleh @Fitri", "pakai uang Pak Irwan",
                   "Fitri yang bayar", "reimburse_expense", "sudah aku transfer balik ke Fitri",
                   "Never work out yourself who is owed", "that money went to a member, not out of the business", "No new expense",
                   '`reimbursed` "none"', "one short question"):
        assert taught in assistant["system"], taught
    assert "{{" not in assistant["system"]
    action = assistant["schema"]["properties"]["actions"]["items"]
    assert action["properties"]["reimburse"] == action["properties"]["reimbursed"] == {"type": "string"}
    assert set(action["required"]) == set(action["properties"]) and action["additionalProperties"] is False
    # Every field is still one plain kind or one of the task fields' "this or null".
    assert base.check_output({"actions": [{"type": "reimburse_expense", "expense_id": "E1", "reimburse": "",
                                           "reimbursed": "", "amount": 0}], "reply": None})["actions"] == [
        {"type": "reimburse_expense", "expense_id": "E1"}]


def test_without_the_feature_nothing_about_reimbursement_is_sent(root):
    j, client = make(root, [HAND_OVER, reply()])
    j.handle(msg("uang kabel sudah aku ganti ya"))
    for call in client.calls:
        for word in ("eimburse", "paid back", "owed"):
            assert word not in call["system"] and word not in call["user"], (call["role"], word)
    assert client.calls[1]["schema"] is base.SPECIALIST_SCHEMA
    assert "reimburse" not in json.dumps(base.SPECIALIST_SCHEMA)


def test_the_expense_block_says_who_is_owed_and_what_was_paid_back(root):
    j, client = make_teknik(root, [reply()])
    bs = j.store.for_business("demo-teknik")
    seed(bs, amount=100000, what="bensin", **OWED)
    seed(bs, amount=900000, what="freon", **REPAID)
    seed(bs, amount=60000, what="makan", paid_by="Joko")
    seed(bs, amount=75000, what="parkir", paid_by="Bayu", reimburse_to="Bayu")
    seed(bs, amount=400000, what="salah catat", status="void", **OWED)
    j.handle(teknik_msg("@Jarvis hai", mentions_jarvis=True))
    block = client.calls[0]["user"].split("<expenses>\n")[1].split("\n</expenses>")[0]
    assert block.splitlines()[1:] == [
        "The latest entries, newest last:",
        "E1 | 2027-01-05 | Rp100.000 | bensin | paid by: Rini | owed to: Rini",
        "E2 | 2027-01-05 | Rp900.000 | freon | paid by: Rini | paid back to: Rini",
        "E3 | 2027-01-05 | Rp60.000 | makan | paid by: Joko",
        "E4 | 2027-01-05 | Rp75.000 | parkir | paid by: Bayu | owed to: Bayu",
        "Still owed to members (not paid back yet), whole book: Rini Rp100.000 in 1 entry; Bayu Rp75.000 in 1 entry",
    ]


def test_an_old_entry_that_is_still_owed_stays_in_sight_of_the_model(root):
    from jarvis.settings import load_settings
    settings = load_settings(root)
    settings.caps["max_expenses_shown"] = 2
    j, client = make_teknik(root, [reply()], settings=settings)
    bs = j.store.for_business("demo-teknik")
    for n in range(1, 5):
        seed(bs, amount=n * 1000, what=f"lama {n}", spent_on="2026-11-0%d" % n, **OWED)
    seed(bs, amount=5000, what="baru 5", paid_by="Joko")
    seed(bs, amount=6000, what="baru 6", paid_by="Joko")
    j.handle(teknik_msg("@Jarvis hai", mentions_jarvis=True))
    block = client.calls[0]["user"].split("<expenses>\n")[1].split("\n</expenses>")[0]
    assert block.splitlines()[2:] == [
        "(4 earlier entries not shown)",
        "E5 | 2027-01-05 | Rp5.000 | baru 5 | paid by: Joko",
        "E6 | 2027-01-05 | Rp6.000 | baru 6 | paid by: Joko",
        "Still owed to members (not paid back yet), whole book: Rini Rp10.000 in 4 entries",
        "Earlier entries that are still owed:",
        "(2 more not shown)",
        "E3 | 2026-11-03 | Rp3.000 | lama 3 | paid by: Rini | owed to: Rini",
        "E4 | 2026-11-04 | Rp4.000 | lama 4 | paid by: Rini | owed to: Rini",
    ]


# --- what Jarvis says ----------------------------------------------------------------------
def marked(amount=250000, what="kabel", expense_id="E1"):
    e = Expense(id=expense_id, spent_on="2027-01-05", amount=amount, what=what, reimburse_to="Rini")
    return AppliedAction(type="reimburse_expense", expense_id=expense_id, expense=e)


def decide(mentioned, applied=(), kind="ack", text="Sudah aku tandai diganti semua ya", rejected=(), **more):
    return reply_policy.apply(mentioned=mentioned, applied=list(applied), rejected=list(rejected),
                              proposed={"kind": kind, "text": text}, max_chars=600, **more)


def test_unaddressed_a_mark_is_the_receipt_reaction_and_no_text():
    r = decide(False, [marked(), marked(60000, "makan", "E2")])
    assert (r.kind, r.text, r.reaction) == ("none", "", "🧾")
    nothing = decide(False, already_reimbursed=[marked().expense])
    assert (nothing.kind, nothing.text, nothing.reaction) == ("none", "", None)


def test_addressed_a_mark_gets_the_models_line_or_a_plain_one():
    assert decide(True, [marked()]).text == "Sudah aku tandai diganti semua ya"
    assert decide(True, [marked()], kind="none", text="").text == "Oke, aku tandai sudah diganti: Rp250.000 kabel"


def test_addressed_a_mark_that_did_not_happen_is_never_claimed():
    again = decide(True, already_reimbursed=[marked().expense])
    assert again.text == "Sudah ditandai diganti sebelumnya: Rp250.000 kabel."
    refused = [{"type": "reimburse_expense", "expense_id": "E2", "reason": "nobody is owed for E2"}]
    none_owed = decide(True, rejected=refused, not_owed=[marked(60000, "makan", "E2").expense])
    assert none_owed.text == "Tidak ada yang perlu diganti untuk: Rp60.000 makan (tidak tercatat pakai uang pribadi)."
    mixed = decide(True, [marked()], rejected=refused, not_owed=[marked(60000, "makan", "E2").expense],
                   already_reimbursed=[marked(75000, "parkir", "E3").expense])
    assert mixed.text == ("Oke, aku tandai sudah diganti: Rp250.000 kabel. Sudah ditandai diganti sebelumnya: "
                          "Rp75.000 parkir. Tidak ada yang perlu diganti untuk: Rp60.000 makan (tidak tercatat pakai "
                          "uang pribadi).")
    # Something else failed as well: that is still said.
    worse = decide(True, rejected=[*refused, {"type": "new_expense", "reason": "x"}],
                   not_owed=[marked(60000, "makan", "E2").expense])
    assert worse.text.endswith(reply_policy.SOMETHING_FAILED)
    # A question claims nothing and is kept.
    asked = decide(True, kind="question", text="yang kabel atau yang makan, Kak?", already_reimbursed=[marked().expense])
    assert (asked.kind, asked.text) == ("question", "yang kabel atau yang makan, Kak?")


# --- from the message to the outbox, with a scripted model ----------------------------------
def test_an_expense_paid_by_someone_else_is_owed_to_that_person(root):
    j, client = make_teknik(root, [HAND_OVER, reply([new_expense(250000, "kabel", paid_by="Bayu")], "ack", "Dicatat")])
    res = j.handle(teknik_msg("beli kabel 250rb, dibayar oleh @Pak Bayu"))
    bs = j.store.for_business("demo-teknik")
    e = bs.expenses()[0]
    assert (e.paid_by, e.reimburse_to, e.reimbursed_at, e.recorded_by) == ("Bayu", "Bayu", None, "Rini")
    assert sent(bs) == [("reaction", "🧾", "m1")] and (res.reply.kind, res.reply.text) == ("none", "")
    assert bs.owed_totals() == [("Bayu", 250000, 1)] and bs.attention() == []


def test_what_the_finance_person_pays_is_owed_to_nobody(root):
    j, _ = make_teknik(root, [HAND_OVER, reply([new_expense(701000, "tiket kapal")])])
    j.handle(teknik_msg("tiket kapal 701.000", sender="sim:joko"))
    bs = j.store.for_business("demo-teknik")
    assert (bs.expenses()[0].paid_by, bs.expenses()[0].reimburse_to) == ("Joko", None) and bs.owed_totals() == []


def test_sudah_diganti_marks_the_entries_with_a_reaction_only(root):
    j, client = make_teknik(root, [HAND_OVER, reply([repay("E1"), repay("E2"), repay("E3")], "ack",
                                                    "Sudah aku tandai tiga-tiganya"),
                                   reply([], "answer", "x")])
    bs = j.store.for_business("demo-teknik")
    for what in ("kabel", "bensin", "makan"):
        seed(bs, what=what, **OWED)
    res = j.handle(teknik_msg("tiga-tiganya sudah aku ganti ya", sender="sim:joko"))
    assert [c["role"] for c in client.calls] == ["router", "assistant"]
    assert "Rini Rp750.000 in 3 entries" in client.calls[1]["user"]  # the model could see what was owed
    assert [(e.id, e.reimbursed_at) for e in bs.expenses()] == [("E1", TRIGGER_AT), ("E2", TRIGGER_AT),
                                                               ("E3", TRIGGER_AT)]
    assert bs.expenses_owed() == [] and len(bs.expenses()) == 3  # marked; no new expense
    assert sent(bs) == [("reaction", "🧾", "m1")] and (res.reply.kind, res.reply.text) == ("none", "")
    assert [h["by"] for h in bs.expense_history() if h["action"] == "reimburse_expense"] == ["Joko"] * 3
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "reimbursed E1; reimbursed E2; reimbursed E3"
    # The next call is shown them as paid back, and nobody as still owed.
    j.handle(teknik_msg("@Jarvis hai", mid="m2", minute=1, mentions_jarvis=True))
    assert "kabel | paid by: Rini | paid back to: Rini" in client.calls[2]["user"]
    assert "Still owed" not in client.calls[2]["user"]


def test_addressed_the_reply_says_what_really_happened(root):
    j, _ = make_teknik(root, [reply([repay("E1"), repay("E2"), repay("E3")], "ack", "Sudah aku tandai semuanya 🧾")])
    bs = j.store.for_business("demo-teknik")
    seed(bs, what="kabel", **OWED)
    seed(bs, what="freon", amount=900000, **REPAID)
    seed(bs, what="makan", amount=60000, paid_by="Joko")
    res = j.handle(teknik_msg("@Jarvis semua sudah diganti", sender="sim:joko", mentions_jarvis=True))
    assert res.reply.text == ("Oke, aku tandai sudah diganti: Rp250.000 kabel. Sudah ditandai diganti sebelumnya: "
                              "Rp900.000 freon. Tidak ada yang perlu diganti untuk: Rp60.000 makan (tidak tercatat "
                              "pakai uang pribadi).")
    assert bs.get_expense("E2").reimbursed_at == PAID_BACK_AT and bs.get_expense("E3").reimbursed_at is None
    assert [k for k, _ in notes(bs)] == ["rejected_action"]


def test_unaddressed_a_question_about_which_entry_is_dropped(root):
    j, _ = make_teknik(root, [HAND_OVER, reply([], "question", "yang kabel atau yang bensin, Kak?")])
    bs = j.store.for_business("demo-teknik")
    seed(bs, **OWED)
    res = j.handle(teknik_msg("sudah diganti ya", sender="sim:joko"))
    # No action was proposed, so the task rule decides as for every business: one question is
    # allowed. Only the prompt keeps Jarvis quiet here (DESIGN.md, "Speaking").
    assert res.reply.kind == "question" and bs.expenses_owed() != []
    j, _ = make_teknik(root, [HAND_OVER, reply([repay("E9")], "question", "yang mana, Kak?")])
    res = j.handle(teknik_msg("sudah diganti ya", sender="sim:joko"))
    assert (res.reply.kind, res.reply.text) == ("none", "")  # only expense actions proposed: never asks uninvited


# --- the free route ---------------------------------------------------------------------------
BOOK = [  # (day, amount, what, paid_by, reimburse_to, reimbursed_at)
    ("2026-11-20", 400000, "sewa tangga", "Bayu", "Bayu", None),
    ("2026-12-28", 100000, "makan tim", "Rini", "Rini", None),
    ("2027-01-02", 1000000, "pipa tembaga", "Rini", "Rini", PAID_BACK_AT),
    ("2027-01-04", 250000, "kabel", "Rini", "Rini", None),
    ("2027-01-04", 60000, "makan siang", "Joko", None, None),
    ("2027-01-05", 50000, "bensin", "Bayu", "Bayu", None),
]


def free(root, text, book=BOOK, void=(), sender="sim:rini", **more):
    """Ask with a model that has no replies: any model call would fail the test."""
    j, client = make_teknik(root, [])
    bs = j.store.for_business("demo-teknik")
    for day, amount, what, paid_by, owed, repaid in book:
        seed(bs, spent_on=day, amount=amount, what=what, paid_by=paid_by, reimburse_to=owed, reimbursed_at=repaid,
             status="void" if what in void else "ok")
    more.setdefault("mentions_jarvis", True)
    res = j.handle(teknik_msg(text, sender=sender, **more))
    assert client.calls == [] and res.model_calls == 0 and res.error is None, res
    return bs, res


@pytest.mark.parametrize("text", ["yang belum direimburse berapa?", "@Jarvis yg blm direimburse berapa ya",
                                  "belum direimburse apa aja", "rekap reimburse", "berapa uang yang belum diganti",
                                  "Jarvis, utang reimburse berapa?", "apa aja yang belum direimburse",
                                  "uang yang belum diganti berapa?", "yang belum dibayar balik berapa",
                                  "rekap reimbursement", "belum di reimburse apa aja", "total reimbursement berapa"])
def test_what_is_still_owed_per_person_largest_first(root, text):
    bs, res = free(root, text)
    assert (res.status, res.route, res.reply.kind) == ("handled", "free_route", "answer")
    assert res.reply.text == ("belum diganti: Rp800.000 (4 catatan)\n- Pak Bayu: Rp450.000 (2)\n"
                              "- Kak Rini: Rp350.000 (2)")
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "free_route:expenses_owed"
    assert [o["text"] for o in bs.outbox()] == [res.reply.text]


@pytest.mark.parametrize("text", ["utang reimburse ke Rini berapa", "yang belum direimburse ke kak rini apa aja?",
                                  "rekap reimburse rini", "reimburse Rini berapa", "utang ke Rini berapa?",
                                  "uang yang belum diganti ke kak rini berapa", "hutang ke rini"])
def test_a_question_that_names_one_member_gets_that_members_list(root, text):
    _, res = free(root, text, sender="sim:joko")
    assert res.reply.text == ("belum diganti ke Kak Rini: Rp350.000 (2 catatan)\n- 28/12 Rp100.000 makan tim\n"
                              "- 4/1 Rp250.000 kabel")


def test_asking_about_oneself_and_about_someone_owed_nothing(root):
    _, res = free(root, "reimburse aku berapa?", sender="sim:bayu")
    assert res.reply.text.splitlines() == ["belum diganti ke Pak Bayu: Rp450.000 (2 catatan)",
                                           "- 20/11 Rp400.000 sewa tangga", "- 5/1 Rp50.000 bensin"]
    _, res = free(root, "utang reimburse ke Joko berapa")
    assert res.reply.text == "nggak ada yang belum diganti ke Ko Joko 👍"
    _, res = free(root, "yang belum direimburse berapa", book=BOOK[2:3] + BOOK[4:5])
    assert res.reply.text == "nggak ada yang belum diganti 👍"


def test_void_entries_are_owed_to_nobody_and_a_long_list_is_capped(root):
    _, res = free(root, "yang belum direimburse berapa", void=("sewa tangga", "kabel"))
    assert res.reply.text == "belum diganti: Rp150.000 (2 catatan)\n- Kak Rini: Rp100.000 (1)\n- Pak Bayu: Rp50.000 (1)"
    many = [("2027-01-05", 1000 * n, f"barang {n}", "Rini", "Rini", None) for n in range(1, 21)]
    _, res = free(root, "utang reimburse ke rini berapa", book=many)
    lines = res.reply.text.splitlines()
    assert lines[0] == "belum diganti ke Kak Rini: Rp210.000 (20 catatan)" and len(lines) == 17
    assert lines[-1] == "+5 lagi"


@pytest.mark.parametrize("text", ["yang kabel sudah diganti ya", "reimburse Rini yang kabel sudah ya",
                                  "belum diganti ke rini dan bayu berapa", "utang reimburse ke tono berapa",
                                  "rekap reimburse bulan lalu", "kenapa belum diganti", "utang reimburse ke @Rini berapa",
                                  # "diganti" is also "replaced" (a cable, a camera): without a money word the
                                  # question may be about goods, and the model reads it.
                                  "yang belum diganti apa aja?", "apa aja yang belum diganti", "belum diganti apa",
                                  "yang belum diganti berapa", "berapa yang belum diganti",
                                  "yang belum dibalikin apa aja", "yang belum diganti ke kak rini apa aja?",
                                  "utang ke tono berapa", "utang berapa", "kamera yang belum diganti berapa"])
def test_anything_not_clearly_a_question_about_what_is_owed_goes_to_the_model(root, text):
    j, client = make_teknik(root, [reply([], "answer", "dari model")])
    res = j.handle(teknik_msg(text, mentions_jarvis=True))
    assert res.route == "assistant" and res.reply.text == "dari model" and len(client.calls) == 1


def test_a_business_without_the_feature_gets_no_such_answer(root):
    j, client = make(root, [reply([], "answer", "dari model")])
    res = j.handle(msg("@Jarvis rekap reimburse", mentions_jarvis=True))
    assert res.route == "assistant" and len(client.calls) == 1
