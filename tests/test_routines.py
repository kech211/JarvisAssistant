"""Routine duties: fixed code turns a repeating duty into an ordinary task on
the day it is due. No model call, no message."""

import json
import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from jarvis.context import Registry
from jarvis.routines import (MISSED_AFTER_HOUR, MISSED_NOTE, ROUTINE_ACTOR, Routine, RoutinesError, ensure_routines,
                             is_due, load_routines)
from jarvis.store import SCHEMA, Store
from tests.conftest import NOW, WIB, make, msg, reply

CLOSING = {"key": "closing", "name": "Closing kas dan bank", "owner": "Adi", "notes": ["Balance kas kecil"],
           "when": {"weekdays": ["tue", "thu", "sat"]}}
PIUTANG = {"key": "piutang", "name": "Cek piutang jatuh tempo", "when": {"month_days": [10, 20, "last"]}}
TUE, WED, THU = (datetime(2027, 1, d, 10, 0, tzinfo=WIB) for d in (5, 6, 7))


def write_routines(root, key="alpha", routines=(CLOSING, PIUTANG), text=None):
    path = root / "businesses" / key / "routines.json"
    path.write_text(text if text is not None else json.dumps({"routines": list(routines)}), encoding="utf-8")


def setup(root, key="alpha"):
    business = Registry.load(root).get(key)
    store = Store(":memory:")
    return store.for_business(key), business, store


def routine(weekdays=(), month_days=()):
    return Routine(key="r", name="R", owner=None, notes=(), weekdays=tuple(weekdays), month_days=tuple(month_days))


# --- is_due ---------------------------------------------------------------
def test_is_due_on_weekdays():
    r = routine(weekdays=(1, 3, 5))
    assert is_due(r, date(2027, 1, 5)) and is_due(r, date(2027, 1, 7)) and is_due(r, date(2027, 1, 9))
    assert not is_due(r, date(2027, 1, 4)) and not is_due(r, date(2027, 1, 6)) and not is_due(r, date(2027, 1, 10))


def test_is_due_on_month_days_and_last():
    r = routine(month_days=(10, 20, "last"))
    assert is_due(r, date(2027, 3, 10)) and is_due(r, date(2027, 3, 20)) and not is_due(r, date(2027, 3, 11))
    assert is_due(r, date(2027, 2, 28)) and not is_due(r, date(2027, 2, 27))
    assert is_due(r, date(2028, 2, 29)) and not is_due(r, date(2028, 2, 28))  # leap year
    assert is_due(r, date(2027, 12, 31)) and not is_due(r, date(2027, 12, 30))


def test_day_31_is_not_due_in_a_30_day_month():
    r = routine(month_days=(31,))
    assert is_due(r, date(2027, 1, 31))
    assert not any(is_due(r, date(2027, 4, d)) for d in range(1, 31))


# --- the file ---------------------------------------------------------------
def test_missing_file_means_no_routines(root):
    _, business, _ = setup(root)
    assert load_routines(business) == []


def test_load_reads_the_file(root):
    write_routines(root)
    _, business, _ = setup(root)
    closing, piutang = load_routines(business)
    assert closing == Routine(key="closing", name="Closing kas dan bank", owner="Adi", notes=("Balance kas kecil",),
                              weekdays=(1, 3, 5), month_days=())
    assert piutang.owner is None and piutang.notes == () and piutang.month_days == (10, 20, "last")


