"""What the page shows, and where."""

from datetime import timedelta

from jarvis.page.model import RowTag
from jarvis.page.preview import to_html
from jarvis.page.view import HEARTBEAT_COL, HEARTBEAT_ROW, Connection, draw
from tests.page.conftest import stamp


def page(world, **more):
    return draw(world.registry, world.store, world.now, world.config, draw_id="d", **more)


def section_of(tab, needle):
    """The section title above the first row that mentions `needle`."""
    title = None
    for row in tab.rows:
        if row[1].kind == "section":
            title = row[1].value
        if any(needle in str(cell.value) for cell in row[1:]):
            return title
    return None


def test_today_sorts_tasks_into_late_due_pushed_silent(world):
    world.task(world.alpha, "Late one", deadline="2027-01-03")
    world.task(world.alpha, "Due one", deadline="2027-01-05")
    world.task(world.alpha, "Pushed one", deadline="2027-01-20", push_today=True)
    world.task(world.alpha, "Silent one", days_old=4)
    world.task(world.alpha, "Fine one", deadline="2027-01-20")
    today = page(world)[0]
    assert section_of(today, "Late one") == "🔴 Late"
    assert section_of(today, "Due one") == "🟡 Due today"
    assert section_of(today, "Pushed one") == "🔥 Pushed today"
    assert section_of(today, "Silent one") == "💤 Silent (no news)"
    assert section_of(today, "Fine one") is None


def test_a_task_shows_once_on_today_even_with_two_reasons(world):
    world.task(world.alpha, "Late and silent", deadline="2027-01-01", days_old=5)
    today = page(world)[0]
    rows = [r for r in today.rows if RowTag.parse(r[0].value)]
    assert len(rows) == 1
    assert rows[0][6].value == "4 days late, silent 5 days"


def test_quiet_day_says_so(world):
    world.task(world.alpha, "Fine", deadline="2027-01-20")
    assert "Nothing urgent today" in str(page(world)[0].values())


def test_today_is_the_business_own_day(world):
    # 23:30 UTC on the 4th is already the 5th in Jakarta.
    world.now = world.now.replace(hour=6, minute=30) - timedelta(days=0)
    world.task(world.alpha, "Due", deadline="2027-01-05")
    assert section_of(page(world)[0], "Due") == "🟡 Due today"


def test_done_tab_only_keeps_recent_closings(world):
    world.task(world.alpha, "Closed lately", status="done", days_old=2)
    world.task(world.alpha, "Closed long ago", status="done", days_old=30)
    text = str(page(world)[2].values())
    assert "Closed lately" in text and "Closed long ago" not in text


def test_status_lines(world):
    assert "not connected to WhatsApp yet" in str(page(world)[0].values())
    assert "🟢 connected" in str(page(world, connection=Connection(True))[0].values())
    assert "NOT connected" in str(page(world, connection=Connection(False))[0].values())
    assert page(world)[0].rows[HEARTBEAT_ROW][HEARTBEAT_COL].value == "5 Jan 10:00"


def test_summary_counts_today_and_yesterday(world):
    from jarvis.types import Task
    for days in (0, 0, 1):
        task = Task(id="", name="x", owner=None, asked_by=None, deadline=None, deadline_time=None, items=[],
                    notes=[], status="open")
        world.alpha.create_task(task, by="Adi", at=stamp(world.now - timedelta(days=days)), source_message_id=None)
    text = str(page(world)[0].values())
    assert "Today: 2 new, 0 finished, 0 late, 0 silent, 3 still open · Yesterday: 1 new, 0 finished" in text


def test_notes_tab_lists_what_jarvis_could_not_do(world):
    world.alpha.add_attention(kind="model_error", detail="timeout", message_id="m1", at=stamp(world.now))
    world.alpha.add_attention(kind="model_error", detail="very old", message_id="m0",
                              at=stamp(world.now - timedelta(days=40)))
    text = str(page(world)[3].values())
    assert "Alpha · Jarvis could not read: timeout" in text and "very old" not in text


def test_indonesian_is_the_default_language(world):
    from jarvis.page.config import PageConfig
    tabs = draw(world.registry, world.store, world.now, PageConfig(), draw_id="d")
    assert [t.name for t in tabs] == ["Hari ini", "Semua tugas", "Selesai", "Catatan Jarvis"]


def test_every_row_has_the_same_width_and_the_tag_stays_hidden_in_the_preview(world):
    world.task(world.alpha, "Kirim <cat>", deadline="2027-01-05")
    tabs = page(world)
    assert {len(row) for tab in tabs for row in tab.rows} == {9}
    html = to_html(tabs)
    assert "Kirim &lt;cat&gt;" in html and '"draw_id"' not in html and '{"b"' not in html


def test_every_note_kind_has_words_in_both_languages():
    from jarvis.page.config import WORDS
    assert set(WORDS["id"]["kinds"]) == set(WORDS["en"]["kinds"])
    assert {"send_failed", "reply_not_sent", "connection_gap", "message_not_stored"} <= set(WORDS["id"]["kinds"])


def test_last_message_time_comes_from_people_not_from_jarvis(world):
    from tests.conftest import msg
    world.alpha.save_message(msg("halo", mid="m1", minute=-30), "Ana")
    world.alpha.save_message(msg("siap", mid="m2", minute=-5), "Jarvis")
    assert "Last message | 5 Jan 09:30" in world_text(world)


def world_text(world):
    return "\n".join(" | ".join(str(c.value) for c in row[1:]) for row in page(world)[0].rows)
