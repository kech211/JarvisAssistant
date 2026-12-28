"""The guard: when to mail the owner (the Watch) and when to make a backup."""

import json
import os
import signal
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timedelta

import pytest

import jarvis.guard as guard_module
from jarvis.guard import Guard, Watch
from jarvis.health import Health, Problem
from jarvis.notify import MailError
from jarvis.whatsapp.state import State
from tests.conftest import NOW

MIN = timedelta(minutes=1)
HOUR = timedelta(hours=1)


class PretendMailer:
    def __init__(self):
        self.sent, self.failing, self.file_tries = [], False, 0

    def send(self, subject, body, attachment=None, to=None):
        self.file_tries += attachment is not None
        if self.failing:
            raise MailError("the mail could not be sent (OSError)")
        self.sent.append({"subject": subject, "body": body, "attachment": attachment, "to": to})

    @property
    def subjects(self):
        return [m["subject"] for m in self.sent]


class Scene:
    """A Watch with a pretend mailer and a clock that only moves when told."""

    def __init__(self, folder, mail=True):
        self.folder, self.now, self.lines = folder, NOW, []
        self.mailer = PretendMailer() if mail else None
        self.restart()

    def restart(self):
        self.watch = Watch(self.folder / "alerts.json", self.mailer, label="Lab", log=self.lines.append)

    def round(self, *problems, after=MIN, unknown=()):
        self.now += after
        self.watch.round(Health(at=self.now, problems=tuple(problems), unknown=frozenset(unknown)), self.now)

    def good(self, looks=3, *problems):
        """Three good looks in a row: what it takes for an incident to count as over."""
        for _ in range(looks):
            self.round(*problems)

    @property
    def subjects(self):
        return self.mailer.subjects


@pytest.fixture
def scene(tmp_path):
    return Scene(tmp_path)


def down(since=None, kind="connection"):
    return Problem(kind, "problem", since=since)


def test_no_problems_no_mail_no_log(scene):
    for _ in range(5):
        scene.round()
    assert scene.subjects == [] and scene.lines == []


def test_an_outage_is_mailed_once_after_ten_minutes(scene):
    start = scene.now + MIN
    for _ in range(10):  # minutes 1 to 10: lasted 0 to 9 minutes
        scene.round(down(start))
    assert scene.subjects == []
    scene.round(down(start))
    assert len(scene.subjects) == 1 and scene.subjects[0].startswith("[Jarvis Lab] PROBLEM")
    body = scene.mailer.sent[0]["body"]
    assert "5 Jan 2027 10:01 WIB" in body and "not read" in body
    for _ in range(30):
        scene.round(down(start))
    assert len(scene.subjects) == 1  # once per incident


def test_an_outage_without_a_known_start_counts_from_when_the_guard_first_saw_it(scene):
    for _ in range(10):
        scene.round(down(kind="whatsapp_offline"))
    assert scene.subjects == []
    scene.round(down(kind="whatsapp_offline"))
    assert len(scene.subjects) == 1 and "5 Jan 2027 10:01 WIB" in scene.mailer.sent[0]["body"]


def test_an_old_outage_seen_for_the_first_time_waits_two_minutes_to_be_sure(scene):
    """Right after a restart of everything Jarvis looks "down since long ago" for a moment."""
    start = scene.now - HOUR
    scene.round(down(start))
    scene.round(down(start))
    assert scene.subjects == []
    scene.round(down(start))
    assert len(scene.subjects) == 1


def test_a_short_outage_is_never_mailed(scene):
    start = scene.now
    for _ in range(5):
        scene.round(down(start))
    scene.good()
    assert scene.subjects == []
    assert json.loads((scene.folder / "alerts.json").read_text())["incidents"] == {}


def test_recovery_is_mailed_once_with_the_duration(scene):
    start = scene.now
    for _ in range(11):
        scene.round(down(start))
    scene.round(down(start), after=3 * HOUR)
    scene.good()
    assert len(scene.subjects) == 2 and scene.subjects[1].startswith("[Jarvis Lab] RECOVERED")
    body = scene.mailer.sent[1]["body"]
    assert "3 hours 12 minutes" in body and "were not read" in body
    assert "5 Jan 2027 10:00 WIB" in body and "5 Jan 2027 13:12 WIB" in body
    scene.round()
    assert len(scene.subjects) == 2


def test_a_reminder_every_24_hours_while_it_lasts(scene):
    start = scene.now
    for _ in range(11):
        scene.round(down(start))
    scene.round(down(start), after=23 * HOUR)
    assert len(scene.subjects) == 1
    scene.round(down(start), after=HOUR)
    assert len(scene.subjects) == 2 and scene.subjects[1].startswith("[Jarvis Lab] STILL A PROBLEM")
    scene.round(down(start), after=23 * HOUR)
    assert len(scene.subjects) == 2
    scene.round(down(start), after=HOUR)
    assert len(scene.subjects) == 3


