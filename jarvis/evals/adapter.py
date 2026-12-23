"""Turns one test case into what the Jarvis pipeline takes as input.

A case has `now`, `open_tasks` and `chat`. We build a fresh Jarvis with an
empty in-memory store, put the open tasks in, store every chat message
except the last as history, and let Jarvis handle the last one.

Nothing here names a business. The case file says which business it is
written for; the group and the sender ids are looked up in that business's
own folder.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from jarvis.types import IncomingMessage, ModelClient, Result

REPO_ROOT = Path(__file__).resolve().parents[2]


def business_key_of(case_file: dict[str, Any]) -> str:
    """Which business folder a case file is written for: its `business_key`,
    else its `business` name in lower case."""
    return str(case_file.get("business_key") or case_file.get("business") or "").strip().lower()


def business_for(jarvis: Any, case: dict[str, Any]) -> Any:
    """The business a case runs in. `load_cases` stamps every case with the
    `business_key` of its file; a hand-built case without one runs in the
    only business there is."""
    key = case.get("business_key")
    if key:
        try:
            return jarvis.registry.get(key)
        except KeyError:
            raise ValueError(f"no business folder with the key '{key}' is loaded") from None
    businesses = jarvis.registry.all()
    if len(businesses) != 1:
        raise ValueError("the case has no 'business_key' and there is not exactly one business to pick")
    return businesses[0]


def _time_on_day(now: datetime, hhmm: str) -> datetime:
    """A chat time like "16.14" on the day of `now`.

    A time later than `now` cannot be from today, so it is from yesterday.
    """
    hour, minute = str(hhmm).replace(":", ".").split(".")[:2]
    at = now.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
    if at > now:
        at -= timedelta(days=1)
    return at


def case_to_messages(case: dict[str, Any], business: Any) -> list[IncomingMessage]:
    """The chat of a case as messages in the business's first group, sent
    from each member's first id (looked up by the `from` name)."""
    now = datetime.fromisoformat(case["now"])
    chat = case["chat"]
    group_id = business.groups[0][0]
    jarvis_names = {n.lower() for n in business.jarvis_names}
    messages = []
    for index, entry in enumerate(chat, start=1):
        kind = entry.get("type", "text")
        if kind == "voice":
            text = entry.get("transcript") or entry.get("text") or ""
        else:
            text = entry.get("text") or ""  # for a photo this is the caption
        is_last = index == len(chat)
        mentions = {str(m).lower() for m in entry.get("mentions") or []}
        messages.append(IncomingMessage(
            group_id=group_id,
            sender_id=business.id_for_name(entry["from"]),
            sender_name=entry["from"],
            # Jarvis takes the trigger message's time as "now", so the last
            # message gets the case's `now` exactly.
            sent_at=now if is_last else _time_on_day(now, entry["time"]),
            message_id=str(entry.get("id") or f"m{index}"),
            kind=kind,
            text=text,
            image_shows=entry.get("image_shows"),
            reply_to=entry.get("reply_to"),
            mentions_jarvis=bool(mentions & jarvis_names),
            forwarded=bool(entry.get("forwarded", False)),
        ))
    return messages


def seed_tasks(jarvis: Any, case: dict[str, Any], business_key: str) -> None:
    """Put the case's open tasks in the store, with the ids the case uses."""
    store = jarvis.store.for_business(business_key)
    for task in case.get("open_tasks") or []:
        store.seed_task(
            id=task["id"],
            name=task["name"],
            owner=task.get("owner"),
            deadline=task.get("deadline"),
            items=list(task.get("items") or []),
            status=task.get("status", "open"),
        )


def make_jarvis_from(businesses_dir: Path | str | None = None) -> Callable[[ModelClient], Any]:
    """A factory of fresh Jarvises (empty store, in memory only) that read
    the business folders from `businesses_dir`, or from the default place
    (see jarvis/locations.py) when none is given."""
    def make(model: ModelClient) -> Any:
        from jarvis import locations
        from jarvis.pipeline import Jarvis  # imported late: the evals load without the core

        return Jarvis(root=REPO_ROOT, db_path=":memory:", model=model,
                      businesses_dir=businesses_dir or locations.businesses_dir(REPO_ROOT))
    return make


def default_make_jarvis(model: ModelClient) -> Any:
    return make_jarvis_from(None)(model)


def enabled_handlers(business_key: str, businesses_dir: Path | str | None = None) -> list[str] | None:
    """The specialists switched on for a business, or None when no loaded
    business folder has that key (private folders may be missing from a copy
    of the code)."""
    from jarvis import locations
    from jarvis.context import Registry

    registry = Registry.load(REPO_ROOT, businesses_dir or locations.businesses_dir(REPO_ROOT))
    found = next((b for b in registry.all() if b.key == business_key), None)
    return list(dict.fromkeys(found.specialists)) if found else None


def play_case(
    case: dict[str, Any],
    model: ModelClient,
    make_jarvis: Callable[[ModelClient], Any] | None = None,
) -> Result:
    """Run one case from scratch and return what Jarvis did on the last message."""
    from jarvis.websearch import FixedSearcher

    jarvis = (make_jarvis or default_make_jarvis)(model)
    # No network in a test: the "web" answers with what the case file says.
    jarvis.searcher = FixedSearcher(case.get("web_results") or [])
    business = business_for(jarvis, case)
    seed_tasks(jarvis, case, business.key)
    messages = case_to_messages(case, business)
    for message in messages[:-1]:
        jarvis.store_only(message)
    return jarvis.handle(messages[-1])
