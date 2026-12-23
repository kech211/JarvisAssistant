"""The two-way sync between the owner's page and the task store.

The rules under test: the store is the truth; an edit on the page reaches
the store; a change in the store reaches the page; neither ever silently
overwrites the other; businesses never mix.
"""

import random

from jarvis.page.model import RowTag
from jarvis.page.sheet import SheetError

import pytest


def kinds(bs):
    return [row["kind"] for row in bs.attention()]


# --- the page shows the store ---------------------------------------------

def test_first_sync_draws_four_tabs(world):
    world.task(world.alpha, "Kirim cat", owner="Adi")
    report = world.sync()
    assert report.wrote
    assert list(world.sheet.grid) == ["Today", "All tasks", "Done", "Jarvis notes"]
    assert "T1 Kirim cat" in world.tab_text("All tasks")


def test_a_chat_change_shows_up_on_the_page(world):
    world.task(world.alpha, "Kirim cat", owner="Adi")
    world.sync()
    world.chat_change(world.alpha, "T1", action="done_task", status="done")
    world.sync()
    assert "T1 Kirim cat" not in world.tab_text("All tasks")
    assert "T1 Kirim cat" in world.tab_text("Done")


def test_nothing_changed_means_nothing_rewritten(world):
    world.task(world.alpha)
    world.sync()
    report = world.sync()
    assert not report.wrote
    assert world.sheet.writes == 1
    assert world.sheet.touches == 1  # only the "page checked" time moved


def test_both_businesses_show_but_rows_keep_their_business(world):
    world.task(world.alpha, "Tugas alpha")
    world.task(world.beta, "Tugas beta")
    world.sync()
    assert [tag.business for _, _, tag in world.sheet.rows_of("alpha", "T1")] == ["alpha"]
    assert [tag.business for _, _, tag in world.sheet.rows_of("beta", "T1")] == ["beta"]


# --- an edit on the page reaches the store ---------------------------------

def test_tick_done_closes_the_task_with_history(world):
    world.task(world.alpha, owner="Adi")
    world.sync()
    world.sheet.edit("alpha", "T1", "done", True)
    report = world.sync()
    assert world.alpha.get_task("T1").status == "done"
    last = world.alpha.task_history("T1")[-1]
    assert (last["action"], last["by"]) == ("done_task", "Ana (page)")
    assert last["before"]["status"] == "open"
    assert len(report.applied) == 1 and report.wrote
    assert world.sheet.rows_of("alpha", "T1")[0][0] == "Done"


def test_tick_and_untick_push_today(world):
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "push", True)
    world.sync()
    assert world.alpha.get_task("T1").push_today is True
    assert "Pushed today" in world.tab_text("Today")
    world.sheet.edit("alpha", "T1", "push", False)
    world.sync()
    assert world.alpha.get_task("T1").push_today is False


def test_change_owner_by_name_or_nickname(world):
    world.task(world.alpha, owner="Ana")
    world.sync()
    world.sheet.edit("alpha", "T1", "owner", "di")  # Adi's nickname
    world.sync()
    assert world.alpha.get_task("T1").owner == "Adi"
    world.sheet.edit("alpha", "T1", "owner", "")
    world.sync()
    assert world.alpha.get_task("T1").owner is None


def test_unknown_owner_is_refused_and_said_so(world):
    world.task(world.alpha, owner="Ana")
    world.sync()
    world.sheet.edit("alpha", "T1", "owner", "Zorro")
    report = world.sync()
    assert world.alpha.get_task("T1").owner == "Ana"
    assert kinds(world.alpha) == ["page_rejected_edit"]
    assert len(report.rejected) == 1
    assert "Zorro" in world.tab_text("Today")  # the owner sees why on the first tab
    assert all(tag.drawn[3] == "Ana" for _, _, tag in world.sheet.rows_of("alpha", "T1"))


@pytest.mark.parametrize("typed, saved", [
    ("2027-01-31", "2027-01-31"), ("31/1/2027", "2027-01-31"), ("31/1", "2027-01-31"),
    ("31-01-2027", "2027-01-31"), ("", None)])
def test_change_deadline(world, typed, saved):
    world.task(world.alpha, deadline="2027-01-10")
    world.sync()
    world.sheet.edit("alpha", "T1", "deadline", typed)
    world.sync()
    assert world.alpha.get_task("T1").deadline == saved


def test_a_short_date_already_past_means_next_year(world):
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "deadline", "3/1")  # today is 5 January 2027
    world.sync()
    assert world.alpha.get_task("T1").deadline == "2028-01-03"


@pytest.mark.parametrize("typed", ["besok", "31/02/2027", "2027-13-01", True])
def test_a_deadline_that_is_not_a_date_is_refused(world, typed):
    world.task(world.alpha, deadline="2027-01-10")
    world.sync()
    world.sheet.edit("alpha", "T1", "deadline", typed)
    world.sync()
    assert world.alpha.get_task("T1").deadline == "2027-01-10"
    assert kinds(world.alpha) == ["page_rejected_edit"]