@pytest.mark.parametrize("bad", [
    "{not json",
    json.dumps([CLOSING]),
    json.dumps({"routines": [dict(CLOSING, owner="Nobody")]}),  # not a member
    json.dumps({"routines": [dict(CLOSING, owner="Bima")]}),  # a member of the OTHER business
    json.dumps({"routines": [dict(CLOSING, owner=["Adi"])]}),
    json.dumps({"routines": [dict(CLOSING, owner={"name": "Adi"})]}),
    json.dumps({"routines": [dict(CLOSING, owner=7)]}),
    json.dumps({"routines": [CLOSING, CLOSING]}),  # key used twice
    json.dumps({"routines": [dict(CLOSING, key="Closing Kas")]}),
    json.dumps({"routines": [dict(CLOSING, when={"weekdays": ["tuesday"]})]}),
    json.dumps({"routines": [dict(CLOSING, when={"month_days": [0]})]}),
    json.dumps({"routines": [dict(CLOSING, when={"month_days": [32]})]}),
    json.dumps({"routines": [dict(CLOSING, when={"month_days": ["first"]})]}),
    json.dumps({"routines": [dict(CLOSING, when={"weekdays": ["tue"], "month_days": [1]})]}),
    json.dumps({"routines": [dict(CLOSING, when={})]}),
    json.dumps({"routines": [dict(CLOSING, when={"weekdays": []})]}),
    json.dumps({"routines": [dict(CLOSING, name="")]}),
    json.dumps({"routines": [dict(CLOSING, notes="one string")]}),
    json.dumps({"routines": [{"key": "x", "name": "X"}]}),
])
def test_invalid_file_raises_a_plain_reason(root, bad):
    write_routines(root, text=bad)
    _, business, _ = setup(root)
    with pytest.raises(RoutinesError) as err:
        load_routines(business)
    assert str(err.value)


def test_the_unreadable_note_never_holds_a_folder_path(root):
    path = root / "businesses" / "alpha" / "routines.json"
    path.mkdir()  # exists, but cannot be read as a file
    bs, business, _ = setup(root)
    assert ensure_routines(bs, business, TUE) == []
    (note,) = bs.attention()
    assert note["kind"] == "routines_unreadable" and "routines.json" in note["detail"]
    path.rmdir()
    for text in ("{broken", json.dumps({"routines": [dict(CLOSING, owner=["Adi"])]})):
        write_routines(root, text=text)
        assert ensure_routines(bs, business, TUE) == []
    assert len(bs.attention()) == 3
    assert all(str(root) not in n["detail"] and "/" not in n["detail"] for n in bs.attention())


# --- ensure_routines ----------------------------------------------------------
def test_due_routine_becomes_an_ordinary_open_task(root):
    write_routines(root)
    bs, business, _ = setup(root)
    (task,) = ensure_routines(bs, business, TUE)
    assert (task.id, task.name, task.owner, task.asked_by) == ("T1", "Closing kas dan bank", "Adi", None)
    assert (task.deadline, task.deadline_time, task.items, task.notes) == ("2027-01-05", None, [], ["Balance kas kecil"])
    assert task.status == "open" and task.group_id == "sim:alpha-group"
    assert bs.tasks(status="open") == [task]
    (line,) = bs.task_history("T1")
    assert (line["action"], line["by"], line["source_message_id"]) == ("new_task", ROUTINE_ACTOR,
                                                                       "routine:closing:2027-01-05")
    assert line["at"] == TUE.isoformat(timespec="seconds")
    (run,) = bs.routine_runs()
    assert (run["routine_key"], run["due_date"], run["task_id"]) == ("closing", "2027-01-05", "T1")
    assert bs.routine_task_ids() == {"T1"} and bs.outbox() == [] and bs.attention() == []


def test_second_call_the_same_day_creates_nothing(root):
    write_routines(root)
    bs, business, _ = setup(root)
    assert len(ensure_routines(bs, business, TUE)) == 1
    assert ensure_routines(bs, business, TUE) == [] and ensure_routines(bs, business, TUE.replace(hour=23)) == []
    assert len(bs.tasks()) == 1 and len(bs.routine_runs()) == 1


def test_nothing_on_a_day_that_is_not_due_and_no_backfill(root):
    write_routines(root)
    bs, business, _ = setup(root)
    assert ensure_routines(bs, business, WED) == [] and bs.tasks() == []
    # Tuesday was never run; Thursday makes Thursday's only.
    assert [t.deadline for t in ensure_routines(bs, business, THU)] == ["2027-01-07"]
    assert [r["due_date"] for r in bs.routine_runs()] == ["2027-01-07"]


def test_today_is_the_day_in_the_business_time_zone(root):
    write_routines(root)
    bs, business, _ = setup(root)
    # 18:30 UTC on Monday is already 01:30 on Tuesday in Asia/Jakarta.
    (task,) = ensure_routines(bs, business, datetime(2027, 1, 4, 18, 30, tzinfo=timezone.utc))
    assert task.deadline == "2027-01-05"
    # 17:30 UTC on Tuesday is already Wednesday there: nothing is due.
    assert ensure_routines(bs, business, datetime(2027, 1, 5, 17, 30, tzinfo=timezone.utc)) == []


