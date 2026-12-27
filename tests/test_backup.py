"""Backups (jarvis/backup.py): a copy that is consistent while Jarvis writes,
never readable without the key, restorable, and thinned out by age.

Every database here is built with the real Store and State, so the real
schema is what gets backed up. All names and texts are invented.
"""

import json
import os
import sqlite3
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from jarvis import backup
from jarvis.backup import BackupError
from jarvis.store import Store
from jarvis.types import IncomingMessage
from jarvis.whatsapp.state import State

NOW = datetime(2026, 12, 27, 3, 0, 0, tzinfo=timezone.utc)  # a Sunday, ISO week 52
MARKER = "MARKER-pesan-contoh-7f3a9c"  # a text that must never be readable in a backup file
STATUS_KEYS = {"ok", "at", "last_ok_at", "file", "bytes", "kept", "error", "offsite"}


@pytest.fixture
def key():
    return Fernet.generate_key().decode()


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """Send every temp file of the code under test to a folder the test can
    look into afterwards: it has to be empty again."""
    folder = tmp_path / "scratch"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def message(n, text="halo"):
    return IncomingMessage(group_id="sim:alpha", sender_id="s1", sender_name="Sari",
                           sent_at=NOW - timedelta(minutes=n), message_id=f"m{n}", text=text)


def make_db(folder: Path, messages: int = 5) -> Path:
    """A small database with rows in the brain's tables and the connection's."""
    path = folder / "live" / "jarvis.db"
    store = Store(path)
    alpha, beta = store.for_business("alpha"), store.for_business("beta")
    for n in range(messages):
        alpha.save_message(message(n, f"{MARKER} {n}"), "Sari")
    alpha.seed_task(name=f"antar barang {MARKER}", owner="Sari")
    beta.seed_task(name="hitung stok")
    alpha.add_routine_run(routine_key="buka", due_date="2026-12-27", task_id="T1", at="2026-12-27T00:00:00+00:00")
    store.close()
    state = State(path)
    state.set_status(note=MARKER)
    state.add_gap(1.0, 2.0)
    state.close()
    return path


def counts(db_file: Path) -> dict:
    conn = sqlite3.connect(str(db_file))
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"
                                             " AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    finally:
        conn.close()


def dump(db_file: Path) -> list:
    conn = sqlite3.connect(str(db_file))
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def touch_backup(dest: Path, moment: datetime) -> str:
    dest.mkdir(parents=True, exist_ok=True)
    name = backup.archive_name(moment)
    (dest / name).write_bytes(b"x")
    return name


# --- the key ---------------------------------------------------------------

def test_key_from_env_prefers_the_backup_key(key):
    other = Fernet.generate_key().decode()
    assert backup.key_from_env({"JARVIS_BACKUP_KEY": key, "JARVIS_BUNDLE_KEY": other}) == key
    assert backup.key_from_env({"JARVIS_BUNDLE_KEY": f" {other}\n"}) == other


@pytest.mark.parametrize("env", [{}, {"JARVIS_BACKUP_KEY": "  "}, {"JARVIS_BACKUP_KEY": "not-a-key"},
                                 {"JARVIS_BUNDLE_KEY": "c2hvcnQ="}])
def test_no_key_or_an_unusable_key_is_an_error(env):
    with pytest.raises(BackupError) as err:
        backup.key_from_env(env)
    for value in env.values():
        if value.strip():
            assert value.strip() not in str(err.value)  # the key never shows in an error


@pytest.mark.parametrize("bad", ["", "not-a-key"])
def test_bad_key_writes_no_file_and_leaves_nothing_behind(tmp_path, scratch, bad):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    with pytest.raises(BackupError):
        backup.make_backup(db, dest, bad, NOW)
    assert not dest.exists() or list(dest.iterdir()) == []
    assert list(scratch.iterdir()) == []


# --- the snapshot ------------------------------------------------------------