def test_text_typed_into_a_tick_box_is_refused(world):
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "done", "ya")
    world.sync()
    assert world.alpha.get_task("T1").status == "open"
    assert kinds(world.alpha) == ["page_rejected_edit"]


def test_accept_and_dismiss_a_maybe(world):
    world.task(world.alpha, "Servis AC?", status="maybe")
    world.task(world.alpha, "Beli galon?", status="maybe")
    world.sync()
    assert "Maybe a task?" in world.tab_text("Today")
    world.sheet.edit("alpha", "T1", "decision", "Yes, a task")
    world.sheet.edit("alpha", "T2", "decision", "No")
    world.sync()
    assert world.alpha.get_task("T1").status == "open"
    assert world.alpha.get_task("T2").status == "cancelled"
    assert world.alpha.task_history("T2")[-1]["action"] == "cancel_task"


def test_reopen_from_the_done_tab_goes_back_to_what_it_was(world):
    world.task(world.alpha, "Was open")
    world.task(world.alpha, "Was maybe", status="maybe")
    world.sync()
    world.sheet.edit("alpha", "T1", "done", True)
    world.sheet.edit("alpha", "T2", "decision", "No")
    world.sync()
    world.sheet.edit("alpha", "T1", "reopen", True)
    world.sheet.edit("alpha", "T2", "reopen", True)
    world.sync()
    assert world.alpha.get_task("T1").status == "open"
    assert world.alpha.get_task("T2").status == "maybe"
    assert world.alpha.task_history("T1")[-1]["action"] == "reopen_task"


def test_several_edits_on_one_row_all_land(world):
    world.task(world.alpha, owner="Ana", deadline="2027-01-10")
    world.sync()
    world.sheet.edit("alpha", "T1", "owner", "Adi", tab="All tasks")
    world.sheet.edit("alpha", "T1", "deadline", "2027-01-12", tab="All tasks")
    world.sheet.edit("alpha", "T1", "push", True, tab="All tasks")
    world.sync()
    task = world.alpha.get_task("T1")
    assert (task.owner, task.deadline, task.push_today) == ("Adi", "2027-01-12", True)


# --- neither side silently overwrites the other ----------------------------

def test_chat_and_page_change_different_things_both_stay(world):
    world.task(world.alpha, owner="Ana", deadline="2027-01-10")
    world.sync()
    world.sheet.edit("alpha", "T1", "push", True)
    world.chat_change(world.alpha, "T1", deadline="2027-01-11")
    world.sync()
    task = world.alpha.get_task("T1")
    assert (task.deadline, task.push_today) == ("2027-01-11", True)
    assert kinds(world.alpha) == []


def test_chat_and_page_change_the_same_thing_the_store_stays_and_the_owner_is_told(world):
    world.task(world.alpha, deadline="2027-01-10")
    world.sync()
    world.sheet.edit("alpha", "T1", "deadline", "2027-01-08")
    world.chat_change(world.alpha, "T1", deadline="2027-01-09")
    report = world.sync()
    assert world.alpha.get_task("T1").deadline == "2027-01-09"
    assert kinds(world.alpha) == ["page_conflict"]
    assert len(report.conflicts) == 1
    detail = world.alpha.attention()[0]["detail"]
    assert "2027-01-08" in detail and "2027-01-09" in detail
    assert "Jarvis needs you" in world.tab_text("Today")
    assert all(tag.drawn[4] == "2027-01-09" for _, _, tag in world.sheet.rows_of("alpha", "T1"))


def test_tick_done_on_a_task_the_chat_cancelled_is_a_clash(world):
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "done", True)
    world.chat_change(world.alpha, "T1", action="cancel_task", status="cancelled")
    world.sync()
    assert world.alpha.get_task("T1").status == "cancelled"
    assert kinds(world.alpha) == ["page_conflict"]


def test_chat_and_page_agree_is_no_clash_and_no_second_history_line(world):
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "done", True)
    world.chat_change(world.alpha, "T1", action="done_task", status="done")
    lines = len(world.alpha.task_history("T1"))
    world.sync()
    assert kinds(world.alpha) == []
    assert len(world.alpha.task_history("T1")) == lines


def test_two_different_answers_on_two_tabs_change_nothing(world):
    world.task(world.alpha, deadline="2027-01-05", owner="Ana")  # due today: on both tabs
    world.sync()
    assert len(world.sheet.rows_of("alpha", "T1")) == 2
    world.sheet.edit("alpha", "T1", "owner", "Adi", tab="Today")
    world.sheet.edit("alpha", "T1", "owner", "", tab="All tasks")
    world.sync()
    assert world.alpha.get_task("T1").owner == "Ana"
    assert kinds(world.alpha) == ["page_rejected_edit"]