def test_an_open_old_one_is_cancelled_as_missed(root):
    write_routines(root)
    bs, business, _ = setup(root)
    ensure_routines(bs, business, TUE)
    (new,) = ensure_routines(bs, business, THU)
    old = bs.get_task("T1")
    assert old.status == "cancelled" and old.notes == ["Balance kas kecil", "terlewat, tidak ditandai selesai"]
    last = bs.task_history("T1")[-1]
    assert (last["action"], last["by"], last["source_message_id"]) == ("cancel_task", ROUTINE_ACTOR,
                                                                      "routine:closing:2027-01-07")
    assert last["before"]["status"] == "open"
    (note,) = bs.attention()
    assert note["kind"] == "routine_missed"
    assert note["detail"] == "Closing kas dan bank (2027-01-05) tidak ditandai selesai"
    assert new.id == "T2" and new.status == "open" and bs.tasks(status="open") == [new]


def at(day, hour, minute=0, second=0):
    return datetime(2027, 1, day, hour, minute, second, tzinfo=WIB)


def test_the_old_one_is_not_cancelled_before_six_in_the_morning(root):
    write_routines(root)
    bs, business, _ = setup(root)
    ensure_routines(bs, business, TUE)
    (new,) = ensure_routines(bs, business, at(7, 0, 0, 30))  # half a minute into Thursday
    assert new.id == "T2" and bs.get_task("T1").status == "open" and bs.attention() == []
    assert ensure_routines(bs, business, at(7, 5, 59)) == [] and bs.get_task("T1").status == "open"
    assert ensure_routines(bs, business, at(7, 6, 0)) == []  # nothing new is made, the old one is closed
    old = bs.get_task("T1")
    assert old.status == "cancelled" and old.notes[-1] == MISSED_NOTE == "terlewat, tidak ditandai selesai"
    assert [n["kind"] for n in bs.attention()] == ["routine_missed"] and bs.get_task("T2").status == "open"
    assert bs.task_history("T1")[-1]["source_message_id"] == "routine:closing:2027-01-07"
    assert MISSED_AFTER_HOUR == 6


def test_six_is_six_in_the_business_time_zone(root):
    write_routines(root)
    bs, business, _ = setup(root)
    ensure_routines(bs, business, TUE)
    ensure_routines(bs, business, datetime(2027, 1, 6, 22, 59, tzinfo=timezone.utc))  # Thursday 05:59 there
    assert bs.get_task("T1").status == "open" and bs.get_task("T2").deadline == "2027-01-07"
    ensure_routines(bs, business, datetime(2027, 1, 6, 23, 0, tzinfo=timezone.utc))  # Thursday 06:00 there
    assert bs.get_task("T1").status == "cancelled"


def test_every_stale_earlier_one_is_cancelled(root):
    write_routines(root)
    bs, business, _ = setup(root)
    ensure_routines(bs, business, at(5, 3))  # Tuesday, before six
    ensure_routines(bs, business, at(7, 3))  # Thursday, before six: Tuesday's stays open
    assert [t.status for t in bs.tasks()] == ["open", "open"]
    (new,) = ensure_routines(bs, business, at(9, 8))  # Saturday morning
    assert [t.status for t in bs.tasks()] == ["cancelled", "cancelled", "open"] and new.id == "T3"
    assert [n["detail"] for n in bs.attention()] == ["Closing kas dan bank (2027-01-05) tidak ditandai selesai",
                                                    "Closing kas dan bank (2027-01-07) tidak ditandai selesai"]


def test_a_missed_task_a_person_reopened_is_never_cancelled_again(root):
    write_routines(root)
    bs, business, _ = setup(root)
    ensure_routines(bs, business, TUE)
    ensure_routines(bs, business, THU)
    missed = bs.get_task("T1")
    assert missed.status == "cancelled"
    bs.change_task(missed, replace(missed, status="open"), action="reopen_task", by="Adi", at="x",
                   source_message_id="m9")
    for moment in (THU, at(7, 23), at(9, 12), at(12, 12)):  # later that day, Saturday, next Tuesday
        ensure_routines(bs, business, moment)
    assert bs.get_task("T1").status == "open" and bs.get_task("T1").notes.count(MISSED_NOTE) == 1
    assert len([n for n in bs.attention() if "2027-01-05" in n["detail"]]) == 1


