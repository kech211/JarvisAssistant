"""Reimbursement, the findings of the review: a pay-back that must not be
counted as a second expense, a mark given twice, undoing a mark after the
payer was corrected, the receipt of a typed line that says whose money it
was, and the one-off backfill for entries written before the feature.

demo-teknik (invented; expenses on): Bayu is the owner, Rini buys, Joko is
the finance person (on "pays_from_business").
"""

import sqlite3

import pytest

from jarvis import reply_policy
from jarvis.models import ScriptedClient
from jarvis.pipeline import Jarvis, backfill_reimburse
from jarvis.store import Store
from jarvis.types import Expense
from tests.conftest import TEKNIK, new_expense
from tests.test_reimbursement import OWED, PAID_BACK_AT, REPAID, notes, repay, run, seed

BENSIN = {"amount": 100000, "what": "bensin", "reimburse_to": "Rini"}


# --- a pay-back is not a second expense ----------------------------------------------
@pytest.mark.parametrize("order", [0, 1])
def test_the_transfer_that_paid_someone_back_is_not_recorded_as_an_expense(root, order):
    proposed = [repay(), new_expense(250000, "transfer ke Rini")]
    res, bs = run(root, proposed[::-1] if order else proposed, seeds=[OWED])
    assert [a.type for a in res.actions] == ["reimburse_expense"] and res.rejected == []
    assert [e.id for e in bs.expenses()] == ["E1"] and bs.expense_total() == 250000
    assert [kind for kind, _ in notes(bs)] == ["expense_payback_dropped"]
    assert "Rp250.000" in notes(bs)[0][1] and "transfer ke Rini" in notes(bs)[0][1]
    assert res.reply.text == "sip"  # nothing failed: the model's line stays


@pytest.mark.parametrize("order", [0, 1])
def test_one_transfer_for_everything_marked_in_the_turn_is_dropped_too(root, order):
    proposed = [repay("E1"), repay("E2"), new_expense(350000, "transfer balik ke Rini")]
    res, bs = run(root, proposed[::-1] if order else proposed, seeds=[OWED, BENSIN])
    assert sorted(a.expense_id for a in res.actions) == ["E1", "E2"] and len(bs.expenses()) == 2
    assert [kind for kind, _ in notes(bs)] == ["expense_payback_dropped"]


def test_another_amount_or_a_mark_that_did_not_happen_drops_nothing(root):
    res, bs = run(root, [repay(), new_expense(45000, "lakban")], seeds=[OWED])
    assert [a.type for a in res.actions] == ["reimburse_expense", "new_expense"] and notes(bs) == []
    # E1 was paid back before this turn: this answer marked nothing, so the purchase is a purchase.
    res, bs = run(root, [repay(), new_expense(250000, "kabel lagi")], seeds=[REPAID])
    assert [a.type for a in res.actions] == ["new_expense"] and len(bs.expenses()) == 2
    # No mark at all in the answer.
    res, bs = run(root, [new_expense(250000, "kabel lagi")], seeds=[OWED])
    assert [a.type for a in res.actions] == ["new_expense"] and notes(bs) == []


# --- the same entry named twice in one answer -----------------------------------------
def test_marking_one_entry_twice_in_one_answer_says_it_once(root):
    res, bs = run(root, [repay(), repay()], seeds=[OWED])
    assert [a.type for a in res.actions] == ["reimburse_expense"]
    assert res.actions.already_reimbursed == [] and res.reply.text == "sip"


def test_two_marks_on_an_entry_nobody_is_owed_for_explain_it_once(root):
    res, bs = run(root, [repay(), repay()], seeds=[{"paid_by": "Joko"}])
    assert res.reply.text == reply_policy.NOT_OWED.format(names="Rp250.000 kabel")
    # Something else that failed is still said.
    res, bs = run(root, [repay(), repay(), repay("E9")], seeds=[{"paid_by": "Joko"}])
    assert res.reply.text.endswith(reply_policy.SOMETHING_FAILED)


