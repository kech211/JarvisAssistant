"""Checks every action the model proposes, then writes the valid ones.

The model suggests; this code decides. Three things can happen to an action:
- applied: it passed every check and was written;
- rejected: it failed a check (also: a field of the wrong kind). It is
  skipped, written to `attention`, and reported;
- ignored: it is harmless and changes nothing ("done" on a task that is
  already done). It is skipped and only noted in the debug log.
The other actions in the same reply still go through.
"""

from __future__ import annotations

import copy
import logging
import math
import re
from datetime import date, datetime, time, timedelta
from typing import Any

from jarvis.context import Business
from jarvis.store import BusinessStore, clean
from jarvis.types import AppliedAction, Expense, Task

log = logging.getLogger("jarvis")

CHANGE_FIELDS = ("name", "owner", "deadline", "deadline_time", "add_items", "remove_items", "note", "certainty")
CLEAR_WORDS = {"none", "null", "-", "clear"}  # in an update, these mean "remove the value"
NOTE_FOR = {"new_task": "saved as", "update_task": "updated", "done_task": "closed",
            "cancel_task": "cancelled", "reopen_task": "reopened"}
STATUS_AFTER = {"done_task": "done", "cancel_task": "cancelled"}

# Expenses: only for a business that has "expenses" in its features.
EXPENSE_NOTE_FOR = {"new_expense": "saved as", "update_expense": "updated", "void_expense": "voided"}
EXPENSE_FIELDS = ("amount", "what", "spent_on", "category", "paid_by", "paid_to", "method", "ref", "note")
MAX_AMOUNT = 10_000_000_000  # Rupiah. Above this it is a typing slip or a misread receipt, not a purchase.
MAX_DAYS_AHEAD, MAX_DAYS_BACK = 1, 366  # how far from today the day of an expense may lie
# How long a stored text may get. Longer is cut: these are labels, not stories.
EXPENSE_TEXT_CAPS = {"what": 120, "category": 30, "paid_to": 80, "method": 30, "ref": 64, "note": 300}
# A bank account, card or phone number: never stored in a field people read, whatever the
# model proposes. The whole rule is `mask_long_numbers` below; this is its "run of digits".
_LONG_NUMBER = re.compile(r"(?<!\d)\+?\d+(?:[ .-]\d+)*")
_MONEY_WORD = r"(?:rp|idr|total|subtotal|dp|jumlah|nominal|harga|sebesar|senilai|biaya|bayar|tagihan|sisa)"
_AMOUNT_RUN = r"[1-9]\d{7,10}"  # a number with no dots that can be an amount: up to MAX_AMOUNT, no leading 0
# What is NOT such a number, tried in this order at each place in the text.
_NOT_PRIVATE = re.compile(
    r"(?P<date>(?<![\d./-])(?:(?P<d>\d{1,2})(?P<s>[-/.])(?P<m>\d{1,2})(?P=s)\d{2,4}"
    r"|\d{4}(?P<t>[-/])(?P<m2>\d{1,2})(?P=t)(?P<d2>\d{1,2}))(?!\d|[-/.]\d))"
    r"|(?P<dotted>(?<![\d.])(?<!\d-)[1-9]\d{0,2}(?:\.\d{3})+(?!\d|[.-]\d))"
    rf"|(?P<after>(?<![A-Za-z]){_MONEY_WORD}[\s.:=]{{0,3}}{_AMOUNT_RUN}(?!\d|[.-]\d))"
    rf"|(?P<before>(?<![A-Za-z\d.,/-]){_AMOUNT_RUN}(?=\s{{0,2}}(?:rupiah|rp|idr)\b|,-))"
    r"|(?P<time>(?<![\d.:])(?P<hh>\d{1,2})[.:](?P<mm>\d{2})(?!\d|[.:]\d))"
    r"|(?P<code>(?<![A-Za-z0-9])(?P<word>[A-Za-z]{2,})[-/]\d{1,4}(?:[-/.]\d{1,4})*(?!\d|[-/.]\d))",
    re.IGNORECASE)