def test_one_outage_that_changes_its_face_is_one_incident(scene):
    """Stopped, then started but not yet through to WAHA: the owner gets one alarm, not two."""
    start = scene.now
    for _ in range(11):
        scene.round(down(start, "not_running"))
    for _ in range(11):
        scene.round(down(start, "connection"))
    scene.good()
    assert [s.split("]")[1].split(":")[0].strip() for s in scene.subjects] == ["PROBLEM", "RECOVERED"]


def test_other_problems_are_mailed_at_once(scene):
    reached = Problem("spend_reached", "problem", numbers={"spent": 4.02, "limit": 4.0})
    backup = Problem("backup_failed", "problem", since=scene.now)
    scene.round(backup)
    assert len(scene.subjects) == 1  # at once
    for _ in range(3):  # spending waits two minutes, in case a limit was just changed
        scene.round(reached, backup)
    assert len(scene.subjects) == 2
    body = scene.mailer.sent[1]["body"]
    assert "$4.02" in body and "$4.00" in body


def test_a_warning_is_mailed_once_without_reminders_or_a_recovery_mail(scene):
    warning = Problem("spend_warning", "warning", business="alpha", numbers={"spent": 1.7, "limit": 2.0})
    for _ in range(3):
        scene.round(warning)
    assert len(scene.subjects) == 1 and scene.subjects[0].startswith("[Jarvis Lab] WARNING")
    assert "alpha" in scene.mailer.sent[0]["body"] and "85%" in scene.mailer.sent[0]["body"]
    scene.round(warning, after=30 * HOUR)
    scene.round()
    assert len(scene.subjects) == 1


def test_the_same_kind_for_two_businesses_is_two_incidents(scene):
    alpha = Problem("spend_reached", "problem", business="alpha", numbers={"spent": 2.0, "limit": 2.0})
    beta = Problem("spend_reached", "problem", business="beta", numbers={"spent": 3.0, "limit": 3.0})
    for _ in range(3):
        scene.round(alpha, beta)
    assert len(scene.subjects) == 2
    scene.good(3, beta)
    assert len(scene.subjects) == 3 and "RECOVERED" in scene.subjects[2] and "alpha" in scene.mailer.sent[2]["body"]


def test_two_problems_at_once_each_follow_their_own_rules(scene):
    start = scene.now
    failed = Problem("backup_failed", "problem", since=scene.now)
    scene.round(down(start), failed)
    assert len(scene.subjects) == 1 and "backup" in scene.subjects[0].lower()
    for _ in range(10):
        scene.round(down(start), failed)
    assert len(scene.subjects) == 2
    scene.good(3, down(start))  # the backup works again, the outage goes on
    assert len(scene.subjects) == 3 and "RECOVERED" in scene.subjects[2] and "backup" in scene.subjects[2].lower()
    scene.good()
    assert len(scene.subjects) == 4


def test_a_restart_in_the_middle_of_an_incident_neither_repeats_nor_forgets(scene):
    start = scene.now
    for _ in range(5):
        scene.round(down(start))
    scene.restart()
    for _ in range(6):
        scene.round(down(start))
    assert len(scene.subjects) == 1  # the first five minutes still counted
    scene.restart()
    scene.round(down(start))
    assert len(scene.subjects) == 1  # not mailed again
    scene.round()
    scene.restart()  # also between the good looks: the count is kept
    scene.round()
    assert len(scene.subjects) == 1
    scene.restart()
    scene.round()
    assert len(scene.subjects) == 2 and "RECOVERED" in scene.subjects[1]


def test_a_mail_that_cannot_be_sent_is_tried_again_next_round(scene):
    scene.mailer.failing = True
    problem = Problem("backup_failed", "problem", since=scene.now)
    scene.round(problem)
    scene.round(problem)
    assert scene.subjects == []
    assert len([line for line in scene.lines if "could not be sent" in line]) == 1  # said once, not every minute
    scene.restart()  # the waiting mail survives a restart too
    scene.mailer.failing = False
    scene.round(problem)
    assert len(scene.subjects) == 1 and "PROBLEM" in scene.subjects[0]
    scene.round(problem)
    assert len(scene.subjects) == 1


def test_a_failed_alert_and_its_recovery_both_arrive_in_order(scene):
    scene.mailer.failing = True
    scene.round(Problem("backup_failed", "problem", since=scene.now))
    scene.good()
    scene.mailer.failing = False
    scene.round()
    assert [s.split("]")[1].split(":")[0].strip() for s in scene.subjects] == ["PROBLEM", "RECOVERED"]


