"""The privacy gate for web searches. Fixed code, not a model's judgement.

A search query leaves the building, so it must be generic. It is refused
when it contains, as whole words in any letter case:
  - the business's name or key,
  - a member's name, nickname or WhatsApp display name (longer than 2 letters),
  - a term from `private_terms` in business.json,
  - a person's name from an open task ("Antar cat ke Pak Gun" -> "Gun").
"""

from __future__ import annotations

import re

from jarvis.context import Business
from jarvis.store import BusinessStore

TITLES = ("pak", "bu", "ibu", "bapak", "ko", "kak", "mas", "mbak")
_AFTER_TITLE = re.compile(r"\b(?:" + "|".join(TITLES) + r")\.?\s+([^\W\d_]+)", re.IGNORECASE)
MIN_NAME_LETTERS = 3  # "ko", "ka", "bu" are everyday words, not names


def private_terms(business: Business, store: BusinessStore) -> list[str]:
    """Every word or phrase that may not appear in a search query."""
    terms = [business.name, business.key, *business.private_terms]
    for member in business.members:
        terms += [n for n in (member.name, *member.called, *member.display_names) if len(n.strip()) >= MIN_NAME_LETTERS]
    for task in store.tasks(status=["open", "maybe"]):
        terms += [name for name in _AFTER_TITLE.findall(task.name) if len(name) >= MIN_NAME_LETTERS]
    seen: dict[str, str] = {}
    for term in terms:
        plain = " ".join(str(term).lower().split())
        if plain and plain not in TITLES:
            seen.setdefault(plain, plain)
    return list(seen)


def found_in(query: str, terms: list[str]) -> str | None:
    """The first private term that appears in the query as a whole word or
    phrase, or None when the query is clean."""
    flat = " ".join(str(query).lower().split())
    for term in terms:
        if re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", flat):
            return term
    return None
