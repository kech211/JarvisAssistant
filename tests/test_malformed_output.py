"""Whatever the model sends back, a message is either applied in full or not
at all, and handle() never raises."""

import logging

import pytest

from jarvis import reply_policy
from jarvis.store import BusinessStore, Store
from jarvis.types import Task
from tests.conftest import make, msg, new_task, reply

SEED = dict(id="T1", name="Antar cat", items=[{"name": "Cat", "qty": 1, "unit": "pail"}])


def update(**changes):
    return {"type": "update_task", "task_id": "T1", "changes": changes}


BAD_ACTIONS = [
    {"type": ["new_task"], "name": "x"},
    {"type": {"a": 1}, "task_id": "T1"},
    {"type": "done_task", "task_id": ["T1"]},
    new_task(["Beli"]),
    new_task("x", owner={"name": "Adi"}),
    new_task("x", deadline=20270106),
    new_task("x", source_message_ids="m1"),
    new_task("x", source_message_ids=7),
    new_task("x", items="gula"),
    new_task("x", items={"name": "gula"}),
    new_task("x", items=[5]),
    new_task("x", items=[{"name": ["gula"], "qty": 1, "unit": "kg"}]),
    new_task("x", items=[{"name": "gula", "qty": 1, "unit": 5}]),
    new_task("x", certainty=["sure"]),
    update(remove_items="Cat"),
    update(remove_items=[5]),
    update(add_items="gula"),
    update(note=["macet"]),
    update(name=5),
    update(owner=["Adi"]),
    {"type": "update_task", "task_id": "T1", "changes": "owner=Adi"},
]


@pytest.mark.parametrize("bad", BAD_ACTIONS)
def test_a_field_of_the_wrong_kind_rejects_that_action_only(root, bad):
    j, _ = make(root, [reply([new_task("Yang benar"), bad, new_task("Juga benar")], "ack", "sip")])
    bs = j.store.for_business("alpha")
    bs.seed_task(**SEED)
    res = j.handle(msg("@Jarvis tolong", mentions_jarvis=True))
    assert res.status == "handled" and res.error is None
    assert [a.task.name for a in res.actions] == ["Yang benar", "Juga benar"]
    assert len(res.rejected) == 1 and res.rejected[0]["reason"]
    assert [a["kind"] for a in bs.attention()] == ["rejected_action"]
    assert [t.name for t in bs.tasks()] == ["Antar cat", "Yang benar", "Juga benar"]
    assert bs.get_task("T1").items == SEED["items"] and len(bs.task_history()) == 2


@pytest.mark.parametrize("time", [15.30, 1530, "15.30", "3pm", "15:3", "25:00", "15:00:00", ["15:00"], True])
def test_deadline_time_accepts_only_hh_mm_text(root, time):
    j, _ = make(root, [reply([new_task("Telp", deadline_time=time)])])
    res = j.handle(msg("@Jarvis tolong", mentions_jarvis=True))
    assert res.actions == [] and "deadline_time" in res.rejected[0]["reason"]


@pytest.mark.parametrize("qty", [float("nan"), float("inf"), -float("inf"), "2", True, [2]])
def test_quantity_is_a_finite_number_or_nothing(root, qty):
    items = [{"name": "Gula", "qty": qty, "unit": "kg"}]
    j, _ = make(root, [reply([new_task("Beli", items=items), new_task("Beli lagi", items=[
        {"name": "Gula", "qty": None, "unit": "kg"}, {"name": "Teh", "qty": 2.5, "unit": None}])])])
    res = j.handle(msg("@Jarvis tolong", mentions_jarvis=True))
    assert [a.task.name for a in res.actions] == ["Beli lagi"] and "quantity" in res.rejected[0]["reason"]
    assert res.actions[0].task.items == [{"name": "Gula", "qty": None, "unit": "kg"},
                                         {"name": "Teh", "qty": 2.5, "unit": None}]


@pytest.mark.parametrize("bad_reply", [{"kind": "ack", "text": ["sip"]}, {"kind": "ack", "text": 5},
                                       {"kind": ["ack"], "text": "sip"}])
def test_unusable_reply_saves_nothing_and_a_redelivery_saves_once(root, bad_reply):
    j, client = make(root, [{"actions": [new_task("Beli lem")], "reply": bad_reply},
                            reply([new_task("Beli lem")], "ack", "sip")])
    bs = j.store.for_business("alpha")
    m = msg("@Jarvis catat beli lem", mentions_jarvis=True)
    first = j.handle(m)
    assert first.status == "error" and first.actions == [] and first.rejected == []
    assert bs.tasks() == [] and bs.task_history() == []
    assert bs.message("sim:alpha-group", "m1")["decided"] == 0 and not bs.message("sim:alpha-group", "m1")["handled_note"]
    assert [a["kind"] for a in bs.attention()] == ["model_error"]

    again = j.handle(m)  # the platform delivers it again
    assert again.status == "handled" and len(client.calls) == 2
    assert [t.name for t in bs.tasks()] == ["Beli lem"] and len(bs.task_history()) == 1