def test_without_mail_the_state_is_still_kept_and_logged(tmp_path):
    scene = Scene(tmp_path, mail=False)
    start = scene.now
    for _ in range(11):
        scene.round(down(start))
    assert len(scene.lines) == 1 and "PROBLEM" in scene.lines[0] and "not mailed" in scene.lines[0]
    notes = json.loads((tmp_path / "alerts.json").read_text())
    assert notes["incidents"]["connection"]["alerted_at"] and notes["pending"] == []
    scene.good()
    assert len(scene.lines) == 2 and "RECOVERED" in scene.lines[1]


def test_what_cannot_be_read_right_now_is_not_called_recovered(scene):
    """One round with a locked data file must not end an outage on paper."""
    start = scene.now
    for _ in range(11):
        scene.round(down(start))
    scene.round(Problem("unreadable", "problem"), unknown={"database"})
    assert len(scene.subjects) == 1
    scene.round(down(start))
    scene.round()
    scene.round(Problem("unreadable", "problem"), unknown={"database"})  # not a good look, and not a bad one
    scene.round()
    assert len(scene.subjects) == 1
    scene.round()
    assert len(scene.subjects) == 2 and "RECOVERED" in scene.subjects[1]


def test_notes_that_cannot_be_written_do_not_make_the_same_mail_go_out_every_minute(scene, monkeypatch):
    def full_disk(self, notes):
        raise OSError("no space left")
    monkeypatch.setattr(Watch, "_save", full_disk)
    problem = Problem("backup_failed", "problem", since=scene.now)
    for _ in range(5):
        scene.round(problem)
    assert len(scene.subjects) == 1
    assert len([line for line in scene.lines if "could not be written" in line]) == 1
    monkeypatch.undo()
    scene.round(problem)
    scene.good()
    assert len(scene.subjects) == 2 and "RECOVERED" in scene.subjects[1]
    assert json.loads((scene.folder / "alerts.json").read_text())["incidents"] == {}


def test_the_watch_remembers_when_it_first_ran(scene):
    scene.round()
    first = json.loads((scene.folder / "alerts.json").read_text())["watching_since"]
    scene.restart()
    scene.round(after=HOUR)
    assert json.loads((scene.folder / "alerts.json").read_text())["watching_since"] == first == scene.now.replace(
        hour=10, minute=1).isoformat(timespec="seconds")


def test_a_broken_notes_file_starts_afresh(scene):
    (scene.folder / "alerts.json").write_text("{half a file")
    scene.restart()
    scene.round(Problem("backup_failed", "problem"))
    assert len(scene.subjects) == 1


def test_mails_and_logs_hold_only_fixed_words_and_numbers(scene):
    scene.round(Problem("worker_stuck", "problem", since=scene.now - 20 * MIN, numbers={"waiting": 4}),
                Problem("backup_overdue", "problem", since=scene.now - 40 * HOUR, numbers={"hours": 40}),
                Problem("backup_offsite", "warning"), Problem("unreadable", "problem"))
    for _ in range(11):
        scene.round(Problem("worker_stuck", "problem", since=scene.now - 20 * MIN, numbers={"waiting": 4}))
    text = "\n".join(m["subject"] + "\n" + m["body"] for m in scene.mailer.sent)
    assert "4 messages" in text and "@" not in text and "Traceback" not in text
    assert all(m["subject"].startswith("[Jarvis Lab] ") for m in scene.mailer.sent)


# --- the guard itself -------------------------------------------------------

class PretendBackup:
    """Stands in for jarvis.backup.run_once and writes the same status file."""

    def __init__(self):
        self.calls, self.ok, self.explode, self.error = [], True, False, "no room"

    def __call__(self, db_path, dest, env, now, *, extras=(), offsite=None, status_file=None, **more):
        self.calls.append({"db": db_path, "dest": dest, "env": env, "now": now, "extras": list(extras),
                           "offsite": offsite, "status_file": status_file})
        if self.explode:
            raise RuntimeError("a path and a secret that must not be logged")
        earlier = json.loads(status_file.read_text()).get("last_ok_at") if status_file.exists() else None
        stamp = now.isoformat(timespec="seconds")
        status = {"ok": self.ok, "at": stamp, "last_ok_at": stamp if self.ok else earlier, "file": "x.bak",
                  "bytes": 10, "kept": 1, "error": None if self.ok else self.error, "offsite": None}
        status_file.write_text(json.dumps(status))
        return status


class Post:
    """A guard in a temp folder, with a clock, a pretend mailer and a pretend backup."""

    def __init__(self, folder, env=None, mail=True, connected=True):
        self.data, self.backups, self.local = folder / "data", folder / "backups", folder / "local"
        for path in (self.data, self.backups, self.local):
            path.mkdir()
        self.db = self.data / "jarvis.db"
        self.now, self.lines, self.backup = NOW, [], PretendBackup()
        self.mailer = PretendMailer() if mail else None
        self.env = {"JARVIS_PROJECT_LABEL": "Lab", **(env or {})}
        self.beat(connected)
        self.start()

    def start(self):
        self.guard = Guard(self.db, self.data, self.backups, self.local, self.env, now=lambda: self.now,
                           mailer=self.mailer, backup=self.backup, log=self.lines.append)

    def beat(self, connected=True):
        state = State(self.db)
        state.set_status(heartbeat_at=self.now.timestamp(), listener="connected" if connected else "disconnected",
                         session_status="WORKING", dry_run=False,
                         deaf_since=None if connected else self.now.timestamp())
        state.close()

    def round(self, after=MIN, beat=True):
        self.now += after
        if beat:
            self.beat()
        self.guard.run_round()


