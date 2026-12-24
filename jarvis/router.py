"""Model call 1: stay quiet, or hand the chat to exactly one specialist.

Small and cheap on purpose. It leans towards handing over, because a missed
task costs more than one extra model call.

The list of choices in the prompt is built from the specialists that are
enabled for the business, so adding a specialist needs no change here.
"""

from __future__ import annotations

from jarvis import prompt_parts
from jarvis.specialists import base


def schema(specialists: list[str], allow_quiet: bool = True) -> dict:
    return {
        "type": "object",
        "properties": {"route": {"type": "string", "enum": [*(["quiet"] if allow_quiet else []), *specialists]},
                       "reason": {"type": "string"}},
        "required": ["route", "reason"],
        "additionalProperties": False,
    }


def choose(turn: base.Turn, specialists: list[str], allow_quiet: bool = True) -> str:
    """Returns one of `specialists`, or "quiet" when that is allowed.
    Someone who spoke to Jarvis is waiting, so then quiet is not allowed."""
    routes = "\n".join(f"- {name}: {base.get(name).route_description}" for name in specialists)
    # Two prompt files: the one for someone who is waiting never offers "quiet".
    system = prompt_parts.system_prompt(turn.root, "router" if allow_quiet else "router_mentioned", turn.business,
                                        turn.knowledge, turn.settings, routes=routes)
    user = prompt_parts.user_prompt(turn.business, turn.store, turn.trigger, turn.mentioned, turn.settings,
                                    brief=True)
    answer = turn.model.complete(role="router", system=system, user=user,
                                 schema=schema(specialists, allow_quiet))
    route = answer.data.get("route") if isinstance(answer.data, dict) else None
    if route in specialists or (route == "quiet" and allow_quiet):
        return route
    # Anything else is treated as "hand over": better one extra look by a
    # specialist than a dropped message. The Assistant is the safe pair of hands.
    return "assistant" if "assistant" in specialists else specialists[0]
