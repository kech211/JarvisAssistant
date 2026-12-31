"""The review findings on the expense book, each as it would show in a group.
The business is demo-teknik (invented; Assistant only; expenses on)."""

import pytest

from jarvis import reply_policy
from jarvis.types import AppliedAction, Expense
from tests.conftest import TEKNIK_GROUP, make_teknik, new_expense, new_task, reply, teknik_msg

HAND_OVER = {"route": "assistant", "reason": "money spent"}


def book(j):
    return j.store.for_business("demo-teknik")


def seed(bs, **fields):
    fields = {"spent_on": "2027-01-05", "amount": 250000, "what": "kabel", "paid_by": "Rini", **fields}
    return bs.create_expense(Expense(id="", **fields), by="Rini", at="2027-01-05T09:00:00+08:00",
                             source_message_id=None)


def run(root, actions, seeds=(), text="@Jarvis catat ya", said="Dicatat ya Kak 🧾", mentioned=True, **more):
    replies = [reply(actions, "ack", said)] if mentioned else [HAND_OVER, reply(actions, "ack", said)]
    j, _ = make_teknik(root, replies)
    bs = book(j)
    for fields in seeds:
        seed(bs, **fields)
    return j.handle(teknik_msg(text, mentions_jarvis=mentioned, **more)), bs


def notes(bs):
    return [(a["kind"], a["detail"]) for a in bs.attention()]


def sent(bs):
    return [(o["kind"], o["text"]) for o in bs.outbox()]


# --- 1. the same reference -------------------------------------------------------
def test_the_same_reference_with_another_amount_is_recorded_and_the_owner_is_told(root):
    res, bs = run(root, [new_expense(701000, "tiket kapal", ref="trx-991")], seeds=[{"ref": "TRX-991"}])
    assert [(e.id, e.amount, e.ref) for e in bs.expenses()] == [("E1", 250000, "TRX-991"), ("E2", 701000, "trx-991")]
    assert [a.expense_id for a in res.actions] == ["E2"] and res.rejected == []
    (kind, detail), = notes(bs)
    assert kind == "expense_same_ref" and "E1" in detail and "E2" in detail
    assert "Rp250.000" in detail and "Rp701.000" in detail and "referensi" in detail
    assert sent(bs) == [("text", "Dicatat ya Kak 🧾")]


def test_the_same_reference_and_amount_is_not_recorded_and_jarvis_does_not_say_it_was(root):
    res, bs = run(root, [new_expense(250000, "kabel NYM", ref="trx-991")], seeds=[{"ref": "TRX-991"}])
    assert len(bs.expenses()) == 1 and res.actions == [] and res.rejected == [] and bs.attention() == []
    (kind, text), = sent(bs)
    assert kind == "text" and "Dicatat" not in text
    assert "sudah tercatat" in text.lower() and "Rp250.000 kabel" in text and "\n" not in text
    assert res.reply.text == text


def test_one_new_and_one_already_recorded_are_told_apart_in_the_reply(root):
    res, bs = run(root, [new_expense(45000, "lakban"), new_expense(250000, "kabel", ref="TRX-991")],
                  seeds=[{"ref": "TRX-991"}])
    assert [e.what for e in bs.expenses()] == ["kabel", "lakban"]
    assert res.reply.text == "Oke, aku catat pengeluaran: Rp45.000 lakban. Sudah tercatat sebelumnya: Rp250.000 kabel."


def test_a_question_next_to_a_duplicate_is_kept_because_it_claims_nothing(root):
    j, _ = make_teknik(root, [reply([new_expense(250000, "kabel", ref="TRX-991")], "question", "yang mana ya Kak?")])
    seed(book(j), ref="TRX-991")
    assert j.handle(teknik_msg("@Jarvis ini", mentions_jarvis=True)).reply.text == "yang mana ya Kak?"


def test_a_duplicate_nobody_addressed_to_jarvis_stays_silent(root):
    res, bs = run(root, [new_expense(250000, "kabel", ref="TRX-991")], seeds=[{"ref": "TRX-991"}], mentioned=False)
    assert sent(bs) == [] and (res.reply.kind, res.reply.reaction) == ("none", None)