def test_many_calls_after_six_write_one_note_per_missed_task(root):
    write_routines(root)
    bs, business, _ = setup(root)
    ensure_routines(bs, business, TUE)
    for hour in (6, 7, 7, 12, 23):
        ensure_routines(bs, business, at(7, hour))
    assert len(bs.attention()) == 1 and len(bs.task_history("T1")) == 2 and len(bs.tasks()) == 2


def test_one_closed_as_done_between_midnight_and_six_is_left_alone(root):
    write_routines(root)
    bs, business, _ = setup(root)
    (old,) = ensure_routines(bs, business, TUE)
    ensure_routines(bs, business, at(7, 0, 1))
    bs.change_task(old, replace(old, status="done"), action="done_task", by="Adi", at="x", source_message_id="m9")
    ensure_routines(bs, business, at(7, 6, 30))
    assert bs.get_task("T1").status == "done" and bs.get_task("T1").notes == ["Balance kas kecil"]
    assert bs.attention() == [] and len(bs.task_history("T1")) == 2


def test_nothing_is_closed_on_a_day_the_duty_is_not_due(root):
    write_routines(root)
    bs, business, _ = setup(root)
    ensure_routines(bs, business, TUE)
    assert ensure_routines(bs, business, WED) == [] and bs.get_task("T1").status == "open" and bs.attention() == []


def test_a_done_old_one_is_left_alone(root):
    write_routines(root)
    bs, business, _ = setup(root)
    (old,) = ensure_routines(bs, business, TUE)
    bs.change_task(old, replace(old, status="done"), action="done_task", by="Adi", at="x", source_message_id="m9")
    (new,) = ensure_routines(bs, business, THU)
    assert bs.get_task("T1").status == "done" and bs.get_task("T1").notes == ["Balance kas kecil"]
    assert len(bs.task_history("T1")) == 2 and bs.attention() == [] and new.id == "T2"


@pytest.mark.parametrize("status,action", [("done", "done_task"), ("cancelled", "cancel_task")])
def test_a_task_closed_by_a_person_is_not_made_again_the_same_day(root, status, action):
    write_routines(root)
    bs, business, _ = setup(root)
    (task,) = ensure_routines(bs, business, TUE)
    bs.change_task(task, replace(task, status=status), action=action, by="Adi", at="x", source_message_id="m9")
    assert ensure_routines(bs, business, TUE.replace(hour=20)) == []
    assert [t.status for t in bs.tasks()] == [status]


def test_invalid_file_gives_one_attention_row_and_no_crash(root):
    write_routines(root, routines=[dict(CLOSING, owner="Nobody")])
    bs, business, _ = setup(root)
    assert ensure_routines(bs, business, TUE) == [] and ensure_routines(bs, business, THU) == []
    (note,) = bs.attention()
    assert note["kind"] == "routines_unreadable" and "Nobody" in note["detail"]
    assert bs.tasks() == [] and bs.routine_runs() == []
    write_routines(root, text="{broken")  # a different fault is a new note
    assert ensure_routines(bs, business, TUE) == []
    assert [n["kind"] for n in bs.attention()] == ["routines_unreadable"] * 2


def test_two_businesses_stay_apart(root):
    write_routines(root, "alpha")
    write_routines(root, "beta", [dict(CLOSING, name="Tutup buku", owner="Bela")])
    registry, store = Registry.load(root), Store(":memory:")
    a, b = store.for_business("alpha"), store.for_business("beta")
    ensure_routines(a, registry.get("alpha"), TUE)
    assert b.tasks() == [] and b.routine_runs() == [] and b.routine_task_ids() == set()
    (task,) = ensure_routines(b, registry.get("beta"), TUE)  # the same key and day, the other business
    assert (task.id, task.name, task.owner, task.group_id) == ("T1", "Tutup buku", "Bela", "sim:beta-group")
    assert [t.name for t in a.tasks()] == ["Closing kas dan bank"] and len(a.routine_runs()) == 1
    assert a.routine_runs("closing")[0]["task_id"] == "T1" and a.routine_runs("piutang") == []


