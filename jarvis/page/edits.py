"""Carries the owner's edits from the page into the task store.

How an edit is recognised: every task row carries a hidden tag with the
values Jarvis drew and the store's values at that moment (the "base"). A
cell that differs from what was drawn is an edit.

How an edit is judged, per task and per field:
- the store already holds what the owner wants      -> nothing to do
- the store still holds the base value               -> the edit is saved
- the store moved on to something else (the chat)    -> the store stays, and
  the owner is told on the page. Nothing is overwritten silently, either way.

Every saved edit goes through the same store call the chat uses, so it gets
a history line and can be undone like any other change.

The expenses tab has rows of a second kind, with up to two blue cells:
"Batal", which voids the expense, and "Sudah diganti", which marks it as
paid back to the member who is owed it. They are told apart by the tag's
kind and judged by the same three rules (see `_apply_expense`).
"""

from __future__ import annotations

import copy
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from jarvis.context import Business, Registry
from jarvis.page.config import WORDS
from jarvis.page.expenses import base_of, keeps_expenses, label_of
from jarvis.page.model import (BUSINESS_COL, COLUMNS, EXPENSE_COLUMNS, E_BUSINESS, E_BUSINESS_BEFORE, E_ID, TASK_COL,
                               RowTag, TAG_COL, Value)
from jarvis.page.sheet import Grid
from jarvis.store import BusinessStore, Store
from jarvis.types import Task

STORE_FIELDS = ("status", "push_today", "owner", "deadline")  # what the page can change on a task
FIELD_OF = {"done": "status", "reopen": "status", "decision": "status", "push": "push_today", "owner": "owner",
            "deadline": "deadline"}  # the meaning of a blue cell -> the task field it changes
OLDEST_YEAR = 2020  # a deadline before this is a typing slip (a bare number becomes a date around 1900)
REOPEN = "(reopen)"  # stands for "whatever the task was before it was closed"
CLOSED = ("done", "cancelled")
MISSING = object()


class Refused(Exception):
    """An entry on the page that cannot be used. Carries the words key and details."""

    def __init__(self, key: str, **details: Any):
        super().__init__(key)
        self.key, self.details = key, details


@dataclass
class Outcome:
    applied: list[dict[str, Any]] = field(default_factory=list)  # {business, task_id, field, value}
    conflicts: list[str] = field(default_factory=list)  # what the owner was told
    rejected: list[str] = field(default_factory=list)
    busy: bool = False  # the store could not be written just now; the page must not be redrawn over the edits


def page_actor(business: Business) -> str:
    """The name written into history for an edit made on the page."""
    owner = next((m.name for m in business.members if m.role.lower().startswith("owner")), "owner")
    return f"{owner} (page)"


