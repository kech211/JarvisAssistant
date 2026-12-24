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
from datetime import date, datetime
from typing import Any, Callable

from jarvis.context import Business, Member
from jarvis.prompt_parts import DAYS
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


RULES: list[Rule] = [
    Rule("all_open_tasks", _match_all, _answer_all),
    Rule("my_open_tasks", _match_mine, _answer_person),
    Rule("person_open_tasks", _match_person, _answer_person),
]


# --- entry ------------------------------------------------------------------

def fit(text: str, max_chars: int) -> str:
    """As many whole lines as fit, then "+N lagi" for the ones left out."""
    if len(text) <= max_chars:
        return text
    lines = text.split("\n")
    for keep in range(len(lines) - 1, 0, -1):
        short = "\n".join([*lines[:keep], f"+{len(lines) - keep} lagi"])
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
    if msg.reply_to and "tugas" not in text.split():
        return None  # a bare question under a quoted bubble: the quote has to be read
    for rule in RULES:
        match = rule.matcher(text, business)
        if match:
            reply = rule.answer(business, store, sender, msg.sent_at, match)
            return (rule.name, fit(reply, max_chars)) if reply else None
    return None
