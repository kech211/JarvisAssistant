"""The free route: fixed code answers CLEAR questions about the task list
straight from the store, with no model call (see DESIGN.md, "The free route").

It only reads. Whether chat creates, changes or closes a task is always the
model's decision, so nothing here ever writes a task. A message that does
not match a rule WHOLE falls through to the router exactly as before: when
in doubt, no match.

To add a rule, append one `Rule(name, matcher, answer)` to RULES:
  matcher(text, business) -> a match (any truthy value) or None; `text` is
      the normalised message (see `normalise`)
  answer(business, store, sender, now, match) -> the reply text, one line
      per item after the first line (`try_answer` cuts it to whole lines)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
import calendar
from datetime import date, datetime, timedelta
from typing import Any, Callable

from jarvis.context import Business, Member
from jarvis.money import rupiah
from jarvis.prompt_parts import DAYS, MONTHS
from jarvis.store import BusinessStore
from jarvis.types import IncomingMessage, Task

MAX_QUESTION_CHARS = 60
OPEN = ["open", "maybe"]  # what the model is shown as the open list

_FOLD = {"yg": "yang", "blm": "belum", "belom": "belum", "saja": "aja", "aj": "aja",
         "gak": "tidak", "ga": "tidak", "ngga": "tidak", "nggak": "tidak", "tdk": "tidak"}
_TAIL = {"ya", "dong", "nih", "ko", "kak"}


@dataclass(frozen=True)
class Rule:
    name: str
    matcher: Callable[[str, Business], Any]
    answer: Callable[[Business, BusinessStore, Member, datetime, Any], str]


def _own_handles(business: Business) -> set[str]:
    """What follows the "@" when WhatsApp writes a mention of Jarvis: the
    number (or name) part of each of Jarvis's own ids."""
    found = set()
    for own in business.jarvis_ids:
        head = own.split("@")[0].lstrip("+")
        found.update(part for part in (head, head.split(":")[0], head.split(":")[-1]) if part)
    return found


def without_mention(text: str, business: Business) -> str:
    """The message with the mention of Jarvis (its names and its own id)
    taken out, trimmed. A mention of anyone else stays."""
    for name in business.jarvis_names:
        text = re.sub(rf"@?\b{re.escape(name)}\b", " ", text, flags=re.IGNORECASE)
    for handle in _own_handles(business):  # WhatsApp writes a mention as @<number>
        text = re.sub(rf"@\+?{re.escape(handle)}(?!\w)", " ", text, flags=re.IGNORECASE)
    return " ".join(text.split())


def normalise(text: str, business: Business) -> str:
    """Lower case, the mention of Jarvis removed, punctuation and repeated
    spaces removed, common chat spellings folded, trailing fillers dropped."""
    text = without_mention(text, business).lower()
    words = [_FOLD.get(w, w) for w in re.sub(r"[^\w\s@]|_", " ", text).split()]
    while words and words[-1] in _TAIL:
        words.pop()
    return " ".join(words)


# --- rules ------------------------------------------------------------------

_ALL = re.compile(r"apa( aja)? yang belum (beres|selesai)|yang belum (beres|selesai) apa( aja)?"
                  r"|ada tugas apa( aja)?|list tugas|daftar tugas|tugas apa( aja)? yang belum (selesai|beres)")
_MINE = re.compile(r"(tugasku|tugas (aku|saya))( tinggal)? apa( aja)?")
_PERSON = re.compile(r"tugas (?P<name>[\w ]+?)( yang belum (beres|selesai))? apa( aja)?"
                     r"|(?P<name2>[\w ]+?) ada tugas apa( aja)?")


def _match_all(text: str, business: Business) -> Any:
    return _ALL.fullmatch(text)


def _match_mine(text: str, business: Business) -> Any:
    return _MINE.fullmatch(text)


def _match_person(text: str, business: Business) -> Member | None:
    """The name must resolve to exactly one member, else no match."""
    found = _PERSON.fullmatch(text)
    if not found:
        return None
    name = found.group("name") or found.group("name2")
    member = business.find_member(name)
    if member is None and " " in name:  # "tugas kak adi apa": the form of address in front of the name
        title, rest = name.split(" ", 1)
        member = business.find_member(rest)
        if member is None or member.address_as.lower() != title:
            return None
    return member