# A word that goes before an account or phone number: "BCA-123-456-7890" is not an invoice number.
_ACCOUNT_WORDS = {"bca", "bri", "bni", "bsi", "btn", "mandiri", "cimb", "permata", "danamon", "jago", "dana", "ovo",
                  "gopay", "shopeepay", "linkaja", "rek", "rekening", "norek", "wa", "hp", "tlp", "telp", "no",
                  "nik", "ktp", "npwp", "kartu", "va"}
_KEPT = "\ue000"  # stands for a kept piece while the rest is searched; never part of a stored text
# What a field of the wrong kind raises if a check below misses it. Caught per
# action, so the worst case is one rejected action, never a crash.
MALFORMED = (TypeError, ValueError, AttributeError, KeyError, IndexError, OverflowError)


class Rejected(Exception):
    """This one action is not acceptable. The text is the reason."""


class Ignored(Exception):
    """This one action is harmless but changes nothing. The text says why."""


def validate_and_apply(store: BusinessStore, business: Business, proposed: list[Any], *, trigger_id: str,
                       by: str | None, group_id: str, now: datetime) -> tuple[list[AppliedAction], list[dict]]:
    applied: list[AppliedAction] = []
    rejected: list[dict] = []
    at = now.isoformat(timespec="seconds")
    for action in proposed:
        try:
            if not isinstance(action, dict):
                raise Rejected("action is not an object")
            with store.transaction():  # an action that fails half-way leaves nothing behind
                done = _apply_one(store, business, action, trigger_id=trigger_id, by=by, group_id=group_id,
                                  now=now, at=at)
            applied.append(done)
        except Ignored as why:
            log.debug("ignored an action for message %s: %s", trigger_id, why)
        except (Rejected, *MALFORMED) as why:
            reason = str(why) if isinstance(why, Rejected) else f"malformed action ({type(why).__name__}: {why})"
            shown = dict(action) if isinstance(action, dict) else {"raw": repr(action)}
            shown["reason"] = reason
            rejected.append(shown)
            store.add_attention(kind="rejected_action", message_id=trigger_id, at=at,
                                detail=clean(f"{shown.get('type', '?')}: {reason}"))
    return applied, rejected


def _apply_one(store: BusinessStore, business: Business, action: dict, *, trigger_id: str, by: str | None,
               group_id: str, now: datetime, at: str) -> AppliedAction:
    kind = action.get("type")
    if isinstance(kind, str) and kind in EXPENSE_NOTE_FOR:
        if "expenses" not in business.features:
            raise Rejected("expenses are not switched on for this business")
        return _expense_action(store, business, action, kind, trigger_id, by, group_id, now, at)
    if not isinstance(kind, str) or kind not in NOTE_FOR:
        raise Rejected(f"unknown action type {kind!r}")
    if kind == "new_task":
        return _new_task(store, business, action, trigger_id, by, group_id, now, at)

    task_id = action.get("task_id")
    before = store.get_task(task_id) if isinstance(task_id, str) else None
    if before is None:
        raise Rejected(f"no task {task_id!r} in this business")
    after = copy.deepcopy(before)
    changes: dict[str, Any] = {}

    if kind == "reopen_task":
        if before.status not in ("done", "cancelled"):
            raise Rejected(f"{task_id} is {before.status}; only done or cancelled tasks can be reopened")
        # Back to what it was before it was closed: a "maybe" stays a "maybe".
        earlier = store.status_before_closing(task_id)
        after.status = earlier if earlier in ("open", "maybe") else "open"
    else:
        if before.status == STATUS_AFTER.get(kind):
            raise Ignored(f"{task_id} is already {before.status}")
        if before.status not in ("open", "maybe"):
            raise Rejected(f"{task_id} is already {before.status}")
        if kind == "update_task":
            changes = _update(business, after, _changes_of(action), now)
            if after == before:
                raise Ignored(f"update of {task_id} changes nothing")
        else:
            after.status = STATUS_AFTER[kind]

    store.change_task(before, after, action=kind, by=by, at=at, source_message_id=trigger_id)
    store.set_handled_note(group_id, trigger_id, f"{NOTE_FOR[kind]} {task_id}")
    return AppliedAction(type=kind, task_id=after.id, task=after, changes=changes)


