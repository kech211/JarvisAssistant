"""Reads a photo from the chat with a small vision model and says in a few
words what it shows (see "Photos" in DESIGN.md).

Only the WhatsApp connection calls this, only for a business that switched
the "photos" feature on, and only for a photo nobody has described yet. The
answer goes into the message's `image_shows`, which the Assistant already
knows how to turn into an expense when it describes a receipt.

The picture is held in memory for the one request and nowhere else: it is
never written to disk, to the database or to the log.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from jarvis.actions import mask_long_numbers  # the one rule for "an account, card or phone number"
from jarvis.settings import DEFAULT_CAPS, Settings
from jarvis.types import ModelClient, ModelError, ModelReply

ROLE = "photo_reader"
PROMPT_FILE = "photo_reader.md"
KINDS = ("receipt", "other")
IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")  # what the model reads; nothing else is sent
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"kind": {"type": "string", "enum": list(KINDS)}, "text": {"type": "string"}},
    "required": ["kind", "text"],
    "additionalProperties": False,
}
# The words that go with the picture. Everything the model must know is in the prompt file.
ASK = "Describe the photo above as the instructions say."
# The reference number of a receipt: ONE word of at most 24 characters after the literal word "ref".
# It keeps its digits; what follows it is judged like any other text.
_REF = re.compile(r"\bref\b[\s:.#]{0,3}([0-9A-Za-z][0-9A-Za-z/.-]{0,23})", re.IGNORECASE)
# An account balance: the word, up to two words after it ("saldo akhir", "sisa saldo anda") and the figure.
_BALANCE = re.compile(r"[\s,;]*\b(?:sisa\s+)?(?:saldo|balance)\b(?:\s+[A-Za-z]+){0,2}?[\s:=]*(?:(?:rp|idr)\.?\s*)?"
                      r"\d[\d.,]*\d|[\s,;]*\b(?:sisa\s+)?(?:saldo|balance)\b[\s:=]*(?:(?:rp|idr)\.?\s*)?\d",
                      re.IGNORECASE)
_REF_KEPT = "\ue001"  # stands for a reference while the rest of the line is masked

class Unreadable(Exception):
    """The picture is not of a kind that can be sent to the model. Nothing was sent."""


@dataclass
class Reading:
    kind: str  # "receipt" | "other"
    text: str  # one line, long numbers masked, cut to the cap
    reply: ModelReply | None = None  # what the call cost; None when no model was called (the fake reader)


def image_type(data: bytes) -> str | None:
    """The kind of picture, told from its first bytes, or None when it is
    not one of the four kinds the model reads. What WAHA calls the file is
    not trusted: a wrong name would only buy a rejected request."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def tidy(text: Any, max_chars: int) -> str:
    """The description as it is stored: one line, an account balance
    ("saldo 12.345.678") taken out, every account, card or phone number
    replaced by "…" (actions.mask_long_numbers, the rule for expense
    fields), cut at `max_chars`. The ONE word right after the literal word
    "ref" (at most 24 letters, digits, "/", "-", ".") is the reference of a
    receipt and keeps its digits; a second number after it does not."""
    line = " ".join(str(text if isinstance(text, str) else "").replace(_REF_KEPT, "").split())
    line = _BALANCE.sub("", line).lstrip(" ,;")
    refs: list[str] = []

    def aside(found: re.Match) -> str:
        refs.append(found.group(1))
        return found.group(0)[:found.start(1) - found.start()] + _REF_KEPT

    line = mask_long_numbers(_REF.sub(aside, line))
    kept = iter(refs)
    return re.sub(_REF_KEPT, lambda _: next(kept), line)[:max(int(max_chars), 0)].strip()

class PhotoReader:
    """`read(model, data)` -> Reading, by one model call of the role "photo_reader"."""

    def __init__(self, root: Path | str, settings: Settings):
        self._system = (Path(root) / "prompts" / PROMPT_FILE).read_text(encoding="utf-8").strip()
        self._max_chars = int(settings.caps.get("max_image_shows_chars", DEFAULT_CAPS["max_image_shows_chars"]))

    def read(self, model: ModelClient, data: bytes, mime: str | None = None) -> Reading:
        """Raises Unreadable (not a picture the model reads; no call was
        made) or ModelError (the call failed, or its answer cannot be
        used; the error carries `usage` when the answer was paid for).
        `mime` is what WAHA called the file; only the bytes decide."""
        kind_of_file = image_type(data)
        if kind_of_file is None:
            raise Unreadable(f"not a JPEG, PNG, WebP or GIF picture (WAHA called it {mime or 'nothing'})")
        answer = model.complete(role=ROLE, system=self._system, user=ASK, schema=SCHEMA,
                                images=[(kind_of_file, data)])
        found = answer.data if isinstance(getattr(answer, "data", None), dict) else {}
        kind = found.get("kind")
        text = tidy(found.get("text"), self._max_chars)
        if kind not in KINDS or not text:
            problem = ModelError("the photo reader's answer has no usable kind or text")
            problem.usage = answer if isinstance(answer, ModelReply) else None  # it was answered, so it was paid for
            problem.maybe_billed = True
            raise problem
        return Reading(kind=kind, text=text, reply=answer if isinstance(answer, ModelReply) else None)


class FakePhotoReader:
    """Pretends to read, for the simulator and the tests: no model call, no
    cost. `script` is a list of answers used in order ({"kind", "text"}, or
    an exception to raise), or a function (data, mime) -> such an answer.
    Each answer is tidied like a real one. `seen` keeps (size, mime) of
    every picture it was handed, never the picture."""

    def __init__(self, script: list | Callable[..., Any], max_chars: int = DEFAULT_CAPS["max_image_shows_chars"]):
        self._script, self._max_chars = script, max_chars
        self.seen: list[tuple[int, str | None]] = []

    def read(self, model: Any, data: bytes, mime: str | None = None) -> Reading:
        self.seen.append((len(data), mime))
        if callable(self._script):
            answer = self._script(data, mime)
        elif len(self.seen) > len(self._script):
            raise ModelError("FakePhotoReader has no more answers")
        else:
            answer = self._script[len(self.seen) - 1]
        if isinstance(answer, BaseException):
            raise answer
        kind = answer.get("kind")
        return Reading(kind=kind if kind in KINDS else "other", text=tidy(answer.get("text"), self._max_chars))
