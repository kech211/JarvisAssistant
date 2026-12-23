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