def _tick(value: Value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise Refused("bad_value", value=value)


def parse_date(value: Value, today: date) -> str | None:
    """"2027-01-31", "31/1/2027", "31-01-2027" or "31/1" -> "2027-01-31". Empty -> None."""
    if not isinstance(value, str):
        raise Refused("bad_date", value=value)
    text = value.strip()
    if not text:
        return None
    found = _read_date(text, today)
    if found is None or found.year < OLDEST_YEAR:
        raise Refused("bad_date", value=value)
    return found.isoformat()


def _read_date(text: str, today: date) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    parts = text.replace("-", "/").replace(".", "/").split("/")
    try:
        numbers = [int(p) for p in parts]
        if len(numbers) == 3:
            day, month, year = numbers
            return date(year + 2000 if year < 100 else year, month, day)
        if len(numbers) == 2:
            guess = date(today.year, numbers[1], numbers[0])
            # A day and month already behind us means next year's.
            return guess if guess >= today else date(today.year + 1, numbers[1], numbers[0])
    except ValueError:
        pass
    return None


def _wanted(meaning: str, value: Value, business: Business, today: date) -> tuple[str, Any] | None:
    """What a changed cell asks for, as (store field, value). None: asks for nothing."""
    if meaning == "done":
        return ("status", "done") if _tick(value) else None
    if meaning == "reopen":
        return ("status", REOPEN) if _tick(value) else None
    if meaning == "push":
        return ("push_today", _tick(value))
    if meaning == "deadline":
        return ("deadline", parse_date(value, today))
    if meaning == "owner":
        if not isinstance(value, str):
            raise Refused("bad_owner", value=value)
        if not value.strip():
            return ("owner", None)
        member = business.find_member(value)
        if member is None:
            raise Refused("bad_owner", value=value)
        return ("owner", member.name)
    if meaning == "decision":
        text = value.strip().lower() if isinstance(value, str) else None
        if text == "":
            return None
        if text in {w["accept"].lower() for w in WORDS.values()}:
            return ("status", "open")
        if text in {w["dismiss"].lower() for w in WORDS.values()}:
            return ("status", "cancelled")
        raise Refused("bad_value", value=value)
    raise Refused("bad_value", value=value)


def _same(a: Any, b: Any) -> bool:
    """Cell values compared the way a person would: " Adi " is "Adi", and a tick is not a number."""
    if isinstance(a, str) and isinstance(b, str):
        return a.strip() == b.strip()
    return type(a) is type(b) and a == b


def task_rows(seen: Grid, names: dict[str, str]) -> dict[tuple[str, str], list[tuple[RowTag, list[Value]]]]:
    """Every task row on the page, grouped by (business, task).

    A row only counts when its hidden tag and its visible cells name the
    same business and task. Tags and cells come apart when the owner sorts
    without the hidden column, or copies a row: such a row is skipped (and
    redrawn), so one task's cells can never be read as another task's edits.
    `names` maps business key -> the name shown on the page.
    """
    found: dict[tuple[str, str], list[tuple[RowTag, list[Value]]]] = {}
    for rows in seen.values():
        for row in rows:
            tag = RowTag.parse(row[TAG_COL]) if row else None
            if tag is None or tag.kind != "task":
                continue
            cells = list(row) + [""] * (COLUMNS - len(row))
            shown_task = cells[TASK_COL] if isinstance(cells[TASK_COL], str) else ""
            if tag.business in names and (cells[BUSINESS_COL] != names[tag.business]
                                          or not shown_task.startswith(tag.task_id + " ")):
                continue
            found.setdefault((tag.business, tag.task_id), []).append((tag, cells))
    return found


def expense_rows(seen: Grid, names: dict[str, str]) -> dict[tuple[str, str], list[tuple[RowTag, list[Value]]]]:
    """Every expense row on the page, grouped by (business, expense).

    As for task rows, tag and visible cells must agree: the ID cell must
    show the tag's expense, and when the page shows more than one business
    the business cell must show the tag's business. A row that fails is
    skipped (and redrawn), so one expense's tick can never void another.
    A row drawn before the reimbursement columns existed has its business
    two cells further left; its tag says which layout it was drawn in.
    """
    found: dict[tuple[str, str], list[tuple[RowTag, list[Value]]]] = {}
    for rows in seen.values():
        for row in rows:
            tag = RowTag.parse(row[TAG_COL]) if row else None
            if tag is None or tag.kind != "expense":
                continue
            cells = list(row) + [""] * (EXPENSE_COLUMNS - len(row))
            if cells[E_ID] != tag.task_id:
                continue
            business_col = E_BUSINESS if "cols" in tag.base else E_BUSINESS_BEFORE
            if tag.business in names and len(names) > 1 and cells[business_col] != names[tag.business]:
                continue
            found.setdefault((tag.business, tag.task_id), []).append((tag, cells))
    return found


def _show(value: Any, w: dict) -> str:
    if value is None or value == "":
        return w["none"]
    if isinstance(value, bool):
        return "✓" if value else "✗"
    return w.get("st_" + value, value) if isinstance(value, str) else str(value)


class _Notes:
    """Writes what the owner must be told into the business's attention list, once."""

    def __init__(self, bs: BusinessStore, at: str, outcome: Outcome):
        self._bs, self._at, self._outcome = bs, at, outcome

    def add(self, kind: str, text: str, draw_id: str) -> None:
        (self._outcome.conflicts if kind == "page_conflict" else self._outcome.rejected).append(text)
        mark = f"page:{draw_id}"
        # The same problem is found again every round until the page is
        # redrawn, so it is only written down the first time.
        if not any(n["kind"] == kind and n["detail"] == text and n["message_id"] == mark
                   for n in self._bs.attention()):
            self._bs.add_attention(kind=kind, detail=text, message_id=mark, at=self._at)


def saved_from(history: list[dict], draw_id: str) -> dict[str, Any]:
    """What the page itself already saved from this drawing: field -> value.

    Normally empty: after a save the page is redrawn and gets a new drawing
    id. It matters when the redraw did not happen (the write failed, or the
    owner kept editing): the old edits are still sitting on the page, and
    the store has moved on from the tag's base because of them, not because
    of the chat.
    """
    saved: dict[str, Any] = {}
    for line in history:
        if line["source_message_id"] == f"page:{draw_id}":
            before, after = line["before"] or {}, line["after"] or {}
            saved.update({name: after.get(name) for name in STORE_FIELDS if before.get(name) != after.get(name)})
    return saved


def _status_action(before: str, after: str) -> str:
    if after == "done":
        return "done_task"
    if after == "cancelled":
        return "cancel_task"
    return "reopen_task" if before in CLOSED else "update_task"


def _apply_task(business: Business, bs: BusinessStore, task_id: str, rows: list[tuple[RowTag, list[Value]]],
                now: datetime, w: dict, notes: _Notes, outcome: Outcome) -> None:
    draw_id = rows[0][0].draw_id
    task = bs.get_task(task_id)
    if task is None:
        notes.add("page_rejected_edit", w["gone"].format(task=task_id), draw_id)
        return
    label = f"{task.id} {task.name}"
    today = now.astimezone(business.tz).date()
    history = bs.task_history(task_id)

    # 1. What does the page ask for, field by field?
    asks: dict[str, list[tuple[RowTag, Any]]] = {}
    touched: set[str] = set()  # fields with a changed cell, usable or not
    put_back: dict[str, RowTag] = {}  # fields whose cells all show the drawn value again
    for tag, cells in rows:
        saved = saved_from(history, tag.draw_id)
        for col, meaning in tag.fields.items():
            name = FIELD_OF[meaning]
            if _same(cells[col], tag.drawn.get(col, "")):
                if name in saved:
                    put_back[name] = tag
                continue
            touched.add(name)
            try:
                ask = _wanted(meaning, cells[col], business, today)
            except Refused as no:
                notes.add("page_rejected_edit", w[no.key].format(task=label, business=business.name,
                                                                 field=w["f_" + name], **no.details), tag.draw_id)
                continue
            if ask is not None:
                asks.setdefault(name, []).append((tag, ask[1]))
    # An edit was saved from this drawing and the owner has since put the
    # cell back the way it was drawn: he changed his mind, so undo it.
    for name, tag in put_back.items():
        if name not in touched and name in tag.base:
            asks[name] = [(tag, tag.base[name])]

    # 2. Judge each field against the store as it is now.
    changes: dict[str, Any] = {}
    for name, wishes in asks.items():
        tag = wishes[0][0]
        if len({repr(v) for _, v in wishes}) > 1:
            notes.add("page_rejected_edit", w["two_answers"].format(task=label, field=w["f_" + name]), tag.draw_id)
            continue
        wanted, current = wishes[0][1], getattr(task, name)
        # What the owner was looking at: the tag's base, or his own later edit of this drawing.
        base = saved_from(history, tag.draw_id).get(name, tag.base.get(name, MISSING))
        if wanted == REOPEN:
            if current not in CLOSED:
                continue  # somebody reopened it already
            wanted = bs.status_before_closing(task_id) or "open"
        if wanted == current:
            continue
        if current == base:
            changes[name] = wanted
        else:
            notes.add("page_conflict", w["conflict"].format(task=label, field=w["f_" + name],
                                                            wanted=_show(wanted, w), current=_show(current, w)),
                      tag.draw_id)

    # 3. Save: plain fields in one history line, a status change in its own.
    if not changes:
        return
    at, by, mark = now.isoformat(timespec="seconds"), page_actor(business), f"page:{draw_id}"
    plain = {k: v for k, v in changes.items() if k != "status"}
    if plain:
        after = copy.deepcopy(task)
        for name, value in plain.items():
            setattr(after, name, value)
        task = bs.change_task(task, after, action="update_task", by=by, at=at, source_message_id=mark)
    if "status" in changes:
        after = copy.deepcopy(task)
        after.status = changes["status"]
        bs.change_task(task, after, action=_status_action(task.status, after.status), by=by, at=at,
                       source_message_id=mark)
    outcome.applied += [{"business": business.key, "task_id": task_id, "field": k, "value": v}
                        for k, v in changes.items()]


def _as_drawn(bs: BusinessStore, expense: Any, tag: RowTag) -> bool:
    """True when the expense is still what the owner was looking at when he
    ticked: nothing but this page, from this very drawing, changed it since
    the row was drawn. (The page's own save counts as "not changed": when
    the redraw after it failed, the old row is still on the screen, and a
    second tick on it is not a clash with the chat.)"""
    drawn = {"status": tag.base.get("status"), "at": tag.base.get("at")}
    if base_of(expense) == drawn:
        return True
    for line in reversed(bs.expense_history(expense.id)):
        if line["source_message_id"] == f"page:{tag.draw_id}":
            continue
        after = line["after"] or {}
        return {"status": after.get("status"), "at": after.get("updated_at")} == drawn
    return False


def _apply_expense(business: Business, bs: BusinessStore, expense_id: str, rows: list[tuple[RowTag, list[Value]]],
                   now: datetime, w: dict, notes: _Notes, outcome: Outcome) -> None:
    """The two boxes of one expense, "Batal" and "Sudah diganti", each
    judged like a task edit:
    - the store already holds what the tick asks for (void already; paid
      back already; by the chat, or by this page a round ago)          -> nothing to do
    - the expense is still what the owner was looking at               -> it is voided, or
      marked as paid back at this moment
    - the expense was changed in the chat since the row was drawn      -> the store stays,
      and the owner is told. He may be voiding (or paying back) an amount that is no longer there.
    "Batal" is judged first, and a void expense is owed to nobody, so a
    row with both boxes ticked is voided and nothing more.
    Neither is undone from the page: unticking a saved tick does nothing
    (a void cannot be undone in the chat either; "paid back" can)."""
    draw_id = rows[0][0].draw_id
    expense = bs.get_expense(expense_id)
    label = label_of(expense) if expense is not None else expense_id
    asked: dict[str, RowTag] = {}  # meaning -> the first row that asks for it
    for tag, cells in rows:
        for col, meaning in tag.fields.items():
            if _same(cells[col], tag.drawn.get(col, "")):
                continue
            try:
                if _tick(cells[col]):
                    asked.setdefault(meaning, tag)
            except Refused as no:
                notes.add("page_rejected_edit", w[no.key].format(task=label, business=business.name,
                                                                 field=w["f_" + meaning], **no.details), tag.draw_id)
    if not asked:
        return
    if expense is None:  # said only when a tick was asked for: a row left alone needs no note
        notes.add("page_rejected_edit", w["exp_gone"].format(expense=expense_id), draw_id)
        return
    if expense.status == "void":
        return
    at, by, mark = now.isoformat(timespec="seconds"), page_actor(business), f"page:{draw_id}"
    if "void" in asked:
        if not _as_drawn(bs, expense, asked["void"]):
            notes.add("page_conflict", w["exp_conflict"].format(expense=label), asked["void"].draw_id)
            return
        after = copy.deepcopy(expense)
        after.status = "void"
        bs.change_expense(expense, after, action="void_expense", by=by, at=at, source_message_id=mark)
        outcome.applied.append({"business": business.key, "expense_id": expense_id, "field": "status",
                                "value": "void"})
        return
    if expense.reimbursed_at:
        return
    if not _as_drawn(bs, expense, asked["reimbursed"]):
        notes.add("page_conflict", w["exp_conflict_reimbursed"].format(expense=label), asked["reimbursed"].draw_id)
        return
    if not expense.reimburse_to:  # cannot happen on a row drawn with the box, but never mark a debt nobody has
        return
    after = copy.deepcopy(expense)
    after.reimbursed_at = at
    bs.change_expense(expense, after, action="reimburse_expense", by=by, at=at, source_message_id=mark)
    outcome.applied.append({"business": business.key, "expense_id": expense_id, "field": "reimbursed_at",
                            "value": at})


def apply_edits(registry: Registry, store: Store, seen: Grid, now: datetime, w: dict) -> Outcome:
    """Save every usable edit found on the page. Safe to run twice on the same page."""
    outcome = Outcome()
    known = {b.key: b for b in registry.all()}
    names = {k: b.name for k, b in known.items()}
    at = now.isoformat(timespec="seconds")
    found = [(_apply_task, key, rows) for key, rows in task_rows(seen, names).items()]
    if any(keeps_expenses(b) for b in known.values()):  # with no expense book anywhere, nothing more is looked for
        found += [(_apply_expense, key, rows) for key, rows in expense_rows(seen, names).items()]
    for apply, (business_key, task_id), rows in found:
        business = known.get(business_key)
        if business is None or (apply is _apply_expense and not keeps_expenses(business)):
            outcome.rejected.append(f"row for unknown business {business_key!r} ignored")
            continue
        # From here on only this business's store and members are in reach.
        bs = store.for_business(business.key)
        notes = _Notes(bs, at, outcome)
        try:
            # Reading the task and saving it happen in one transaction, so a
            # change from the chat cannot slip in between and be overwritten.
            with bs.transaction():
                apply(business, bs, task_id, rows, now, w, notes, outcome)
        except sqlite3.OperationalError as busy:
            # The chat side was writing at that moment. Nothing was saved and
            # the edit stays on the page (the sync does not redraw this round),
            # so the next round saves it. Not worth a note to the owner.
            outcome.busy = True
        except Exception as problem:  # one bad row must not stop the others
            try:
                notes.add("page_rejected_edit", w["broken"].format(task=task_id, problem=type(problem).__name__),
                          rows[0][0].draw_id)
            except Exception:
                outcome.rejected.append(f"{business.key} {task_id}: {problem!r}")
    return outcome


def expire_pushes(registry: Registry, store: Store, now: datetime) -> int:
    """"Push today" is for today: a push switched on before today is switched off."""
    from jarvis.page.view import pushed_on  # here to keep the two files free of an import circle
    cleared = 0
    for business in registry.all():
        bs = store.for_business(business.key)
        today = now.astimezone(business.tz).date()
        for task in bs.tasks(["open", "maybe"]):
            if not task.push_today:
                continue
            day = pushed_on(bs.task_history(task.id), business)
            if day is None or day >= today:
                continue
            with bs.transaction():  # read again inside, so a chat change in between is kept
                fresh = bs.get_task(task.id)
                if fresh is not None and fresh.push_today:
                    after: Task = copy.deepcopy(fresh)
                    after.push_today = False
                    bs.change_task(fresh, after, action="update_task", by="Jarvis (page)",
                                   at=now.isoformat(timespec="seconds"), source_message_id=None)
                    cleared += 1
    return cleared