def _new_task(store, business, action, trigger_id, by, group_id, now, at) -> AppliedAction:
    name = _text(_str(action, "name"))
    if not name:
        raise Rejected("a new task needs a name")
    deadline = _date(action.get("deadline"))
    deadline_time = _time(action.get("deadline_time"))
    if deadline_time and not deadline:
        deadline = now.astimezone(business.tz).date().isoformat()  # "jam 3" with no day means today
    certainty = _str(action, "certainty") or "sure"
    if certainty not in ("sure", "maybe"):
        raise Rejected(f"certainty must be sure or maybe, not {certainty!r}")

    # Only messages that really exist in this group count as sources.
    cited = [m for m in _list(action, "source_message_ids") if isinstance(m, str) and store.message(group_id, m)]
    sources = list(dict.fromkeys(cited)) or [trigger_id]
    first = store.message(group_id, sources[0])
    asked_by = (first or {}).get("sender") if (first or {}).get("sender") not in (None, "Jarvis") else by

    task = Task(id="", name=name, owner=_owner(business, _str(action, "owner")), asked_by=asked_by,
                deadline=deadline, deadline_time=deadline_time, items=_items(action.get("items")), notes=[],
                status="maybe" if certainty == "maybe" else "open", group_id=group_id,
                source_message_ids=sources)
    store.create_task(task, by=by, at=at, source_message_id=trigger_id)
    for message_id in sources:
        store.set_handled_note(group_id, message_id, f"saved as {task.id}")
    return AppliedAction(type="new_task", task_id=task.id, task=task)


# --- expenses ---------------------------------------------------------------
def _expense_action(store, business, action, kind, trigger_id, by, group_id, now, at) -> AppliedAction:
    today = now.astimezone(business.tz).date()  # the business's own day, not the server's
    if kind == "new_expense":
        return _new_expense(store, business, action, trigger_id, by, group_id, today, at)

    expense_id = action.get("expense_id")
    before = store.get_expense(expense_id) if isinstance(expense_id, str) else None
    if before is None:
        raise Rejected(f"no expense {expense_id!r} in this business")
    after = copy.deepcopy(before)
    changes: dict[str, Any] = {}
    if kind == "void_expense":
        if before.status == "void":
            raise Ignored(f"{expense_id} is already void")
        after.status = "void"
    else:
        if before.status == "void":
            raise Rejected(f"{expense_id} is void; a cancelled expense cannot be changed")
        changes = _update_expense(store, business, after, _changes_of(action, EXPENSE_FIELDS), today)
        if after == before:
            raise Ignored(f"update of {expense_id} changes nothing")
    store.change_expense(before, after, action=kind, by=by, at=at, source_message_id=trigger_id)
    store.set_handled_note(group_id, trigger_id, f"{EXPENSE_NOTE_FOR[kind]} {expense_id}")
    return AppliedAction(type=kind, expense_id=after.id, expense=after, changes=changes)


def _new_expense(store, business, action, trigger_id, by, group_id, today: date, at) -> AppliedAction:
    amount = _amount(action.get("amount"))
    what = _label(action, "what")
    if not what:
        raise Rejected("a new expense needs `what`: a few words saying what was paid for")
    spent_on = _spent_on(action.get("spent_on"), today) or today.isoformat()

    # Only messages that really exist in this group count as sources.
    cited = [m for m in _list(action, "source_message_ids") if isinstance(m, str) and store.message(group_id, m)]
    sources = list(dict.fromkeys(cited)) or [trigger_id]
    first = store.message(group_id, sources[0])
    sender = (first or {}).get("sender") if (first or {}).get("sender") not in (None, "Jarvis") else by
    named = _str(action, "paid_by")
    paid_by = _payer(business, named) if named and named.strip() else sender

    ref = _label(action, "ref")
    known = store.expense_with_ref(ref)
    if known is not None:  # the same receipt forwarded a second time
        raise Ignored(f"an expense with reference {ref!r} is already recorded as {known.id}")
    for other in store.expenses(status="ok"):
        if (other.amount == amount and _loose(other.what) == _loose(what)
                and set(other.source_message_ids) & set(sources)):
            raise Ignored(f"the same expense from the same message is already recorded as {other.id}")

    expense = Expense(id="", spent_on=spent_on, amount=amount, what=what,
                      category=(_label(action, "category") or "").lower() or None, paid_by=paid_by,
                      paid_to=_label(action, "paid_to"), method=(_label(action, "method") or "").lower() or None,
                      ref=ref, note=_label(action, "note"), group_id=group_id, source_message_ids=sources)
    store.create_expense(expense, by=by, at=at, source_message_id=trigger_id)
    for message_id in sources:
        store.set_handled_note(group_id, message_id, f"saved as {expense.id}")
    return AppliedAction(type="new_expense", expense_id=expense.id, expense=expense)


