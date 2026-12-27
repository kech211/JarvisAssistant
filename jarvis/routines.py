"""Routine duties: work that repeats (closing the till on Tuesday, Thursday
and Saturday; a check on the 10th, the 20th and the last day of the month).

Fixed code, with no model call, turns a duty into an ordinary task on the
day it is due. Staff close it by chatting, like any task, and the owner's
page shows it. Jarvis never sends a message about it.

The duties of a business are in `<business folder>/routines.json`
(optional). See DESIGN.md, "Routine duties".
"""

from __future__ import annotations

import calendar
import json
import logging
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import date, datetime

from jarvis.context import Business
from jarvis.store import BusinessStore
from jarvis.types import Task

log = logging.getLogger("jarvis")

FILE_NAME = "routines.json"
ROUTINE_ACTOR = "Jarvis (rutin)"
MISSED_NOTE = "terlewat, tidak ditandai selesai"
MISSED_AFTER_HOUR = 6  # an earlier one still open is called missed from this hour of the next due day
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # position = Python's weekday number
_KEY = re.compile(r"[a-z0-9-]+")


class RoutinesError(Exception):
    """routines.json cannot be read or is filled in wrongly."""


@dataclass(frozen=True)
class Routine:
    key: str
    name: str
    owner: str | None
    notes: tuple[str, ...]
    weekdays: tuple[int, ...]  # Python weekday numbers, Monday = 0
    month_days: tuple[int | str, ...]  # 1..31 and/or "last"


def load_routines(business: Business) -> list[Routine]:
    """The duties of one business. [] when it has no routines.json."""
    path = business.folder / FILE_NAME
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as err:  # its own text names the whole folder path: say only what went wrong
        raise RoutinesError(f"{FILE_NAME} could not be read: {err.strerror or type(err).__name__}") from None
    except ValueError as err:
        raise RoutinesError(f"{FILE_NAME} could not be read: {err}") from None
    if not isinstance(data, dict) or not isinstance(data.get("routines"), list):
        raise RoutinesError(f'{FILE_NAME} must look like {{"routines": [...]}}')
    members = {m.name for m in business.members}
    found: list[Routine] = []
    for number, entry in enumerate(data["routines"], start=1):
        routine = _routine(entry, number, members)
        if routine.key in {r.key for r in found}:
            raise RoutinesError(f"{FILE_NAME}: key used twice: {routine.key}")
        found.append(routine)
    return found


def _routine(entry: object, number: int, members: set[str]) -> Routine:
    if not isinstance(entry, dict):
        raise RoutinesError(f"{FILE_NAME}: routine {number} is not an object")
    key = entry.get("key")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise RoutinesError(f"{FILE_NAME}: routine {number} needs a key made of a-z, 0-9 and '-'")
    where = f"{FILE_NAME}: routine '{key}'"
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise RoutinesError(f"{where} needs a name")
    owner = entry.get("owner")
    if owner is not None and (not isinstance(owner, str) or owner not in members):
        raise RoutinesError(f"{where}: owner {owner!r} is not a member of this business")
    notes = entry.get("notes", [])
    if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
        raise RoutinesError(f"{where}: notes must be a list of texts")
    when = entry.get("when")
    if not isinstance(when, dict) or len(when) != 1 or not set(when) <= {"weekdays", "month_days"}:
        raise RoutinesError(f"{where}: 'when' needs exactly one of weekdays or month_days")
    (kind, days), = when.items()
    if not isinstance(days, list) or not days:
        raise RoutinesError(f"{where}: {kind} must be a list with at least one day")
    weekdays: tuple[int, ...] = ()
    month_days: tuple[int | str, ...] = ()
    if kind == "weekdays":
        wrong = [d for d in days if not isinstance(d, str) or d not in WEEKDAYS]
        if wrong:
            raise RoutinesError(f"{where}: unknown weekday {wrong[0]!r} (use {', '.join(WEEKDAYS)})")
        weekdays = tuple(WEEKDAYS.index(d) for d in days)
    else:
        wrong = [d for d in days
                 if d != "last" and not (isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= 31)]
        if wrong:
            raise RoutinesError(f'{where}: unknown day of the month {wrong[0]!r} (use 1 to 31, or "last")')
        month_days = tuple(days)
    return Routine(key=key, name=name.strip(), owner=owner, notes=tuple(notes), weekdays=weekdays,
                   month_days=month_days)


