"""The client the live program uses: it sends each role to the provider of
the model that settings.json names for it.

A model id starting with "gemini-" goes to Google (gemini_client.py);
everything else goes to Claude (anthropic_client.py). A provider's client is
only built when a role first needs it, so a provider no role uses needs no
key and no installed package.
"""

from __future__ import annotations

from typing import Any

from jarvis.settings import Settings
from jarvis.types import ModelClient, ModelReply


def is_gemini(model: str | None) -> bool:
    return bool(model) and model.startswith("gemini-")


class LiveClient:
    def __init__(self, settings: Settings, anthropic: ModelClient | None = None, gemini: ModelClient | None = None):
        self._settings = settings
        self._anthropic, self._gemini = anthropic, gemini  # tests pass fakes here

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any]) -> ModelReply:
        return self._client_for(role).complete(role=role, system=system, user=user, schema=schema)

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