@pytest.fixture
def post(tmp_path):
    return Post(tmp_path)


def test_first_round_makes_a_backup_when_there_is_none(post):
    post.round()
    assert len(post.backup.calls) == 1
    call = post.backup.calls[0]
    assert (call["db"], call["dest"], call["status_file"]) == (post.db, post.backups, post.data / "backup.json")
    assert call["extras"] == [post.local / "ids.json", post.local / "whatsapp.json", post.local / "learning.json"]
    assert call["now"] == post.now and call["env"] is post.env and call["offsite"] is None
    assert post.mailer.sent == []


def test_then_one_backup_every_24_hours(post):
    post.round()
    for _ in range(23):
        post.round(after=HOUR)
    assert len(post.backup.calls) == 1
    post.round(after=HOUR)
    assert len(post.backup.calls) == 2


def test_a_restart_does_not_make_another_backup_unless_the_last_good_one_is_20_hours_old(post):
    post.round()
    post.start()
    post.round(after=19 * HOUR)
    assert len(post.backup.calls) == 1
    post.start()
    post.round(after=2 * HOUR)
    assert len(post.backup.calls) == 2


def test_a_failed_backup_is_tried_again_after_an_hour_and_mailed_once(post):
    post.backup.ok = False
    post.round()
    post.round(after=30 * MIN)
    assert len(post.backup.calls) == 1
    assert len(post.mailer.sent) == 1 and "backup" in post.mailer.subjects[0].lower()
    post.backup.ok = True
    post.round(after=30 * MIN)
    assert len(post.backup.calls) == 2
    post.round()
    post.round()
    assert len(post.mailer.sent) == 1  # the look of a round comes before its backup, and one good look is not enough
    post.round()
    assert "RECOVERED" in post.mailer.subjects[-1] and len(post.mailer.sent) == 2


def test_the_backup_is_mailed_elsewhere_only_when_asked_and_only_when_it_is_sealed(tmp_path):
    asked = {"JARVIS_BACKUP_EMAIL_TO": "vault@example.test"}
    for env, mail, wanted in (({}, True, False), (asked, True, False), (asked, False, False),
                              ({**asked, "JARVIS_BUNDLE_KEY": "k"}, True, True),
                              ({**asked, "JARVIS_BACKUP_KEY": "k"}, True, True)):
        folder = tmp_path / str(len(list(tmp_path.iterdir())))
        folder.mkdir()
        post = Post(folder, env=env, mail=mail)
        post.round()
        assert (post.backup.calls[0]["offsite"] is not None) == wanted, env


def test_the_copy_elsewhere_is_one_mail_with_the_file(tmp_path):
    post = Post(tmp_path, env={"JARVIS_BACKUP_EMAIL_TO": "vault@example.test, ", "JARVIS_BACKUP_KEY": "k"})
    post.round()
    send = post.backup.calls[0]["offsite"]
    small = tmp_path / "small.bak"
    small.write_bytes(b"sealed")
    send(small)
    mail = post.mailer.sent[-1]
    assert mail["to"] == ["vault@example.test"] and mail["attachment"] == small
    assert mail["subject"].startswith("[Jarvis Lab] ")
    big = tmp_path / "big.bak"
    with big.open("wb") as handle:
        handle.truncate(17 * 1024 * 1024 + 1)  # a file with a size and nothing in it
    with pytest.raises(MailError, match="17 MB"):
        send(big)
    assert len(post.mailer.sent) == 1


def test_an_outage_seen_by_the_guard_is_mailed(post):
    post.round()
    post.beat(connected=False)
    for _ in range(12):
        post.round(beat=False)
    assert len(post.mailer.sent) == 1 and "PROBLEM" in post.mailer.subjects[0]
    for _ in range(3):
        post.round()
    assert "RECOVERED" in post.mailer.subjects[-1]


def test_the_guard_only_speaks_when_something_changes(post):
    for _ in range(30):
        post.round()
    assert len(post.lines) <= 2  # the backup that was made; nothing per round


