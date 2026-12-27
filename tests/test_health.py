"""One read-only look at everything: connection, spending, backups, waiting work."""

import json
import sqlite3
from datetime import timedelta

from jarvis.health import Health, read_health
from jarvis.whatsapp.state import State
from tests.conftest import NOW

TS = NOW.timestamp()


def running(tmp_path, **notes):
    """A data folder in which Jarvis is connected and a backup was made an hour ago."""
    db = tmp_path / "jarvis.db"
    state = State(db)
    state.set_status(**{"heartbeat_at": TS - 5, "listener": "connected", "session_status": "WORKING",
                        "dry_run": False, "spent_usd": 0.91, "spend_limit_usd": 4.0, **notes})
    state.close()
    return db


def backup_file(tmp_path, **changes):
    status = {"ok": True, "at": iso(hours=1), "last_ok_at": iso(hours=1), "file": "jarvis-1.bak", "bytes": 1000,
              "kept": 3, "error": None, "offsite": None, **changes}
    (tmp_path / "backup.json").write_text(json.dumps(status), encoding="utf-8")


def iso(**ago):
    return (NOW - timedelta(**ago)).isoformat(timespec="seconds")


def look(tmp_path, db=None, at=NOW):
    return read_health(db or tmp_path / "jarvis.db", tmp_path, at)


def kinds(health):
    return sorted(p.kind for p in health.problems)


def only(health, kind):
    found = [p for p in health.problems if p.kind == kind]
    assert len(found) == 1, kinds(health)
    return found[0]


def test_all_well_means_no_problems(tmp_path):
    running(tmp_path)
    backup_file(tmp_path)
    health = look(tmp_path)
    assert isinstance(health, Health) and health.problems == ()
    assert health.state == "connected" and health.since is None
    assert (health.spend.spent, health.spend.limit) == (0.91, 4.0)
    assert health.backup.state == "ok" and health.backup.last_ok_at == NOW - timedelta(hours=1)


def test_listening_only_is_not_a_problem(tmp_path):
    running(tmp_path, dry_run=True)
    backup_file(tmp_path)
    health = look(tmp_path)
    assert health.state == "listening_only" and health.problems == ()


def test_a_data_file_that_never_existed_is_not_an_alarm_and_is_not_created(tmp_path):
    backup_file(tmp_path)
    health = look(tmp_path)
    assert health.state == "never_started" and health.problems == ()
    assert not (tmp_path / "jarvis.db").exists()


def test_a_stopped_program_is_a_problem_since_its_last_sign_of_life(tmp_path):
    running(tmp_path, heartbeat_at=TS - 3 * 3600)
    backup_file(tmp_path)
    problem = only(look(tmp_path), "not_running")
    assert problem.severity == "problem" and problem.since == NOW - timedelta(hours=3)
    assert look(tmp_path).since == problem.since


def test_no_line_to_waha_is_a_problem_since_jarvis_went_deaf(tmp_path):
    running(tmp_path, listener="disconnected", deaf_since=TS - 1200, last_error="secret words from a chat")
    backup_file(tmp_path)
    health = look(tmp_path)
    problem = only(health, "connection")
    assert problem.severity == "problem" and problem.since == NOW - timedelta(minutes=20)
    assert "secret words" not in repr(health)  # no free text from the data file, ever


def test_whatsapp_offline_takes_its_start_from_the_guards_notes(tmp_path):
    running(tmp_path, session_status="SCAN_QR_CODE")
    backup_file(tmp_path)
    assert only(look(tmp_path), "whatsapp_offline").since is None  # the data file does not say since when
    (tmp_path / "alerts.json").write_text(json.dumps(
        {"watching_since": iso(days=2), "incidents": {"connection": {"first_seen": iso(minutes=30)}}}))
    assert only(look(tmp_path), "whatsapp_offline").since == NOW - timedelta(minutes=30)