def test_a_crash_after_the_first_action_undoes_everything(root, monkeypatch):
    j, _ = make(root, [reply([new_task("Satu"), {"type": "done_task", "task_id": "T1"}], "ack", "sip"),
                       reply([new_task("Satu")], "ack", "sip")])
    bs = j.store.for_business("alpha")
    bs.seed_task(**SEED)
    real = reply_policy.apply
    monkeypatch.setattr(reply_policy, "apply", lambda **kw: 1 / 0)  # breaks after both actions were written
    res = j.handle(msg("@Jarvis catat", mentions_jarvis=True, mid="m1"))
    assert res.status == "error" and "ZeroDivisionError" in res.error and res.actions == []
    assert [t.id for t in bs.tasks()] == ["T1"] and bs.get_task("T1").status == "open"
    assert bs.task_history() == [] and [a["kind"] for a in bs.attention()] == ["internal_error"]
    assert bs.message("sim:alpha-group", "m1")["decided"] == 0 and not bs.message("sim:alpha-group", "m1")["handled_note"]
    assert [o["text"] for o in bs.outbox()] == [reply_policy.TROUBLE]  # spoken to: told once that it failed

    monkeypatch.setattr(reply_policy, "apply", real)
    res = j.handle(msg("@Jarvis catat", mentions_jarvis=True, mid="m1"))
    assert res.status == "handled" and [t.name for t in bs.tasks()] == ["Antar cat", "Satu"]
    assert bs.message("sim:alpha-group", "m1")["decided"] == 1


def test_task_and_its_history_are_written_together(monkeypatch):
    bs = Store(":memory:").for_business("alpha")
    task = bs.seed_task(id="T1", name="Lama")

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(BusinessStore, "_history", boom)
    fresh = Task(id="", name="Baru", owner=None, asked_by=None, deadline=None, deadline_time=None, items=[],
                 notes=[], status="open")
    with pytest.raises(RuntimeError):
        bs.create_task(fresh, by="Ana", at="2027-01-05T10:00:00+07:00", source_message_id="m1")
    changed = Task(**{**task.__dict__, "status": "done"})
    with pytest.raises(RuntimeError):
        bs.change_task(task, changed, action="done_task", by="Ana", at="x", source_message_id="m1")
    assert [(t.name, t.status) for t in bs.tasks()] == [("Lama", "open")]


def test_transaction_undoes_only_the_failed_inner_block():
    bs = Store(":memory:").for_business("alpha")
    with bs.transaction():
        bs.seed_task(name="Tetap")
        with pytest.raises(ValueError):
            with bs.transaction():
                bs.seed_task(name="Hilang")
                raise ValueError
    assert [t.name for t in bs.tasks()] == ["Tetap"]
    with pytest.raises(ValueError):
        with bs.transaction():
            bs.seed_task(name="Hilang juga")
            raise ValueError
    assert [t.name for t in bs.tasks()] == ["Tetap"]


# --- text that SQLite cannot store as it is -----------------------------------
def test_half_an_emoji_is_stored_and_handled(root):
    j, client = make(root, [reply(kind="answer", text="halo juga \ud83d")])
    res = j.handle(msg("@Jarvis halo \ud83d", mentions_jarvis=True, sender_name="Ana \udc00",
                       image_shows="foto \ud83d"))
    bs = j.store.for_business("alpha")
    row = bs.message("sim:alpha-group", "m1")
    assert res.status == "handled" and res.reply.text == "halo juga ?"
    assert (row["text"], row["sender_name"], row["image_shows"]) == ("@Jarvis halo ?", "Ana ?", "foto ?")
    assert "halo ?" in client.calls[0]["user"] and bs.outbox()[0]["text"] == "halo juga ?"
    j.store_only(msg("dari orang asing \ud83d", sender="sim:stranger", sender_name="Tamu \ud83d", mid="m2"))
    assert bs.message("sim:alpha-group", "m2")["text"] == "dari orang asing ?"


def test_task_text_from_the_model_is_cleaned_too(root):
    j, _ = make(root, [reply([new_task("Beli \ud83d lem", items=[{"name": "Lem \ud83d", "qty": 1, "unit": "pcs"}])])])
    res = j.handle(msg("@Jarvis catat", mentions_jarvis=True))
    assert res.status == "handled" and res.actions[0].task.name == "Beli ? lem"
    assert j.store.for_business("alpha").tasks()[0].items[0]["name"] == "Lem ?"


def test_a_store_failure_is_an_error_result_and_is_logged(root, monkeypatch, caplog):
    j, client = make(root, [reply()])

    def broken(self, message, sender):
        raise OSError("database is locked")

    monkeypatch.setattr(BusinessStore, "save_message", broken)
    with caplog.at_level(logging.ERROR, logger="jarvis"):
        res = j.handle(msg("@Jarvis halo", mentions_jarvis=True))
        assert j.store_only(msg("halo", mid="m2")).status == "error"
    assert res.status == "error" and "database is locked" in res.error and client.calls == []
    assert "could not store message" in caplog.text
