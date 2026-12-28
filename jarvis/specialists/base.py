"""What every specialist has in common: the shape of a turn, the shape of
the answer, and the list of specialists that exist.

To add a specialist: write one small file with a class that has `name`,
`route_description`, `only_when_asked` and `run`, call `register()` on it,
give it a prompt file in prompts/, and import the file in pipeline.py.
Businesses switch it on in business.json. The router's prompt is built from
the `route_description` lines, so the router needs no change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from jarvis.context import Business, Member
from jarvis.knowledge import Knowledge
from jarvis.settings import Settings
from jarvis.store import BusinessStore, clean
from jarvis.types import IncomingMessage, ModelClient, ModelError


@dataclass
class Turn:
    """Everything a specialist may use for one incoming message. The store
    and the knowledge loader are already tied to this one business."""

    root: Path
    business: Business
    store: BusinessStore
    knowledge: Knowledge
    model: ModelClient  # already counted against the per-message call budget
    settings: Settings
    trigger: IncomingMessage
    sender: Member
    mentioned: bool
    searcher: Any = None  # web search, already counted against the per-message search budget
    # Notes for the owner's page ({"kind", "detail"}), gathered while the
    # specialist works. They live on the turn, not in the specialist's
    # answer, so the pipeline still has them when the turn fails later.
    notes: list[dict[str, str]] = field(default_factory=list)


class Specialist(Protocol):
    name: str
    route_description: str  # one line the router reads to decide who gets the chat
    only_when_asked: bool  # True: never runs unless Jarvis was mentioned or replied to

    def run(self, turn: Turn) -> dict[str, Any]:
        """Returns {"actions": [...], "reply": {"kind": ..., "text": ...}}.
        Anything for the owner's page is appended to `turn.notes`; the
        pipeline writes those whether the turn succeeds or fails."""
        ...


_REGISTRY: dict[str, Specialist] = {}


def register(specialist: Specialist) -> None:
    _REGISTRY[specialist.name] = specialist


def get(name: str) -> Specialist | None:
    return _REGISTRY.get(name)


def names() -> list[str]:
    return list(_REGISTRY)


# --- the answer every specialist gives ---------------------------------------
def _nullable(kind: str) -> dict[str, Any]:
    return {"type": [kind, "null"]}


_ITEM = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "qty": _nullable("number"), "unit": _nullable("string")},
    "required": ["name", "qty", "unit"],
    "additionalProperties": False,
}

# One flat action with every field present (null or [] when unused). Strict
# JSON schemas handle this far better than "one of five different shapes".
_ACTION = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["new_task", "update_task", "done_task", "cancel_task", "reopen_task"]},
        "task_id": _nullable("string"),
        "name": _nullable("string"),
        "owner": _nullable("string"),
        "deadline": _nullable("string"),
        "deadline_time": _nullable("string"),
        "items": {"type": "array", "items": _ITEM},
        "add_items": {"type": "array", "items": _ITEM},
        "remove_items": {"type": "array", "items": {"type": "string"}},
        "note": _nullable("string"),
        "certainty": {"anyOf": [{"type": "string", "enum": ["sure", "maybe"]}, {"type": "null"}]},
        "source_message_ids": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["type", "task_id", "name", "owner", "deadline", "deadline_time", "items", "add_items",
                 "remove_items", "note", "certainty", "source_message_ids"],
    "additionalProperties": False,
}

SPECIALIST_SCHEMA = {
    "type": "object",
    "properties": {
        "actions": {"type": "array", "items": _ACTION},
        "reply": {
            "type": "object",
            "properties": {"kind": {"type": "string", "enum": ["none", "ack", "question", "answer"]},
                           "text": {"type": "string"}},
            "required": ["kind", "text"],
            "additionalProperties": False,
        },
    },
    "required": ["actions", "reply"],
    "additionalProperties": False,
}


# What the flat action gains for a business with the "expenses" feature. None
# of these is "this or null": an unused text is "" and an unused amount is 0
# (check_output drops both). Strict JSON schemas only allow so many fields
# that can be two kinds of thing, and the task fields have used most of them.
EXPENSE_TYPES = ["new_expense", "update_expense", "void_expense", "reimburse_expense"]
# `reimburse` ("yes" | "no") and `reimbursed` ("none", in an update: undo "paid back") are plain
# text like the rest, "" when unused. What they may hold is checked in actions.py, not here.
_EXPENSE_FIELDS = {"expense_id": {"type": "string"}, "amount": {"type": "integer"}, "what": {"type": "string"},
                   "spent_on": {"type": "string"}, "category": {"type": "string"}, "paid_by": {"type": "string"},
                   "paid_to": {"type": "string"}, "method": {"type": "string"}, "ref": {"type": "string"},
                   "reimburse": {"type": "string"}, "reimbursed": {"type": "string"}}
_EXPENSE_ACTION = {
    **_ACTION,
    "properties": {**_ACTION["properties"],
                   "type": {"type": "string", "enum": [*_ACTION["properties"]["type"]["enum"], *EXPENSE_TYPES]},
                   **_EXPENSE_FIELDS},
    "required": [*_ACTION["required"], *_EXPENSE_FIELDS],
}
_EXPENSE_SCHEMA = {**SPECIALIST_SCHEMA,
                   "properties": {**SPECIALIST_SCHEMA["properties"],
                                  "actions": {"type": "array", "items": _EXPENSE_ACTION}}}


def schema_for(business: Business) -> dict[str, Any]:
    """The answer shape the Assistant is held to for this business. Without
    the "expenses" feature it is SPECIALIST_SCHEMA itself, the very same
    object as before the feature existed. With it, the action can also be
    one of EXPENSE_TYPES and carries the expense fields."""
    return _EXPENSE_SCHEMA if "expenses" in business.features else SPECIALIST_SCHEMA


def schema_with(**extra: dict[str, Any]) -> dict[str, Any]:
    """The shared answer shape plus extra top-level fields of one specialist."""
    return {**SPECIALIST_SCHEMA, "properties": {**SPECIALIST_SCHEMA["properties"], **extra},
            "required": [*SPECIALIST_SCHEMA["required"], *extra]}


def note_knowledge_problems(turn: Turn, prompt: str) -> None:
    """Notes for the owner's page when a knowledge document did not fit in
    the prompt named `prompt`, or could not be read. Call it after the
    prompt was built. The pipeline writes each distinct note once per
    business, not once per message."""
    from jarvis import prompt_parts  # late: prompt_parts does not need to load for the registry

    _, left_out = prompt_parts.documents_shown(turn.knowledge, turn.settings.caps["max_knowledge_chars"], prompt)
    if left_out:
        turn.notes.append({"kind": "knowledge_too_large", "detail":
                           "these knowledge documents did not fit in the prompt and were left out: " + ", ".join(left_out)})
    for name in dict.fromkeys(turn.knowledge.unreadable):
        turn.notes.append({"kind": "knowledge_unreadable", "detail": f"this file could not be read and was skipped: {name}"})


def _unused(key: str, value: Any) -> bool:
    """Null, an empty list or text, and an `amount` of 0 (how the expense
    schema says "no amount") all mean: this field was not used."""
    return value in (None, [], "") or (key == "amount" and value == 0 and not isinstance(value, bool))


def check_output(data: Any) -> dict[str, Any]:
    """Make sure the model's answer has the agreed outline, and drop the
    unused (null / empty) fields of the flat actions."""
    if not isinstance(data, dict) or not isinstance(data.get("actions"), list):
        raise ModelError("specialist reply has no list of actions")
    reply = data.get("reply")
    if reply is None:
        reply = {"kind": "none", "text": ""}
    if not isinstance(reply, dict):
        raise ModelError("specialist reply has an unusable 'reply'")
    actions = [
        {k: v for k, v in a.items() if k == "type" or not _unused(k, v)} if isinstance(a, dict) else a
        for a in data["actions"]
    ]
    kind, text = reply.get("kind") or "none", reply.get("text") or ""
    if not isinstance(kind, str) or not isinstance(text, str):
        # Refused before anything is saved, so no half-applied reply is left behind.
        raise ModelError("specialist reply has a 'kind' or 'text' that is not text")
    return {"actions": actions, "reply": {"kind": kind, "text": clean(text)}}
