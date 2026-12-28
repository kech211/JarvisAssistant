"""The SOP expert: answers "how do we do this / are we allowed / who
approves" from this business's knowledge documents, and from nothing else.
"""

from __future__ import annotations

from typing import Any

from jarvis import prompt_parts
from jarvis.specialists import base
from jarvis.store import clean

# One extra field on top of the shared answer: what the documents did not cover.
SCHEMA = base.schema_with(knowledge_gap={"type": ["string", "null"]})


def _box(turn: base.Turn) -> list[tuple[str, str]]:
    """The owner's notes from the knowledge box of the page. A store that
    cannot give them means an answer without notes, never a failed answer."""
    try:
        return turn.store.box_notes()
    except Exception:
        return []


class SopExpert:
    name = "sop_expert"
    route_description = ("answers questions about this company's own rules, procedures, approvals, prices, "
                         "stock and product knowledge from its stored documents, also when the answer may "
                         "turn out to be \"that is not written down\"")
    only_when_asked = True  # people discussing how to do something are not asking Jarvis
    answer_is_kept = True  # see reply_policy: its answer survives a save that did not work

    def run(self, turn: base.Turn) -> dict[str, Any]:
        system = prompt_parts.system_prompt(turn.root, self.name, turn.business, turn.knowledge, turn.settings,
                                            box=_box(turn))
        base.note_knowledge_problems(turn, self.name)  # before the model call, so a failing call keeps the note
        user = prompt_parts.user_prompt(turn.business, turn.store, turn.trigger, turn.mentioned, turn.settings)
        answer = turn.model.complete(role=self.name, system=system, user=user, schema=SCHEMA)
        output = base.check_output(answer.data)
        gap = answer.data.get("knowledge_gap")
        if isinstance(gap, str) and gap.strip():
            # Shown on the owner's page as "Jarvis did not know", so the document can be completed.
            turn.notes.append({"kind": "knowledge_gap", "detail": clean(gap.strip())})
        return output


base.register(SopExpert())