def _update_expense(store: BusinessStore, business: Business, expense: Expense, changes: dict,
                    today: date) -> dict[str, Any]:
    """Change `expense` in place. Returns what really changed. A field left
    out (or null, "" or 0) stays as it is; "none" empties an optional one."""
    was = {key: getattr(expense, key) for key in EXPENSE_FIELDS}
    if changes.get("amount") not in (None, 0, ""):
        expense.amount = _amount(changes["amount"])
    if _label(changes, "what"):
        expense.what = _label(changes, "what")
    if changes.get("spent_on") not in (None, ""):
        expense.spent_on = _spent_on(changes["spent_on"], today)
    payer = _str(changes, "paid_by")
    if payer is not None and payer.strip():
        expense.paid_by = None if _is_clear(payer) else _payer(business, payer)
    for key in ("category", "paid_to", "method", "ref", "note"):
        value = _str(changes, key)
        if value is None or not value.strip():
            continue
        new = None if _is_clear(value) else _label(changes, key)
        if new and key in ("category", "method"):
            new = new.lower()
        if new and key == "ref":
            other = store.expense_with_ref(new)
            if other is not None and other.id != expense.id:
                raise Rejected(f"reference {new!r} is already on {other.id}")
        setattr(expense, key, new)
    return {key: getattr(expense, key) for key in EXPENSE_FIELDS if getattr(expense, key) != was[key]}