def _label(business: Business, owner: str | None) -> str:
    member = next((m for m in business.members if m.name == owner), None)
    if member is None:
        return owner or "belum ada yang pegang"
    return f"{member.address_as} {member.name}".strip()


def _day(task: Task, today: date) -> str:
    if not task.deadline:
        return ""
    day = date.fromisoformat(task.deadline)
    gap = (day - today).days
    word = {0: "hari ini", 1: "besok"}.get(gap) or f"{DAYS[day.weekday()]} {day.day}/{day.month}"
    at = f" {task.deadline_time}" if task.deadline_time else ""
    return f", {word}{at}" + (" (telat)" if gap < 0 else "")


def _lines(business: Business, tasks: list[Task], today: date, with_owner: bool = True) -> list[str]:
    tasks = sorted(tasks, key=lambda t: (t.deadline is None, t.deadline or ""))  # nearest dates first
    return [f"- {t.name}" + (f" ({_label(business, t.owner)})" if with_owner else "") + _day(t, today)
            + (" (belum pasti)" if t.status == "maybe" else "") for t in tasks]


def _answer_all(business: Business, store: BusinessStore, sender: Member, now: datetime, match: Any) -> str:
    tasks = store.tasks(status=OPEN)
    if not tasks:
        return "nggak ada yang belum beres 👍"
    return "\n".join(["yang belum beres:", *_lines(business, tasks, now.astimezone(business.tz).date())])


def _answer_person(business: Business, store: BusinessStore, sender: Member, now: datetime, match: Any) -> str:
    who = match if isinstance(match, Member) else sender
    label = _label(business, who.name)
    tasks = [t for t in store.tasks(status=OPEN) if t.owner == who.name]
    if not tasks:
        return f"{label} lagi nggak ada tugas yang belum beres 👍"
    return "\n".join([f"tugas {label} yang belum beres:",
                      *_lines(business, tasks, now.astimezone(business.tz).date(), with_owner=False)])


# --- expenses (only for a business with the "expenses" feature) --------------
# The periods a question may name. Anything else ("tahun ini", "minggu lalu",
# one category, one person) is not matched and goes to the model.
PERIODS = ("hari ini", "kemarin", "minggu ini", "bulan ini", "bulan lalu", "bulan kemarin")
_PERIOD = "(" + "|".join(PERIODS) + ")"
_HOW_MUCH = "(berapa|brp)"
_EXPENSE_TOTAL = re.compile(
    rf"total pengeluaran {_PERIOD}( {_HOW_MUCH})?|{_HOW_MUCH} (total )?pengeluaran {_PERIOD}"
    rf"|pengeluaran {_PERIOD} (total )?{_HOW_MUCH}|{_PERIOD} pengeluaran {_HOW_MUCH}"
    rf"|rekap pengeluaran( {_PERIOD})?")
_EXPENSE_LIST = re.compile(rf"(list|daftar|rincian) pengeluaran {_PERIOD}|pengeluaran {_PERIOD} apa( aja)?")
MAX_EXPENSE_LINES = 15  # lines of one answer; the rest is summed up as "+N lagi"


def _match_period(pattern: re.Pattern, text: str, business: Business) -> str | None:
    """The period the question names, or None. "rekap pengeluaran" with no
    period means this month. Never matches for a business without the feature."""
    if "expenses" not in business.features:
        return None
    found = pattern.fullmatch(text)
    if not found:
        return None
    named = next((value for value in found.groups() if value in PERIODS), "bulan ini")
    return "bulan lalu" if named == "bulan kemarin" else named


def _match_expense_total(text: str, business: Business) -> str | None:
    return _match_period(_EXPENSE_TOTAL, text, business)


def _match_expense_list(text: str, business: Business) -> str | None:
    return _match_period(_EXPENSE_LIST, text, business)


def period_days(period: str, today: date) -> tuple[date, date]:
    """First and last day of a named period, both included. A week starts on Monday."""
    if period == "hari ini":
        return today, today
    if period == "kemarin":
        return today - timedelta(days=1), today - timedelta(days=1)
    if period == "minggu ini":
        monday = today - timedelta(days=today.weekday())
        return monday, monday + timedelta(days=6)
    first = today.replace(day=1)
    if period == "bulan lalu":
        first = (first - timedelta(days=1)).replace(day=1)
    return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])


