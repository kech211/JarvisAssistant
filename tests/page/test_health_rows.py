"""The alarm rows on the first tab: since when not connected, spending, the last backup."""

from datetime import timedelta

import jarvis.page.__main__ as cli
from jarvis.health import Backup, Health, Problem, Spend
from jarvis.page.config import WORDS, PageConfig
from jarvis.page.sync import sync_once
from jarvis.page.view import HEARTBEAT_COL, HEARTBEAT_ROW, Connection, draw
from tests.conftest import NOW

GOOD_BACKUP = Backup("ok", last_ok_at=NOW - timedelta(hours=7))


def health(now=NOW, **more):
    return Health(at=now, **{"backup": GOOD_BACKUP, **more})


def outage(since, now=NOW):
    return health(now, state="no_connection", since=since, problems=(Problem("connection", "problem", since=since),))


def rows(world, config=None, **more):
    tab = draw(world.registry, world.store, world.now, config or world.config, draw_id="d", **more)[0]
    return [[(cell.value, cell.kind) for cell in row[1:4]] for row in tab.rows]


def row_with(found, label):
    hits = [row for row in found if row[0][0] == label]
    assert len(hits) == 1, (label, found[:10])
    return hits[0]


def test_without_health_the_page_is_exactly_as_before(world):
    plain = rows(world)
    assert [r[0][0] for r in plain[:5]] == ["", "Jarvis", "Last message", "Page checked", ""]
    assert not any(r[0][0] in ("AI cost", "Backup") for r in plain)


def test_the_new_rows_sit_right_under_page_checked_and_the_heartbeat_stays_put(world):
    drawn = rows(world, health=health(spend=Spend(None, 0.91, 4.0)))
    assert [r[0][0] for r in drawn[:6]] == ["", "Jarvis", "Last message", "Page checked", "AI cost", "Backup"]
    tab = draw(world.registry, world.store, world.now, world.config, draw_id="d", health=health())[0]
    assert tab.rows[HEARTBEAT_ROW][HEARTBEAT_COL].value == "5 Jan 10:00"


def test_not_connected_says_since_when_in_the_warning_style(world):
    since = NOW - timedelta(hours=3, minutes=25)
    drawn = rows(world, health=outage(since), connection=Connection(False))
    text, kind = row_with(drawn, "Jarvis")[1]
    assert kind == "warn"
    assert text == ("🔴 NOT connected to WhatsApp. Down since 05-01 06:35, 3 hours by now."
                    " Messages written in that time were not read")


def test_the_same_in_indonesian(world):
    since = NOW - timedelta(hours=3)
    drawn = rows(world, PageConfig(), health=outage(since), connection=Connection(False))
    assert row_with(drawn, "Jarvis")[1][0] == (
        "🔴 TIDAK terhubung ke WhatsApp. Terputus sejak 05-01 07:00, sudah 3 jam. Pesan selama itu tidak terbaca")


def test_the_duration_moves_in_coarse_steps(world):
    def said(**ago):
        drawn = rows(world, health=outage(NOW - timedelta(**ago)), connection=Connection(False))
        return row_with(drawn, "Jarvis")[1][0].split(", ")[1].split(" by now")[0]
    assert [said(minutes=m) for m in (0, 9, 10, 19, 59)] == [
        "less than 10 minutes", "less than 10 minutes", "10 minutes", "10 minutes", "50 minutes"]
    assert [said(minutes=m) for m in (60, 119, 120)] == ["1 hour", "1 hour", "2 hours"]
    assert [said(hours=h) for h in (47, 48, 73)] == ["47 hours", "2 days", "3 days"]


def test_no_since_line_while_connected_or_just_started_or_when_the_start_is_unknown(world):
    since = NOW - timedelta(hours=3)
    for connection in (Connection(True), Connection(False, starting=True), Connection()):
        text, kind = row_with(rows(world, health=outage(since), connection=connection), "Jarvis")[1]
        assert "since" not in text and kind == "note"
    text, kind = row_with(rows(world, health=outage(None), connection=Connection(False)), "Jarvis")[1]
    assert text == "🔴 NOT connected to WhatsApp" and kind == "warn"