def _amount(value: Any) -> int:
    """Whole Rupiah. Text ("250rb") is never worked out here: reading the
    chat is the model's job, and a wrong guess would be a wrong number in
    the books. True and False are numbers to Python, so they are named."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Rejected(f"amount must be a whole number of Rupiah, not {value!r}")
    if isinstance(value, float) and not (math.isfinite(value) and value.is_integer()):
        raise Rejected(f"amount must be a whole number of Rupiah, not {value!r}")
    amount = int(value)
    if amount <= 0 or amount > MAX_AMOUNT:
        raise Rejected(f"amount {amount} is not between 1 and {MAX_AMOUNT} Rupiah")
    return amount


def _spent_on(value: Any, today: date) -> str | None:
    """A real day, close enough to today to be believed. None: not given."""
    if value is None or value == "":
        return None
    try:
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError
        day = date.fromisoformat(value)
    except ValueError:
        raise Rejected(f"spent_on {value!r} is not a real date (YYYY-MM-DD)") from None
    if day > today + timedelta(days=MAX_DAYS_AHEAD):
        raise Rejected(f"spent_on {value} is in the future (today is {today.isoformat()})")
    if day < today - timedelta(days=MAX_DAYS_BACK):
        raise Rejected(f"spent_on {value} is more than {MAX_DAYS_BACK} days ago (today is {today.isoformat()})")
    return day.isoformat()


def _payer(business: Business, value: str) -> str:
    member = business.find_member(value)
    if member is None:
        raise Rejected(f"paid_by {value!r} is not a member of this business")
    return member.name


def _label(holder: dict, key: str) -> str | None:
    """A short text field of an expense: one line, long numbers taken out
    (see mask_long_numbers; the reference keeps its digits), cut to its cap. None when empty."""
    text = _text(_str(holder, key))
    if key != "ref":
        text = " ".join(mask_long_numbers(text).split())
    return text[:EXPENSE_TEXT_CAPS[key]] or None


def mask_long_numbers(text: Any) -> str:
    """`text` with every bank account, card and phone number replaced by
    "…". The one rule, used for the expense fields, for the description of
    a photo (photo_reader.tidy) and for notes that quote what the model wrote.

    First, what is clearly something else is set aside and kept:
    - a date ("28-12-2026", "28/12/2026", "2026-12-28") and a time ("12:26", "14.05");
    - an amount written with dots for the thousands ("701.000", "Rp 2.350.000"):
      one to three digits, not starting with 0, then groups of exactly three;
    - an amount written without dots, which only its neighbour gives away: 8 to 11
      digits, not starting with 0, right after a money word (Rp, IDR, total,
      subtotal, DP, jumlah, nominal, harga, sebesar, senilai, biaya, bayar,
      tagihan, sisa) or right before "rupiah", "Rp", "IDR" or ",-";
    - a short code hanging on a word ("INV-2026-001-123"): groups of at most 4
      digits, at most 12 digits in all, and the word is not a bank, a wallet or
      "rek", "hp", "wa" and the like. A longer such code goes as a whole, word included.

    Then every run of digit groups joined by ONE space, dot or hyphen (a
    leading "+" included) is masked when it holds 8 or more digits; a run
    that is joined by a space somewhere needs 10 ("kabel 100 200 300 m" and
    "2026 14.05" stay), and below that each of its space-separated pieces is
    judged alone. So a number of 8 or more digits with no separators is masked
    unless it was set aside as an amount above; under 8 digits nothing is masked.

    What this cannot tell apart: an account number written exactly like an
    amount ("123.456.789") stays, and so does a number of 8 to 11 digits right
    after a money word."""
    if not isinstance(text, str) or not text:
        return ""
    kept: list[str] = []

    def aside(found: re.Match) -> str:
        if found.group("date"):
            day, month = found.group("d") or found.group("d2"), found.group("m") or found.group("m2")
            if not (1 <= int(day) <= 31 and 1 <= int(month) <= 12):
                return found.group(0)
        elif found.group("time"):
            if not (int(found.group("hh")) <= 24 and int(found.group("mm")) <= 59):
                return found.group(0)
        elif found.group("code"):
            if found.group("word").lower() in _ACCOUNT_WORDS:
                return found.group(0)
            if sum(c.isdigit() for c in found.group(0)) > 12:
                return "…"
        kept.append(found.group(0))
        return _KEPT

    def mask(found: re.Match) -> str:
        run = found.group(0)

        def digits(piece: str) -> int:
            return sum(c.isdigit() for c in piece)

        if digits(run) >= (10 if " " in run else 8):
            return "…"
        return " ".join("…" if digits(piece) >= 8 else piece for piece in run.split(" "))

    masked = _LONG_NUMBER.sub(mask, _NOT_PRIVATE.sub(aside, text.replace(_KEPT, "")))
    pieces = iter(kept)
    return re.sub(_KEPT, lambda _: next(pieces), masked)


def _changes_of(action: dict, fields: tuple[str, ...] = CHANGE_FIELDS) -> dict:
    """Accept both the documented shape ({"changes": {...}}) and the flat
    shape the model's JSON schema uses (all fields side by side)."""
    nested = action.get("changes")
    if isinstance(nested, dict):
        return nested
    if nested is not None:
        raise Rejected("changes must be an object")
    return {k: action.get(k) for k in fields}