def test_the_guard_never_dies_and_logs_only_the_kind_of_failure(post, monkeypatch):
    post.backup.explode = True
    post.round()
    assert any("RuntimeError" in line for line in post.lines)
    assert not any("secret" in line for line in post.lines)

    def broken(*args, **more):
        raise ValueError("chat text that must not be logged")
    monkeypatch.setattr(guard_module, "read_health", broken)
    post.round()
    assert any("ValueError" in line for line in post.lines) and not any("chat text" in line for line in post.lines)


def test_the_guard_changes_nothing_in_the_data_file(post):
    before = post.db.read_bytes()
    post.guard.run_round()
    post.guard.run_round()
    assert post.db.read_bytes() == before
    tables = sqlite3.connect(post.db).execute("SELECT name FROM sqlite_master").fetchall()
    assert all(name.startswith(("wa_", "outbox", "sqlite_")) for (name,) in tables)


def test_the_loop_sleeps_a_minute_between_rounds(post):
    naps = []

    class Enough(Exception):
        pass

    def nap(seconds):
        naps.append(seconds)
        post.now += timedelta(seconds=seconds)
        if len(naps) == 3:
            raise Enough
    with pytest.raises(Enough):
        post.guard.run_forever(sleep=nap)
    assert naps == [60, 60, 60] and len(post.backup.calls) == 1


def test_the_command_line(tmp_path, monkeypatch):
    made = {}
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # the start clears leftovers in the temp folder

    def pretend_run(self, sleep=None):
        made["guard"] = self
    monkeypatch.setattr(Guard, "run_forever", pretend_run)
    lines = []
    code = guard_module.main(["--db", str(tmp_path / "d" / "jarvis.db"), "--data", str(tmp_path / "d"),
                              "--backups", str(tmp_path / "b"), "--local", str(tmp_path / "l")],
                             env={"JARVIS_PROJECT_LABEL": "Lab"}, log=lines.append)
    guard = made["guard"]
    assert code == 0 and guard.db == tmp_path / "d" / "jarvis.db" and guard.backups == tmp_path / "b"
    assert guard.mailer is None and any("off" in line for line in lines)  # no mail settings: said once
    assert any("guard" in line.lower() and "Lab" in line for line in lines)


def test_the_real_backup_module_is_only_looked_for_when_a_backup_is_due(post, monkeypatch):
    """jarvis.backup is another module; when it is missing the guard says so and goes on watching."""
    import builtins
    real_import = builtins.__import__

    def no_backup_module(name, *args, **more):
        if name == "jarvis.backup":
            raise ImportError("no such module")
        return real_import(name, *args, **more)
    monkeypatch.setattr(builtins, "__import__", no_backup_module)
    post.guard = Guard(post.db, post.data, post.backups, post.local, post.env, now=lambda: post.now,
                       mailer=post.mailer, log=post.lines.append)
    post.round()
    assert any("ImportError" in line for line in post.lines)
    post.round()  # still alive


def test_the_server_files_run_the_guard_apart_from_the_live_data():
    yaml = pytest.importorskip("yaml")
    from pathlib import Path
    deploy = Path(__file__).parents[1] / "deploy"
    text = (deploy / "docker-compose.hostinger.yml").read_text()
    assert len(text) < 8192, "the panel takes no more than 8192 characters"
    compose = yaml.safe_load(text)
    guard, jarvis, page = (compose["services"][name] for name in ("guard", "jarvis", "page"))
    assert guard["mem_limit"] == "400m" and "networks" not in guard and "ports" not in guard
    assert guard["environment"]["JARVIS_RUN"] == (
        "jarvis.guard --db /app/data/jarvis.db --data /app/data --backups /app/backups --local /app/local")
    volumes = [v.split()[0] for v in guard["volumes"]]
    assert volumes == ["jarvis_local:/app/local:ro", "jarvis_data:/app/data", "jarvis_backups:/app/backups"]
    assert "jarvis_backups" in compose["volumes"]
    assert not any("backups" in v for service in (jarvis, page) for v in service["volumes"])
    optional = ["JARVIS_PROJECT_LABEL", "JARVIS_BACKUP_KEY", "JARVIS_BUNDLE_KEY", "JARVIS_BACKUP_EMAIL_TO",
                "JARVIS_SMTP_HOST", "JARVIS_SMTP_PORT", "JARVIS_SMTP_USER", "JARVIS_SMTP_PASSWORD",
                "JARVIS_ALERT_EMAIL_TO", "JARVIS_ALERT_EMAIL_FROM", "JARVIS_BACKUP_MAX_DB_MB"]
    assert all(guard["environment"][name] == "${" + name + ":-}" for name in optional)
    assert "ANTHROPIC_API_KEY" not in guard["environment"] and "WAHA_API_KEY" not in guard["environment"]
    assert all(jarvis["environment"][name] == "${" + name + ":-}"
               for name in ("JARVIS_SPEND_LIMITS_USD", "JARVIS_SPEND_RECOUNT"))
    # What was there before is as it was.
    assert jarvis["mem_limit"] == "400m" and page["mem_limit"] == "200m"
    assert jarvis["environment"]["JARVIS_RUN"] == "jarvis.whatsapp serve --root /app --db /app/data/jarvis.db"
    local = yaml.safe_load((deploy / "docker-compose.yml").read_text())["services"]["guard"]
    assert local["entrypoint"][:3] == ["python", "-m", "jarvis.guard"] and "../backups:/app/backups" in [
        v.split()[0] for v in local["volumes"]]
    assert local["mem_limit"] == "400m"
    example = (deploy / "env.example").read_text()
    assert all(f"\n{name}=\n" in example for name in optional)