def test_snapshot_while_another_connection_writes(tmp_path, scratch):
    path = tmp_path / "live" / "jarvis.db"
    writer = Store(path)  # stays open: its rows stay in the WAL file, not yet in the main file
    alpha = writer.for_business("alpha")
    for n in range(50):
        alpha.save_message(message(n), "Sari")
    wal = Path(str(path) + "-wal")
    assert wal.is_file() and wal.stat().st_size > 0
    raw_copy = tmp_path / "raw.db"
    raw_copy.write_bytes(path.read_bytes())
    assert counts(raw_copy).get("messages", 0) < 50  # why the raw file is never copied

    second = Store(path, busy_timeout_ms=200)
    snap = tmp_path / "snap.db"
    with second.for_business("alpha").transaction():  # an open write transaction, not committed
        second.for_business("alpha").save_message(message(999), "Sari")
        rows = backup.snapshot(path, snap)
    assert rows["messages"] == 50  # everything committed, nothing half-written
    assert counts(snap)["messages"] == 50
    assert not Path(str(snap) + "-wal").exists()  # the snapshot is one complete file
    assert writer.for_business("alpha").message_count("sim:alpha") == 51  # the writer was not disturbed
    writer.close()
    second.close()


def test_backups_while_a_thread_keeps_writing(tmp_path, scratch, key):
    """The real situation: Jarvis writes all the time. Every backup made
    meanwhile opens, is sound, and holds a whole number of transactions."""
    import threading
    path = make_db(tmp_path, messages=0)
    stop = threading.Event()

    def keep_writing():
        store = Store(path)
        alpha, n = store.for_business("alpha"), 0
        while not stop.is_set():
            with alpha.transaction():  # two rows that belong together
                alpha.save_message(message(n), "Sari")
                alpha.save_message(message(n + 1), "Sari")
            n += 2
        store.close()

    writer = threading.Thread(target=keep_writing)
    writer.start()
    try:
        seen = []
        for round_ in range(5):
            made = backup.make_backup(path, tmp_path / "backups", key, NOW + timedelta(seconds=round_))
            seen.append(backup.verify(made, key)["messages"])
    finally:
        stop.set()
        writer.join()
    assert all(n % 2 == 0 for n in seen) and seen == sorted(seen)
    assert list(scratch.iterdir()) == []


def test_snapshot_of_a_missing_database_makes_nothing(tmp_path):
    missing = tmp_path / "nowhere" / "jarvis.db"
    with pytest.raises(BackupError):
        backup.snapshot(missing, tmp_path / "snap.db")
    assert not missing.exists() and not (tmp_path / "snap.db").exists()


def test_a_snapshot_that_fails_integrity_is_refused(tmp_path, scratch, key, monkeypatch):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    monkeypatch.setattr(backup, "integrity_problems", lambda db_file: ["row 3 missing from index"])
    with pytest.raises(BackupError):
        backup.snapshot(db, tmp_path / "snap.db")
    assert not (tmp_path / "snap.db").exists()
    with pytest.raises(BackupError):
        backup.make_backup(db, dest, key, NOW)
    assert not dest.exists() or list(dest.iterdir()) == []
    assert list(scratch.iterdir()) == []


def test_integrity_problems_sees_a_damaged_file(tmp_path):
    db = make_db(tmp_path, messages=400)
    assert backup.integrity_problems(db) == []
    data = bytearray(db.read_bytes())
    data[5000:9000] = b"\xff" * 4000
    db.write_bytes(bytes(data))
    assert backup.integrity_problems(db)


# --- backup, verify, restore -------------------------------------------------

