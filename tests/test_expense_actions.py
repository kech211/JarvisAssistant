"""Every check fixed code makes on an expense action the model proposes.
The business is demo-teknik (invented; expenses on; time zone +08:00, so
the test clock of 10.00 WIB on 5 January 2027 is 11.00 there)."""

import pytest

from tests.conftest import TEKNIK_GROUP, make, make_teknik, msg, new_expense, new_task, reply, teknik_msg


def run(root, actions, seed=(), text="@Jarvis catat ya", minute=0, **more):
    """One mentioned message (so no router call) answered with `actions`."""
    j, _ = make_teknik(root, [reply(actions, "ack", "sip")])
    bs = j.store.for_business("demo-teknik")
    for action in seed:
        _seed(bs, **action)
    return j.handle(teknik_msg(text, mentions_jarvis=True, minute=minute, **more)), bs


def _seed(bs, **fields):
    from jarvis.types import Expense
    fields = {"spent_on": "2027-01-05", "amount": 250000, "what": "kabel", **fields}
    return bs.create_expense(Expense(id="", **fields), by="Rini", at="2027-01-05T09:00:00+08:00",
                             source_message_id=None)


def notes(bs):
    return [(a["kind"], a["detail"]) for a in bs.attention()]


# --- new_expense ---------------------------------------------------------------
def test_a_new_expense_is_stored_with_sensible_defaults(root):
    res, bs = run(root, [new_expense(701000, "  tiket   kapal ", category="Transport", method="Transfer",
                                     paid_to="Pelni", ref="REF123", note="pp")])
    e = bs.expenses()[0]
    assert (e.id, e.amount, e.what, e.spent_on, e.status) == ("E1", 701000, "tiket kapal", "2027-01-05", "ok")
    assert (e.category, e.method, e.paid_to, e.ref, e.note) == ("transport", "transfer", "Pelni", "REF123", "pp")
    # Nobody was named: the person whose message it comes from paid, and recorded it.
    assert (e.paid_by, e.recorded_by, e.source_message_ids, e.group_id) == ("Rini", "Rini", ["m1"], TEKNIK_GROUP)
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "saved as E1"
    done = res.actions[0]
    assert (done.type, done.expense_id, done.expense.amount, done.task, done.task_id) == (
        "new_expense", "E1", 701000, None, None)
    assert res.rejected == [] and bs.attention() == [] and bs.tasks() == []


def test_the_day_is_the_local_day_of_the_business_not_of_the_server(root):
    # 23.30 WIB on the 5th is already 00.30 on the 6th in the business's own time zone.
    _, bs = run(root, [new_expense()], minute=13 * 60 + 30)
    assert bs.expenses()[0].spent_on == "2027-01-06"


@pytest.mark.parametrize("amount", [True, False, "250000", "250rb", 0, -5000, 1.5, 10_000_000_001, None,
                                    float("nan"), float("inf"), [250000], {"rp": 1}])
def test_an_amount_that_is_not_a_whole_positive_number_is_rejected(root, amount):
    res, bs = run(root, [new_expense(amount)])
    assert bs.expenses() == [] and len(res.rejected) == 1 and "amount" in res.rejected[0]["reason"]
    assert notes(bs)[0][0] == "rejected_action" and notes(bs)[0][1].startswith("new_expense: ")


@pytest.mark.parametrize("amount, stored", [(1, 1), (250000.0, 250000), (10_000_000_000, 10_000_000_000)])
def test_whole_amounts_up_to_ten_billion_are_accepted(root, amount, stored):
    res, bs = run(root, [new_expense(amount)])
    assert res.rejected == [] and bs.expenses()[0].amount == stored and type(bs.expenses()[0].amount) is int


@pytest.mark.parametrize("day, ok", [("2027-01-06", True), ("2027-01-07", False), ("2027-01-04", True),
                                     ("2026-01-04", True), ("2026-01-03", False), ("2027-02-30", False),
                                     ("kemarin", False), ("05-01-2027", False), (20270105, False)])
def test_the_day_must_be_real_at_most_tomorrow_and_at_most_366_days_back(root, day, ok):
    res, bs = run(root, [new_expense(spent_on=day)])
    assert (len(bs.expenses()) == 1) is ok and (res.rejected == []) is ok
    if ok:
        assert bs.expenses()[0].spent_on == day
    else:
        assert "spent_on" in res.rejected[0]["reason"]