def test_with_the_real_backup_step_a_sealed_file_lands_outside_the_data_folder(tmp_path):
    """The two halves together: skipped where the backup module is not there."""
    backup = pytest.importorskip("jarvis.backup")
    from cryptography.fernet import Fernet
    from jarvis.health import read_health
    post = Post(tmp_path, env={"JARVIS_BACKUP_KEY": Fernet.generate_key().decode(),
                               "JARVIS_BACKUP_EMAIL_TO": "vault@example.test"})
    (post.local / "ids.json").write_text("{}")
    post.guard = Guard(post.db, post.data, post.backups, post.local, post.env, now=lambda: post.now,
                       mailer=post.mailer, log=post.lines.append)  # no stand-in: jarvis.backup.run_once
    def contents():
        conn = sqlite3.connect(post.db)
        try:
            return list(conn.iterdump())
        finally:
            conn.close()
    before = contents()
    post.round(beat=False)
    made = backup.list_backups(post.backups)
    assert len(made) == 1 and b"SQLite format" not in made[0].read_bytes()
    assert contents() == before  # every row as it was (SQLite may tidy its own side files while copying)
    assert not any("bak" in p.name or p.suffix == ".enc" for p in post.data.iterdir())
    health = read_health(post.db, post.data, post.now)
    assert health.problems == () and health.backup.state == "ok" and health.backup.offsite_ok is True
    assert len(post.mailer.sent) == 1 and post.mailer.sent[0]["attachment"] == made[0]
    restored = backup.restore(made[0], post.env["JARVIS_BACKUP_KEY"], tmp_path / "scratch")
    assert sorted(p.name for p in restored) == ["ids.json", "jarvis.db"]
    # And without any key: no backup, said as a problem, mailed once.
    other = tmp_path / "second"
    other.mkdir()
    bare = Post(other)
    bare.guard = Guard(bare.db, bare.data, bare.backups, bare.local, bare.env, now=lambda: bare.now,
                       mailer=bare.mailer, log=bare.lines.append)
    bare.round()
    bare.round()
    assert backup.list_backups(bare.backups) == [] and len(bare.mailer.sent) == 1
    assert "backup failed" in bare.mailer.subjects[0]


# --- review findings ----------------------------------------------------------

SENTENCE = "The database could not be copied (OSError). Nothing was kept."


def test_the_watch_step_runs_before_the_backup_step(post, monkeypatch):
    """A backup that gets the guard killed must not take the alarms down with it."""
    order = []
    real = guard_module.read_health

    def look(*args, **more):
        order.append("watch")
        return real(*args, **more)
    monkeypatch.setattr(guard_module, "read_health", look)
    make = post.backup

    def backup(*args, **more):
        order.append("backup")
        return make(*args, **more)
    post.guard._backup = backup
    post.round()
    assert order == ["watch", "backup"]


def test_the_log_says_why_a_backup_failed(post):
    post.backup.ok, post.backup.error = False, SENTENCE
    post.round()
    assert any(SENTENCE in line and "one hour" in line for line in post.lines)


def test_a_reason_that_is_not_one_plain_sentence_is_not_copied_into_the_log(post):
    post.backup.ok, post.backup.error = False, "Traceback (most recent call last):\n  File x"
    post.round()
    assert not any("Traceback" in line for line in post.lines)
    assert any("did not work" in line for line in post.lines)