def test_a_run_row_made_by_another_process_first_is_not_an_error(root, monkeypatch):
    """The other process made today's task between our first look and our
    transaction: we must make nothing, and not raise."""
    write_routines(root)
    bs, business, _ = setup(root)
    seen = {"n": 0}
    real = type(bs).routine_runs

    def racing(self, routine_key=None):
        seen["n"] += 1
        if seen["n"] == 1:  # our first look sees nothing; then the other process writes
            rows = real(self, routine_key)
            other = self.seed_task(name="Closing kas dan bank", deadline="2027-01-05")
            self.add_routine_run(routine_key="closing", due_date="2027-01-05", task_id=other.id, at="x")
            return rows
        return real(self, routine_key)

    monkeypatch.setattr(type(bs), "routine_runs", racing)
    assert ensure_routines(bs, business, TUE) == []
    assert len(bs.tasks()) == 1 and len(real(bs)) == 1


def test_two_programs_on_one_file_make_the_task_once(root, tmp_path):
    write_routines(root)
    business = Registry.load(root).get("alpha")
    first, second = Store(tmp_path / "j.db"), Store(tmp_path / "j.db")  # two connections, as two programs have
    assert len(ensure_routines(first.for_business("alpha"), business, TUE)) == 1
    assert ensure_routines(second.for_business("alpha"), business, TUE) == []
    assert len(second.for_business("alpha").tasks()) == 1 and len(first.for_business("alpha").routine_runs()) == 1
    first.close(), second.close()


def test_a_primary_key_clash_counts_as_already_made(root, monkeypatch):
    write_routines(root)
    bs, business, _ = setup(root)

    def clash(self, **kw):
        raise sqlite3.IntegrityError("UNIQUE constraint failed: routine_runs")

    monkeypatch.setattr(type(bs), "add_routine_run", clash)
    assert ensure_routines(bs, business, TUE) == []
    assert bs.tasks() == [] and bs.task_history() == []  # the half-made task was undone


# --- the store ------------------------------------------------------------------
def test_an_older_database_keeps_its_tasks_and_gains_the_table(tmp_path):
    path = tmp_path / "old.db"
    old_schema = SCHEMA[:SCHEMA.index("CREATE TABLE IF NOT EXISTS routine_runs")]
    conn = sqlite3.connect(path)
    conn.executescript(old_schema)
    conn.execute("INSERT INTO tasks (business, id, name, status, items, notes) VALUES ('alpha','T1','Antar cat','open','[]','[]')")
    conn.execute("INSERT INTO tasks (business, id, name, status, items, notes) VALUES ('alpha','T2','Beli kuas','done','[]','[]')")
    conn.commit()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "routine_runs" not in tables and "tasks" in tables

    store = Store(path)
    bs = store.for_business("alpha")
    assert [(t.id, t.name, t.status) for t in bs.tasks()] == [("T1", "Antar cat", "open"), ("T2", "Beli kuas", "done")]
    assert bs.routine_runs() == [] and bs.routine_task_ids() == set()
    bs.add_routine_run(routine_key="closing", due_date="2027-01-07", task_id="T2", at="x")
    bs.add_routine_run(routine_key="closing", due_date="2027-01-05", task_id="T1", at="x")
    assert [r["due_date"] for r in bs.routine_runs()] == ["2027-01-05", "2027-01-07"]  # by due date
    with pytest.raises(sqlite3.IntegrityError):
        bs.add_routine_run(routine_key="closing", due_date="2027-01-05", task_id="T9", at="x")
    store.close()
    again = Store(path)  # opening twice changes nothing
    assert len(again.for_business("alpha").tasks()) == 2 and len(again.for_business("alpha").routine_runs()) == 2
    again.close()


# --- the pipeline ---------------------------------------------------------------
@pytest.fixture
def clock(monkeypatch):
    """Set the real clock the pipeline compares a message's time with."""
    def set_to(moment):
        monkeypatch.setattr("jarvis.pipeline._wall_clock", lambda: moment)
    set_to(NOW)
    return set_to


