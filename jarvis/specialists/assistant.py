"""The Assistant: writes tasks down, keeps the list right, gives short answers."""

from __future__ import annotations

from typing import Any

from jarvis import prompt_parts
from jarvis.specialists import base


class Assistant:
    name = "assistant"
    route_description = ("writes down and updates tasks and shopping lists, marks work done or cancelled, "
                         "answers questions about the task list, handles small talk, and answers anything "
                         "about another business (by saying it is out of scope here)")
    only_when_asked = False  # it also saves tasks from chat nobody addressed to Jarvis

    def run(self, turn: base.Turn) -> dict[str, Any]:
        system = prompt_parts.system_prompt(turn.root, self.name, turn.business, turn.knowledge, turn.settings)
        base.note_knowledge_problems(turn, self.name)  # before the model call, so a failing call keeps the note
        user = prompt_parts.user_prompt(turn.business, turn.store, turn.trigger, turn.mentioned, turn.settings)
        answer = turn.model.complete(role=self.name, system=system, user=user, schema=base.schema_for(turn.business))
        return base.check_output(answer.data)


base.register(Assistant())
