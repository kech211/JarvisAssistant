"""Draws the page from the task store. Reading only: nothing here changes a task.

Each business is read through its own BusinessStore, one after the other,
and every row is tagged with the business it came from. That is the only
place where businesses meet: on the owner's screen.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable

from jarvis.context import Business, Registry
from jarvis.health import DEFAULT_LIMITS
from jarvis.page import expenses
from jarvis.page.config import PageConfig, words
from jarvis.page.model import (CHECKBOX, CHOICE, COLUMNS, DATE, HEADER, NOTE, SECTION, TEXT, TITLE, WARN, Cell,
                               RowTag, Tab)
from jarvis.actions import mask_long_numbers
from jarvis.store import Store, clean
from jarvis.types import Task

log = logging.getLogger("jarvis")

PAGE_KINDS = ("page_conflict", "page_rejected_edit")
SPEND_STEP_USD, SPEND_STEP_SHARE = 0.10, 0.05  # the steps spending is shown in while it is below the warning
WIDTHS = (20, 130, 330, 110, 105, 120, 150, 90, 120)

# Where the "page last checked" time sits on the first tab, so the sync can
# refresh that one cell without redrawing anything else.
HEARTBEAT_ROW, HEARTBEAT_COL = 3, 2


@dataclass(frozen=True)
class Connection:
    """What the WhatsApp side reports. None of it known: Connection()."""

    connected: bool | None = None
    starting: bool = False  # Jarvis was started moments ago: "not connected" would be a false alarm
    listening_only: bool = False  # connected and reading, but sending is switched off


def when(text: str | None) -> datetime | None:
    """A stored time as a datetime, or None when missing or unreadable."""
    try:
        moment = datetime.fromisoformat(text) if text else None
    except (ValueError, TypeError):  # not a time at all, or not even text
        return None
    return moment if moment is None or moment.tzinfo else None


def short_time(moment: datetime | None, business_tz, w: dict) -> str:
    if moment is None:
        return ""
    local = moment.astimezone(business_tz)
    return f"{local.day} {w['months'][local.month - 1]} {local:%H:%M}"


@dataclass
class _Line:
    """One task with everything the page needs to know about it."""

    business: Business
    task: Task
    today: date
    updated: datetime | None
    late_days: int = 0
    due_today: bool = False
    pushed: bool = False
    silent_days: int = 0
    routine: bool = False  # made from the business's list of routine duties


def pushed_on(history: list[dict[str, Any]], business: Business) -> date | None:
    """The day "push today" was last switched on, from the task's history."""
    for row in reversed(history):
        before, after = row.get("before") or {}, row.get("after") or {}
        if after.get("push_today") and not before.get("push_today"):
            moment = when(row.get("at"))
            return moment.astimezone(business.tz).date() if moment else None
    return None


def _line(business: Business, task: Task, now: datetime, config: PageConfig) -> _Line:
    today = now.astimezone(business.tz).date()
    updated = when(task.updated_at) or when(task.created_at)
    line = _Line(business=business, task=task, today=today, updated=updated, pushed=bool(task.push_today))
    if task.deadline:
        try:
            gap = (today - date.fromisoformat(task.deadline)).days
            line.late_days, line.due_today = max(gap, 0), gap == 0
        except ValueError:
            pass
    if updated is not None:
        quiet = (today - updated.astimezone(business.tz).date()).days
        line.silent_days = quiet if quiet >= config.silent_after_days else 0
    return line


def _reason(line: _Line, w: dict) -> str:
    parts = []
    if line.late_days:
        parts.append(w["late_by"].format(n=line.late_days))
    if line.due_today:
        parts.append(w["due_today"])
    if line.pushed:
        parts.append(w["pushed"])
    if line.silent_days:
        parts.append(w["silent_for"].format(n=line.silent_days))
    return ", ".join(parts)


def _name(task: Task, w: dict) -> str:
    extra = f" · {w['items'].format(n=len(task.items))}" if task.items else ""
    return f"{task.id} {task.name}{extra}"