def _answer_expenses(business: Business, store: BusinessStore, now: datetime, period: str, lines: bool) -> str:
    today = now.astimezone(business.tz).date()
    start, end = period_days(period, today)
    found = store.expenses(status="ok", start=start.isoformat(), end=end.isoformat())
    label = f"bulan lalu ({MONTHS[start.month - 1]})" if period == "bulan lalu" else period
    if not found:
        return f"belum ada pengeluaran yang tercatat {period}"
    head = f"pengeluaran {label}: {rupiah(sum(e.amount for e in found))} ({len(found)} catatan)"
    if not lines:  # a month is too long to list: a subtotal per category, largest first
        sums: dict[str, int] = {}
        for e in found:
            sums[e.category or "lainnya"] = sums.get(e.category or "lainnya", 0) + e.amount
        return "\n".join([head, *(f"- {name}: {rupiah(total)}"
                                  for name, total in sorted(sums.items(), key=lambda kv: (-kv[1], kv[0])))])
    one_day = start == end
    shown = [("- " if one_day else f"- {date.fromisoformat(e.spent_on).day}/{date.fromisoformat(e.spent_on).month} ")
             + f"{rupiah(e.amount)} {e.what}" + (f" ({_label(business, e.paid_by)})" if e.paid_by else "")
             for e in found[:MAX_EXPENSE_LINES]]
    left = [f"+{len(found) - len(shown)} lagi"] if len(found) > len(shown) else []
    return "\n".join([head, *shown, *left])


def _answer_expense_total(business: Business, store: BusinessStore, sender: Member, now: datetime, match: Any) -> str:
    return _answer_expenses(business, store, now, match, lines=not match.startswith("bulan"))


def _answer_expense_list(business: Business, store: BusinessStore, sender: Member, now: datetime, match: Any) -> str:
    return _answer_expenses(business, store, now, match, lines=True)


# --- what is still owed (reimbursement; same feature) -------------------------
# "belum direimburse apa aja", "uang yang belum diganti berapa", "yang belum dibayar balik
# berapa", "utang reimburse ke Rini berapa", "utang ke Rini berapa", "rekap reimburse". With a
# member's name: that member's list.
# The fixed answer is only given when the question has a money word. "diganti" and "dibalikin"
# alone also mean "replaced" and "returned" (this may be a business that swaps cables and
# cameras): "yang belum diganti apa aja?" can ask about goods, so it goes to the model. So does
# anything else: a period, an amount, a second name, "sudah diganti" as a statement.
_REIMBURSED = "(direimburse|di reimburse|dibayar balik)"  # only ever said of money
_PAID_BACK = f"(diganti|dibalikin|{_REIMBURSED[1:-1]})"  # of money only after "uang"
_REIMBURSE = "(reimburse|reimbursement)"
_ASK = f"({_HOW_MUCH}|apa( aja)?)"
_TO = r"( (ke|kepada|buat|untuk)? ?(?P<name{n}>[\w ]+?))?"
_OWED = re.compile(
    rf"(yang )?belum {_REIMBURSED}{_TO.format(n=1)} {_ASK}"
    rf"|{_ASK} (aja )?yang belum {_REIMBURSED}{_TO.format(n=2)}"
    rf"|(uang|duit) (yang )?belum {_PAID_BACK}{_TO.format(n=6)} {_ASK}"
    rf"|{_ASK} (aja )?(uang|duit) (yang )?belum {_PAID_BACK}{_TO.format(n=7)}"
    rf"|(utang|hutang|total|sisa) {_REIMBURSE}{_TO.format(n=3)}( {_HOW_MUCH})?"
    rf"|(utang|hutang) (ke|kepada|buat|untuk) (?P<name8>[\w ]+?)( {_HOW_MUCH})?"  # a debt to a person
    rf"|{_REIMBURSE}{_TO.format(n=4)} (yang belum )?{_HOW_MUCH}"
    rf"|rekap {_REIMBURSE}{_TO.format(n=5)}")
_ME = {"aku", "saya", "ku", "gue", "gw"}


