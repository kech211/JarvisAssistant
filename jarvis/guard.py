"""The guard: one small program that watches Jarvis and makes the backups.

  python -m jarvis.guard --db /app/data/jarvis.db --data /app/data --backups /app/backups --local /app/local

It runs next to Jarvis, as a program of its own, so it still works when
Jarvis itself has stopped. Once a minute it takes one look
(`jarvis.health.read_health`) and hands it to the `Watch`, which decides
whether the owner gets a mail. Once a day it makes a backup
(`jarvis.backup.run_once`). The look comes first in every round, so a
backup that goes wrong can never keep an alarm from going out.

What it never does: send a WhatsApp message, call a model, or change the
Jarvis data file. Its own notes are two small files in the data folder:
`alerts.json` (what the Watch remembers) and `backup.json` (written by the
backup step).

The Watch, in plain words:
- A problem with the connection (or a stuck worker, or a data file that
  cannot be read) is mailed once it has lasted ten minutes. Anything else
  is mailed at once.
- One mail per incident, then one reminder every 24 hours while it lasts,
  and one "recovered" mail with the duration when it is over.
- An incident is over after three good looks in a row, not after one: a
  connection that comes back for a minute and drops again is one incident.
- The same kind of alarm is mailed at most once in six hours, however often
  it ends and comes back in that time.
- Mail that is switched on while an incident is running sends that alarm at
  the next round.
- A warning is mailed once. No reminders, no "recovered".
- A mail that could not be sent waits in `alerts.json` and is tried again
  every round. A restart loses nothing.
- Mails hold fixed sentences, times (WIB) and numbers. No chat text, no
  names of people, no WhatsApp ids.

The clock: a "last good backup" stamped in the future is not believed (a
backup is made now), and a next backup that lies more than a day ahead is
made now. So a clock that jumps, either way, cannot stop the backups.

Asked to stop (SIGTERM, what `docker stop` sends), it stops cleanly: a
backup in the middle removes its readable scratch copy first. At start it
removes whatever a killed backup may have left behind.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from jarvis.health import CLOCK_SLACK, PROBLEM, WIB, Health, Problem, as_moment, read_health, read_notes
from jarvis.notify import MailError, Mailer, addresses

EVERY_SECONDS = 60
WAIT_SECONDS = 600  # how long a connection problem must last before the owner is mailed
SURE_SECONDS = 120  # ... and how long the guard itself must have seen it (a restart looks like an old outage for a moment)
REMIND_AFTER = timedelta(hours=24)
BACKUP_EVERY = timedelta(hours=24)
BACKUP_AT_START_AFTER = timedelta(hours=20)  # at start: make one when the last good one is older than this
BACKUP_RETRY = timedelta(hours=1)  # after a backup that did not work
# Mail grows a file by a third (base64) and common mail hosts stop at 25 MB: 17 MB is what still fits.
MAX_ATTACHMENT_BYTES = 17 * 1024 * 1024
COPY_RETRIES = 3  # a copy by email that failed: tried again this many rounds, then it waits for the next backup
GOOD_LOOKS = 3  # this many good looks in a row end an incident
ALERT_GAP = timedelta(hours=6)  # the same kind of alarm is not mailed twice within this time
MAX_WAITING_MAILS = 50  # with mail down for weeks, the oldest waiting mails are dropped

# Stopped, cut off from WAHA, WhatsApp offline: three faces of one outage.
# They share one incident, so a change of face is not a second alarm.
OUTAGE = ("connection", "whatsapp_offline", "not_running")
SLOW = OUTAGE + ("worker_stuck", "unreadable")  # mailed only after WAIT_SECONDS
# Spending is judged against a limit that Jarvis itself writes a few seconds after a restart. Right
# after a redeploy with a new limit the guard may still read the old one, so these wait to be sure.
SETTLING = ("spend_warning", "spend_reached")  # mailed only once the guard has seen them for SURE_SECONDS
BACKUP_KINDS = ("backup_overdue", "backup_failed", "backup_offsite")

TITLES = {
    "connection": "Jarvis cannot reach WhatsApp",
    "whatsapp_offline": "the WhatsApp number is not connected",
    "not_running": "Jarvis is not running",
    "worker_stuck": "Jarvis is not working through its messages",
    "spend_warning": "model spending is near its limit",
    "spend_reached": "the model spending limit is reached",
    "backup_overdue": "there is no recent backup",
    "backup_failed": "the backup failed",
    "backup_offsite": "the backup copy by email failed",
    "unreadable": "the Jarvis data file cannot be read",
}
NOT_READ = "Messages written in the groups since then are not read, and Jarvis will not read them later."
EXPLAIN = {
    "connection": "Jarvis is running but cannot reach WAHA, the WhatsApp gateway on the server. " + NOT_READ,
    "whatsapp_offline": "Jarvis reaches WAHA, but the WhatsApp number is not connected there. " + NOT_READ,
    "not_running": "The Jarvis program on the server has stopped or hangs. " + NOT_READ,
    "worker_stuck": "{waiting:.0f} messages were received but have not been decided. Nothing is lost: they are"
                    " stored and will be decided when Jarvis works again.",
    "spend_warning": "Model spending is at ${spent:.2f} of the ${limit:.2f} limit ({percent:.0f}%).",
    "spend_reached": "Model spending is at ${spent:.2f} and the limit is ${limit:.2f}. Jarvis makes no further"
                     " model calls here until the limit is raised. Messages are still stored.",
    "backup_overdue": "There is no good backup of the Jarvis data from the last 36 hours.",
    "backup_failed": "The last backup run did not work. The reason is in the guard's log on the server, on the"
                     " line \"The backup did not work\".",
    "backup_offsite": "The backup was made on the server, but the copy by email could not be sent.",
    "unreadable": "The guard cannot read the Jarvis data file, so it cannot tell whether Jarvis is working.",
}


def say(line: str) -> None:
    print(line, flush=True)


def clock(moment: datetime) -> str:
    local = moment.astimezone(WIB)
    return f"{local.day} {local:%b %Y %H:%M} WIB"


def lasted(length: timedelta) -> str:
    """"3 hours 12 minutes", "2 days 1 hour", "12 minutes"."""
    minutes = max(0, int(length.total_seconds() // 60))
    days, hours, minutes = minutes // 1440, minutes % 1440 // 60, minutes % 60
    parts = [(days, "day"), (hours, "hour")] if days else [(hours, "hour"), (minutes, "minute")]
    words = [f"{n} {name}{'' if n == 1 else 's'}" for n, name in parts if n]
    return " ".join(words) or "less than a minute"


def one_sentence(text: Any) -> str:
    """A status's error text, when it is what the backup step writes: one
    short line. Anything else is not copied into the log."""
    if isinstance(text, str) and 0 < len(text) <= 300 and "\n" not in text and "\r" not in text:
        return text
    return ""


def incident_key(problem: Problem) -> str:
    if problem.kind in OUTAGE:
        return "connection"
    return problem.kind + (f":{problem.business}" if problem.business else "")


def compose(event: str, incident: Mapping[str, Any], now: datetime, label: str) -> tuple[str, str]:
    """(subject, body) of one mail. `event`: alert | reminder | recovered."""
    kind = incident["kind"]
    numbers = {"waiting": 0, "spent": 0.0, "limit": 0.0, **(incident.get("numbers") or {})}
    numbers["percent"] = 100 * numbers["spent"] / numbers["limit"] if numbers["limit"] else 0
    known = as_moment(incident.get("since"))
    start = known or as_moment(incident.get("first_seen")) or now
    warning = incident.get("severity") != PROBLEM
    tag = {"alert": "WARNING" if warning else "PROBLEM", "reminder": "STILL A PROBLEM", "recovered": "RECOVERED"}[event]
    lines = []
    if incident.get("business"):
        lines.append(f"Business: {incident['business']}.")
    if event == "recovered":
        lines.append(f"This is over: {TITLES[kind]}.")
        lines.append(f"It lasted {lasted(now - start)}, from {clock(start)} to {clock(now)}.")
        if kind in OUTAGE:
            lines.append("Messages written in the groups during that time were not read. Jarvis will not read"
                         " them later: ask the staff to send again what matters.")
    else:
        lines.append(EXPLAIN[kind].format(**numbers))
        lines.append(f"{'Since' if known else 'Noticed at'}: {clock(start)}"
                     + (f" ({lasted(now - start)} by now)." if event == "reminder" else "."))
        lines.append("This is a warning. It is sent once." if warning else
                     "You get one reminder a day while this lasts, and one mail when it is over.")
    lines.append("Sent by the Jarvis guard on the server. Nothing was sent to WhatsApp.")
    prefix = "[Jarvis]" if label.lower() == "jarvis" else f"[Jarvis {label}]"
    return f"{prefix} {tag}: {TITLES[kind]}", "\n\n".join(lines)


class Watch:
    """Decides when the owner is mailed. Everything it must remember sits in one small file."""

    def __init__(self, path: Path, mailer: Any | None, label: str | None = None,
                 log: Callable[[str], None] = say):
        self.path, self.mailer, self.log = Path(path), mailer, log
        self.label = (label or "").strip() or "Jarvis"
        self._mail_failing = False
        self._unsaved: dict[str, Any] | None = None  # the notes, while the file cannot be written (disk full)

    def _load(self) -> dict[str, Any]:
        if self._unsaved is not None:
            return json.loads(json.dumps(self._unsaved))  # a copy, so "did anything change" still works
        notes = read_notes(self.path)  # missing or broken: start afresh
        incidents, pending, last_alert = notes.get("incidents"), notes.get("pending"), notes.get("last_alert")
        return {"watching_since": notes.get("watching_since") if as_moment(notes.get("watching_since")) else None,
                # when each kind of alarm was last mailed: {incident key: time}
                "last_alert": {k: v for k, v in last_alert.items() if as_moment(v)}
                if isinstance(last_alert, dict) else {},
                "incidents": {k: v for k, v in incidents.items() if isinstance(v, dict) and v.get("kind") in TITLES}
                if isinstance(incidents, dict) else {},
                "pending": [m for m in pending if isinstance(m, dict) and "subject" in m and "body" in m]
                if isinstance(pending, list) else []}

    def _save(self, notes: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        scratch = self.path.with_suffix(".tmp")
        scratch.write_text(json.dumps(notes, indent=1), encoding="utf-8")
        scratch.replace(self.path)  # swapped in one step: nobody ever reads half a file

    def round(self, health: Health, now: datetime) -> None:
        notes = self._load()
        before = json.dumps(notes, sort_keys=True)
        stamp = now.isoformat(timespec="seconds")
        notes["watching_since"] = notes["watching_since"] or stamp
        incidents = notes["incidents"]
        # Only the last six hours matter (and a time from the future is a clock that jumped: forgotten).
        notes["last_alert"] = {k: v for k, v in notes["last_alert"].items()
                               if timedelta(0) <= now - as_moment(v) < ALERT_GAP}
        seen: dict[str, Problem] = {}
        for problem in health.problems:
            if problem.kind in TITLES:
                seen.setdefault(incident_key(problem), problem)

        for key, problem in seen.items():
            incident = incidents.setdefault(key, {"first_seen": stamp, "since": None, "alerted_at": None,
                                                  "reminded_at": None})
            incident.update(kind=problem.kind, severity=problem.severity, business=problem.business,
                            numbers=dict(problem.numbers))
            incident.pop("good_looks", None)  # it is back (or never went): the count of good looks starts again
            incident.pop("clear_since", None)
            starts = [m for m in (problem.since, as_moment(incident.get("since"))) if m is not None]
            incident["since"] = min(starts).isoformat(timespec="seconds") if starts else None
            first_seen = as_moment(incident.get("first_seen")) or now
            start = min(starts) if starts else first_seen
            slow = problem.kind in SLOW
            due = max(start + timedelta(seconds=WAIT_SECONDS), first_seen + timedelta(seconds=SURE_SECONDS)) \
                if slow else first_seen
            if problem.kind in SETTLING:
                due = first_seen + timedelta(seconds=SURE_SECONDS)
            if not incident.get("alerted_at"):
                if now < due:
                    pass
                elif key in notes["last_alert"]:
                    # It ended and came back within six hours. No second mail yet: when it
                    # still lasts once the six hours are over, it is mailed then.
                    if not incident.get("held"):
                        incident["held"] = True
                        self.log(f"PROBLEM again: {TITLES[problem.kind]} (not mailed again: the same alarm was"
                                 " mailed less than 6 hours ago)")
                else:
                    incident["alerted_at"] = stamp
                    incident["mailed"] = self._tell("alert", incident, now, notes)
                    if incident["mailed"]:
                        notes["last_alert"][key] = stamp
            elif incident.get("mailed") is False and self.mailer is not None:
                # Mail was off when this began and has been switched on since: the alarm goes out now.
                incident["mailed"] = self._tell("alert", incident, now, notes)
                notes["last_alert"][key] = stamp
            elif problem.severity == PROBLEM:
                last = as_moment(incident.get("reminded_at")) or as_moment(incident["alerted_at"]) or now
                if now - last >= REMIND_AFTER:
                    incident["reminded_at"] = stamp
                    self._tell("reminder", incident, now, notes)

        for key in [k for k in incidents if k not in seen]:
            incident = incidents[key]
            area = "backup" if incident["kind"] in BACKUP_KINDS else "database"
            if incident["kind"] != "unreadable" and area in health.unknown:
                continue  # it could not be looked at this round: that is not the same as "over"
            # One good look is not "over": a connection that flaps is up for a minute and down again.
            incident["good_looks"] = int(incident.get("good_looks") or 0) + 1
            incident.setdefault("clear_since", stamp)
            if incident["good_looks"] < GOOD_LOOKS:
                continue
            if incident.get("alerted_at") and incident.get("severity") == PROBLEM:
                # It ended at the first of the good looks, not now.
                self._tell("recovered", incident, as_moment(incident.get("clear_since")) or now, notes)
            del incidents[key]

        self._send_waiting(notes)
        if json.dumps(notes, sort_keys=True) != before or not self.path.exists() or self._unsaved is not None:
            try:
                self._save(notes)
                self._unsaved = None
            except OSError as problem:
                # Kept in memory instead, so a full disk cannot make the same mail go out every minute.
                if self._unsaved is None:
                    self.log(f"The guard's notes could not be written ({type(problem).__name__})."
                             " It goes on from memory; a restart now could repeat a mail.")
                self._unsaved = notes

    def _tell(self, event: str, incident: Mapping[str, Any], now: datetime, notes: dict[str, Any]) -> bool:
        """Log it, and put the mail in the queue. False: mail is off, it was only logged."""
        subject, body = compose(event, incident, now, self.label)
        headline = subject.split("] ", 1)[1]
        if self.mailer is None:
            self.log(f"{headline} (not mailed: email alerts are off)")
            return False
        notes["pending"] = (notes["pending"] + [{"subject": subject, "body": body}])[-MAX_WAITING_MAILS:]
        self.log(f"{headline}. Mailing the owner.")
        return True

    def _send_waiting(self, notes: dict[str, Any]) -> None:
        """Oldest first. The first one that fails stops the round: order is kept and nothing is dropped."""
        while notes["pending"] and self.mailer is not None:
            mail = notes["pending"][0]
            try:
                self.mailer.send(mail["subject"], mail["body"])
            except Exception as problem:
                if not self._mail_failing:
                    self.log(f"An alert mail could not be sent ({type(problem).__name__})."
                             " It is tried again every minute until it goes out.")
                self._mail_failing = True
                return
            if self._mail_failing:
                self.log("Mail works again: the waiting alert mails are going out.")
            self._mail_failing = False
            notes["pending"] = notes["pending"][1:]


class Guard:
    def __init__(self, db: Path | str, data: Path | str, backups: Path | str, local: Path | str,
                 env: Mapping[str, str], *, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 mailer: Any | None = None, backup: Callable[..., dict] | None = None,
                 log: Callable[[str], None] = say):
        """`backup`: stands in for `jarvis.backup.run_once` in tests."""
        self.db, self.data, self.backups, self.local = Path(db), Path(data), Path(backups), Path(local)
        self.env, self.now, self.mailer, self.log = env, now, mailer, log
        self._backup = backup
        self.watch = Watch(self.data / "alerts.json", mailer, env.get("JARVIS_PROJECT_LABEL"), log)
        self._next_backup: datetime | None = None  # worked out on the first round
        self._copy_retry: dict[str, Any] | None = None  # a copy by email that failed: {"file": name, "left": tries}
        self._faults: dict[str, str] = {}

    def run_round(self) -> None:
        """One look, and a backup when it is time. Never raises.

        The look comes first: whatever the backup step does to this program
        (it is the only part that works with a lot of data), the alarms of
        this round have gone out before it starts."""
        now = self.now()
        self._step("watch", lambda: self.watch.round(read_health(self.db, self.data, now), now))
        self._step("backup copy", lambda: self._retry_copy(now))  # before the backup: so it is the NEXT round's work
        self._step("backup", lambda: self._backup_if_due(now))

    def _step(self, name: str, work: Callable[[], None]) -> None:
        try:
            work()
            fault = ""
        except Exception as problem:  # the guard must never die; only the kind of failure is logged
            fault = type(problem).__name__
        if fault and fault != self._faults.get(name):
            self.log(f"The guard's {name} step failed ({fault}). The guard goes on and tries again.")
        self._faults[name] = fault

    def run_forever(self, sleep: Callable[[float], None] = time.sleep) -> None:
        while True:
            self.run_round()
            sleep(EVERY_SECONDS)  # asleep between rounds: no work, no processor time

    # --- backups -------------------------------------------------------------
    def _backup_if_due(self, now: datetime) -> None:
        if not self.db.exists():
            return  # Jarvis never ran here: nothing to back up yet
        status_file = self.data / "backup.json"
        if self._next_backup is None:
            last_good = as_moment(read_notes(status_file).get("last_ok_at"))
            if last_good is not None and last_good > now + CLOCK_SLACK:
                last_good = None  # stamped in the future: the clock jumped, so when it really was is not known
            fresh = last_good is not None and now - last_good < BACKUP_AT_START_AFTER
            self._next_backup = last_good + BACKUP_EVERY if fresh else now
        if self._next_backup - now > BACKUP_EVERY + CLOCK_SLACK:
            # Never more than a day away. If it is, the clock was changed under us; waiting
            # for that far-off time could mean weeks without a backup.
            self.log("The clock on the server changed. A backup is made now, to be sure there is a fresh one.")
            self._next_backup = now
        if now < self._next_backup:
            return
        self._next_backup = now + BACKUP_RETRY  # set first: a run that breaks is still not repeated every minute
        run = self._backup
        if run is None:
            from jarvis.backup import run_once as run  # looked for only now: it is a module of its own
        status = run(self.db, self.backups, self.env, now,
                     extras=[self.local / name for name in ("ids.json", "whatsapp.json", "learning.json")],
                     offsite=self._offsite(), status_file=status_file)
        self._copy_retry = None  # whatever copy was still being tried belongs to an older backup
        reason = one_sentence(status.get("error")) if isinstance(status, dict) else ""
        if isinstance(status, dict) and status.get("ok") is True:
            self._next_backup = now + BACKUP_EVERY
            size = status.get("bytes")
            self.log(f"Backup made ({size if isinstance(size, int) else '?'} bytes). The next one is in 24 hours."
                     + (f" {reason}" if reason else ""))
            self._note_copy(status)
        else:
            self.log("The backup did not work" + (f": {reason}" if reason else ".")
                     + " It is tried again in one hour.")

    def _note_copy(self, status: Mapping[str, Any]) -> None:
        """After a good backup: when its copy by email failed, remember to try again."""
        copy, name = status.get("offsite"), status.get("file")
        if not isinstance(copy, dict) or copy.get("ok") is not False:
            return
        reason = one_sentence(copy.get("error"))
        path = self.backups / name if isinstance(name, str) and name and Path(name).name == name else None
        if path is None or not path.is_file() or path.stat().st_size > MAX_ATTACHMENT_BYTES:
            self.log("The backup copy by email was not sent" + (f": {reason}" if reason else "."))
            return  # too large (or gone): trying again would end the same way
        self._copy_retry = {"file": name, "left": COPY_RETRIES}
        self.log("The backup copy by email was not sent" + (f": {reason}" if reason else ".")
                 + " It is tried again in the next rounds.")

    def _retry_copy(self, now: datetime) -> None:
        retry, send = self._copy_retry, self._offsite()
        if retry is None:
            return
        path = self.backups / retry["file"]
        if send is None or not path.is_file():
            self._copy_retry = None
            return
        from jarvis.backup import record_offsite
        retry["left"] -= 1
        if retry["left"] <= 0:
            self._copy_retry = None
        status_file = self.data / "backup.json"
        try:
            send(path)
        except Exception as problem:  # only its kind is written down, as the backup step does
            record_offsite(status_file, False, now, f"The copy to the second place failed ({type(problem).__name__}).")
            if self._copy_retry is None:
                self.log(f"The backup copy by email failed {COPY_RETRIES} more times. It waits for the next backup.")
            return
        self._copy_retry = None
        record_offsite(status_file, True, now)
        self.log("The backup copy by email went out on a later try.")

    def _offsite(self) -> Callable[[Path], None] | None:
        """Mails the backup file to a second place, when that is asked for.
        Only a sealed file may leave the server: without a key to seal it
        with, nothing is mailed."""
        to = addresses(self.env.get("JARVIS_BACKUP_EMAIL_TO"))
        sealed = any((self.env.get(name) or "").strip() for name in ("JARVIS_BACKUP_KEY", "JARVIS_BUNDLE_KEY"))
        if self.mailer is None or not to or not sealed:
            return None
        prefix = "[Jarvis]" if self.watch.label.lower() == "jarvis" else f"[Jarvis {self.watch.label}]"

        def send(path: Path) -> None:
            if Path(path).stat().st_size > MAX_ATTACHMENT_BYTES:
                raise MailError("the backup file is larger than 17 MB; it was not mailed")
            self.mailer.send(f"{prefix} backup file", "The sealed backup of the Jarvis data is attached.\n\n"
                             "Keep it. It can only be opened with the backup key.", attachment=Path(path), to=list(to))
        return send


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None,
         log: Callable[[str], None] = say) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.guard", description="Watches Jarvis and makes the backups.")
    parser.add_argument("--db", required=True, help="the Jarvis data file (only read)")
    parser.add_argument("--data", required=True, help="the data folder: the guard keeps alerts.json and backup.json there")
    parser.add_argument("--backups", required=True, help="where the backup files go")
    parser.add_argument("--local", required=True, help="the folder with ids.json and whatsapp.json (backed up too)")
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    mailer = Mailer.from_env(env, log)
    guard = Guard(args.db, args.data, args.backups, args.local, env, mailer=mailer, log=log)
    log(f"Jarvis guard started ({guard.watch.label}): one look every {EVERY_SECONDS} seconds, one backup a day."
        " It only speaks here when something changes.")

    def stop(signum, frame):
        # As an exception, so that every `finally` on the way out runs: a backup
        # in the middle removes its readable scratch copy before the program ends.
        raise SystemExit(0)
    try:
        before = signal.signal(signal.SIGTERM, stop)
    except ValueError:  # not the main thread (a test harness): then there is nothing to catch
        before = None
    try:
        _clear_leftovers(Path(args.backups), log)
        guard.run_forever()
    except (SystemExit, KeyboardInterrupt):
        log("The guard was asked to stop. It stops cleanly; no readable copy of the data is left behind.")
    finally:
        if before is not None:
            signal.signal(signal.SIGTERM, before)
    return 0


def _clear_leftovers(backups: Path, log: Callable[[str], None]) -> None:
    """At start: remove what a backup that was killed half-way left behind
    (a readable scratch copy in the temp folder, a half-written file)."""
    try:
        from jarvis.backup import clear_leftovers
        removed = clear_leftovers(backups)
    except Exception as problem:
        log(f"Leftovers of an earlier backup could not be looked for ({type(problem).__name__}).")
        return
    if removed:
        log(f"Removed {removed} leftovers of a backup that was cut short. Nothing readable is left behind.")


if __name__ == "__main__":
    raise SystemExit(main())