def test_the_same_answer_on_two_tabs_lands_once(world):
    world.task(world.alpha, deadline="2027-01-05")
    world.sync()
    world.sheet.edit("alpha", "T1", "done", True)  # both rows
    world.sync()
    assert [h["action"] for h in world.alpha.task_history("T1")] == ["done_task"]


def test_an_edit_made_while_jarvis_was_working_is_not_lost(world):
    world.task(world.alpha, "A")
    world.task(world.alpha, "B")
    world.sync()
    world.chat_change(world.alpha, "T1", owner="Adi")  # gives Jarvis a reason to redraw
    # The owner ticks B right after Jarvis has read the page, before it writes.
    world.sheet.after_read.append(lambda: world.sheet.edit("alpha", "T2", "done", True))
    report = world.sync()
    assert world.alpha.get_task("T2").status == "done"
    assert report.attempts == 2
    assert world.sheet.rows_of("alpha", "T2")[0][0] == "Done"


def test_a_page_that_keeps_changing_is_left_alone_until_next_round(world):
    world.task(world.alpha, "A", owner="Ana")
    world.sync()
    world.chat_change(world.alpha, "T1", deadline="2027-02-01")
    names = iter(["Adi", "Ana", "Adi", "Ana", "Adi", "Ana", "Adi", "Ana"])
    for _ in range(8):
        world.sheet.after_read.append(lambda: world.sheet.edit("alpha", "T1", "owner", next(names)))
    writes = world.sheet.writes
    report = world.sync()
    assert not report.wrote and world.sheet.writes == writes  # never wrote over a moving page
    world.sheet.after_read.clear()
    assert world.sync().wrote


def test_a_failed_write_does_not_apply_an_edit_twice(world):
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "done", True)
    world.sheet.fail_writes = 1
    report = world.sync()
    assert report.error and world.alpha.get_task("T1").status == "done"
    # The chat reopens it before the page could be redrawn. The old tick is
    # still on the page, and must not close the task a second time.
    world.chat_change(world.alpha, "T1", action="reopen_task", status="open")
    world.sync()
    assert world.alpha.get_task("T1").status == "open"
    assert [h["action"] for h in world.alpha.task_history("T1")] == ["done_task", "reopen_task"]
    assert kinds(world.alpha) == ["page_conflict"]  # the owner is told his tick lost to the chat


def test_a_clash_is_reported_once_even_when_the_write_keeps_failing(world):
    world.task(world.alpha, deadline="2027-01-10")
    world.sync()
    world.sheet.edit("alpha", "T1", "deadline", "2027-01-08")
    world.chat_change(world.alpha, "T1", deadline="2027-01-09")
    world.sheet.fail_writes = 2
    world.sync()
    world.sync()
    world.sync()
    assert kinds(world.alpha) == ["page_conflict"]


def test_a_sheet_that_cannot_be_read_changes_nothing(world):
    world.task(world.alpha)

    def broken():
        raise SheetError("no network")
    world.sheet.read = broken
    report = world.sync()
    assert report.error and not report.wrote


# --- the owner may mess with the sheet --------------------------------------

def test_sorted_rows_still_work(world):
    for n in range(6):
        world.task(world.alpha, f"Tugas {n}")
    world.sync()
    world.sheet.edit("alpha", "T4", "done", True, tab="All tasks")
    random.Random(7).shuffle(world.sheet.grid["All tasks"])
    world.sync()
    assert [t.id for t in world.alpha.tasks("done")] == ["T4"]


def test_a_damaged_or_deleted_row_is_ignored_and_redrawn(world):
    world.task(world.alpha, "A")
    world.task(world.alpha, "B")
    world.sync()
    tab, index, _ = world.sheet.rows_of("alpha", "T1")[0]
    world.sheet.grid[tab][index][0] = "{broken"
    world.sheet.grid[tab][index][7] = True
    del world.sheet.grid[tab][index + 1]
    report = world.sync()
    assert world.alpha.get_task("T1").status == "open"
    assert report.wrote and len(world.sheet.rows_of("alpha", "T2")) == 1


def test_a_missing_tab_or_short_row_does_not_crash(world):
    world.task(world.alpha)
    world.sync()
    del world.sheet.grid["Done"]
    world.sheet.grid["All tasks"][1] = world.sheet.grid["All tasks"][1][:3]
    assert world.sync().wrote
    assert "Done" in world.sheet.grid


# --- businesses never mix ----------------------------------------------------