@pytest.mark.parametrize("ref", ["12", "a-1", "8841…", "…", "---"])
def test_a_reference_too_short_or_masked_counts_as_none(root, ref):
    res, bs = run(root, [new_expense(701000, "tiket", ref=ref)], seeds=[{"ref": ref, "amount": 701000}])
    assert [e.ref for e in bs.expenses()] == [ref, None] and len(res.actions) == 1 and bs.attention() == []


def test_a_useless_reference_in_an_update_changes_nothing(root):
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "ref": "12", "amount": 275000}],
                  seeds=[{"ref": "TRX-991"}])
    assert (bs.get_expense("E1").ref, bs.get_expense("E1").amount) == ("TRX-991", 275000)


# --- 2. a payer who is not a member ----------------------------------------------
def test_a_payer_who_is_not_a_member_keeps_the_expense_under_the_sender(root):
    res, bs = run(root, [new_expense(50000, "bensin", paid_by="Pak Lurah")])
    e, = bs.expenses()
    assert (e.amount, e.what, e.paid_by) == (50000, "bensin", "Rini") and res.rejected == []
    (kind, detail), = notes(bs)
    assert kind == "expense_payer_unknown" and "E1" in detail and "Pak Lurah" in detail and "Rini" in detail


def test_a_number_in_the_payer_never_reaches_the_note(root):
    _, bs = run(root, [new_expense(50000, "bensin", paid_by="Budi 0812-3456-7890")])
    (_, detail), = notes(bs)
    assert "3456" not in detail and "Budi …" in detail


def test_an_update_with_an_unknown_payer_applies_the_rest_and_keeps_the_payer(root):
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "paid_by": "Pak Lurah", "amount": 275000}],
                  seeds=[{}])
    e = bs.get_expense("E1")
    assert (e.amount, e.paid_by) == (275000, "Rini") and res.rejected == []
    assert res.actions[0].changes == {"amount": 275000}
    (kind, detail), = notes(bs)
    assert kind == "expense_payer_unknown" and "E1" in detail and "Pak Lurah" in detail


def test_an_update_that_only_names_an_unknown_payer_changes_nothing_and_is_noted(root):
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "paid_by": "Pak Lurah"}], seeds=[{}])
    assert res.actions == [] and res.rejected == [] and bs.get_expense("E1").paid_by == "Rini"
    assert [k for k, _ in notes(bs)] == ["expense_payer_unknown"] and len(bs.expense_history("E1")) == 1


# --- 3. a typed line and its receipt photo, in two turns --------------------------
def two_turns(root, second, said="Dicatat ya Kak 🧾", mentioned=False):
    replies = [HAND_OVER, reply([new_expense(250000, "kabel")])]
    replies += [reply([second], "ack", said)] if mentioned else [HAND_OVER, reply([second], "ack", said)]
    j, _ = make_teknik(root, replies)
    j.handle(teknik_msg("beli kabel 250rb", mid="m1"))
    res = j.handle(teknik_msg("@Jarvis ini buktinya" if mentioned else "", mid="m2", minute=3, kind="photo",
                              mentions_jarvis=mentioned,
                              image_shows="bukti transfer BCA, Rp250.000, ke Toko Sinar, ref 884120077"))
    return res, book(j)


def test_the_receipt_of_a_typed_expense_is_not_counted_twice_and_fills_in_what_was_missing(root):
    receipt = new_expense(250000, "bayar Toko Sinar", paid_to="Toko Sinar", method="Transfer", ref="884120077",
                          source_message_ids=["m1", "m2"])
    res, bs = two_turns(root, receipt)
    e, = bs.expenses()
    assert (e.id, e.amount, e.what, e.paid_to, e.method, e.ref) == ("E1", 250000, "kabel", "Toko Sinar", "transfer",
                                                                   "884120077")
    assert bs.expense_total() == 250000 and res.rejected == [] and bs.attention() == []
    assert [h["action"] for h in bs.expense_history("E1")] == ["new_expense", "update_expense"]
    done, = res.actions
    assert (done.type, done.expense_id, done.changes) == (
        "update_expense", "E1", {"paid_to": "Toko Sinar", "method": "transfer", "ref": "884120077"})
    assert res.reply.reaction == "🧾" and bs.message(TEKNIK_GROUP, "m2")["handled_note"] == "updated E1"