def test_spending_warns_from_80_percent_and_is_a_problem_at_the_limit(tmp_path):
    backup_file(tmp_path)
    running(tmp_path, spent_usd=3.19)
    assert look(tmp_path).problems == ()
    running(tmp_path, spent_usd=3.2)
    warning = only(look(tmp_path), "spend_warning")
    assert warning.severity == "warning" and warning.business is None
    assert warning.numbers == {"spent": 3.2, "limit": 4.0}
    running(tmp_path, spent_usd=4.0)
    assert only(look(tmp_path), "spend_reached").severity == "problem"
    assert kinds(look(tmp_path)) == ["spend_reached"]  # not a warning as well


def test_spending_per_business(tmp_path):
    backup_file(tmp_path)
    running(tmp_path, business_spend={"alpha": {"spent": 1.7, "limit": 2.0}, "beta": {"spent": 2.5, "limit": 2.0},
                                      "gamma": {"spent": 9.0, "limit": None}})
    health = look(tmp_path)
    assert [(s.business, s.spent, s.limit) for s in health.businesses] == [
        ("alpha", 1.7, 2.0), ("beta", 2.5, 2.0), ("gamma", 9.0, None)]
    assert only(health, "spend_warning").business == "alpha"
    assert only(health, "spend_reached").business == "beta"
    assert only(health, "spend_reached").numbers == {"spent": 2.5, "limit": 2.0}


def test_spending_notes_that_are_missing_or_nonsense_are_left_out(tmp_path):
    backup_file(tmp_path)
    running(tmp_path, spent_usd=None, spend_limit_usd=None)
    assert look(tmp_path).spend is None and look(tmp_path).businesses == ()
    running(tmp_path, business_spend={"alpha": "a lot", "a key with words in it!": {"spent": 1, "limit": 1},
                                      "beta": {"spent": "x", "limit": 2}})
    assert look(tmp_path).businesses == () and look(tmp_path).problems == ()
    running(tmp_path, business_spend=["not", "an", "object"], spend_limit_usd=0)
    assert look(tmp_path).problems == ()  # a limit of nothing is no limit to compare with


def test_no_backup_yet_becomes_a_problem_once_the_guard_ran_26_hours(tmp_path):
    running(tmp_path)
    assert look(tmp_path).backup.state == "missing" and look(tmp_path).problems == ()  # no guard yet
    (tmp_path / "alerts.json").write_text(json.dumps({"watching_since": iso(hours=25)}))
    assert look(tmp_path).problems == ()
    (tmp_path / "alerts.json").write_text(json.dumps({"watching_since": iso(hours=27)}))
    problem = only(look(tmp_path), "backup_overdue")
    assert problem.severity == "problem" and problem.since == NOW - timedelta(hours=27)
    assert look(tmp_path).backup.state == "missing" and look(tmp_path).backup.last_ok_at is None


def test_an_old_backup_is_overdue_after_36_hours(tmp_path):
    running(tmp_path)
    backup_file(tmp_path, at=iso(hours=35), last_ok_at=iso(hours=35))
    assert look(tmp_path).problems == ()
    backup_file(tmp_path, at=iso(hours=37), last_ok_at=iso(hours=37))
    health = look(tmp_path)
    assert only(health, "backup_overdue").numbers == {"hours": 37}
    assert health.backup.state == "overdue"


def test_a_failed_backup_run_is_a_problem(tmp_path):
    running(tmp_path)
    backup_file(tmp_path, ok=False, at=iso(minutes=5), last_ok_at=iso(hours=25), error="disk full at /some/path")
    health = look(tmp_path)
    problem = only(health, "backup_failed")
    assert problem.severity == "problem" and problem.since == NOW - timedelta(minutes=5)
    assert health.backup.state == "failed" and health.backup.last_ok_at == NOW - timedelta(hours=25)
    assert "disk full" not in repr(health)
    backup_file(tmp_path, ok=False, at=iso(minutes=5), last_ok_at=None, error="x")
    assert look(tmp_path).backup.last_ok_at is None and kinds(look(tmp_path)) == ["backup_failed"]


def test_a_failed_copy_elsewhere_is_only_a_warning(tmp_path):
    running(tmp_path)
    backup_file(tmp_path, offsite={"ok": False, "at": iso(hours=1), "error": "mail refused"})
    health = look(tmp_path)
    assert only(health, "backup_offsite").severity == "warning"
    assert health.backup.state == "ok" and health.backup.offsite_ok is False
    backup_file(tmp_path, offsite={"ok": True, "at": iso(hours=1), "error": None})
    assert look(tmp_path).problems == () and look(tmp_path).backup.offsite_ok is True


