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
from datetime import date, datetime, time
from typing import Any

from jarvis.context import Business
from jarvis.store import BusinessStore, clean
from jarvis.types import AppliedAction, Task

log = logging.getLogger("jarvis")

CHANGE_FIELDS = ("name", "owner", "deadline", "deadline_time", "add_items", "remove_items", "note", "certainty")
CLEAR_WORDS = {"none", "null", "-", "clear"}  # in an update, these mean "remove the value"
NOTE_FOR = {"new_task": "saved as", "update_task": "updated", "done_task": "closed",
            "cancel_task": "cancelled", "reopen_task": "reopened"}
STATUS_AFTER = {"done_task": "done", "cancel_task": "cancelled"}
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


def _changes_of(action: dict) -> dict:
    """Accept both the documented shape ({"changes": {...}}) and the flat
    shape the model's JSON schema uses (all fields side by side)."""
    nested = action.get("changes")
    if isinstance(nested, dict):
        return nested
    if nested is not None:
        raise Rejected("changes must be an object")
    return {k: action.get(k) for k in CHANGE_FIELDS}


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