# --- undoing a mark after the payer was corrected --------------------------------------
def test_undoing_a_mark_after_a_payer_change_owes_the_new_payer(root):
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "paid_by": "Bayu"},
                         {"type": "update_expense", "expense_id": "E1", "reimbursed": "none"}], seeds=[REPAID])
    e = bs.get_expense("E1")
    assert (e.paid_by, e.reimburse_to, e.reimbursed_at) == ("Bayu", "Bayu", None)
    assert bs.expense_history("E1")[-1]["after"]["reimburse_to"] == "Bayu"
    # Corrected to the finance person: after the undo nobody is owed.
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "paid_by": "Joko"},
                         {"type": "update_expense", "expense_id": "E1", "reimbursed": "none"}], seeds=[REPAID])
    assert (bs.get_expense("E1").reimburse_to, bs.get_expense("E1").reimbursed_at) == (None, None)


def test_an_undo_keeps_what_was_said_about_whose_money_it_was(root):
    undo = {"type": "update_expense", "expense_id": "E1", "reimbursed": "none"}
    res, bs = run(root, [undo], seeds=[REPAID])
    assert (bs.get_expense("E1").reimburse_to, bs.get_expense("E1").reimbursed_at) == ("Rini", None)
    # The finance person paid with his own money ("yes" at the time): still owed to him.
    res, bs = run(root, [undo], seeds=[{"paid_by": "Joko", "reimburse_to": "Joko", "reimbursed_at": PAID_BACK_AT}])
    assert (bs.get_expense("E1").reimburse_to, bs.get_expense("E1").reimbursed_at) == ("Joko", None)
    # Said in the same action: that wins.
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "paid_by": "Bayu"}, {**undo, "reimburse": "no"}],
                  seeds=[REPAID])
    assert (bs.get_expense("E1").reimburse_to, bs.get_expense("E1").reimbursed_at) == (None, None)


# --- the receipt of a typed line says whose money it was ----------------------------------
def test_a_repeat_that_says_whose_money_it_was_teaches_the_entry(root):
    again = new_expense(250000, "kabel", ref="INV-1234", reimburse="yes")
    res, bs = run(root, [again], seeds=[{"paid_by": "Joko", "ref": "INV-1234"}])
    assert bs.get_expense("E1").reimburse_to == "Joko" and len(bs.expenses()) == 1
    assert [e.id for e in res.actions.duplicates] == ["E1"]
    last = bs.expense_history("E1")[-1]
    assert (last["action"], last["before"]["reimburse_to"], last["after"]["reimburse_to"]) == (
        "update_expense", None, "Joko")
    res, bs = run(root, [{**again, "reimburse": "no"}], seeds=[{**OWED, "ref": "INV-1234"}])
    assert bs.get_expense("E1").reimburse_to is None and len(bs.expense_history("E1")) == 2


def test_a_repeat_changes_nothing_about_who_is_owed_otherwise(root):
    again = new_expense(250000, "kabel", ref="INV-1234")
    res, bs = run(root, [again], seeds=[{**OWED, "ref": "INV-1234"}])  # nothing said
    assert bs.get_expense("E1").reimburse_to == "Rini" and len(bs.expense_history("E1")) == 1
    res, bs = run(root, [{**again, "reimburse": "yes"}], seeds=[{**OWED, "ref": "INV-1234"}])  # says what is known
    assert len(bs.expense_history("E1")) == 1
    res, bs = run(root, [{**again, "reimburse": "no"}], seeds=[{**REPAID, "ref": "INV-1234"}])  # paid back: history
    e = bs.get_expense("E1")
    assert (e.reimburse_to, e.reimbursed_at) == ("Rini", PAID_BACK_AT) and len(bs.expense_history("E1")) == 1


# --- the one-off backfill ------------------------------------------------------------------
def old_book(path, business="demo-teknik"):
    """A data file as the version before the feature left it: nobody is owed for anything."""
    store = Store(path)
    bs = store.for_business(business)
    seed(bs)  # E1, Rini
    seed(bs, paid_by="Joko", what="makan")  # E2, the finance person: the business's own money
    seed(bs, paid_by="Bayu", what="freon", status="void")  # E3: cancelled
    seed(bs, paid_by=None, what="parkir")  # E4: nobody known
    store.close()


def start(root, path, **kw):
    return Jarvis(root=root, db_path=path, model=ScriptedClient([]), businesses_dir=kw.pop("businesses_dir", TEKNIK))