def test_the_spending_row(world):
    drawn = rows(world, health=health(spend=Spend(None, 0.91, 4.0)))
    # Below the warning: a rounded figure ("~"), in steps of 5% of the limit (here 20 cents).
    assert row_with(drawn, "AI cost")[1] == ("~$1.00 of $4.00", "note")
    assert row_with(rows(world, health=health(spend=Spend(None, 3.19, 4.0))), "AI cost")[1] == (
        "~$3.20 of $4.00", "note")
    # From the warning on: to the cent.
    assert row_with(rows(world, health=health(spend=Spend(None, 3.21, 4.0))), "AI cost")[1] == (
        "$3.21 of $4.00 (80%)", "warn")
    assert row_with(rows(world, health=health(spend=Spend(None, 3.2, 4.0))), "AI cost")[1] == (
        "$3.20 of $4.00 (80%)", "warn")
    assert row_with(rows(world, health=health(spend=Spend(None, 4.5, 4.0))), "AI cost")[1] == (
        "$4.50 of $4.00 (LIMIT REACHED)", "warn")
    assert row_with(rows(world, health=health(spend=Spend(None, 1.5, None))), "AI cost")[1] == ("~$1.50", "note")
    assert row_with(rows(world, health=health(spend=Spend(None, 1.53, None))), "AI cost")[1] == ("~$1.50", "note")
    # A small limit: 10-cent steps (5% of it would be finer).
    assert row_with(rows(world, health=health(spend=Spend(None, 0.36, 1.0))), "AI cost")[1] == (
        "~$0.40 of $1.00", "note")
    assert not any(r[0][0] == "AI cost" for r in rows(world, health=health()))  # nothing known: no row


def test_spending_per_business_when_limits_exist(world):
    drawn = rows(world, health=health(spend=Spend(None, 2.1, 10.0), businesses=(
        Spend("alpha", 0.4, 2.0), Spend("beta", 1.7, 2.0), Spend("gone", 9.0, None))))
    start = drawn.index(row_with(drawn, "AI cost"))
    assert drawn[start + 1][:2] == [("", "note"), ("Alpha: ~$0.40 of $2.00", "note")]
    assert drawn[start + 2][:2] == [("", "note"), ("Beta: $1.70 of $2.00 (85%)", "warn")]
    assert drawn[start + 3][0][0] == "Backup"  # a business without a limit gets no row


def test_the_backup_row(world):
    def said(backup):
        return row_with(rows(world, health=health(backup=backup)), "Backup")[1]
    assert said(GOOD_BACKUP) == ("last good one 5 Jan 03:00", "note")
    assert said(Backup("missing")) == ("NONE YET", "warn")
    assert said(Backup("overdue", last_ok_at=NOW - timedelta(hours=40))) == ("OVERDUE: last good one 3 Jan 18:00", "warn")
    assert said(Backup("failed", last_ok_at=NOW - timedelta(hours=7))) == ("FAILED: last good one 5 Jan 03:00", "warn")
    assert said(Backup("failed")) == ("FAILED: none yet", "warn")
    assert said(Backup("unreadable")) == ("FAILED: none yet", "warn")
    assert said(Backup("ok", last_ok_at=NOW - timedelta(hours=7), offsite_ok=False)) == (
        "last good one 5 Jan 03:00 (copy by email failed)", "warn")


def test_every_new_word_exists_in_both_languages():
    assert set(WORDS["id"]) == set(WORDS["en"])
    assert {"down_since", "spending", "backup"} <= set(WORDS["id"])