def _pad(cells: list[Cell]) -> list[Cell]:
    return cells + [Cell()] * (COLUMNS - len(cells))


def _text_row(kind: str, *texts: str) -> list[Cell]:
    return _pad([Cell()] + [Cell(t, kind) for t in texts])


def _base(task: Task) -> dict[str, Any]:
    return {"status": task.status, "push_today": bool(task.push_today), "owner": task.owner,
            "deadline": task.deadline}


def _task_row(line: _Line, w: dict, draw_id: str, last: list[tuple[str, Cell]]) -> list[Cell]:
    """A task row. `last` holds the editable cells at the end: (meaning, cell)."""
    task, business = line.task, line.business
    owners = tuple(m.name for m in business.members)
    cells = [Cell(), Cell(business.name), Cell(_name(task, w)),
             Cell(task.owner or "", CHOICE, owners, editable=True),
             Cell(task.deadline or "", DATE, editable=True),
             Cell(short_time(line.updated, business.tz, w)), Cell(_reason(line, w))]
    fields = {3: "owner", 4: "deadline"}
    for meaning, cell in last:
        fields[len(cells)] = meaning
        cells.append(cell)
    cells = _pad(cells)
    tag = RowTag(business=business.key, task_id=task.id, draw_id=draw_id, fields=fields,
                 drawn={col: cells[col].value for col in fields}, base=_base(task))
    cells[0] = Cell(tag.dump())
    return cells


def _active_row(line: _Line, w: dict, draw_id: str) -> list[Cell]:
    return _task_row(line, w, draw_id, [("done", Cell(False, CHECKBOX, editable=True)),
                                        ("push", Cell(line.pushed, CHECKBOX, editable=True))])


def _maybe_row(line: _Line, w: dict, draw_id: str) -> list[Cell]:
    return _task_row(line, w, draw_id,
                     [("decision", Cell("", CHOICE, (w["accept"], w["dismiss"]), editable=True))])


def _closed_row(line: _Line, w: dict, draw_id: str) -> list[Cell]:
    """A finished or cancelled task: nothing editable but "reopen"."""
    task, business = line.task, line.business
    cells = _pad([Cell(), Cell(business.name), Cell(_name(task, w)), Cell(task.owner or ""),
                  Cell(task.deadline or ""), Cell(short_time(line.updated, business.tz, w)),
                  Cell(w["st_" + task.status]), Cell(False, CHECKBOX, editable=True)])
    tag = RowTag(business=business.key, task_id=task.id, draw_id=draw_id, fields={7: "reopen"},
                 drawn={7: False}, base=_base(task))
    cells[0] = Cell(tag.dump())
    return cells


def _header(w: dict, *names: str) -> list[Cell]:
    return _pad([Cell()] + [Cell(w[n] if n else "", HEADER) for n in names])


ACTIVE_HEADER = ("h_business", "h_task", "h_owner", "h_deadline", "h_updated", "h_why", "h_done", "h_push")
MAYBE_HEADER = ("h_business", "h_task", "h_owner", "h_deadline", "h_updated", "h_why", "h_decision")
DONE_HEADER = ("h_business", "h_task", "h_owner", "h_deadline", "h_closed", "h_status", "h_reopen")
NOTES_HEADER = ("h_when", "h_detail")


def _order(line: _Line) -> tuple:
    return (line.task.deadline or "9999", line.business.name, len(line.task.id), line.task.id)


def _summary(business: Business, history: list[dict], lines: list[_Line], day: date, text: str) -> str:
    def count(action: str) -> int:
        hits = 0
        for row in history:
            moment = when(row.get("at"))
            if row.get("action") == action and moment and moment.astimezone(business.tz).date() == day:
                hits += 1
        return hits
    return text.format(new=count("new_task"), done=count("done_task"),
                       late=sum(1 for x in lines if x.late_days and not x.routine),
                       silent=sum(1 for x in lines if x.silent_days and not x.routine),
                       open=len(lines))


def _last_message(store: Store, business: Business) -> datetime | None:
    """When a person last wrote in any group of this business."""
    return when(store.for_business(business.key).latest_message_at())


