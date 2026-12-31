"""Model clients that need no network: one scripted (unit tests), one that
replays stored replies from a folder (evals, or answering prompts by hand).
The real client is in anthropic_client.py.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable

from jarvis.types import MissingReply, ModelError, ModelReply


def _as_reply(value: Any) -> ModelReply:
    if isinstance(value, BaseException):
        raise value
    if isinstance(value, ModelReply):
        return value
    return ModelReply(data=value, model="scripted")


class ScriptedClient:
    """Answers from a list (one entry per call, in order) or from a function.

    An entry may be a dict, a ModelReply, or an exception to raise.
    Every call is kept in `.calls` so tests can look at the prompts.
    """

    def __init__(self, replies: list | Callable[..., Any]):
        self._replies = replies
        self.calls: list[dict[str, Any]] = []

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any],
                 images: list[tuple[str, bytes]] | None = None) -> ModelReply:
        self.calls.append({"role": role, "system": system, "user": user, "schema": schema})
        if images:  # only a call with pictures has this key, so every other call looks as it always did
            self.calls[-1]["images"] = list(images)
        if callable(self._replies):
            return _as_reply(self._replies(role, system, user, schema))
        index = len(self.calls) - 1
        if index >= len(self._replies):
            raise ModelError("ScriptedClient has no more replies")
        return _as_reply(self._replies[index])


def no_pictures(who: str) -> ModelError:
    """The refusal of a client that cannot send pictures. Nothing was sent, so nothing was billed."""
    err = ModelError(f"{who} cannot send pictures to a model: the call was not made")
    err.maybe_billed = False
    return err


def replay_key(role: str, system: str, user: str) -> str:
    return hashlib.sha256(f"{role}\n{system}\n{user}".encode("utf-8")).hexdigest()[:16]


class ReplayClient:
    """Reads `<key>.reply.json` from a folder. On a miss it writes
    `<key>.prompt.json` and raises MissingReply, so any model (or a person)
    can answer the prompt file and the run can be repeated."""

    def __init__(self, folder: Path | str):
        self.folder = Path(folder)

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any],
                 images: list[tuple[str, bytes]] | None = None) -> ModelReply:
        if images:
            # A stored reply is found by the text of its prompt; a picture is not part of that.
            raise no_pictures("the replay client")
        key = replay_key(role, system, user)
        reply_path = self.folder / f"{key}.reply.json"
        if not reply_path.exists():
            self.folder.mkdir(parents=True, exist_ok=True)
            prompt = {"role": role, "system": system, "user": user, "schema": schema}
            (self.folder / f"{key}.prompt.json").write_text(
                json.dumps(prompt, ensure_ascii=False, indent=1), encoding="utf-8")
            raise MissingReply(key)
        try:
            data = json.loads(reply_path.read_text(encoding="utf-8"))
        except ValueError as err:
            raise ModelError(f"stored reply {reply_path.name} is not valid JSON: {err}") from err
        if not isinstance(data, dict):
            raise ModelError(f"stored reply {reply_path.name} is not a JSON object")
        return ModelReply(data=data, model="replay")
