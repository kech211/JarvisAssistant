"""The table in DESIGN.md, row by row."""

from jarvis import reply_policy
from jarvis.types import AppliedAction, Task


def act(kind, name="Antar cat Bu Mega"):
    task = Task(id="T1", name=name, owner=None, asked_by=None, deadline=None, deadline_time=None,
                items=[], notes=[], status="open")
    return AppliedAction(type=kind, task_id="T1", task=task)


def decide(mentioned, applied=(), kind="none", text="", rejected=(), cap=600):
    return reply_policy.apply(mentioned=mentioned, applied=list(applied), rejected=list(rejected),
                              proposed={"kind": kind, "text": text}, max_chars=cap)


def test_mentioned_always_gets_text():
    r = decide(True, kind="answer", text="ada 2 nih Ko")
    assert (r.kind, r.text, r.reaction) == ("answer", "ada 2 nih Ko", None)


def test_mentioned_without_model_text_gets_fallback():
    saved = decide(True, [act("new_task")])
    assert saved.kind == "ack" and saved.text and "Antar cat Bu Mega" in saved.text
    nothing = decide(True, kind="none")
    assert nothing.kind == "answer" and nothing.text


def test_unmentioned_new_or_update_is_a_silent_reaction():
    for kind in ("new_task", "update_task"):
        r = decide(False, [act(kind)], kind="ack", text="aku catat ya")
        assert (r.kind, r.text, r.reaction) == ("none", "", "📝")


def test_unmentioned_close_cancel_reopen_gets_the_ack():
    for kind in ("done_task", "cancel_task", "reopen_task"):
        r = decide(False, [act(kind)], kind="ack", text="sip, aku tandai selesai")
        assert (r.kind, r.text) == ("ack", "sip, aku tandai selesai")
    mixed = decide(False, [act("done_task"), act("new_task")], kind="ack", text="beres, yang baru aku catat")
    assert mixed.kind == "ack"


def test_unmentioned_close_without_model_text_gets_fallback_ack():
    r = decide(False, [act("done_task")])
    assert r.kind == "ack" and "Antar cat Bu Mega" in r.text


def test_unmentioned_question_is_allowed():
    r = decide(False, kind="question", text="yang mana nih Kak, A atau B?")
    assert (r.kind, r.text) == ("question", "yang mana nih Kak, A atau B?")


def test_unmentioned_answer_or_ack_without_actions_is_suppressed():
    for kind in ("answer", "ack"):
        r = decide(False, kind=kind, text="wah mantap!")
        assert (r.kind, r.text, r.reaction) == ("none", "", None)


def test_long_reply_is_cut_at_the_cap():
    r = decide(True, kind="answer", text="a" * 900, cap=600)
    assert len(r.text) == 600


def test_unknown_kind_is_treated_as_answer_when_mentioned():
    assert decide(True, kind="shout", text="hai").kind == "answer"


def test_reply_does_not_claim_success_when_actions_were_rejected():
    r = decide(True, kind="ack", text="sip udah aku catat", rejected=[{"type": "new_task", "reason": "bad date"}])
    assert r.text != "sip udah aku catat" and r.text
    quiet = decide(False, [act("new_task")], kind="ack", text="x", rejected=[{"reason": "y"}])
    assert quiet.text == "" and quiet.reaction == "📝"


def test_a_question_is_kept_even_when_an_action_was_rejected():
    for mentioned in (True, False):
        r = decide(mentioned, kind="question", text="yang mana, A atau B?", rejected=[{"reason": "no task T9"}])
        assert (r.kind, r.text) == ("question", "yang mana, A atau B?")
    with_saved = decide(False, [act("new_task")], kind="question", text="buat kapan Kak?", rejected=[{"reason": "y"}])
    assert (with_saved.kind, with_saved.reaction) == ("question", "📝")


def test_mentioned_and_rejected_still_gets_the_honest_fallback():
    r = decide(True, [act("new_task")], kind="ack", text="sip semua beres", rejected=[{"reason": "bad date"}])
    assert r.kind == "answer" and "Antar cat Bu Mega" in r.text and reply_policy.SOMETHING_FAILED in r.text