def test_a_broken_backup_note_is_a_problem_not_a_crash(tmp_path):
    running(tmp_path)
    for text in ("not json", "[1, 2]", '{"ok": true, "last_ok_at": "yesterday"}', '{"ok": true, "last_ok_at": 5}'):
        (tmp_path / "backup.json").write_text(text)
        health = look(tmp_path)
        assert kinds(health) == ["backup_failed"] and health.backup.state == "unreadable", text


def test_messages_waiting_more_than_ten_minutes_mean_the_worker_is_stuck(tmp_path):
    db = running(tmp_path)
    backup_file(tmp_path)
    conn = sqlite3.connect(db)
    add = "INSERT INTO wa_inbox (group_id, short_id, full_id, received_at, message) VALUES ('g', ?, ?, ?, '{}')"
    conn.execute(add, ("m1", "m1", TS - 300))
    conn.commit()
    assert look(tmp_path).problems == () and look(tmp_path).waiting == 1
    conn.execute(add, ("m2", "m2", TS - 660))
    conn.execute("INSERT INTO wa_inbox (group_id, short_id, full_id, received_at, message, state)"
                 " VALUES ('g', 'm0', 'm0', ?, '{}', 'done')", (TS - 9000,))
    conn.commit()
    conn.close()
    problem = only(look(tmp_path), "worker_stuck")
    assert problem.severity == "problem" and problem.since == NOW - timedelta(minutes=11)
    assert problem.numbers == {"waiting": 2}


def test_a_stopped_program_is_reported_once_not_also_as_a_stuck_worker(tmp_path):
    db = running(tmp_path, heartbeat_at=TS - 3600)
    backup_file(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO wa_inbox (group_id, short_id, full_id, received_at, message)"
                 " VALUES ('g', 'm1', 'm1', ?, '{}')", (TS - 3000,))
    conn.commit()
    conn.close()
    assert kinds(look(tmp_path)) == ["not_running"]


def test_a_broken_data_file_is_a_problem_not_a_crash(tmp_path):
    backup_file(tmp_path)
    (tmp_path / "jarvis.db").write_bytes(b"this is not a database at all" * 50)
    health = look(tmp_path)
    assert kinds(health) == ["unreadable"] and health.state == "unknown"
    assert "database" in health.unknown and health.spend is None


def test_a_missing_data_folder_is_not_a_crash(tmp_path):
    health = read_health(tmp_path / "nowhere" / "jarvis.db", tmp_path / "nowhere", NOW)
    assert health.state == "never_started" and health.backup.state == "missing"


def test_looking_changes_nothing_in_the_data_file(tmp_path):
    db = running(tmp_path)
    backup_file(tmp_path)
    before = db.read_bytes()
    for _ in range(3):
        look(tmp_path)
    assert db.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir() if not p.name.startswith("jarvis.db")) == ["backup.json"]


def test_the_limits_can_be_changed(tmp_path):
    running(tmp_path, spent_usd=2.0)
    backup_file(tmp_path)
    health = read_health(tmp_path / "jarvis.db", tmp_path, NOW, limits={"spend_warning_share": 0.5})
    assert kinds(health) == ["spend_warning"]


def test_a_data_file_the_whatsapp_side_never_used_stays_untouched(tmp_path):
    db = tmp_path / "jarvis.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    backup_file(tmp_path)
    before = db.read_bytes()
    health = look(tmp_path)
    assert health.state == "never_started" and health.problems == ()
    assert db.read_bytes() == before


# --- review findings: strictly read-only, and a clock that jumped -------------

import pytest

from jarvis.whatsapp.status import read_status

