"""Bugs an independent reviewer found in the first version of the page.

Each test was written by the reviewer to fail, and proves one bug. They all
pass now and stay here so the bugs cannot come back.
"""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from jarvis.page.__main__ import read_connection
from jarvis.page.model import RowTag
from jarvis.page.sync import sync_once


def kinds(bs):
    return [row["kind"] for row in bs.attention()]


# --- A. the owner changes his mind before the page could be redrawn ----------

def test_untick_after_a_failed_write_is_not_silently_thrown_away(world):
    """Owner ticks push, Jarvis saves it, the write to the sheet fails.
    Owner unticks again. The cell now equals what was drawn, so Jarvis sees
    'no edit', keeps push on in the store, and re-ticks the box: the page
    was overwritten by the store without a word."""
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "push", True)
    world.sheet.fail_writes = 1
    world.sync()
    assert world.alpha.get_task("T1").push_today is True
    world.sheet.edit("alpha", "T1", "push", False)  # changed his mind
    world.sync()
    told = bool(world.alpha.attention())
    assert world.alpha.get_task("T1").push_today is False or told


def test_undoing_a_done_tick_while_jarvis_works_is_not_silently_thrown_away(world):
    """Same thing with no failure at all: the untick lands between Jarvis's
    first look and its re-read, so the retry round sees an untouched row."""
    world.task(world.alpha, "A")
    world.sync()
    world.sheet.edit("alpha", "T1", "done", True)
    world.sheet.after_read.append(lambda: world.sheet.edit("alpha", "T1", "done", False))
    world.sync()
    told = bool(world.alpha.attention())
    assert world.alpha.get_task("T1").status == "open" or told


def test_second_edit_of_the_same_cell_after_a_failed_write_is_not_called_a_chat_clash(world):
    """Owner sets a deadline, Jarvis saves it, the write fails. Owner corrects
    the deadline. The store now differs from the tag's base only because of
    the owner's OWN first edit, yet it is judged as 'the chat changed it':
    the correction is refused and the note blames the chat."""
    world.task(world.alpha, deadline="2027-01-10")
    world.sync()
    world.sheet.edit("alpha", "T1", "deadline", "2027-01-12")
    world.sheet.fail_writes = 1
    world.sync()
    world.sheet.edit("alpha", "T1", "deadline", "2027-01-13")  # nobody touched the chat
    world.sync()
    assert kinds(world.alpha) == []
    assert world.alpha.get_task("T1").deadline == "2027-01-13"


def test_second_edit_during_the_retry_is_not_called_a_chat_clash(world):
    """The same, inside one round: first value read, owner retypes, retry."""
    world.task(world.alpha, deadline="2027-01-10")
    world.sync()
    world.sheet.edit("alpha", "T1", "deadline", "2027-01-12")
    world.sheet.after_read.append(lambda: world.sheet.edit("alpha", "T1", "deadline", "2027-01-13"))
    world.sync()
    assert kinds(world.alpha) == []
    assert world.alpha.get_task("T1").deadline == "2027-01-13"


# --- B. a setting that does nothing ------------------------------------------

def test_push_lasts_until_midnight_false_keeps_the_push(world):
    """PAGE.md rule 9 says the setting switches the expiry off. Nothing reads it."""
    world.config = replace(world.config, push_lasts_until_midnight=False)
    world.task(world.alpha)
    world.sync()
    world.sheet.edit("alpha", "T1", "push", True)
    world.sync()
    world.sync(minutes=24 * 60)
    assert world.alpha.get_task("T1").push_today is True


# --- C. rows and tags that came apart ----------------------------------------

def test_sorting_only_the_visible_columns_does_not_move_edits_to_other_tasks(world):
    """The owner selects the visible columns (B..I) and sorts them. The hidden
    tag column stays where it was, so every tag now sits next to another
    task's cells. Jarvis reads that as edits: here beta's task gets alpha's
    deadline, and nobody is told. Nothing checks that the visible task id in
    column C still belongs to the tag."""
    world.task(world.alpha, "Alpha one", deadline="2027-01-20", owner="Ana")
    world.task(world.beta, "Beta one", deadline="2027-02-25", owner="Bima")
    world.sync()
    rows = world.sheet.grid["All tasks"]
    assert RowTag.parse(rows[1][0]).business == "alpha" and RowTag.parse(rows[2][0]).business == "beta"
    rows[1][1:], rows[2][1:] = rows[2][1:], rows[1][1:]  # sorted without column A
    world.sync()
    assert world.alpha.get_task("T1").deadline == "2027-01-20"
    assert world.beta.get_task("T1").deadline == "2027-02-25"


def test_a_tag_pasted_from_another_business_cannot_carry_this_rows_cells_over(world):
    """Requirement 4. The only thing that says which business a row belongs
    to is the tag itself. Beta's tag put on alpha's row (paste, fill-down)
    makes alpha's visible cells change beta's task."""
    world.task(world.alpha, "Alpha one", deadline="2027-01-20")
    world.task(world.beta, "Beta one", deadline="2027-02-25")
    world.sync()
    rows = world.sheet.grid["All tasks"]
    rows[1][0] = rows[2][0]  # alpha's row now carries beta's tag
    assert rows[1][1] == "Alpha"
    world.sync()
    assert world.beta.get_task("T1").deadline == "2027-02-25"


def test_a_deeply_nested_tag_cell_does_not_stop_the_sync(world):
    """RowTag.parse catches ValueError and friends, not RecursionError. One
    such cell (it fits in a Google cell) makes every round raise, so no edit
    of any business is saved until somebody finds and clears that cell."""
    world.task(world.alpha)
    world.task(world.beta)
    world.sync()
    world.sheet.edit("beta", "T1", "done", True)
    world.sheet.grid["Jarvis notes"].append(['{"b":' + "[" * 20000] + [""] * 8)
    world.sync()
    assert world.beta.get_task("T1").status == "done"


# --- D. the connection file ----------------------------------------------------

def test_a_connection_file_with_a_number_for_the_time_does_not_crash(tmp_path):
    """A JavaScript WhatsApp side would naturally write Date.now(). when()
    only catches ValueError, read_connection does not catch TypeError, so
    'sync --once' dies with a traceback and 'sync --every' fails every round
    (the page stops syncing altogether)."""
    path = tmp_path / "wa.json"
    path.write_text(json.dumps({"connected": True, "at": 1799000000}), encoding="utf-8")
    now = datetime(2027, 1, 5, 3, 0, tzinfo=timezone.utc)
    assert read_connection(path, now).connected is False


# --- E. settings ----------------------------------------------------------------

def test_a_number_typed_as_text_in_settings_does_not_stop_the_page(world):
    """load_page_config takes any value for a known key. "3" instead of 3
    (easy to do by hand in settings.json) makes draw() raise TypeError, and
    with it every sync round."""
    from jarvis.page.config import checked
    world.config = checked(world.config, silent_after_days="3")
    world.task(world.alpha)
    report = sync_once(world.registry, world.store, world.sheet, world.now + timedelta(minutes=1), world.config)
    assert report.wrote