def test_an_answer_of_the_sop_expert_or_researcher_survives_a_rejected_save():
    bad = [{"type": "new_task", "reason": "bad date"}]
    for kind in ("answer", "ack"):
        r = reply_policy.apply(mentioned=True, applied=[], rejected=bad, max_chars=600, keep_answer=True,
                               proposed={"kind": kind, "text": "retur bisa 14 hari Mbak, aku catat ya"})
        assert r.kind == "answer" and r.text == "retur bisa 14 hari Mbak, aku catat ya\n" + reply_policy.SAVE_FAILED
    # The Assistant's line is still not trusted, and with no answer there is nothing to keep.
    assert "14 hari" not in decide(True, kind="ack", text="retur 14 hari, aku catat", rejected=bad).text
    empty = reply_policy.apply(mentioned=True, applied=[], rejected=bad, max_chars=600, keep_answer=True,
                               proposed={"kind": "none", "text": ""})
    assert empty.text == reply_policy.SOMETHING_FAILED
    # A long answer is cut so that the line about the save still fits.
    long = reply_policy.apply(mentioned=True, applied=[], rejected=bad, max_chars=100, keep_answer=True,
                              proposed={"kind": "answer", "text": "a" * 500})
    assert len(long.text) == 100 and long.text.endswith(reply_policy.SAVE_FAILED)


# --- expenses -----------------------------------------------------------------
def spent(kind="new_expense", amount=45000, what="lakban"):
    from jarvis.types import Expense
    return AppliedAction(type=kind, expense_id="E1", expense=Expense(id="E1", spent_on="2027-01-05", amount=amount,
                                                                    what=what))


def test_unmentioned_expense_actions_are_a_silent_receipt_reaction():
    for kind in ("new_expense", "update_expense", "void_expense"):
        r = decide(False, [spent(kind)], kind="ack", text="Dicatat ya")
        assert (r.kind, r.text, r.reaction) == ("none", "", "🧾")
    several = decide(False, [spent(), spent(amount=30000, what="baut")])
    assert (several.kind, several.reaction) == ("none", "🧾")


def test_unmentioned_task_saved_next_to_an_expense_keeps_the_task_reaction():
    r = decide(False, [act("new_task"), spent()])
    assert (r.kind, r.text, r.reaction) == ("none", "", "📝")


def test_unmentioned_expense_with_a_closed_task_gets_the_closing_line():
    r = decide(False, [act("done_task"), spent()], kind="ack", text="sip, beli cat beres")
    assert (r.kind, r.text, r.reaction) == ("ack", "sip, beli cat beres", None)
    fallback = decide(False, [act("done_task"), spent()])
    assert "Antar cat Bu Mega" in fallback.text and "Rp45.000 lakban" in fallback.text


def test_mentioned_expense_gets_the_models_line_or_a_fallback_with_the_amount():
    said = decide(True, [spent(amount=701000, what="tiket kapal")], kind="ack", text="Dicatat ya Ko, Rp701.000 tiket kapal 🧾")
    assert (said.kind, said.text, said.reaction) == ("ack", "Dicatat ya Ko, Rp701.000 tiket kapal 🧾", None)
    assert decide(True, [spent(amount=701000, what="tiket kapal")]).text == "Oke, aku catat pengeluaran: Rp701.000 tiket kapal"
    assert decide(True, [spent("update_expense", 275000, "kabel")]).text == "Oke, aku ubah pengeluaran: Rp275.000 kabel"
    assert decide(True, [spent("void_expense", 50000, "bensin")]).text == "Oke, aku batalkan pengeluaran: Rp50.000 bensin"


def test_unmentioned_question_about_an_ambiguous_expense_is_allowed():
    r = decide(False, kind="question", text="yang bensin atau yang kabel, Kak?")
    assert (r.kind, r.reaction) == ("question", None)


def test_a_rejected_expense_next_to_a_saved_one_says_only_what_happened():
    r = decide(True, [spent()], kind="ack", text="dua-duanya dicatat", rejected=[{"type": "new_expense", "reason": "x"}])
    assert r.text.startswith("Oke, aku catat pengeluaran: Rp45.000 lakban.") and "belum berhasil" in r.text
    quiet = decide(False, [spent()], kind="ack", text="dicatat", rejected=[{"type": "new_expense", "reason": "x"}])
    assert (quiet.kind, quiet.text, quiet.reaction) == ("none", "", "🧾")