def is_due(routine: Routine, day: date) -> bool:
    """Is this duty due on this day? A day number the month does not have
    (31 in April) is simply not due that month."""
    if day.weekday() in routine.weekdays:
        return True
    if day.day in [d for d in routine.month_days if d != "last"]:
        return True
    return "last" in routine.month_days and day.day == calendar.monthrange(day.year, day.month)[1]


def ensure_routines(bs: BusinessStore, business: Business, now: datetime) -> list[Task]:
    """Make today's task for every duty that is due today and has none yet.
    Returns the tasks made. "Today" is the day in the business's time zone.
    Earlier days are never made up for. From MISSED_AFTER_HOUR on, earlier
    tasks of a duty that has one today and that are still open are closed
    as missed. Safe to call any number of times, also from two programs at
    once. Never raises because of a bad file."""
    at = now.isoformat(timespec="seconds")
    try:
        routines = load_routines(business)
    except RoutinesError as err:
        detail = str(err)
        if not bs.has_attention("routines_unreadable", detail):
            bs.add_attention(kind="routines_unreadable", detail=detail, message_id=None, at=at)
        return []
    local = now.astimezone(business.tz)
    today = local.date().isoformat()
    made: list[Task] = []
    for routine in routines:
        runs = bs.routine_runs(routine.key)
        has_today = any(run["due_date"] == today for run in runs)
        if not has_today and is_due(routine, local.date()):
            try:
                task = _make(bs, business, routine, today, at)
            except sqlite3.IntegrityError:
                # The other program wrote the same (duty, day) row first. Our own
                # writes were undone with the transaction: the task exists once.
                log.info("routine %s of %s was already made for %s", routine.key, business.key, today)
                task = None
            if task is not None:
                made.append(task)
            has_today = True  # made by us just now, or by the other program
        if has_today and local.hour >= MISSED_AFTER_HOUR:
            _close_missed(bs, routine, today, at)
    return made


def _make(bs: BusinessStore, business: Business, routine: Routine, day: str, at: str) -> Task | None:
    with bs.transaction():  # takes the write lock first, so the look below cannot be overtaken
        if any(run["due_date"] == day for run in bs.routine_runs(routine.key)):
            return None
        task = bs.create_task(
            Task(id="", name=routine.name, owner=routine.owner, asked_by=None, deadline=day, deadline_time=None,
                 items=[], notes=list(routine.notes), status="open",
                 group_id=business.groups[0][0] if business.groups else None),
            by=ROUTINE_ACTOR, at=at, source_message_id=f"routine:{routine.key}:{day}")
        bs.add_routine_run(routine_key=routine.key, due_date=day, task_id=task.id, at=at)
    return task


def _close_missed(bs: BusinessStore, routine: Routine, day: str, at: str) -> None:
    """Every earlier task of this duty that nobody closed: cancel it and
    tell the owner's page. The note on the task is what says "already
    called missed", so a task a person opened again is left alone for good."""
    with bs.transaction():  # the tasks are read under the write lock: two programs cannot both close one
        for run in bs.routine_runs(routine.key):
            old = bs.get_task(run["task_id"]) if run["due_date"] < day else None
            if old is None or old.status != "open" or MISSED_NOTE in old.notes:
                continue
            missed = replace(old, status="cancelled", notes=[*old.notes, MISSED_NOTE])
            bs.change_task(old, missed, action="cancel_task", by=ROUTINE_ACTOR, at=at,
                           source_message_id=f"routine:{routine.key}:{day}")
            bs.add_attention(kind="routine_missed", message_id=None, at=at,
                             detail=f"{routine.name} ({run['due_date']}) tidak ditandai selesai")