def _note_rows(notes: list[tuple[Business, dict]], w: dict) -> list[list[Cell]]:
    """Time first, then one long line that may run over the empty cells to its right."""
    rows = []
    for business, note in notes:
        kind = w["kinds"].get(note.get("kind"), note.get("kind") or "")
        rows.append(_pad([Cell(), Cell(short_time(when(note.get("at")), business.tz, w)),
                          Cell(f"{business.name} · {kind}: {note.get('detail') or ''}", WARN)]))
    return rows


def coarse(length: timedelta, w: dict) -> str:
    """How long, in big steps, so the page is not rewritten every round:
    ten-minute steps in the first hour, whole hours after, whole days from two days."""
    minutes = max(0, int(length.total_seconds() // 60))
    if minutes < 10:
        return w["dur_short"]
    if minutes < 60:
        return w["dur_minutes"].format(n=minutes // 10 * 10)
    hours = minutes // 60
    if hours < 48:
        return w["dur_hour"] if hours == 1 else w["dur_hours"].format(n=hours)
    return w["dur_days"].format(n=hours // 24)


def _warn_row(label: str, text: str, warn: bool) -> list[Cell]:
    return _pad([Cell(), Cell(label, NOTE), Cell(text, WARN if warn else NOTE)])


def _rounded(spent: float, limit: float | None) -> str:
    """Spending in big steps, "1.00": the nearest 10 cents, or the nearest
    5% of the limit when that is the bigger step. Every model call moves the
    real figure by a cent or so, and a row that changed each time would
    rewrite the Sheet all day."""
    step = max(SPEND_STEP_USD, SPEND_STEP_SHARE * limit) if limit else SPEND_STEP_USD
    return f"{math.floor(spent / step + 0.5 + 1e-9) * step:.2f}"


def _spend_text(spend: Any, w: dict) -> tuple[str, bool]:
    """("~$1.00 dari $4.00", in the warning style or not). Rounded while all
    is well; to the cent from the warning on, where the exact figure matters."""
    if spend.limit is None:
        return f"~${_rounded(spend.spent, None)}", False
    share = spend.share or 0.0
    exact = w["spend_of"].format(spent=f"{spend.spent:.2f}", limit=f"{spend.limit:.2f}")
    if share >= 1:
        return exact + w["spend_reached"], True
    if share >= DEFAULT_LIMITS["spend_warning_share"]:
        return exact + w["spend_share"].format(n=int(share * 100 + 1e-9)), True
    return "~" + w["spend_of"].format(spent=_rounded(spend.spent, spend.limit), limit=f"{spend.limit:.2f}"), False


def _health_rows(health: Any, down: bool, state: str, now: datetime, tz, w: dict,
                 names: dict[str, str]) -> tuple[list[Cell], list[list[Cell]]]:
    """The status row and the rows under "page checked", from one look at
    `jarvis.health`: since when Jarvis is not connected, spending, the last backup."""
    if down and health.since is not None:
        state = w["down_since"].format(state=state, since=f"{health.since.astimezone(tz):%d-%m %H:%M}",
                                       length=coarse(now - health.since, w))
    rows = []
    if health.spend is not None:
        rows.append(_warn_row(w["spending"], *_spend_text(health.spend, w)))
        for spend in health.businesses:
            if spend.limit is not None:  # per business only where a limit of its own exists
                text, warn = _spend_text(spend, w)
                rows.append(_warn_row("", f"{names.get(spend.business, spend.business)}: {text}", warn))
    backup = health.backup
    last = w["backup_last"].format(at=short_time(backup.last_ok_at, tz, w)) if backup.last_ok_at else None
    if backup.state == "ok" and last:
        text, warn = (w["backup_offsite"].format(last=last), True) if backup.offsite_ok is False else (last, False)
    elif backup.state == "missing":
        text, warn = w["backup_none"], True
    else:
        text = w["backup_overdue" if backup.state == "overdue" else "backup_failed"].format(
            last=last or w["backup_none_yet"])
        warn = True
    rows.append(_warn_row(w["backup"], text, warn))
    return _warn_row(w["status"], state, down), rows


def _note_unreadable_book(businesses: list[Business], store: Store, fault: Exception, now: datetime, w: dict) -> None:
    """One note for the owner in every business that keeps a book, written
    once per distinct fault and not on every round. Never raises: the page
    is drawn whatever happens here."""
    try:
        detail = clean(mask_long_numbers(w["exp_unreadable"].format(fault=f"{type(fault).__name__}: {fault}")))[:400]
        for business in businesses:
            if not expenses.keeps_expenses(business):
                continue
            bs = store.for_business(business.key)
            if not bs.has_attention("page_expenses_unreadable", detail):
                bs.add_attention(kind="page_expenses_unreadable", detail=detail, message_id=None,
                                 at=now.isoformat(timespec="seconds"))
    except Exception:
        log.exception("the note about the unreadable expense book could not be written")


def draw(registry: Registry, store: Store, now: datetime, config: PageConfig, *, draw_id: str,
         connection: Connection | None = None, health: Any = None) -> list[Tab]:
    """The whole page as it should look right now. `health`: one look from
    `jarvis.health.read_health`, or None to draw the page without the alarm rows."""
    w = words(config)
    connection = connection or Connection()
    businesses = sorted(registry.all(), key=lambda b: b.name)
    open_lines: list[_Line] = []
    maybe_lines: list[_Line] = []
    closed_lines: list[_Line] = []
    notes: list[tuple[Business, dict]] = []
    summaries: list[tuple[str, str, str]] = []  # (business key, name, text)
    last_read: datetime | None = None

    for business in businesses:
        bs = store.for_business(business.key)
        today = now.astimezone(business.tz).date()
        mine = [_line(business, t, now, config) for t in bs.tasks()]
        routine_ids = bs.routine_task_ids()
        for x in mine:
            x.routine = x.task.id in routine_ids
        still_open = [x for x in mine if x.task.status == "open"]
        open_lines += still_open
        maybe_lines += [x for x in mine if x.task.status == "maybe"]
        oldest = today - timedelta(days=config.recent_done_days)
        closed_lines += [x for x in mine if x.task.status in ("done", "cancelled")
                         and (x.updated is None or x.updated.astimezone(business.tz).date() >= oldest)]
        history = bs.task_history()
        summaries.append((business.key, business.name, " · ".join([
            _summary(business, history, still_open, today, w["sum_today"]),
            _summary(business, history, [], today - timedelta(days=1), w["sum_yesterday"])])))
        for note in bs.attention():
            moment = when(note.get("at"))
            if moment is None or now - moment <= timedelta(days=config.notes_days):
                notes.append((business, note))
        seen = _last_message(store, business)
        if seen and (last_read is None or seen > last_read):
            last_read = seen

    notes.sort(key=lambda pair: pair[1].get("at") or "", reverse=True)
    first_tz = businesses[0].tz if businesses else None
    if connection.connected:
        state = w["listening_only"] if connection.listening_only else w["connected"]
    elif connection.starting:
        state = w["starting"]
    else:
        state = w["unknown"] if connection.connected is None else w["disconnected"]

    status_row, health_rows = _text_row(NOTE, w["status"], state), []
    if health is not None:
        try:
            down = connection.connected is False and not connection.starting
            status_row, health_rows = _health_rows(health, down, state, now, first_tz, w,
                                                   {b.key: b.name for b in businesses})
        except Exception:  # a fault in the alarm rows must never cost the owner the page
            status_row, health_rows = _text_row(NOTE, w["status"], state), []

    # --- tab 1: what needs the owner today ---
    # The alarm rows come after "page checked", so that row stays where HEARTBEAT_ROW says.
    today_rows = [
        _text_row(TITLE, "", w["title"]),
        status_row,
        _text_row(NOTE, w["last_read"], short_time(last_read, first_tz, w) or w["never"]),
        _text_row(NOTE, w["last_check"], short_time(now, first_tz, w)),
        *health_rows,
        _text_row(NOTE, "", w["how_to"]),
        _pad([]), _text_row(SECTION, w["summary"]),
    ]
    # Only businesses with the "expenses" feature have a book. With none, `books` is
    # empty: no line here, no tab, and the page is what it was before the tab existed.
    try:
        books = expenses.read_books(businesses, store, now)
        spent = {key: expenses.today_line(book, w) for key, book in books.items()}
    except Exception as fault:  # a fault in the expense book must never cost the owner the task page
        books, spent = {}, {}
        log.exception("the expense book could not be read for the page")
        _note_unreadable_book(businesses, store, fault, now, w)
    for key, name, text in summaries:
        today_rows.append(_text_row(NOTE, name, text))
        if key in spent:
            today_rows.append(_text_row(NOTE, "", spent[key]))
    assert today_rows[HEARTBEAT_ROW][HEARTBEAT_COL].value == short_time(now, first_tz, w)

    fresh = [pair for pair in notes if pair[1].get("kind") in PAGE_KINDS and when(pair[1].get("at"))
             and now - when(pair[1]["at"]) <= timedelta(hours=config.notes_on_today_hours)]
    if fresh:
        today_rows += [_pad([]), _text_row(SECTION, w["sec_notes"])] + _note_rows(fresh[:5], w)

    shown: set[tuple[str, str]] = set()
    # Routine duties get their own section, so daily duties never bury real
    # tasks. One exception: a routine duty the owner pushed shows under
    # "pushed" (he asked for it there) and is then not repeated.
    sections: list[tuple[str, Callable[[_Line], Any]]] = [
        ("sec_late", lambda x: x.late_days and not x.routine), ("sec_due", lambda x: x.due_today and not x.routine),
        ("sec_push", lambda x: x.pushed), ("sec_silent", lambda x: x.silent_days and not x.routine),
        ("sec_routine", lambda x: x.routine)]
    any_section = False
    for title, belongs in sections:
        chosen = sorted((x for x in open_lines if belongs(x) and (x.business.key, x.task.id) not in shown),
                        key=_order)
        if not chosen:
            continue
        any_section = True
        today_rows += [_pad([]), _text_row(SECTION, w[title]), _header(w, *ACTIVE_HEADER)]
        for line in chosen:
            shown.add((line.business.key, line.task.id))
            today_rows.append(_active_row(line, w, draw_id))
    if not any_section:
        today_rows += [_pad([]), _text_row(NOTE, "", w["nothing_today"])]
    if maybe_lines:
        today_rows += [_pad([]), _text_row(SECTION, w["sec_maybe"]), _header(w, *MAYBE_HEADER)]
        today_rows += [_maybe_row(x, w, draw_id) for x in sorted(maybe_lines, key=_order)]

    # --- tab 2: every open task, routine duties after the others, not repeating what tab 1 lets the owner edit ---
    all_rows = [_header(w, *ACTIVE_HEADER)]
    all_rows += [_active_row(x, w, draw_id)  # routine duties last
                 for x in sorted(open_lines, key=lambda x: (x.routine, _order(x)))] or [_text_row(NOTE, "", w["none"])]

    # --- tab 3: closed lately, so wrong closings can be undone ---
    done_rows = [_header(w, *DONE_HEADER)]
    closed_lines.sort(key=lambda x: x.updated.isoformat() if x.updated else "", reverse=True)
    done_rows += [_closed_row(x, w, draw_id) for x in closed_lines] or [_text_row(NOTE, "", w["none"])]

    # --- tab 4: everything Jarvis could not do ---
    notes_rows = [_header(w, *NOTES_HEADER)] + (_note_rows(notes, w) or [_text_row(NOTE, "", w["none"])])

    page = [Tab(w["tab_today"], today_rows, WIDTHS), Tab(w["tab_all"], all_rows, WIDTHS),
            Tab(w["tab_done"], done_rows, WIDTHS), Tab(w["tab_notes"], notes_rows, WIDTHS)]
    if books:  # --- tab 5, only with the feature: the expense book ---
        page.append(expenses.expenses_tab(books, config, draw_id, name_business=len(businesses) > 1))
    return page