def test_the_sheet_is_not_rewritten_every_round_while_an_outage_lasts(world):
    """Only the coarse duration changes the row: one rewrite per step, not one per round."""
    since = world.now - timedelta(hours=2, minutes=5)
    writes = 0
    for _ in range(50):
        world.now += timedelta(minutes=1)
        report = sync_once(world.registry, world.store, world.sheet, world.now, world.config,
                           connection=Connection(False), new_id=world._draw_id,
                           health=outage(since, world.now))
        writes += report.wrote
    assert writes == 1  # the first drawing; "2 hours" stays "2 hours" for the 50 minutes after
    report = sync_once(world.registry, world.store, world.sheet, world.now + timedelta(minutes=10), world.config,
                       connection=Connection(False), new_id=world._draw_id,
                       health=outage(since, world.now + timedelta(minutes=10)))
    assert report.wrote  # 3 hours now
    assert "3 hours by now" in world.tab_text("Today")


def test_a_health_that_breaks_while_drawing_falls_back_to_the_old_rows(world):
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("no such thing")
    drawn = rows(world, health=Broken(), connection=Connection(False))
    assert [r[0][0] for r in drawn[:5]] == ["", "Jarvis", "Last message", "Page checked", ""]
    assert row_with(drawn, "Jarvis")[1] == ("🔴 NOT connected to WhatsApp", "note")


def test_the_page_program_reads_health_at_most_once_a_minute_and_survives_a_fault(tmp_path, monkeypatch):
    calls = []

    def pretend(db_path, data_dir, now):
        calls.append((db_path, data_dir))
        if len(calls) == 2:
            raise RuntimeError("the look itself broke")
        return health(now)
    monkeypatch.setattr(cli, "read_health", pretend)
    reader = cli.health_reader(tmp_path / "data" / "jarvis.db")
    first = reader(NOW)
    assert first.at == NOW and calls == [(tmp_path / "data" / "jarvis.db", tmp_path / "data")]
    assert reader(NOW + timedelta(seconds=30)) is first and len(calls) == 1
    # A fault: the last good look is shown a little longer, so the rows do not come and go.
    assert reader(NOW + timedelta(seconds=61)) is first and len(calls) == 2
    assert reader(NOW + timedelta(seconds=125)).at == NOW + timedelta(seconds=125)
    assert cli.health_reader(":memory:")(NOW) is None and len(calls) == 3  # no data folder to look in


def test_a_look_that_fails_now_and_then_keeps_the_last_good_one_for_five_minutes(tmp_path, monkeypatch):
    failing = Health(at=NOW, state="unknown", backup=Backup("unreadable"), unknown=frozenset({"database"}),
                     problems=(Problem("unreadable", "problem"),))
    answers = []

    def pretend(db_path, data_dir, now):
        answer = answers.pop(0)
        if answer is RuntimeError:
            raise RuntimeError("the look itself broke")
        return answer
    monkeypatch.setattr(cli, "read_health", pretend)
    reader = cli.health_reader(tmp_path / "jarvis.db")
    good = health()
    answers[:] = [good, failing, RuntimeError, failing, failing, failing, failing, good]
    seen = [reader(NOW + timedelta(minutes=m)) for m in range(8)]
    # minute 0 good; minutes 1 to 5 the good one is kept; minute 6 it is too old; minute 7 good again
    assert [look is good for look in seen] == [True] * 6 + [False, True]
    assert seen[6] is failing


def test_ten_rounds_of_one_cent_rewrite_the_sheet_at_most_once(world):
    for start, limit in ((0.91, 4.0), (0.31, 1.0), (2.47, None)):
        writes = []
        for cents in range(11):
            world.now += timedelta(minutes=1)
            report = sync_once(world.registry, world.store, world.sheet, world.now, world.config,
                               new_id=world._draw_id,
                               health=health(world.now, spend=Spend(None, round(start + cents / 100, 2), limit)))
            writes.append(bool(report.wrote))
        assert sum(writes[1:]) <= 1, (start, limit, writes)  # the first round draws the new figures
