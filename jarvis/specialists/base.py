"""What every specialist has in common: the shape of a turn, the shape of
the answer, and the list of specialists that exist.

To add a specialist: write one small file with a class that has `name`,
`route_description`, `only_when_asked` and `run`, call `register()` on it,
give it a prompt file in prompts/, and import the file in pipeline.py.
Businesses switch it on in business.json. The router's prompt is built from
the `route_description` lines, so the router needs no change.
"""

from __future__ import annotations

from dataclasses import dataclass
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


class Specialist(Protocol):
    name: str
    route_description: str  # one line the router reads to decide who gets the chat
    only_when_asked: bool  # True: never runs unless Jarvis was mentioned or replied to

    def run(self, turn: Turn) -> dict[str, Any]:
        """Returns {"actions": [...], "reply": {"kind": ..., "text": ...}} and,
        when there is something for the owner's page, "attention":
        [{"kind": ..., "detail": ...}]. The pipeline saves all of it together."""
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


def schema_with(**extra: dict[str, Any]) -> dict[str, Any]:
    """The shared answer shape plus extra top-level fields of one specialist."""
    return {**SPECIALIST_SCHEMA, "properties": {**SPECIALIST_SCHEMA["properties"], **extra},
            "required": [*SPECIALIST_SCHEMA["required"], *extra]}


def knowledge_notes(turn: Turn) -> list[dict[str, str]]:
    """A note for the owner's page when the knowledge documents did not all
    fit in the prompt (see prompt_parts.documents_shown)."""
    from jarvis import prompt_parts  # late: prompt_parts does not need to load for the registry

    _, left_out = prompt_parts.documents_shown(turn.knowledge, turn.settings.caps["max_knowledge_chars"])
    if not left_out:
        return []
    return [{"kind": "knowledge_too_large",
             "detail": "these knowledge documents did not fit in the prompt and were left out: " + ", ".join(left_out)}]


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
        {k: v for k, v in a.items() if k == "type" or v not in (None, [], "")} if isinstance(a, dict) else a
        for a in data["actions"]
    ]
    kind, text = reply.get("kind") or "none", reply.get("text") or ""
    if not isinstance(kind, str) or not isinstance(text, str):
        # Refused before anything is saved, so no half-applied reply is left behind.
        raise ModelError("specialist reply has a 'kind' or 'text' that is not text")
    return {"actions": actions, "reply": {"kind": kind, "text": clean(text)}}