def test_the_start_clears_what_a_killed_backup_left_and_sigterm_is_a_clean_stop(tmp_path, monkeypatch):
    scratch = tmp_path / "temp"
    for path in (scratch / "jarvis-backup-old", scratch / "jarvis-verify-old", tmp_path / "b"):
        path.mkdir(parents=True)
    (scratch / "jarvis-backup-old" / "jarvis.db").write_text("readable rows")
    (tmp_path / "b" / ".jarvis-20261226-030000Z.tar.gz.enc.part").write_text("half")
    (tmp_path / "b" / "jarvis-20261226-030000Z.tar.gz.enc").write_text("a backup")
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signals can only be caught in the main thread")
    seen, before = {}, signal.getsignal(signal.SIGTERM)

    def run_until_told_to_stop(self, sleep=None):
        seen["leftovers"] = sorted(p.name for p in scratch.iterdir())
        # Without a handler of the guard's own, the signal below would end the test run itself.
        assert signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, signal.SIG_IGN, before)
        try:
            os.kill(os.getpid(), signal.SIGTERM)  # what `docker stop` sends
            for _ in range(100):  # the signal arrives within a moment
                time.sleep(0.05)
            seen["survived"] = True
        finally:
            seen["finally_ran"] = True  # this is where a backup removes its readable copy
    monkeypatch.setattr(Guard, "run_forever", run_until_told_to_stop)
    lines = []
    code = guard_module.main(["--db", str(tmp_path / "d" / "jarvis.db"), "--data", str(tmp_path / "d"),
                              "--backups", str(tmp_path / "b"), "--local", str(tmp_path / "l")],
                             env={}, log=lines.append)
    assert code == 0 and seen == {"leftovers": [], "finally_ran": True}
    assert sorted(p.name for p in (tmp_path / "b").iterdir()) == ["jarvis-20261226-030000Z.tar.gz.enc"]
    assert any("asked to stop" in line for line in lines) and any("left" in line for line in lines)
    assert signal.getsignal(signal.SIGTERM) is before


# --- a clock that jumps ---

def test_a_clock_that_jumps_forward_once_does_not_stop_the_backups(post):
    post.round()
    assert len(post.backup.calls) == 1
    post.round(after=timedelta(days=400))  # the clock is wrong for a moment: a backup with that stamp
    assert len(post.backup.calls) == 2
    post.round(after=-timedelta(days=400))  # right again; the next backup would be 400 days away
    assert len(post.backup.calls) == 3 and any("clock" in line for line in post.lines)
    for _ in range(23):  # and from here on: one a day, as always
        post.round(after=HOUR)
    assert len(post.backup.calls) == 3
    post.round(after=HOUR)
    assert len(post.backup.calls) == 4


def test_after_a_restart_a_last_good_backup_from_the_future_is_not_believed(post):
    post.round(after=timedelta(days=400))
    assert len(post.backup.calls) == 1
    post.now -= timedelta(days=400)
    post.start()  # backup.json says: last good one in 400 days
    post.round()
    assert len(post.backup.calls) == 2
    post.start()
    post.round(after=HOUR)
    assert len(post.backup.calls) == 2  # recovered: the stamp is believable again


def test_a_clock_that_jumps_backward_and_comes_back(post):
    post.round()
    post.round(after=-timedelta(days=400))  # back a year: "last good one" is in the future now
    assert len(post.backup.calls) == 2
    post.round(after=HOUR)
    assert len(post.backup.calls) == 2  # not one per round
    post.round(after=timedelta(days=400))  # right again: the last good one is a year old
    assert len(post.backup.calls) == 3
    post.round(after=HOUR)
    assert len(post.backup.calls) == 3


def test_a_few_minutes_between_two_clocks_is_not_a_jump(post):
    post.round()
    post.now -= 4 * MIN
    post.start()
    post.round()
    assert len(post.backup.calls) == 1 and not any("clock" in line for line in post.lines)


# --- a connection that flaps ---

def flap(scene, down_minutes, up_minutes, hours):
    start = scene.now
    while scene.now - start < hours * HOUR:
        since = scene.now + MIN
        for _ in range(down_minutes):
            scene.round(down(since))
        for _ in range(up_minutes):
            scene.round()


def test_an_incident_ends_only_after_three_good_looks_in_a_row(scene):
    start = scene.now
    for _ in range(11):
        scene.round(down(start))
    assert len(scene.subjects) == 1
    scene.round()
    scene.round()
    scene.round(down(scene.now))  # two good looks, then down again: still the same incident
    scene.round()
    scene.round()
    assert len(scene.subjects) == 1
    scene.round()  # the third good look in a row
    assert len(scene.subjects) == 2 and "RECOVERED" in scene.subjects[1]
    # It ended at the first of the three good looks, 15 minutes after the start.
    assert "It lasted 15 minutes" in scene.mailer.sent[1]["body"]


def test_nine_minutes_down_one_minute_up_for_hours_is_one_alarm(scene):
    flap(scene, 9, 1, hours=5)
    assert len(scene.subjects) == 1 and "PROBLEM" in scene.subjects[0]
    assert len(scene.mailer.sent) == 1 and scene.now - NOW >= 5 * HOUR


def test_twelve_minutes_down_one_minute_up_for_hours_is_no_mail_storm(scene):
    flap(scene, 12, 1, hours=5)
    assert len(scene.subjects) == 1 and "PROBLEM" in scene.subjects[0]


