"""The client the live program uses: it sends each role to the provider of
the model that settings.json names for it.

A model id starting with "gemini-" goes to Google (gemini_client.py);
everything else goes to Claude (anthropic_client.py). A provider's client is
only built when a role first needs it, so a provider no role uses needs no
key and no installed package.

`gemini_guard` is the one rule for what may be sent to Google. Every program
that builds a LiveClient calls it first (the simulator and the evals do).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable

from jarvis import locations

from jarvis.settings import Settings
from jarvis.types import ModelClient, ModelReply


def is_gemini(model: str | None) -> bool:
    return bool(model) and model.startswith("gemini-")


REPO = Path(__file__).resolve().parent.parent
PAID_KEY_VARIABLE = "JARVIS_GEMINI_PAID_KEY"
RULE = f"""Refused: this would send private data to Google.
The rule: real chat and private documents may only go to a Gemini model when
the owner has agreed and the Gemini key is a paid-tier key (Google may use
what a free-tier key sends to improve its products). Only the invented cases
(evals/cases/example-cases.json) with the invented business (businesses/)
may go without that. Two ways out:
  1. The owner has agreed, and the Google Cloud project of the key has
     billing switched on: set {PAID_KEY_VARIABLE}=yes in the environment.
  2. Use the invented cases only:
     --cases evals/cases/example-cases.json --businesses businesses"""


class GeminiRefused(Exception):
    """The run would send private data to Google without the owner's yes."""


def _same_place(path: Path | str, place: Path) -> bool:
    return Path(path).resolve() == place.resolve()


def gemini_guard(models: Iterable[str | None], *, businesses: Path | str, cases: Path | str | None = None) -> str | None:
    """Call before a run that uses `models` on the business folders in
    `businesses` (and the cases file `cases`, for a test run).

    Returns None when no model is a Gemini one. Else returns the line to
    print, naming what is sent to Google, or raises GeminiRefused when
    anything but this repo's invented cases and invented business would go
    and JARVIS_GEMINI_PAID_KEY is not exactly "yes"."""
    gemini = sorted({model for model in models if is_gemini(model)})
    if not gemini:
        return None
    invented = _same_place(businesses, REPO / "businesses") and (
        cases is None or _same_place(cases, REPO / locations.EXAMPLE_CASES))
    if not invented and os.environ.get(PAID_KEY_VARIABLE) != "yes":
        raise GeminiRefused(f"{RULE}\nNow: cases file {cases or '(none)'}, businesses folder {businesses}.")
    return (f"Sending to Google ({', '.join(gemini)}): cases file {cases or '(none)'}, "
            f"businesses folder {businesses}.")


class LiveClient:
    def __init__(self, settings: Settings, anthropic: ModelClient | None = None, gemini: ModelClient | None = None):
        self._settings = settings
        self._anthropic, self._gemini = anthropic, gemini  # tests pass fakes here

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any],
                 images: list[tuple[str, bytes]] | None = None) -> ModelReply:
        # Pictures are only named when there are some, so a call without them is made exactly as before.
        more = {"images": images} if images else {}
        return self._client_for(role).complete(role=role, system=system, user=user, schema=schema, **more)

    def _client_for(self, role: str) -> ModelClient:
        if is_gemini(self._settings.models.get(role)):
            if self._gemini is None:
                from jarvis import gemini_client
                self._gemini = gemini_client.GeminiClient(self._settings)
            return self._gemini
        if self._anthropic is None:
            from jarvis import anthropic_client
            self._anthropic = anthropic_client.AnthropicClient(self._settings)
        return self._anthropic