def _update(business: Business, task: Task, changes: dict, now: datetime) -> dict[str, Any]:
    """Change `task` in place. Returns what really changed."""
    real: dict[str, Any] = {}
    if _text(_str(changes, "name")):
        task.name = real["name"] = _text(changes["name"])
    owner = _str(changes, "owner")
    if owner is not None:
        task.owner = real["owner"] = None if _is_clear(owner) else _owner(business, owner)
    if changes.get("deadline") is not None:
        task.deadline = real["deadline"] = None if _is_clear(changes["deadline"]) else _date(changes["deadline"])
        if task.deadline is None:
            task.deadline_time = None
    if changes.get("deadline_time") is not None:
        cleared = _is_clear(changes["deadline_time"])
        task.deadline_time = real["deadline_time"] = None if cleared else _time(changes["deadline_time"])
        if task.deadline_time and not task.deadline:
            task.deadline = real["deadline"] = now.astimezone(business.tz).date().isoformat()
    for wanted in _list(changes, "remove_items"):
        wanted_name = wanted.get("name") if isinstance(wanted, dict) else wanted
        if not isinstance(wanted_name, str):
            raise Rejected(f"an item to remove must be named in text, not {wanted_name!r}")
        keep = [i for i in task.items if _loose(i.get("name")) != _loose(wanted_name)]
        if len(keep) == len(task.items):
            raise Rejected(f"task {task.id} has no item {wanted_name!r} to remove")
        task.items = keep
        real.setdefault("remove_items", []).append(wanted_name)
    for item in _items(changes.get("add_items")):
        same = next((i for i in task.items if _loose(i.get("name")) == _loose(item["name"])), None)
        if same is not None:  # already on the list: this is a new quantity, not a second line
            same["qty"], same["unit"] = item["qty"], item["unit"] or same.get("unit")
        else:
            task.items.append(item)
        real.setdefault("add_items", []).append(item)
    if _text(_str(changes, "note")):
        task.notes.append(_text(changes["note"]))
        real["note"] = _text(changes["note"])
    if _str(changes, "certainty") == "sure" and task.status == "maybe":
        task.status = "open"  # a "maybe" that got confirmed
        real["certainty"] = "sure"
    return real


# --- small checks ---------------------------------------------------------
def _str(holder: dict, key: str) -> str | None:
    """A field that must be text or absent. Anything else rejects the action."""
    value = holder.get(key)
    if value is not None and not isinstance(value, str):
        raise Rejected(f"{key} must be text, not {type(value).__name__}")
    return value


def _list(holder: dict, key: str) -> list:
    """A field that must be a list or absent. Anything else rejects the action."""
    value = holder.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise Rejected(f"{key} must be a list, not {type(value).__name__}")
    return value


def _text(value: Any) -> str:
    return " ".join(clean(value).split()) if isinstance(value, str) else ""


def _loose(value: Any) -> str:
    """Item names are compared without caring about case or spacing."""
    return "".join(str(value or "").lower().split())


def _is_clear(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in CLEAR_WORDS


def _owner(business: Business, value: Any) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    member = business.find_member(value) if isinstance(value, str) else None
    if member is None:
        raise Rejected(f"owner {value!r} is not a member of this business")
    return member.name


def _date(value: Any) -> str | None:
    if value is None or value == "":
        return None
    try:
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise Rejected(f"deadline {value!r} is not a real date (YYYY-MM-DD)") from None


def _time(value: Any) -> str | None:
    if value is None or value == "":
        return None
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d\d:\d\d", value.strip()):
            raise ValueError
        hour, minute = value.strip().split(":")
        return time(int(hour), int(minute)).strftime("%H:%M")
    except ValueError:
        raise Rejected(f"deadline_time {value!r} is not a real time (HH:MM)") from None


def _items(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):  # a bare "gula" would otherwise be read letter by letter
        raise Rejected(f"items must be a list, not {type(value).__name__}")
    items = []
    for raw in value:
        if isinstance(raw, str):
            raw = {"name": raw}
        if not isinstance(raw, dict):
            raise Rejected(f"an item must be an object, not {raw!r}")
        name = _text(_str(raw, "name"))
        if not name:
            raise Rejected(f"item without a name: {raw!r}")
        qty = raw.get("qty")
        if qty is not None and (isinstance(qty, bool) or not isinstance(qty, (int, float)) or not math.isfinite(qty)):
            raise Rejected(f"quantity of {name!r} is not a number")
        items.append({"name": name, "qty": qty, "unit": _text(_str(raw, "unit")) or None})
    return items