def test_entries_from_before_the_feature_learn_who_is_owed_once(root, tmp_path, capsys):
    path = tmp_path / "data" / "jarvis.db"
    old_book(path)
    j = start(root, path)
    bs = j.store.for_business("demo-teknik")
    assert [e.reimburse_to for e in bs.expenses()] == ["Rini", None, None, None]
    last = bs.expense_history("E1")[-1]
    assert (last["action"], last["by"], last["before"]["reimburse_to"], last["after"]["reimburse_to"]) == (
        "backfill_reimburse", "Jarvis", None, "Rini")
    assert len(bs.expense_history("E2")) == 1 and bs.attention() == []
    said = capsys.readouterr().out.strip().splitlines()
    assert len(said) == 1 and " 1 " in said[0] and "Rini" not in said[0] and "250" not in said[0]

    # Afterwards: a deliberate "nobody is owed" stays, on this start and on every later one.
    seed(bs, what="pipa")  # E5: paid by Rini, reimburse_to empty on purpose
    assert backfill_reimburse(j.store, j.registry) is None
    j.store.close()
    j = start(root, path)
    bs = j.store.for_business("demo-teknik")
    assert bs.get_expense("E5").reimburse_to is None and len(bs.expense_history("E1")) == 2
    assert capsys.readouterr().out == ""


def test_a_business_without_the_feature_is_left_exactly_as_it_was(root, tmp_path, capsys):
    path = tmp_path / "data" / "jarvis.db"
    old_book(path, business="alpha")
    before = sqlite3.connect(path).execute("SELECT name FROM sqlite_master ORDER BY name").fetchall()
    j = Jarvis(root=root, db_path=path, model=ScriptedClient([]))  # alpha and beta: no features
    bs = j.store.for_business("alpha")
    assert [e.reimburse_to for e in bs.expenses()] == [None] * 4 and len(bs.expense_history()) == 4
    j.store.close()
    assert sqlite3.connect(path).execute("SELECT name FROM sqlite_master ORDER BY name").fetchall() == before
    assert capsys.readouterr().out == ""


def test_the_backfill_is_remembered_in_the_file_and_an_older_version_still_opens_it(root, tmp_path):
    path = tmp_path / "data" / "jarvis.db"
    old_book(path)
    start(root, path).store.close()
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT business, key FROM done_once").fetchall() == [("demo-teknik", "backfill_reimburse")]
    # What an older version does on opening: its own tables, by name. The extra one is not in its way.
    assert conn.execute("SELECT COUNT(*) FROM expenses WHERE business='demo-teknik'").fetchone() == (4,)
    conn.close()
    Store(path).close()


# --- the words the model is given -------------------------------------------------------------
def test_the_prompt_says_that_ganti_about_a_thing_is_not_a_pay_back():
    from tests.conftest import REPO
    part = (REPO / "prompts" / "parts" / "expense_actions.md").read_text(encoding="utf-8")
    router = (REPO / "prompts" / "parts" / "expense_router.md").read_text(encoding="utf-8")
    rule = next(line for line in part.splitlines() if line.startswith('- "ganti" and "diganti" also mean "replace"'))
    for word in ("kabel", "kamera", "lampu", "adaptor", "never a pay-back", "never an expense by itself",
                 '"uang"', '"reimburse"', '"transfer balik"', '"ganti uangnya"', '"sudah aku ganti uang kabelnya"',
                 "ask one short question", "not addressed, change nothing"):
        assert word in rule, word
    # No example of a pay-back is a sentence that could be about a swapped thing.
    for text in (part, router):
        for line in text.splitlines():
            if "yang kabel sudah aku ganti ya" in line or '"sudah diganti"' in line:
                assert "swapped" in line, line
    assert '"uang kabel sudah aku ganti ya"' in part and '"uang kabel sudah aku ganti ya"' in router


def test_the_prompt_reads_reimburse_to_someone_as_that_person_having_paid():
    from tests.conftest import REPO
    part = (REPO / "prompts" / "parts" / "expense_actions.md").read_text(encoding="utf-8")
    rule = next(line for line in part.splitlines() if "names the payer too" in line)
    for word in ('"beli kabel 150rb, reimburse ke Pak Irwan"', '"ganti ke Fitri ya"', '"uangnya Fitri"',
                 "paid and is owed", '`reimburse` stays ""', "no reimburse_expense"):
        assert word in rule, word
    example = part.split('Agus "beli kabel printer 150rb, reimburse ke Pak Irwan"')[1].split("\n\n")[0]
    assert 'paid_by: "Irwan"' in example and 'reimburse: ""' in example and '"reimburse_expense"' not in example
