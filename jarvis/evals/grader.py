"""Grades one test case against what Jarvis actually did. No model is used here.

The rules come from the `grading` key of the understanding test file.
Everything in this file is a pure function: same input, same verdict.

Words used below:
- a "hard" check decides whether the case passes the fixed checks;
- a "soft" check is only reported and counted (the handler check);
- `needs_judge` holds the parts that can only be judged by meaning
  (`should_convey`), for a person or a judge model to look at. Until that
  is judged, the case is not "passed": see `final_state`.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from itertools import permutations
from typing import Any

from jarvis.types import AppliedAction, Result

EXPENSE_TYPES = ("new_expense", "update_expense", "void_expense", "reimburse_expense")
# Expense fields a case may name; each one named must be exactly right.
EXPENSE_CHECKED = ("amount", "spent_on", "paid_by", "category", "method", "ref", "paid_to", "reimburse_to")
# Task fields that an update must leave alone unless the expected answer names them.
PLAIN_FIELDS = ("name", "owner", "deadline", "deadline_time")


@dataclass
class Check:
    name: str
    ok: bool
    expected: Any
    got: Any
    hard: bool = True


@dataclass
class CaseGrade:
    case_id: str
    passed: bool  # every hard check is ok (the meaning of the reply is not part of this)
    checks: list[Check] = field(default_factory=list)
    needs_judge: list[dict[str, str]] = field(default_factory=list)
    outcome_got: str = ""

    def failed_checks(self) -> list[Check]:
        return [c for c in self.checks if c.hard and not c.ok]

    def check(self, name: str) -> Check | None:
        for c in self.checks:
            if c.name == name:
                return c
        return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------- outcome

def derive_outcome(action_types: list[str], reply_kind: str) -> str:
    """The one-word outcome of a turn, from what was done and what was said.

    Rule (proved against all cases of the test file in the tests):
      1. any task closed (done_task)            -> "done"
      2. else any task created (new_task)       -> "new_task"
      2b. else any expense action (new, update,
          void; only a business with expenses)  -> "expense"
      3. else any other action (update, cancel,
         reopen)                                -> "update"
      4. else, by what was said: a question     -> "ask"
                                 nothing        -> "quiet"
                                 anything else  -> "answer"
    """
    if "done_task" in action_types:
        return "done"
    if "new_task" in action_types:
        return "new_task"
    if any(t in EXPENSE_TYPES for t in action_types):
        return "expense"
    if action_types:
        return "update"
    if reply_kind == "question":
        return "ask"
    if reply_kind == "none":
        return "quiet"
    return "answer"


def outcome_of_result(result: Result) -> str:
    return derive_outcome([a.type for a in result.actions], result.reply.kind)


# ---------------------------------------------------------------- loose text

def _words(text: Any) -> set[str]:
    """Lower-case words, with letters and digits split apart ("3mm" = "3 mm")."""
    return set(re.findall(r"[a-z]+|\d+", str(text or "").lower()))


def _squash(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def name_similarity(a: Any, b: Any) -> float:
    """0..1: how alike two names are, ignoring case, spacing and punctuation."""
    if _squash(a) and _squash(a) == _squash(b):
        return 1.0
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def names_match(a: Any, b: Any) -> bool:
    """Do two names mean the same item?

    Every word of the shorter name must be in the longer one, and numbers
    must agree. So "Selotip kertas" is "selotip kertas 2 inci", but "Paku 5cm" is
    not "Paku 7cm" and "Cat putih 5 kg" is not "Cat hitam 5 kg".
    """
    if _squash(a) and _squash(a) == _squash(b):
        return True
    tokens_a, tokens_b = _words(a), _words(b)
    numbers_a, numbers_b = {t for t in tokens_a if t.isdigit()}, {t for t in tokens_b if t.isdigit()}
    words_a, words_b = tokens_a - numbers_a, tokens_b - numbers_b
    if not words_a or not words_b:
        return False
    if numbers_a and numbers_b and numbers_a != numbers_b:  # a name without any number does not contradict
        return False
    shorter, longer = sorted((words_a, words_b), key=len)
    return shorter <= longer


def _contains(haystack: Any, needle: Any) -> bool:
    """Case-insensitive 'needle appears in haystack', extra spaces ignored."""
    def flat(s: Any) -> str:
        return " ".join(str(s or "").lower().split())

    return flat(needle) in flat(haystack)


def _same_qty(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a).strip().lower() == str(b).strip().lower()


def _same_unit(a: Any, b: Any) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


def _best_pairing(n_left: int, n_right: int, score) -> list[tuple[int, int]]:
    """Pair left things with right things, one to one, best total score.

    Tries every arrangement when the lists are short (they always are in
    practice), otherwise takes the best remaining pair again and again.
    """
    if n_left == 0 or n_right == 0:
        return []
    if max(n_left, n_right) <= 6:
        best: list[tuple[int, int]] = []
        best_total = -1.0
        if n_left <= n_right:
            for perm in permutations(range(n_right), n_left):
                pairs = list(enumerate(perm))
                total = sum(score(i, j) for i, j in pairs)
                if total > best_total:
                    best, best_total = pairs, total
        else:
            for perm in permutations(range(n_left), n_right):
                pairs = [(i, j) for j, i in enumerate(perm)]
                total = sum(score(i, j) for i, j in pairs)
                if total > best_total:
                    best, best_total = pairs, total
        return sorted(best)
    scored = sorted(((score(i, j), i, j) for i in range(n_left) for j in range(n_right)), reverse=True)
    used_left: set[int] = set()
    used_right: set[int] = set()
    pairs = []
    for _, i, j in scored:
        if i not in used_left and j not in used_right:
            pairs.append((i, j))
            used_left.add(i)
            used_right.add(j)
    return sorted(pairs)


def _show_item(item: dict[str, Any]) -> str:
    qty = item.get("qty")
    if isinstance(qty, float) and qty.is_integer():
        qty = int(qty)
    parts = [str(item.get("name") or "?")]
    if qty is not None:
        parts.append(str(qty))
    if item.get("unit"):
        parts.append(str(item["unit"]))
    return " ".join(parts)


def _show_items(items: list[dict[str, Any]]) -> str:
    return "; ".join(_show_item(i) for i in items) if items else "(no items)"


def items_match(expected: list[dict[str, Any]], got: list[dict[str, Any]]) -> bool:
    """Same number of items; each pairs with one of the same name, qty and unit."""
    if len(expected) != len(got):
        return False

    def score(i: int, j: int) -> float:
        e, g = expected[i], got[j]
        bonus = 0.01 if _same_qty(e.get("qty"), g.get("qty")) and _same_unit(e.get("unit"), g.get("unit")) else 0.0
        same = 1.0 if names_match(e.get("name"), g.get("name")) else 0.0  # a real match beats mere likeness
        return same + 0.1 * name_similarity(e.get("name"), g.get("name")) + bonus

    for i, j in _best_pairing(len(expected), len(got), score):
        e, g = expected[i], got[j]
        if not names_match(e.get("name"), g.get("name")):
            return False
        if not _same_qty(e.get("qty"), g.get("qty")) or not _same_unit(e.get("unit"), g.get("unit")):
            return False
    return True


def _find_item(items: list[dict[str, Any]], name: Any) -> dict[str, Any] | None:
    same = [item for item in items if names_match(item.get("name"), name)]
    return max(same, key=lambda item: name_similarity(item.get("name"), name), default=None)


# ---------------------------------------------------------------- actions

def _action_key(type_: str, task_id: Any) -> tuple[str, str | None]:
    # A new task or a new expense has no id to compare: only how many were created counts.
    return (type_, None if type_ in ("new_task", "new_expense") else task_id)


def _check_expenses(exp_actions: list[dict[str, Any]], got: list[AppliedAction]) -> list[Check]:
    """Expected expenses against the ones written. A new expense is paired
    with a written one of the same amount (the amount is the point of the
    book); every field the case names in `expense` must then be exactly
    right, and every word in `what_keywords` must be in `what`. For an
    update, every field in `changes` must be what the expense now holds."""
    checks: list[Check] = []
    left = [a.expense for a in got if a.type == "new_expense" and a.expense is not None]
    wanted = [a.get("expense") or {} for a in exp_actions if a["type"] == "new_expense"]
    for n, want in enumerate(wanted, start=1):
        label = "new_expense" if len(wanted) == 1 else f"new_expense {n}"
        match = next((e for e in left if e.amount == want.get("amount")), None)
        checks.append(Check(f"{label}.amount", match is not None, want.get("amount"),
                            want.get("amount") if match else [e.amount for e in left]))
        if match is None:
            continue
        left.remove(match)
        for name in EXPENSE_CHECKED[1:]:
            if name in want:
                checks.append(Check(f"{label}.{name}", getattr(match, name) == want[name], want[name],
                                    getattr(match, name)))
        missing = [k for k in want.get("what_keywords") or [] if not _contains(match.what, k)]
        if want.get("what_keywords"):
            checks.append(Check(f"{label}.what_keywords", not missing, want["what_keywords"], match.what))
    for a in exp_actions:
        if a["type"] != "update_expense":
            continue
        done = [g.expense for g in got if g.type == "update_expense" and g.expense_id == a.get("expense_id")]
        for name, value in (a.get("changes") or {}).items():
            if done:
                checks.append(Check(f"update {a.get('expense_id')}.{name}", getattr(done[-1], name) == value, value,
                                    getattr(done[-1], name)))
    return checks


def _show_actions(keys: Counter) -> str:
    if not keys:
        return "(no actions)"
    parts = []
    for (type_, task_id), n in sorted(keys.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        label = type_ if task_id is None else f"{type_} {task_id}"
        parts.append(label if n == 1 else f"{label} x{n}")
    return ", ".join(parts)


def _pair_new_tasks(expected: list[dict[str, Any]], got: list[AppliedAction]) -> list[tuple[int, int]]:
    def score(i: int, j: int) -> float:
        name = got[j].task.name
        keywords = expected[i].get("name_keywords") or []
        hits = sum(1 for k in keywords if _contains(name, k))
        # keywords decide; likeness to the example name breaks ties
        return hits + 0.5 * name_similarity(expected[i].get("name"), name)

    return _best_pairing(len(expected), len(got), score)


def _check_new_task(label: str, want: dict[str, Any], got: AppliedAction) -> list[Check]:
    task = got.task
    checks = [Check(f"{label}.owner", task.owner == want.get("owner"), want.get("owner"), task.owner)]

    allowed = [want.get("deadline")]
    for d in want.get("deadline_any_of") or []:
        if d not in allowed:
            allowed.append(d)
    checks.append(Check(
        f"{label}.deadline",
        task.deadline in allowed,
        allowed[0] if len(allowed) == 1 else {"any_of": allowed},
        task.deadline,
    ))

    # No time in the expected answer means no time may be saved.
    checks.append(Check(f"{label}.deadline_time", task.deadline_time == want.get("deadline_time"),
                        want.get("deadline_time"), task.deadline_time))

    want_items = want.get("items") or []
    checks.append(Check(f"{label}.items", items_match(want_items, task.items or []),
                        _show_items(want_items), _show_items(task.items or [])))

    keywords = want.get("name_keywords") or []
    missing = [k for k in keywords if not _contains(task.name, k)]
    if keywords:
        got_text = task.name if not missing else f"{task.name}  (missing: {', '.join(missing)})"
        checks.append(Check(f"{label}.name_keywords", not missing, keywords, got_text))

    if want.get("certainty") in ("sure", "maybe"):
        want_status = "open" if want["certainty"] == "sure" else "maybe"
        checks.append(Check(f"{label}.certainty", task.status == want_status,
                            f"{want['certainty']} (saved as {want_status})", f"saved as {task.status}"))
    return checks


def _items_after(before: list[dict[str, Any]], changes: dict[str, Any]) -> list[dict[str, Any]]:
    """The item list an update should leave behind: what was there, minus
    the removed names, plus the added items (same name: new quantity)."""
    items = [dict(i) for i in before]
    for removed in changes.get("remove_items") or []:
        name = removed.get("name") if isinstance(removed, dict) else removed
        # The exact name when it is there, else the item it loosely means.
        gone = [i for i in items if _squash(i.get("name")) == _squash(name)] or \
               [i for i in items if names_match(i.get("name"), name)]
        items = [i for i in items if i not in gone]
    for added in changes.get("add_items") or []:
        # Like Jarvis itself: only the very same name is a new quantity,
        # anything else ("Kuas K3" / "Kuas roll K3 besar") is a new line.
        same = next((i for i in items if _squash(i.get("name")) == _squash(added.get("name"))), None)
        if same is not None:
            same["qty"], same["unit"] = added.get("qty"), added.get("unit")
        else:
            items.append(dict(added))
    return items


def _check_rest_unchanged(label: str, changes: dict[str, Any], task: Any, before: dict[str, Any]) -> Check:
    """An update may only touch what the expected answer names. Everything
    else must be as it was in the seeded task (a note may be added only when
    a note is expected)."""
    touched = []
    for name in PLAIN_FIELDS:
        # Date and time move together (a time with no date gets today's date),
        # so naming one of them frees the other.
        named = name in changes or (name in ("deadline", "deadline_time") and
                                    ("deadline" in changes or "deadline_time" in changes))
        if not named and getattr(task, name) != before.get(name):
            touched.append(f"{name}: {before.get(name)!r} became {getattr(task, name)!r}")
    if not items_match(_items_after(before.get("items") or [], changes), task.items or []):
        touched.append("items: now " + _show_items(task.items or []))
    old_notes, notes = list(before.get("notes") or []), list(task.notes or [])
    if notes != old_notes and not ("note" in changes and notes[:len(old_notes)] == old_notes):
        touched.append(f"notes: now {notes!r}")
    return Check(f"{label}.rest_unchanged", not touched, "nothing else changed", "; ".join(touched) or "nothing else changed")


def _check_update(label: str, changes: dict[str, Any], got: AppliedAction,
                  before: dict[str, Any] | None = None) -> list[Check]:
    """Each expected change is checked against the task as it is afterwards;
    `before` is the task as the case seeded it."""
    task = got.task
    items = task.items or []
    checks: list[Check] = []
    if before is not None:
        checks.append(_check_rest_unchanged(label, changes, task, before))
    if "owner" in changes:
        checks.append(Check(f"{label}.owner", task.owner == changes["owner"], changes["owner"], task.owner))
    if "deadline" in changes:
        checks.append(Check(f"{label}.deadline", task.deadline == changes["deadline"], changes["deadline"], task.deadline))
    if "deadline_time" in changes:
        checks.append(Check(f"{label}.deadline_time", task.deadline_time == changes["deadline_time"],
                            changes["deadline_time"], task.deadline_time))
    if "add_items" in changes:
        ok = True
        for want in changes["add_items"]:
            found = _find_item(items, want.get("name"))
            if found is None or not _same_qty(want.get("qty"), found.get("qty")) or not _same_unit(want.get("unit"), found.get("unit")):
                ok = False
        checks.append(Check(f"{label}.add_items", ok,
                            "task now includes: " + _show_items(changes["add_items"]),
                            "task now has: " + _show_items(items)))
    if "remove_items" in changes:
        names = [r.get("name") if isinstance(r, dict) else r for r in changes["remove_items"]]
        still_there = [n for n in names if _find_item(items, n) is not None]
        checks.append(Check(f"{label}.remove_items", not still_there,
                            "task no longer has: " + ", ".join(str(n) for n in names),
                            "task now has: " + _show_items(items)))
    if "note" in changes:
        # The wording of a note is free. It only has to exist.
        added = str((got.changes or {}).get("note") or "").strip()
        notes = [n for n in (task.notes or []) if str(n).strip()]
        checks.append(Check(f"{label}.note", bool(added or notes), "a note was added",
                            added or (notes[-1] if notes else "(no note)")))
    return checks


# ---------------------------------------------------------------- handler

def handler_names(expected_handler: str | None, route: str | None) -> tuple[str, str]:
    """Expected handler and actual route in the same words. Nobody = "quiet"."""
    want = expected_handler if expected_handler else "quiet"
    got = route if route else "(nothing ran)"
    return want, got


# ---------------------------------------------------------------- grade

def grade(case: dict[str, Any], result: Result, expected: dict[str, Any] | None = None) -> CaseGrade:
    """Compare what Jarvis did (`result`) with the case's expected answer.

    `expected` can be given to grade against something other than
    `case["expected"]` (used for the alternative answer of undecided cases).
    """
    exp = expected if expected is not None else case["expected"]
    exp_actions = exp.get("actions") or []
    exp_reply = exp.get("reply") or {}
    checks: list[Check] = []

    outcome_got = outcome_of_result(result)
    checks.append(Check("outcome", outcome_got == exp.get("outcome"), exp.get("outcome"), outcome_got))

    if "kind" in exp_reply:
        checks.append(Check("reply.kind", result.reply.kind == exp_reply["kind"], exp_reply["kind"], result.reply.kind))

    want_keys = Counter(_action_key(a["type"], a.get("task_id") or a.get("expense_id")) for a in exp_actions)
    got_keys = Counter(_action_key(a.type, a.task_id or a.expense_id) for a in result.actions)
    checks.append(Check("actions", want_keys == got_keys, _show_actions(want_keys), _show_actions(got_keys)))

    # New tasks: pair expected with actual by name, then check each pair.
    want_new = [a.get("task") or {} for a in exp_actions if a["type"] == "new_task"]
    got_new = [a for a in result.actions if a.type == "new_task"]
    for i, j in _pair_new_tasks(want_new, got_new):
        label = "new_task" if len(want_new) == 1 else f"new_task {i + 1}"
        checks.extend(_check_new_task(label, want_new[i], got_new[j]))

    checks.extend(_check_expenses(exp_actions, result.actions))

    # A refused action means the model proposed something wrong, even when
    # the rest of its answer happens to look right.
    reasons = [str(r.get("reason", r)) if isinstance(r, dict) else str(r) for r in result.rejected or []]
    checks.append(Check("no_rejected_actions", not reasons, "no refused actions", "; ".join(reasons) or "none"))

    # Updates: the last update of that task shows the task as it ended up.
    seeded = {t.get("id"): t for t in case.get("open_tasks") or []}
    for a in exp_actions:
        if a["type"] != "update_task" or not a.get("changes"):
            continue
        matching = [g for g in result.actions if g.type == "update_task" and g.task_id == a.get("task_id")]
        if matching:
            checks.extend(_check_update(f"update {a.get('task_id')}", a["changes"], matching[-1],
                                        seeded.get(a.get("task_id"))))

    text = result.reply.text or ""
    if exp_reply.get("must_include"):
        missing = [w for w in exp_reply["must_include"] if not _contains(text, w)]
        checks.append(Check("reply.must_include", not missing, exp_reply["must_include"],
                            "all there" if not missing else "missing: " + ", ".join(missing)))
    if exp_reply.get("must_not_include"):
        present = [w for w in exp_reply["must_not_include"] if _contains(text, w)]
        checks.append(Check("reply.must_not_include", not present, exp_reply["must_not_include"],
                            "none there" if not present else "found: " + ", ".join(present)))

    if "handler" in exp:
        want_h, got_h = handler_names(exp.get("handler"), result.route)
        checks.append(Check("handler", want_h == got_h, want_h, got_h, hard=False))

    needs_judge = []
    if exp_reply.get("should_convey"):
        needs_judge.append({"should_convey": exp_reply["should_convey"], "reply_text": text})

    return CaseGrade(
        case_id=str(case.get("id", "")),
        passed=all(c.ok for c in checks if c.hard),
        checks=checks,
        needs_judge=needs_judge,
        outcome_got=outcome_got,
    )


def final_state(fixed_ok: bool, verdicts: list[str]) -> str:
    """What a graded case counts as, once the meaning of its reply is in.

    `verdicts` holds one entry per `should_convey` of the case ("pass",
    "fail", or anything else for "not judged yet").
      failed    a fixed check failed, or a judge said the reply misses the point
      unjudged  the fixed checks passed, the meaning is not judged yet:
                this is NOT a pass and stays out of the pass rate
      passed    everything there is to check was checked and is right
    """
    if not fixed_ok or "fail" in verdicts:
        return "failed"
    if any(v != "pass" for v in verdicts):
        return "unjudged"
    return "passed"