def _match_owed(text: str, business: Business) -> Any:
    """("all", None), ("member", Member) or ("me", None) when the question
    asks what is still owed; None otherwise. A name must resolve to exactly
    one member, else no match (the model reads it). Never matches for a
    business without the feature."""
    if "expenses" not in business.features:
        return None
    found = _OWED.fullmatch(text)
    if not found:
        return None
    name = next((value for key, value in found.groupdict().items() if key.startswith("name") and value), None)
    # "utang reimburse berapa": the question word is not a name.
    name = re.sub(rf"(^| ){_HOW_MUCH}$", "", name).strip() or None if name else None
    if name is None:
        return ("all", None)
    if name in _ME:
        return ("me", None)
    member = business.find_member(name)
    if member is None and " " in name:  # "ke kak rini": the form of address in front of the name
        title, rest = name.split(" ", 1)
        member = business.find_member(rest)
        if member is None or member.address_as.lower() != title:
            return None
    return ("member", member) if member is not None else None


def _answer_owed(business: Business, store: BusinessStore, sender: Member, now: datetime, match: Any) -> str:
    """The sum still owed and who it is owed to, largest first; for one
    member, that member's entries (oldest first, capped like the expense lists)."""
    scope, member = match
    if scope == "all":
        totals = store.owed_totals()
        if not totals:
            return "nggak ada yang belum diganti 👍"
        head = (f"belum diganti: {rupiah(sum(total for _, total, _ in totals))} "
                f"({sum(count for _, _, count in totals)} catatan)")
        return "\n".join([head, *(f"- {_label(business, name)}: {rupiah(total)} ({count})"
                                  for name, total, count in totals)])
    who = sender if scope == "me" else member
    label = _label(business, who.name)
    found = store.expenses_owed(to=who.name)
    if not found:
        return f"nggak ada yang belum diganti ke {label} 👍"
    shown = [f"- {date.fromisoformat(e.spent_on).day}/{date.fromisoformat(e.spent_on).month} "
             f"{rupiah(e.amount)} {e.what}" for e in found[:MAX_EXPENSE_LINES]]
    left = [f"+{len(found) - len(shown)} lagi"] if len(found) > len(shown) else []
    return "\n".join([f"belum diganti ke {label}: {rupiah(sum(e.amount for e in found))} ({len(found)} catatan)",
                      *shown, *left])


RULES: list[Rule] = [
    Rule("all_open_tasks", _match_all, _answer_all),
    Rule("my_open_tasks", _match_mine, _answer_person),
    Rule("person_open_tasks", _match_person, _answer_person),
    Rule("expenses_total", _match_expense_total, _answer_expense_total),
    Rule("expenses_list", _match_expense_list, _answer_expense_list),
    Rule("expenses_owed", _match_owed, _answer_owed),
]


# --- entry ------------------------------------------------------------------

def fit(text: str, max_chars: int) -> str:
    """As many whole lines as fit, then "+N lagi" for the ones left out."""
    if len(text) <= max_chars:
        return text
    lines = text.split("\n")
    # An answer that was already capped ends with its own "+N lagi": those N are counted on.
    already = re.fullmatch(r"\+(\d+) lagi", lines[-1])
    more = int(already.group(1)) if already else 0
    lines = lines[:-1] if already else lines
    for keep in range(len(lines) - 1, 0, -1):
        short = "\n".join([*lines[:keep], f"+{len(lines) - keep + more} lagi"])
        if len(short) <= max_chars:
            return short
    return text[:max_chars]


def try_answer(business: Business, store: BusinessStore, msg: IncomingMessage, sender: Member | None,
               max_chars: int) -> tuple[str, str] | None:
    """(rule name, reply text) when `msg` is a clear question a rule answers,
    else None. The caller has checked that the message itself speaks to
    Jarvis and stands alone in its burst."""
    if sender is None or msg.kind != "text" or msg.forwarded:
        return None
    plain = without_mention(msg.text or "", business)
    if len(plain) > MAX_QUESTION_CHARS:
        return None
    if re.search(r"@[^\W_]", plain):
        return None  # someone else is mentioned: who it is about is the model's to read
    text = normalise(msg.text or "", business)
    if msg.reply_to and not {"tugas", "pengeluaran"} & set(text.split()):
        return None  # a bare question under a quoted bubble: the quote has to be read
    for rule in RULES:
        match = rule.matcher(text, business)
        if match:
            reply = rule.answer(business, store, sender, msg.sent_at, match)
            return (rule.name, fit(reply, max_chars)) if reply else None
    return None