def test_todays_duty_is_among_the_open_tasks_the_assistant_sees(root, clock):
    write_routines(root)
    j, client = make(root, [reply(kind="answer", text="oke")])
    res = j.handle(msg("@Jarvis closing sudah beres", sender="sim:adi", mentions_jarvis=True))  # NOW is a Tuesday
    assert res.status == "handled" and res.model_calls == 1 and [c["role"] for c in client.calls] == ["assistant"]
    prompt = client.calls[0]["user"]
    open_part = prompt[prompt.index("<open_tasks>"):prompt.index("</open_tasks>")]
    assert "Closing kas dan bank" in open_part and "T1" in open_part
    bs = j.store.for_business("alpha")
    assert [t.name for t in bs.tasks(status="open")] == ["Closing kas dan bank"]
    assert [row["text"] for row in bs.outbox()] == ["oke"]  # nothing was sent about the duty itself
    assert j.store.for_business("beta").tasks() == []


def test_the_wall_clock_is_the_real_time_in_utc():
    from jarvis.pipeline import _wall_clock
    assert abs(_wall_clock() - datetime.now(timezone.utc)) < timedelta(minutes=1)
    assert _wall_clock().utcoffset() == timedelta(0)


@pytest.mark.parametrize("ahead", [timedelta(days=3),  # the message is 3 days old (a backlog)
                                   timedelta(days=-1),  # the message is dated a day ahead (a wrong clock)
                                   timedelta(hours=6, minutes=1), timedelta(hours=-6, minutes=-1)])
def test_a_message_far_from_the_real_time_makes_no_duty(root, clock, ahead):
    write_routines(root)
    clock(NOW + ahead)
    j, client = make(root, [reply(kind="answer", text="oke")])
    res = j.handle(msg("@Jarvis halo", mentions_jarvis=True))
    bs = j.store.for_business("alpha")
    assert res.status == "handled" and res.reply.text == "oke"
    assert bs.tasks() == [] and bs.routine_runs() == [] and bs.attention() == []


def test_a_message_within_six_hours_of_the_real_time_makes_the_duty(root, clock):
    write_routines(root)
    clock(NOW + timedelta(hours=6))
    j, _ = make(root, [reply(kind="answer", text="oke")])
    j.handle(msg("@Jarvis halo", mentions_jarvis=True))
    assert [t.deadline for t in j.store.for_business("alpha").tasks()] == ["2027-01-05"]


def test_without_a_patched_clock_a_simulated_date_makes_nothing(root):
    write_routines(root)  # NOW is far from the real time of this test run
    j, _ = make(root, [reply(kind="answer", text="oke")])
    assert j.handle(msg("@Jarvis halo", mentions_jarvis=True)).status == "handled"
    assert j.store.for_business("alpha").tasks() == []


def test_a_business_without_the_file_behaves_as_before(root, clock):
    j, client = make(root, [reply(kind="answer", text="kosong nih")])
    res = j.handle(msg("@Jarvis ada apa?", mentions_jarvis=True))
    bs = j.store.for_business("alpha")
    assert res.status == "handled" and res.model_calls == 1 and [c["role"] for c in client.calls] == ["assistant"]
    assert bs.tasks() == [] and bs.routine_runs() == [] and bs.attention() == [] and bs.task_history() == []


def test_a_fault_in_the_routines_never_breaks_the_message(root, clock, monkeypatch):
    import jarvis.pipeline as pipeline
    called = []

    def boom(*a, **kw):
        called.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline, "ensure_routines", boom)
    j, client = make(root, [reply(kind="answer", text="oke")])
    res = j.handle(msg("@Jarvis halo", mentions_jarvis=True))
    assert res.status == "handled" and res.reply.text == "oke" and called == [1]


def test_a_broken_file_does_not_break_the_message(root, clock):
    write_routines(root, text="{broken")
    j, client = make(root, [reply(kind="answer", text="oke")])
    res = j.handle(msg("@Jarvis halo", mentions_jarvis=True))
    assert res.status == "handled"
    assert [n["kind"] for n in j.store.for_business("alpha").attention()] == ["routines_unreadable"]


def test_the_example_business_has_valid_routines():
    from tests.conftest import EXAMPLE, REPO
    (toko,) = Registry.load(REPO, EXAMPLE).all()
    routines = load_routines(toko)
    assert len(routines) == 2 and {r.owner for r in routines if r.owner} <= {m.name for m in toko.members}