def test_a_row_cannot_reach_into_another_business(world):
    world.task(world.alpha, "Alpha one")
    world.task(world.beta, "Beta one")
    world.task(world.beta, "Beta two")
    world.sync()
    # Forge alpha's row so that it claims beta's second task, then tick it.
    tab, index, tag = world.sheet.rows_of("alpha", "T1")[0]
    forged = RowTag(business="alpha", task_id="T2", draw_id=tag.draw_id, fields=tag.fields, drawn=tag.drawn,
                    base=tag.base)
    world.sheet.grid[tab][index][0] = forged.dump()
    world.sheet.grid[tab][index][7] = True
    world.sync()
    # The row still shows "T1 ...", so tag and row disagree: skipped and redrawn.
    assert world.beta.get_task("T2").status == "open" and world.alpha.get_task("T1").status == "open"
    assert kinds(world.alpha) == [] and kinds(world.beta) == []
    # Forge the visible cell too: alpha has no T2, and beta's T2 stays out of reach.
    tab, index, tag = world.sheet.rows_of("alpha", "T1")[0]
    world.sheet.grid[tab][index][0] = forged.dump()
    world.sheet.grid[tab][index][2] = "T2 Beta two"
    world.sheet.grid[tab][index][7] = True
    world.sync()
    assert world.beta.get_task("T2").status == "open"
    assert kinds(world.alpha) == ["page_rejected_edit"] and kinds(world.beta) == []


def test_a_copy_of_a_tab_made_by_the_owner_is_left_alone(world):
    world.task(world.alpha)
    world.sync()
    copy_of = [list(row) for row in world.sheet.grid["All tasks"]]
    copy_of[1][7] = True  # a tick in the copy is not an edit
    world.sheet.grid["Copy of All tasks"] = copy_of
    world.sync()
    assert world.alpha.get_task("T1").status == "open"
    assert world.sheet.grid["Copy of All tasks"] == copy_of


@pytest.mark.parametrize("fields", [{"-1": "done"}, {"0": "done"}, {"2": "owner"}, {"40": "done"}, {"7": "explode"}])
def test_a_tag_pointing_at_odd_cells_is_not_a_tag(fields):
    import json
    raw = {"b": "alpha", "t": "T1", "d": "d1", "f": fields, "c": {}, "s": {}}
    assert RowTag.parse(json.dumps(raw)) is None


def test_a_bare_number_in_a_deadline_cell_is_refused(world):
    world.task(world.alpha, deadline="2027-01-10")
    world.sync()
    world.sheet.edit("alpha", "T1", "deadline", "1900-01-04")  # what Google shows after typing "5"
    world.sync()
    assert world.alpha.get_task("T1").deadline == "2027-01-10"


def test_an_owner_from_another_business_is_refused(world):
    world.task(world.alpha, owner="Ana")
    world.sync()
    world.sheet.edit("alpha", "T1", "owner", "Bela")  # Bela works at beta
    world.sync()
    assert world.alpha.get_task("T1").owner == "Ana"


def test_a_row_naming_an_unknown_business_is_ignored(world):
    world.task(world.alpha)
    world.sync()
    tab, index, tag = world.sheet.rows_of("alpha", "T1")[0]
    forged = RowTag(business="gamma", task_id="T1", draw_id=tag.draw_id, fields=tag.fields, drawn=tag.drawn,
                    base=tag.base)
    world.sheet.grid[tab][index][0] = forged.dump()
    world.sheet.grid[tab][index][7] = True
    report = world.sync()
    assert world.alpha.get_task("T1").status == "open" and not report.error


def test_one_business_failing_does_not_block_the_other(world):
    world.task(world.alpha, owner="Ana")
    world.task(world.beta)
    world.sync()
    world.sheet.edit("alpha", "T1", "owner", "Zorro")
    world.sheet.edit("beta", "T1", "done", True)
    world.sync()
    assert world.beta.get_task("T1").status == "done"


# --- push today is for today -------------------------------------------------

def test_push_today_clears_itself_after_midnight(world):
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "push", True)
    world.sync()
    world.sync(minutes=60)
    assert world.alpha.get_task("T1").push_today is True  # same day
    world.sync(minutes=24 * 60)
    assert world.alpha.get_task("T1").push_today is False
    assert world.alpha.task_history("T1")[-1]["by"] == "Jarvis (page)"


def test_a_busy_store_is_retried_next_round_without_bothering_the_owner(world, monkeypatch):
    import sqlite3
    from jarvis.store import BusinessStore
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "done", True)
    real = BusinessStore.change_task

    def busy(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(BusinessStore, "change_task", busy)
    writes = world.sheet.writes
    report = world.sync()
    assert world.alpha.get_task("T1").status == "open" and kinds(world.alpha) == []
    assert report.error and world.sheet.writes == writes  # the tick was not wiped from the page
    monkeypatch.setattr(BusinessStore, "change_task", real)
    world.sync()
    assert world.alpha.get_task("T1").status == "done"