GOOD = {"heartbeat_at": TS - 5, "listener": "connected", "session_status": "WORKING", "dry_run": False}
STATES = {
    "never_started": {"listener": "connected", "session_status": "WORKING"},
    "not_running": {**GOOD, "heartbeat_at": TS - 121},
    "still_running_at_the_edge": {**GOOD, "heartbeat_at": TS - 120},
    "no_connection": {**GOOD, "listener": "disconnected"},
    "no_listener_note": {"heartbeat_at": TS - 5, "session_status": "WORKING"},
    "whatsapp_offline": {**GOOD, "session_status": "SCAN_QR_CODE"},
    "stopped_and_offline": {**GOOD, "heartbeat_at": TS - 9000, "session_status": "FAILED", "listener": "x"},
    "listening_only": {**GOOD, "dry_run": True},
    "connected": GOOD,
}


@pytest.mark.parametrize("case", sorted(STATES))
def test_health_and_the_status_call_agree_on_every_state(tmp_path, case):
    """health.py works the state out itself (read-only); status.py is the original."""
    db = tmp_path / "jarvis.db"
    state = State(db)
    state.set_status(**STATES[case])
    state.close()
    backup_file(tmp_path)
    mine = look(tmp_path).state  # first: read_status opens the file for writing
    theirs = read_status(db, TS)["state"]
    assert mine == theirs
    if case in ("never_started", "not_running", "no_connection", "whatsapp_offline", "listening_only", "connected"):
        assert mine == case


def test_every_state_of_the_status_call_is_covered():
    from jarvis.whatsapp.status import LINES
    assert set(LINES) <= set(STATES)


def snapshot_of(db):
    """Everything about a data file that a look must leave as it is."""
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return (db.read_bytes(), conn.execute("PRAGMA journal_mode").fetchone()[0],
                conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall(),
                sorted(p.name for p in db.parent.iterdir()))
    finally:
        conn.close()


def restored_file(tmp_path, drop=()):
    """A data file as a restore leaves it: one file, journal mode DELETE, no side files."""
    db = running(tmp_path)
    conn = sqlite3.connect(db)
    for table in drop:
        conn.execute(f"DROP TABLE {table}")
    conn.commit()
    assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    conn.close()
    backup_file(tmp_path)
    return db


def test_looking_changes_nothing_in_a_restored_file(tmp_path):
    db = restored_file(tmp_path)
    before = snapshot_of(db)
    assert before[1] == "delete" and before[3] == ["backup.json", "jarvis.db"]
    for _ in range(3):
        health = look(tmp_path)
    assert health.state == "connected" and health.problems == ()
    assert snapshot_of(db) == before  # same bytes, same journal mode, same tables, no file beside it


@pytest.mark.parametrize("drop", [("wa_sends", "wa_gaps"), ("wa_inbox",), ("wa_inbox", "wa_sends", "wa_gaps", "outbox")])
def test_looking_adds_no_table_to_a_file_that_lacks_some(tmp_path, drop):
    db = restored_file(tmp_path, drop)
    before = snapshot_of(db)
    health = look(tmp_path)
    assert snapshot_of(db) == before
    assert health.state == "connected" and health.waiting == 0 and health.spend.spent == 0.91
    assert read_status(db, TS)["state"] == "connected"  # the original agrees (and, unlike the look, adds its tables)


def test_a_heartbeat_that_is_not_a_number_is_a_problem_not_a_crash(tmp_path):
    running(tmp_path, heartbeat_at="yesterday")
    backup_file(tmp_path)
    assert kinds(look(tmp_path)) == ["unreadable"]


def test_a_last_good_backup_dated_after_now_is_not_believed(tmp_path):
    """The clock jumped ahead once and a backup was stamped with that time:
    without this, health would say "ok" for as long as the jump was wide."""
    running(tmp_path)
    ahead = (NOW + timedelta(days=30)).isoformat(timespec="seconds")
    backup_file(tmp_path, at=ahead, last_ok_at=ahead)
    health = look(tmp_path)
    assert health.backup.state == "overdue" and kinds(health) == ["backup_overdue"]
    assert only(health, "backup_overdue").since is None  # since when is not known
    # A few minutes of difference between two clocks is not a jump.
    near = (NOW + timedelta(minutes=4)).isoformat(timespec="seconds")
    backup_file(tmp_path, at=near, last_ok_at=near)
    assert look(tmp_path).backup.state == "ok"
    # Recovery: the next good backup carries a believable time again.
    backup_file(tmp_path)
    assert look(tmp_path).problems == ()