def test_round_trip_gives_the_same_rows_and_extras(tmp_path, scratch, key):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    local = tmp_path / "live" / "local"
    local.mkdir()
    (local / "ids.json").write_text('{"Sari": "id-1"}')
    (local / "whatsapp.json").write_text('{"dry_run": true}')
    extras = [local / "ids.json", local / "whatsapp.json", local / "learning.json"]  # the last one is missing

    made = backup.make_backup(db, dest, key, NOW, extras=extras)

    assert made.name == "jarvis-20261227-030000Z.tar.gz.enc"
    assert [p.name for p in dest.iterdir()] == [made.name]
    assert stat.S_IMODE(made.stat().st_mode) == 0o600
    assert list(scratch.iterdir()) == []
    assert backup.verify(made, key) == counts(db)
    assert list(scratch.iterdir()) == []

    target = tmp_path / "restored"
    written = backup.restore(made, key, target)
    assert sorted(str(p.relative_to(target)) for p in written) == ["jarvis.db", "local/ids.json",
                                                                 "local/whatsapp.json"]
    assert dump(target / "jarvis.db") == dump(db)
    assert counts(target / "jarvis.db") == counts(db)
    assert (target / "local" / "ids.json").read_text() == '{"Sari": "id-1"}'
    assert (target / "local" / "whatsapp.json").read_text() == '{"dry_run": true}'
    assert not (target / "local" / "learning.json").exists()
    assert sorted(p.name for p in target.iterdir()) == ["jarvis.db", "local"]  # no staging folder left
    assert stat.S_IMODE((target / "jarvis.db").stat().st_mode) == 0o600
    assert list(scratch.iterdir()) == []
    # The restored file is a database Jarvis can open and use.
    store = Store(target / "jarvis.db")
    assert [t.name for t in store.for_business("beta").tasks()] == ["hitung stok"]
    store.close()


def test_backup_file_shows_nothing_readable(tmp_path, scratch, key):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    extra = tmp_path / "ids.json"
    extra.write_text(json.dumps({"name": MARKER}))
    made = backup.make_backup(db, dest, key, NOW, extras=[extra])
    data = made.read_bytes()
    assert MARKER.encode() in db.read_bytes()  # the test would notice if the marker were not in the db at all
    assert MARKER.encode() not in data
    assert b"SQLite format 3" not in data and b"jarvis.db" not in data
    assert key.encode() not in data


def test_two_extras_with_the_same_name_are_refused(tmp_path, scratch, key):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "ids.json").write_text("{}")
    with pytest.raises(BackupError):
        backup.make_backup(db, dest, key, NOW, extras=[tmp_path / "a" / "ids.json", tmp_path / "b" / "ids.json"])
    assert not dest.exists() or list(dest.iterdir()) == []


@pytest.mark.parametrize("broken_step", ["_encrypt", "verify"])
def test_a_failing_step_leaves_no_file_anywhere(tmp_path, scratch, key, monkeypatch, broken_step):
    db, dest = make_db(tmp_path), tmp_path / "backups"

    def fail(*args, **kwargs):
        raise OSError("disk went away")
    monkeypatch.setattr(backup, broken_step, fail)
    with pytest.raises(Exception):
        backup.make_backup(db, dest, key, NOW)
    assert not dest.exists() or list(dest.iterdir()) == []
    assert list(scratch.iterdir()) == []


def test_backup_whose_rows_differ_from_the_snapshot_is_thrown_away(tmp_path, scratch, key, monkeypatch):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    monkeypatch.setattr(backup, "verify", lambda backup_file, key: {"messages": 1})
    with pytest.raises(BackupError):
        backup.make_backup(db, dest, key, NOW)
    assert list(dest.iterdir()) == []