def test_what_is_needed_and_must_be_text(root):
    res, bs = run(root, [new_expense(what="  "), new_expense(what=None), new_expense(what=5)])
    assert bs.expenses() == [] and len(res.rejected) == 3


def test_paid_by_resolves_nicknames_and_a_non_member_falls_back_to_the_sender_with_a_note(root):
    res, bs = run(root, [new_expense(paid_by="pak bayu"), new_expense(50000, "bensin", paid_by="Pak Lurah")])
    assert [(e.what, e.paid_by) for e in bs.expenses()] == [("kabel", "Bayu"), ("bensin", "Rini")]
    assert res.rejected == [] and [n[0] for n in notes(bs)] == ["expense_payer_unknown"]
    assert "Pak Lurah" in notes(bs)[0][1]


def test_paid_by_falls_back_to_the_sender_of_the_first_source_message(root):
    j, _ = make_teknik(root, [{"route": "assistant", "reason": ""},
                              reply([new_expense(source_message_ids=["m1", "ghost"])])])
    j.store_only(teknik_msg("beli kabel 250rb", sender="sim:bayu", mid="m1"))
    j.handle(teknik_msg("tadi pake uang kas ya", sender="sim:rini", mid="m2", minute=1))
    bs = j.store.for_business("demo-teknik")
    e = bs.expenses()[0]
    # Only messages that exist in the group count as sources; who typed the trigger recorded it.
    assert (e.paid_by, e.recorded_by, e.source_message_ids) == ("Bayu", "Rini", ["m1"])
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "saved as E1"
    assert bs.message(TEKNIK_GROUP, "m2")["handled_note"] is None


def test_a_receipt_reference_already_recorded_is_ignored_not_saved_twice(root):
    # The same reference AND the same amount; what the model calls it does not matter.
    res, bs = run(root, [new_expense(250000, "tiket", ref="trx-991 ")], seed=[{"ref": "TRX-991"}])
    assert len(bs.expenses()) == 1 and res.actions == [] and res.rejected == [] and bs.attention() == []


def test_the_reference_of_a_voided_expense_can_be_recorded_again(root):
    res, bs = run(root, [new_expense(701000, "tiket", ref="TRX-991")], seed=[{"ref": "TRX-991", "status": "void"}])
    assert [e.status for e in bs.expenses()] == ["void", "ok"] and len(res.actions) == 1


def test_one_message_may_hold_several_expenses_but_not_the_same_one_twice(root):
    res, bs = run(root, [new_expense(120000, "pipa"), new_expense(45000, "Lakban"), new_expense(30000, "baut"),
                         new_expense(45000, "lakban "), new_expense(45000, "lakban", note="lagi")])
    assert [(e.id, e.amount, e.what) for e in bs.expenses()] == [("E1", 120000, "pipa"), ("E2", 45000, "Lakban"),
                                                                 ("E3", 30000, "baut")]
    assert len(res.actions) == 3 and res.rejected == [] and bs.attention() == []
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "saved as E1; saved as E2; saved as E3"
    assert bs.expense_total() == 195000


def test_the_same_amount_and_thing_from_another_message_is_a_new_expense(root):
    j, _ = make_teknik(root, [reply([new_expense(50000, "bensin")]), reply([new_expense(50000, "bensin")])])
    j.handle(teknik_msg("@Jarvis bensin 50rb", mentions_jarvis=True, mid="m1"))
    j.handle(teknik_msg("@Jarvis bensin 50rb lagi", mentions_jarvis=True, mid="m2", minute=5))
    assert len(j.store.for_business("demo-teknik").expenses()) == 2


def test_account_and_card_numbers_never_reach_a_stored_field(root):
    _, bs = run(root, [new_expense(what="transfer ke 1234567890123", paid_to="Toko Jaya 0812 3456 7890",
                                   note="rek 9876-5432-1098 a.n. toko, tgl 2027-01-05", ref="20270105112233")])
    e = bs.expenses()[0]
    for text in (e.what, e.paid_to, e.note):
        assert not any(run in text for run in ("1234567890123", "3456", "9876", "5432"))
    assert "2027-01-05" in e.note  # a date is not an account number
    assert e.ref == "20270105112233"  # the reference is what it is: it is how a duplicate is seen


def test_a_task_and_an_expense_can_come_from_one_reply(root):
    res, bs = run(root, [new_task("Pasang unit di ruko"), new_expense()])
    assert [a.type for a in res.actions] == ["new_task", "new_expense"]
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "saved as T1; saved as E1"