def test_what_is_already_on_the_entry_is_not_overwritten_and_nothing_new_means_nothing_done(root):
    res, bs = two_turns(root, new_expense(250000, "kabel listrik", source_message_ids=["m2", "m1"]))
    assert len(bs.expenses()) == 1 and res.actions == [] and res.reply.reaction is None
    assert len(bs.expense_history("E1")) == 1


def test_asked_about_the_receipt_jarvis_says_it_was_already_recorded(root):
    receipt = new_expense(250000, "bayar Toko Sinar", ref="884120077", source_message_ids=["m1", "m2"])
    res, bs = two_turns(root, receipt, mentioned=True)
    assert res.reply.text == "Sudah tercatat sebelumnya: Rp250.000 kabel." and bs.expense_total() == 250000


def test_a_different_amount_from_the_same_message_is_still_a_new_expense(root):
    res, bs = two_turns(root, new_expense(275000, "kabel", source_message_ids=["m1", "m2"]))
    assert [e.amount for e in bs.expenses()] == [250000, 275000]


def test_in_one_answer_two_things_at_the_same_price_are_both_recorded(root):
    res, bs = run(root, [new_expense(45000, "lakban"), new_expense(45000, "isolasi"), new_expense(45000, "Lakban ")])
    assert [e.what for e in bs.expenses()] == ["lakban", "isolasi"]
    # The repeat inside one answer is dropped quietly: the first one WAS recorded just now.
    assert res.reply.text == "Dicatat ya Kak 🧾"


# --- 4. what the model wrote never reaches a note with a long number ---------------
@pytest.mark.parametrize("action", [
    new_expense("0812-3456-7890"), new_expense(81234567890123),
    {"type": "update_expense", "expense_id": "E1", "ref": "1234567890"},
    new_expense(spent_on="081234567890"),
])
def test_a_rejection_note_carries_no_account_or_phone_number(root, action):
    res, bs = run(root, [action], seeds=[{}, {"ref": "1234567890", "amount": 250000}])
    assert len(res.rejected) == 1
    (kind, detail), = notes(bs)
    assert kind == "rejected_action" and "…" in detail and "3456" not in detail and "4567" not in detail


# --- 7. small things --------------------------------------------------------------
def test_none_as_the_new_what_is_ignored_not_stored(root):
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "what": "none", "amount": 275000}],
                  seeds=[{}])
    assert (bs.get_expense("E1").what, bs.get_expense("E1").amount) == ("kabel", 275000)
    res, bs = run(root, [{"type": "update_expense", "expense_id": "E1", "what": " None "}], seeds=[{}])
    assert bs.get_expense("E1").what == "kabel" and res.actions == []


# --- the policy on its own ---------------------------------------------------------
def _expense(**fields):
    return Expense(**{"id": "E1", "spent_on": "2027-01-05", "amount": 45000, "what": "lakban", **fields})


def test_the_policy_names_the_existing_entry_instead_of_the_models_line():
    r = reply_policy.apply(mentioned=True, applied=[], rejected=[], proposed={"kind": "ack", "text": "Dicatat ya"},
                           max_chars=600, duplicates=[_expense()])
    assert (r.kind, r.text) == ("answer", "Sudah tercatat sebelumnya: Rp45.000 lakban.")
    # Without a duplicate nothing changes.
    r = reply_policy.apply(mentioned=True, applied=[], rejected=[], proposed={"kind": "ack", "text": "Dicatat ya"},
                           max_chars=600)
    assert r.text == "Dicatat ya"