def test_wrong_key_fails_cleanly(tmp_path, scratch, key):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    made = backup.make_backup(db, dest, key, NOW)
    wrong = Fernet.generate_key().decode()
    with pytest.raises(BackupError) as err:
        backup.verify(made, wrong)
    assert wrong not in str(err.value) and str(tmp_path) not in str(err.value)
    target = tmp_path / "restored"
    with pytest.raises(BackupError):
        backup.restore(made, wrong, target)
    assert not target.exists() or list(target.iterdir()) == []
    with pytest.raises(BackupError):
        backup.verify(made, "not-a-key")
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("damage", ["truncated", "flipped", "empty", "not_a_tar"])
def test_a_damaged_file_fails_cleanly(tmp_path, scratch, key, damage):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    made = backup.make_backup(db, dest, key, NOW)
    data = bytearray(made.read_bytes())
    if damage == "truncated":
        data = data[: len(data) // 2]
    elif damage == "flipped":
        data[len(data) // 2] ^= 0x01
    elif damage == "empty":
        data = bytearray()
    else:
        data = bytearray(Fernet(key.encode()).encrypt(b"this is no archive"))
    made.write_bytes(bytes(data))
    with pytest.raises(BackupError):
        backup.verify(made, key)
    target = tmp_path / "restored"
    with pytest.raises(BackupError):
        backup.restore(made, key, target)
    assert not target.exists() or list(target.iterdir()) == []
    assert list(scratch.iterdir()) == []


def test_verify_of_a_missing_file_is_a_backup_error(tmp_path, key):
    with pytest.raises(BackupError):
        backup.verify(tmp_path / "jarvis-20261227-030000Z.tar.gz.enc", key)


def test_an_archive_with_a_strange_member_is_refused(tmp_path, scratch, key):
    """A backup file made by someone else may not write outside the target."""
    import io
    import tarfile
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo("../outside.txt")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
    bad = tmp_path / "jarvis-20261227-030000Z.tar.gz.enc"
    bad.write_bytes(Fernet(key.encode()).encrypt(buffer.getvalue()))
    with pytest.raises(BackupError):
        backup.restore(bad, key, tmp_path / "restored" / "deep")
    assert not (tmp_path / "restored" / "outside.txt").exists()
    assert not (tmp_path / "outside.txt").exists()


def test_restore_refuses_to_overwrite(tmp_path, scratch, key):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    extra = tmp_path / "ids.json"
    extra.write_text('{"new": 1}')
    made = backup.make_backup(db, dest, key, NOW, extras=[extra])

    target = tmp_path / "restored"
    target.mkdir()
    (target / "jarvis.db").write_text("the live database")
    with pytest.raises(BackupError):
        backup.restore(made, key, target)
    assert (target / "jarvis.db").read_text() == "the live database"
    assert sorted(p.name for p in target.iterdir()) == ["jarvis.db"]

    # Only an extras file in the way: also refused, and the database is not written either.
    other = tmp_path / "other"
    (other / "local").mkdir(parents=True)
    (other / "local" / "ids.json").write_text('{"old": 1}')
    with pytest.raises(BackupError):
        backup.restore(made, key, other)
    assert not (other / "jarvis.db").exists()
    assert (other / "local" / "ids.json").read_text() == '{"old": 1}'

    # The live database itself: restoring into its folder is refused the same way.
    with pytest.raises(BackupError):
        backup.restore(made, key, db.parent)
    assert counts(db)["messages"] == 5


def test_restore_with_force_replaces_and_drops_the_old_wal(tmp_path, scratch, key):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    made = backup.make_backup(db, dest, key, NOW)
    target = tmp_path / "restored"
    target.mkdir()
    (target / "jarvis.db").write_text("old")
    # Leftovers of the old database: SQLite would apply them to the new file.
    (target / "jarvis.db-wal").write_text("old wal")
    (target / "jarvis.db-shm").write_text("old shm")
    backup.restore(made, key, target, force=True)
    assert sorted(p.name for p in target.iterdir()) == ["jarvis.db"]
    assert dump(target / "jarvis.db") == dump(db)


# --- retention ---------------------------------------------------------------

def test_archive_name_is_utc():
    jakarta = timezone(timedelta(hours=7))
    assert backup.archive_name(datetime(2026, 12, 27, 6, 5, 9, tzinfo=jakarta)) == "jarvis-20261226-230509Z.tar.gz.enc"


def test_prune_fifteen_daily_files(tmp_path):
    dest = tmp_path / "backups"
    names = [touch_backup(dest, NOW - timedelta(days=d)) for d in range(15)]  # newest first
    deleted = backup.prune(dest, NOW, daily=14, weekly=0)
    assert deleted == [names[14]]
    assert sorted(p.name for p in dest.iterdir()) == sorted(names[:14])
    assert backup.prune(dest, NOW, daily=14, weekly=0) == []


def test_prune_keeps_only_the_newest_of_a_day(tmp_path):
    dest = tmp_path / "backups"
    early = touch_backup(dest, NOW.replace(hour=1))
    late = touch_backup(dest, NOW.replace(hour=2))
    newest = touch_backup(dest, NOW)
    yesterday_early = touch_backup(dest, NOW - timedelta(days=1, hours=2))
    yesterday_late = touch_backup(dest, NOW - timedelta(days=1))
    assert sorted(backup.prune(dest, NOW)) == sorted([early, late, yesterday_early])
    assert sorted(p.name for p in dest.iterdir()) == sorted([newest, yesterday_late])


def test_prune_days_and_weeks_together(tmp_path):
    dest = tmp_path / "backups"
    names = {d: touch_backup(dest, NOW - timedelta(days=d)) for d in range(70)}
    backup.prune(dest, NOW)
    # NOW is a Sunday, the last day of its ISO week: the newest backup of each
    # of the 8 weeks is a Sunday. Two of those Sundays are also among the 14 days.
    keep = set(range(14)) | {7 * w for w in range(8)}
    assert len(keep) == 20
    assert sorted(p.name for p in dest.iterdir()) == sorted(names[d] for d in keep)


def test_prune_week_rule_in_the_middle_of_a_week(tmp_path):
    dest = tmp_path / "backups"
    wednesday = datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc)
    names = {d: touch_backup(dest, wednesday - timedelta(days=d)) for d in range(30)}
    backup.prune(dest, wednesday, daily=2, weekly=3)
    # Days: Wed 23 and Tue 22. Weeks: this one (newest: Wed 23), then Sun 20 and Sun 13.
    assert sorted(p.name for p in dest.iterdir()) == sorted(names[d] for d in (0, 1, 3, 10))


def test_prune_never_deletes_the_newest(tmp_path):
    dest = tmp_path / "backups"
    old = touch_backup(dest, NOW - timedelta(days=400))
    older = touch_backup(dest, NOW - timedelta(days=401))
    assert backup.prune(dest, NOW) == [older]
    assert [p.name for p in dest.iterdir()] == [old]
    assert backup.prune(dest, NOW, daily=0, weekly=0) == []
    assert [p.name for p in dest.iterdir()] == [old]


def test_prune_leaves_foreign_files_alone(tmp_path):
    dest = tmp_path / "backups"
    touch_backup(dest, NOW)
    foreign = ["notes.txt", "jarvis-20200101-000000Z.tar.gz.enc.part", "jarvis-20200101-000000Z.tar.gz",
               "other-20200101-000000Z.tar.gz.enc", "jarvis-20209999-000000Z.tar.gz.enc",
               "xjarvis-20200101-000000Z.tar.gz.enc"]
    for name in foreign:
        (dest / name).write_text("mine")
    (dest / "jarvis-20200102-000000Z.tar.gz.enc").mkdir()  # a folder with a matching name is not a backup
    assert backup.prune(dest, NOW, daily=0, weekly=0) == []
    assert sorted(p.name for p in dest.iterdir() if p.is_file()) == sorted(foreign + [backup.archive_name(NOW)])
    assert (dest / "jarvis-20200102-000000Z.tar.gz.enc").is_dir()


def test_prune_of_a_missing_folder_deletes_nothing(tmp_path):
    assert backup.prune(tmp_path / "nothing-here", NOW) == []


def test_list_backups_is_oldest_first(tmp_path):
    dest = tmp_path / "backups"
    b = touch_backup(dest, NOW)
    a = touch_backup(dest, NOW - timedelta(days=3))
    (dest / "notes.txt").write_text("x")
    assert [p.name for p in backup.list_backups(dest)] == [a, b]


# --- run_once ----------------------------------------------------------------

def test_run_once_writes_the_exact_status(tmp_path, scratch, key):
    db, dest, status_file = make_db(tmp_path), tmp_path / "backups", tmp_path / "status" / "backup.json"
    status_file.parent.mkdir()
    touch_backup(dest, NOW - timedelta(days=300))
    touch_backup(dest, NOW - timedelta(days=301))
    seen = []

    status = backup.run_once(db, dest, {"JARVIS_BUNDLE_KEY": key}, NOW, offsite=seen.append,
                             status_file=status_file)

    name = "jarvis-20261227-030000Z.tar.gz.enc"
    assert status == {"ok": True, "at": "2026-12-27T03:00:00+00:00", "last_ok_at": "2026-12-27T03:00:00+00:00",
                      "file": name, "bytes": (dest / name).stat().st_size, "kept": 1, "error": None,
                      "offsite": {"ok": True, "at": "2026-12-27T03:00:00+00:00", "error": None}}
    assert seen == [dest / name]
    assert json.loads(status_file.read_text()) == status
    assert [p.name for p in status_file.parent.iterdir()] == ["backup.json"]  # no half-written file beside it
    assert [p.name for p in dest.iterdir()] == [name]
    assert list(scratch.iterdir()) == []


def test_run_once_without_offsite_says_null(tmp_path, scratch, key):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    status = backup.run_once(db, dest, {"JARVIS_BACKUP_KEY": key}, NOW)
    assert set(status) == STATUS_KEYS
    assert status["ok"] is True and status["offsite"] is None and status["kept"] == 1


def test_run_once_never_raises_and_keeps_last_ok_at(tmp_path, scratch, key):
    db, dest, status_file = make_db(tmp_path), tmp_path / "backups", tmp_path / "backup.json"
    assert backup.run_once(db, dest, {"JARVIS_BACKUP_KEY": key}, NOW, status_file=status_file)["ok"]
    later = NOW + timedelta(days=1)
    called = []

    status = backup.run_once(db, dest, {}, later, offsite=called.append, status_file=status_file)  # no key

    assert status == {"ok": False, "at": "2026-12-28T03:00:00+00:00", "last_ok_at": "2026-12-27T03:00:00+00:00",
                      "file": None, "bytes": None, "kept": 1, "error": status["error"], "offsite": None}
    assert isinstance(status["error"], str) and status["error"]
    assert called == []  # nothing to send away
    assert json.loads(status_file.read_text()) == status
    assert len(list(dest.iterdir())) == 1

    # A third run that fails for another reason still remembers the good one.
    status = backup.run_once(tmp_path / "gone.db", dest, {"JARVIS_BACKUP_KEY": key}, later + timedelta(days=1),
                             status_file=status_file)
    assert status["ok"] is False and status["last_ok_at"] == "2026-12-27T03:00:00+00:00"
    assert not (tmp_path / "gone.db").exists()


def test_run_once_first_failure_has_no_last_ok_at(tmp_path, scratch):
    status_file = tmp_path / "backup.json"
    status_file.write_text("{ this is not json")
    status = backup.run_once(make_db(tmp_path), tmp_path / "backups", {}, NOW, status_file=status_file)
    assert set(status) == STATUS_KEYS
    assert status["ok"] is False and status["last_ok_at"] is None and status["kept"] == 0
    assert json.loads(status_file.read_text()) == status


def test_run_once_errors_show_no_path_key_or_content(tmp_path, scratch, key, monkeypatch):
    db, dest = make_db(tmp_path), tmp_path / "backups"

    def fail(*args, **kwargs):
        raise RuntimeError(f"secret {key} in {tmp_path} with {MARKER}")
    monkeypatch.setattr(backup, "_encrypt", fail)
    status = backup.run_once(db, dest, {"JARVIS_BACKUP_KEY": key}, NOW)
    assert status["ok"] is False and status["file"] is None
    assert "RuntimeError" in status["error"]
    for secret in (key, str(tmp_path), MARKER, "secret"):
        assert secret not in status["error"]
    bad_key = "this-is-not-a-usable-key"
    status = backup.run_once(db, dest, {"JARVIS_BACKUP_KEY": bad_key}, NOW)
    assert status["ok"] is False and bad_key not in json.dumps(status)
    assert not dest.exists() or list(dest.iterdir()) == []


def test_run_once_records_an_offsite_failure_without_failing(tmp_path, scratch, key):
    db, dest, status_file = make_db(tmp_path), tmp_path / "backups", tmp_path / "backup.json"

    def offsite(path):
        raise ConnectionError(f"could not reach the other place with {key} for {path}")
    status = backup.run_once(db, dest, {"JARVIS_BACKUP_KEY": key}, NOW, offsite=offsite, status_file=status_file)
    assert status["ok"] is True and status["error"] is None
    assert status["file"] == "jarvis-20261227-030000Z.tar.gz.enc"
    assert status["last_ok_at"] == "2026-12-27T03:00:00+00:00"
    assert status["offsite"]["ok"] is False and status["offsite"]["at"] == "2026-12-27T03:00:00+00:00"
    assert "ConnectionError" in status["offsite"]["error"]
    assert key not in json.dumps(status) and str(tmp_path) not in json.dumps(status)
    assert json.loads(status_file.read_text()) == status


def test_run_once_survives_a_status_file_it_cannot_write(tmp_path, scratch, key):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    status = backup.run_once(db, dest, {"JARVIS_BACKUP_KEY": key}, NOW,
                             status_file=tmp_path / "no-such-folder" / "deeper" / "backup.json")
    assert status["ok"] is True


def test_run_once_prunes_with_the_given_numbers(tmp_path, scratch, key):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    for d in range(1, 6):
        touch_backup(dest, NOW - timedelta(days=d))
    status = backup.run_once(db, dest, {"JARVIS_BACKUP_KEY": key}, NOW, daily=3, weekly=0)
    assert status["kept"] == 3 and len(list(dest.iterdir())) == 3


def test_run_once_treats_a_time_without_zone_as_utc(tmp_path, scratch, key):
    status = backup.run_once(make_db(tmp_path), tmp_path / "backups", {"JARVIS_BACKUP_KEY": key},
                             NOW.replace(tzinfo=None))
    assert status["at"] == "2026-12-27T03:00:00+00:00" and status["file"] == "jarvis-20261227-030000Z.tar.gz.enc"


# --- the command line --------------------------------------------------------

def test_cli_once_list_verify_restore(tmp_path, scratch, key, capsys):
    db, dest, env = make_db(tmp_path), tmp_path / "backups", {"JARVIS_BACKUP_KEY": key}
    extra = tmp_path / "ids.json"
    extra.write_text("{}")
    status_file = tmp_path / "backup.json"

    code = backup.main(["once", "--db", str(db), "--dest", str(dest), "--extras", str(extra),
                        str(tmp_path / "missing.json"), "--status-file", str(status_file)], env=env, now=NOW)
    out = capsys.readouterr().out
    name = "jarvis-20261227-030000Z.tar.gz.enc"
    assert code == 0 and name in out
    assert json.loads(status_file.read_text())["ok"] is True

    assert backup.main(["list", "--dest", str(dest)], env=env) == 0
    assert name in capsys.readouterr().out

    assert backup.main(["verify", "--file", str(dest / name)], env=env) == 0
    out = capsys.readouterr().out
    assert "messages" in out and "5" in out

    target = tmp_path / "restored"
    assert backup.main(["restore", "--file", str(dest / name), "--to", str(target)], env=env) == 0
    assert counts(target / "jarvis.db") == counts(db)
    assert (target / "local" / "ids.json").read_text() == "{}"
    capsys.readouterr()

    assert backup.main(["restore", "--file", str(dest / name), "--to", str(target)], env=env) != 0  # in the way
    assert backup.main(["restore", "--file", str(dest / name), "--to", str(target), "--force"], env=env) == 0
    out = capsys.readouterr().out
    assert key not in out and MARKER not in out


def test_cli_failures_exit_non_zero_and_say_why(tmp_path, scratch, key, capsys):
    db, dest = make_db(tmp_path), tmp_path / "backups"
    assert backup.main(["once", "--db", str(db), "--dest", str(dest)], env={}, now=NOW) != 0
    assert capsys.readouterr().out.strip()
    assert not dest.exists() or list(dest.iterdir()) == []
    backup.make_backup(db, dest, key, NOW)
    made = backup.list_backups(dest)[0]
    wrong = {"JARVIS_BACKUP_KEY": Fernet.generate_key().decode()}
    assert backup.main(["verify", "--file", str(made)], env=wrong) != 0
    assert backup.main(["restore", "--file", str(made), "--to", str(tmp_path / "r")], env=wrong) != 0
    assert backup.main(["verify", "--file", str(made)], env={}) != 0
    out = capsys.readouterr().out
    assert out.strip() and wrong["JARVIS_BACKUP_KEY"] not in out


def test_cli_restore_has_no_default_target(tmp_path, key):
    with pytest.raises(SystemExit) as stop:
        backup.main(["restore", "--file", str(tmp_path / "x.enc")], env={"JARVIS_BACKUP_KEY": key})
    assert stop.value.code != 0


def test_cli_list_of_an_empty_folder(tmp_path, capsys):
    assert backup.main(["list", "--dest", str(tmp_path / "none")], env={}) == 0
    assert capsys.readouterr().out.strip()
