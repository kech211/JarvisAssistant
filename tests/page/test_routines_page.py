"""Routine duties on the page: their own section, made by the sync without
any chat, closed with the same tick as any other task."""

import json

from jarvis import routines
from jarvis.page.view import draw
from jarvis.store import BusinessStore
from tests.page.test_view import section_of

DUTY = "Closing kas dan bank"


def page(world):
    return draw(world.registry, world.store, world.now, world.config, draw_id="d")


def mark_routine(monkeypatch, *pairs):
    """Say which (business, task id) pairs were made from a routine."""
    monkeypatch.setattr(BusinessStore, "routine_task_ids",
                        lambda self: {tid for key, tid in pairs if key == self._business})


def write_routines(world, key, content=None, owner="Adi"):
    """A routines.json for today (the test clock is a Tuesday)."""
    content = content or {"routines": [{"key": "closing", "name": DUTY, "owner": owner,
                                        "when": {"weekdays": ["tue", "thu", "sat"]}}]}
    path = next(b for b in world.registry.all() if b.key == key).folder / "routines.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def duty(world, bs=None):
    return [t for t in (bs or world.alpha).tasks() if t.name == DUTY]


# --- drawing ----------------------------------------------------------------

def test_routine_tasks_get_their_own_section_and_normal_tasks_stay_put(world, monkeypatch):
    world.task(world.alpha, "Daily duty", deadline="2027-01-05")  # T1
    world.task(world.alpha, "Missed duty", deadline="2027-01-03", days_old=4)  # T2: late and silent
    world.task(world.alpha, "Real late", deadline="2027-01-03")
    world.task(world.alpha, "Real due", deadline="2027-01-05")
    world.task(world.alpha, "Maybe one", status="maybe")
    mark_routine(monkeypatch, ("alpha", "T1"), ("alpha", "T2"))
    today = page(world)[0]
    assert section_of(today, "Daily duty") == "🔁 Routine"
    assert section_of(today, "Missed duty") == "🔁 Routine"
    assert section_of(today, "Real late") == "🔴 Late"
    assert section_of(today, "Real due") == "🟡 Due today"
    titles = [row[1].value for row in today.rows if row[1].kind == "section"]
    assert titles[-2:] == ["🔁 Routine", "❓ Maybe a task? (Jarvis was unsure)"]
    assert str(today.values()).count("Daily duty") == 1
    assert "Today: 0 new, 0 finished, 1 late, 0 silent, 4 still open" in str(today.values())


def test_a_pushed_routine_task_shows_under_pushed_only(world, monkeypatch):
    world.task(world.alpha, "Daily duty", deadline="2027-01-05", push_today=True)
    mark_routine(monkeypatch, ("alpha", "T1"))
    today = page(world)[0]
    assert section_of(today, "Daily duty") == "🔥 Pushed today"
    assert "🔁 Routine" not in str(today.values())


def test_routine_section_alone_does_not_say_nothing_urgent(world, monkeypatch):
    world.task(world.alpha, "Daily duty", deadline="2027-01-05")
    mark_routine(monkeypatch, ("alpha", "T1"))
    assert "Nothing urgent today" not in str(page(world)[0].values())


def test_routine_marks_stay_inside_their_business(world, monkeypatch):
    world.task(world.alpha, "Alpha duty", deadline="2027-01-05")
    world.task(world.beta, "Beta task", deadline="2027-01-05")  # also T1, but not a routine
    mark_routine(monkeypatch, ("alpha", "T1"))
    today = page(world)[0]
    assert section_of(today, "Alpha duty") == "🔁 Routine"
    assert section_of(today, "Beta task") == "🟡 Due today"


def test_all_tasks_tab_lists_routine_tasks_last(world, monkeypatch):
    world.task(world.alpha, "Daily duty", deadline="2027-01-05")
    world.task(world.alpha, "Real later", deadline="2027-01-20")
    world.task(world.alpha, "Real undated")
    mark_routine(monkeypatch, ("alpha", "T1"))
    names = [row[2].value for row in page(world)[1].rows[1:]]
    assert names == ["T2 Real later", "T3 Real undated", "T1 Daily duty"]


def test_indonesian_title_and_note_kinds(world):
    from jarvis.page.config import WORDS
    assert WORDS["id"]["sec_routine"] == "🔁 Rutin"
    assert WORDS["id"]["kinds"]["routine_missed"] == "rutin terlewat"
    assert WORDS["id"]["kinds"]["routines_unreadable"] == "daftar rutin tidak terbaca"
    assert {"routine_missed", "routines_unreadable"} <= set(WORDS["en"]["kinds"])


# --- the sync makes the duties (the real routines code) ----------------------

def test_sync_makes_todays_duty_without_any_chat(world):
    write_routines(world, "alpha")
    world.sync()
    world.sync()  # a second round makes nothing new
    [task] = duty(world)
    assert (task.status, task.deadline, task.owner) == ("open", "2027-01-05", "Adi")
    assert task.id in world.alpha.routine_task_ids()
    today = world.tab_text("Today")
    assert today.index("🔁 Routine") < today.index(DUTY)
    assert "Due today" not in today and "Nothing urgent" not in today
    assert DUTY in world.tab_text("All tasks")
    assert world.beta.tasks() == [] and world.alpha.outbox() == []
    assert world.store.all_model_calls() == []


def test_ticking_done_on_a_routine_row_closes_it_and_it_is_not_made_again(world):
    write_routines(world, "alpha")
    world.sync()
    [task] = duty(world)
    world.sheet.edit("alpha", task.id, "done", True)
    report = world.sync()
    world.sync()
    assert len(report.applied) == 1
    assert [t.status for t in duty(world)] == ["done"]
    assert world.alpha.task_history(task.id)[-1]["by"] == "Ana (page)"
    assert DUTY not in world.tab_text("Today") and DUTY in world.tab_text("Done")


def test_a_business_without_routines_draws_the_same_page_as_before(world):
    world.task(world.alpha, "Real due", deadline="2027-01-05")
    before = [tab.values() for tab in page(world)]
    world.sync(minutes=0)
    assert [tab.values() for tab in page(world)] == before
    assert len(world.alpha.tasks()) == 1 and world.alpha.attention() == []
    assert "Routine" not in world.tab_text("Today") + world.tab_text("All tasks")


def test_an_unreadable_routines_file_becomes_a_note_not_a_crash(world):
    write_routines(world, "alpha", "{not json")
    report = world.sync()
    assert report.wrote and report.routine_problems == []
    assert "Alpha · routine list unreadable" in world.tab_text("Jarvis notes")


def test_routines_failing_for_one_business_does_not_break_the_round(world, monkeypatch):
    write_routines(world, "beta", owner="Bela")
    world.task(world.alpha, "Real due", deadline="2027-01-05")
    real = routines.ensure_routines

    def flaky(bs, business, now):
        if business.key == "alpha":
            raise RuntimeError("boom")
        return real(bs, business, now)

    monkeypatch.setattr(routines, "ensure_routines", flaky)
    report = world.sync()
    assert report.wrote and report.error is None
    assert len(report.routine_problems) == 1 and report.routine_problems[0].startswith("alpha: ")
    assert "Real due" in world.tab_text("Today")
    assert [t.name for t in duty(world, world.beta)] == [DUTY]