# --- 6. never a question about money to people who did not speak to Jarvis ----------
def test_a_question_about_an_expense_nobody_addressed_to_jarvis_is_dropped(root):
    j, _ = make_teknik(root, [HAND_OVER, reply([new_expense(25000, "baut")], "question", "25 ribu ya, Kak?")])
    res = j.handle(teknik_msg("beli baut 25"))
    assert (res.reply.kind, res.reply.text, res.reply.reaction) == ("none", "", "🧾")
    assert sent(book(j)) == [("reaction", "🧾")]


def test_a_question_next_to_a_refused_or_an_empty_expense_change_is_dropped_too(root):
    for action in ({"type": "update_expense", "expense_id": "E9", "amount": 1000},  # rejected: no such entry
                   {"type": "update_expense", "expense_id": "E1", "amount": 250000}):  # ignored: changes nothing
        j, _ = make_teknik(root, [HAND_OVER, reply([action], "question", "yang mana ya?")])
        seed(book(j))
        res = j.handle(teknik_msg("eh salah"))
        assert (res.status, res.reply.kind, res.reply.text) == ("handled", "none", "") and sent(book(j)) == []


def test_addressed_the_question_about_an_expense_is_asked(root):
    j, _ = make_teknik(root, [reply([], "question", "25 ribu ya, Kak?")])
    assert j.handle(teknik_msg("@Jarvis beli baut 25", mentions_jarvis=True)).reply.text == "25 ribu ya, Kak?"


def test_questions_about_tasks_are_asked_as_before_also_in_a_business_with_an_expense_book(root):
    # A task saved next to it, or no action at all: the task rules decide, and they allow one question.
    for n, actions in enumerate(([new_task("Beli pipa")], [], [new_task("Beli pipa"), new_expense(25000, "baut")])):
        j, _ = make_teknik(root, [HAND_OVER, reply(actions, "question", "yang undangan atau kartu nama?")])
        res = j.handle(teknik_msg("kelar ya pak"))
        assert (res.reply.kind, res.reply.text) == ("question", "yang undangan atau kartu nama?"), n


def test_the_policy_drops_the_question_only_when_told_the_answer_was_about_expenses_only():
    done = AppliedAction(type="new_expense", expense_id="E1", expense=_expense())
    ask = {"kind": "question", "text": "25 ribu ya?"}
    r = reply_policy.apply(mentioned=False, applied=[done], rejected=[], proposed=ask, max_chars=600,
                           expense_only=True)
    assert (r.kind, r.text, r.reaction) == ("none", "", "🧾")
    # A plain list, as every caller passed it before: exactly the old behaviour.
    r = reply_policy.apply(mentioned=False, applied=[done], rejected=[], proposed=ask, max_chars=600)
    assert (r.kind, r.text, r.reaction) == ("question", "25 ribu ya?", "🧾")
    r = reply_policy.apply(mentioned=True, applied=[done], rejected=[], proposed=ask, max_chars=600,
                           expense_only=True)
    assert (r.kind, r.text) == ("question", "25 ribu ya?")


def test_the_expense_rules_come_after_what_you_return_and_say_when_to_stay_silent(root):
    j, client = make_teknik(root, [HAND_OVER, reply()])
    j.handle(teknik_msg("beli kabel 250rb"))
    system = client.calls[1]["system"]
    assert system.index("## What you return") < system.index("## Expenses") < system.index("## Examples")
    assert "{{" not in system
    for taught in ("Addressed: ask one short question naming them", "Not addressed: change nothing and say nothing",
                   "uang masuk", "is that member's report",
                   "Not addressed: kind \"none\", empty text, whatever you did"):
        assert taught in system, taught
    # Nowhere may the expense part ask for a question without saying "addressed".
    part = system[system.index("## Expenses"):system.index("## Examples")]
    for line in part.splitlines():
        if "question" in line:
            assert "ddressed" in line, line


def test_one_expense_is_not_called_expenses(root):
    j, client = make_teknik(root, [reply()])
    seed(book(j))
    j.handle(teknik_msg("@Jarvis hai", mentions_jarvis=True))
    assert "so far: Rp250.000 in 1 expense.\n" in client.calls[0]["user"]