# --- update_expense --------------------------------------------------------------
def test_an_update_changes_only_what_is_given(root):
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "amount": 275000}],
                  seed=[{"category": "bahan", "paid_by": "Rini"}])
    e = bs.get_expense("E1")
    assert (e.amount, e.what, e.category, e.paid_by, e.spent_on) == (275000, "kabel", "bahan", "Rini", "2027-01-05")
    assert res.actions[0].changes == {"amount": 275000} and res.actions[0].expense.amount == 275000
    line = bs.expense_history("E1")[-1]
    assert (line["action"], line["before"]["amount"], line["after"]["amount"], line["by"], line["source_message_id"]) \
        == ("update_expense", 250000, 275000, "Rini", "m1")
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "updated E1"


def test_none_clears_an_optional_field_and_the_nested_shape_works_too(root):
    seed = [{"category": "bahan", "paid_by": "Rini", "paid_to": "Toko A", "method": "tunai", "ref": "R1", "note": "x"}]
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "category": "none", "paid_by": "NONE",
                          "paid_to": "-", "method": "clear", "ref": "null", "note": "none"}], seed=seed)
    e = bs.get_expense("E1")
    assert (e.category, e.paid_by, e.paid_to, e.method, e.ref, e.note) == (None,) * 6 and res.rejected == []
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1",
                          "changes": {"what": "kabel NYM", "spent_on": "2027-01-04", "paid_by": "jok"}}], seed=seed)
    e = bs.get_expense("E1")
    assert (e.what, e.spent_on, e.paid_by, e.category) == ("kabel NYM", "2027-01-04", "Joko", "bahan")


@pytest.mark.parametrize("change, word", [({"amount": "275rb"}, "amount"), ({"amount": -1}, "amount"),
                                          ({"spent_on": "2027-03-01"}, "spent_on"),
                                          ({"spent_on": "none"}, "spent_on"), ({"ref": "R-200"}, "E2")])
def test_an_update_is_checked_like_a_new_expense(root, change, word):
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", **change}],
                  seed=[{}, {"ref": "R-200", "what": "bensin"}])
    assert word in res.rejected[0]["reason"] and len(bs.expense_history("E1")) == 1
    assert bs.get_expense("E1").amount == 250000


def test_updating_an_unknown_or_a_void_expense_is_rejected(root):
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E7", "amount": 1},
                         {"type": "update_expense", "expense_id": "E1", "amount": 1},
                         {"type": "update_expense", "amount": 1}, {"type": "void_expense", "expense_id": "T1"}],
                  seed=[{"status": "void"}])
    assert len(res.rejected) == 4 and "void" in res.rejected[1]["reason"] and bs.get_expense("E1").amount == 250000
    assert [kind for kind, _ in notes(bs)] == ["rejected_action"] * 4


def test_an_update_that_changes_nothing_is_ignored(root):
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "amount": 250000, "what": "kabel"},
                         {"type": "update_expense", "expense_id": "E1"}], seed=[{}])
    assert res.actions == [] and res.rejected == [] and bs.attention() == [] and len(bs.expense_history()) == 1


# --- void_expense ----------------------------------------------------------------
def test_void_keeps_the_row_and_voiding_twice_is_ignored(root):
    res, bs = run(root, [{"type": "void_expense", "expense_id": "E1"}, {"type": "void_expense", "expense_id": "E1"}],
                  seed=[{}])
    assert bs.get_expense("E1").status == "void" and bs.expense_total() == 0
    assert [a.type for a in res.actions] == ["void_expense"] and res.rejected == [] and bs.attention() == []
    assert bs.expense_history("E1")[-1]["action"] == "void_expense"
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "voided E1"


# --- the feature switch ---------------------------------------------------------
@pytest.mark.parametrize("action", [new_expense(), {"type": "update_expense", "expense_id": "E1", "amount": 1},
                                    {"type": "void_expense", "expense_id": "E1"}])
def test_a_business_without_the_feature_never_gets_an_expense(root, action):
    j, _ = make(root, [reply([action, new_task("Antar cat")], "ack", "sip")])
    res = j.handle(msg("@Jarvis catat", mentions_jarvis=True))
    bs = j.store.for_business("alpha")
    assert bs.expenses() == [] and bs.expense_history() == []
    assert "not switched on" in res.rejected[0]["reason"] and notes(bs)[0][0] == "rejected_action"
    assert [t.name for t in bs.tasks()] == ["Antar cat"]  # the rest of the reply still goes through