def test_incidents_that_really_end_and_come_back_are_mailed_once_per_six_hours(scene):
    flap(scene, 12, 3, hours=5)
    assert [s.split("] ")[1].split(":")[0] for s in scene.subjects] == ["PROBLEM", "RECOVERED"]
    assert sum("No second mail" in line or "not mailed again" in line for line in scene.lines) >= 1
    flap(scene, 12, 3, hours=2)  # the six hours are over in here
    tags = [s.split("] ")[1].split(":")[0] for s in scene.subjects]
    assert tags == ["PROBLEM", "RECOVERED", "PROBLEM", "RECOVERED"]
    flap(scene, 12, 3, hours=12)
    assert len(scene.subjects) <= 4 + 2 * 2


def test_reminders_still_come_once_a_day_while_it_flaps(scene):
    flap(scene, 9, 1, hours=49)
    tags = [s.split("] ")[1].split(":")[0] for s in scene.subjects]
    assert tags == ["PROBLEM", "STILL A PROBLEM", "STILL A PROBLEM"]


# --- mail switched on later, and the copy by email ---

def test_mail_switched_on_during_an_incident_sends_the_alert_at_the_next_round(tmp_path):
    scene = Scene(tmp_path, mail=False)
    start = scene.now
    for _ in range(12):
        scene.round(down(start))
    assert any("not mailed" in line for line in scene.lines)
    scene.mailer = PretendMailer()
    scene.restart()  # the settings went in; the guard was started again
    scene.round(down(start))
    assert len(scene.subjects) == 1 and "PROBLEM" in scene.subjects[0]
    scene.round(down(start), after=HOUR)
    assert len(scene.subjects) == 1  # once
    for _ in range(3):
        scene.round()
    assert "RECOVERED" in scene.subjects[-1] and len(scene.subjects) == 2


def real_post(tmp_path):
    """A guard with the real backup step and a copy by email asked for."""
    pytest.importorskip("jarvis.backup")
    from cryptography.fernet import Fernet
    post = Post(tmp_path, env={"JARVIS_BACKUP_KEY": Fernet.generate_key().decode(),
                               "JARVIS_BACKUP_EMAIL_TO": "vault@example.test"})
    post.guard = Guard(post.db, post.data, post.backups, post.local, post.env, now=lambda: post.now,
                       mailer=post.mailer, log=post.lines.append)
    return post


def offsite_note(post):
    return json.loads((post.data / "backup.json").read_text())["offsite"]


def test_a_failed_copy_by_email_is_tried_again_on_the_next_round(tmp_path):
    post = real_post(tmp_path)
    post.mailer.failing = True
    post.round()
    assert offsite_note(post)["ok"] is False and post.mailer.file_tries == 1
    post.mailer.failing = False
    post.round()
    note = offsite_note(post)
    assert (note["ok"], note["error"]) == (True, None) and datetime.fromisoformat(note["at"]) == post.now
    files = [m for m in post.mailer.sent if m["attachment"] is not None]
    assert len(files) == 1 and files[0]["to"] == ["vault@example.test"]
    post.round()
    post.round()
    assert len([m for m in post.mailer.sent if m["attachment"] is not None]) == 1  # sent once


def test_the_copy_is_tried_three_more_times_and_then_waits_for_the_next_backup(tmp_path):
    post = real_post(tmp_path)
    post.mailer.failing = True
    for _ in range(10):
        post.round()
    assert post.mailer.file_tries == 1 + 3  # with the backup, then three rounds
    note = offsite_note(post)
    assert note["ok"] is False and note["error"] == "The copy to the second place failed (MailError)."
    assert any("next backup" in line for line in post.lines)
    post.mailer.failing = False
    post.round(after=24 * HOUR)  # the next backup takes its copy along
    assert offsite_note(post)["ok"] is True
    assert len([m for m in post.mailer.sent if m["attachment"] is not None]) == 1


def test_the_local_image_installs_what_the_backups_need():
    """deploy/Dockerfile installs the project itself: what it needs must be in pyproject.toml."""
    import tomllib
    from pathlib import Path
    root = Path(__file__).parents[1]
    needed = tomllib.loads((root / "pyproject.toml").read_text())["project"]["dependencies"]
    assert "cryptography" in needed and "anthropic" in needed
    assert "pip install --no-cache-dir ." in (root / "deploy" / "Dockerfile").read_text()


def test_a_spending_alarm_from_a_limit_that_was_just_raised_is_never_mailed(scene):
    """Right after a redeploy the guard can read the old limit for a few seconds, before Jarvis
    writes the new one. That must not become a mail."""
    stale = Problem("spend_warning", "warning", numbers={"spent": 0.32, "limit": 0.35})
    scene.round(stale)
    scene.good()
    scene.round(after=30 * HOUR)
    assert scene.subjects == []


def test_a_spending_alarm_that_stays_is_mailed_after_two_minutes(scene):
    reached = Problem("spend_reached", "problem", numbers={"spent": 4.02, "limit": 4.0})
    scene.round(reached)
    assert scene.subjects == []
    scene.round(reached)
    scene.round(reached)
    assert len(scene.subjects) == 1
