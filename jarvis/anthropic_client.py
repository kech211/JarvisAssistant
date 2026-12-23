"""The real model client, on the official `anthropic` SDK.

The API key is read by the SDK from the environment variable
ANTHROPIC_API_KEY. It is never passed in code and never written to a file.
"""

from __future__ import annotations

import json
from typing import Any

from jarvis.settings import Settings
from jarvis.types import ModelError, ModelReply

NO_KEY = "the API key is missing or was refused: set ANTHROPIC_API_KEY in the environment"
DEFAULT_MAX_TOKENS = 8000  # these models think before answering; leave room for that


def create_message(client: Any, **request: Any) -> Any:
    """One `messages.create` call. Every way the SDK can fail becomes a
    ModelError with a plain sentence, so callers handle one kind of error."""
    import anthropic

    try:
        return client.messages.create(**request)
    except TypeError as err:
        # With no key at all the SDK raises a bare TypeError ("Could not
        # resolve authentication method"). Any other TypeError is a real bug.
        if "authentication method" not in str(err):
            raise
        raise ModelError(NO_KEY) from err
    except anthropic.AuthenticationError as err:
        raise ModelError(NO_KEY) from err
    except anthropic.RateLimitError as err:
        raise ModelError("rate limit reached even after the SDK's retries") from err
    except anthropic.BadRequestError as err:
        raise ModelError(f"the API rejected the request: {err.message}") from err
    except anthropic.APIStatusError as err:
        raise ModelError(f"API error {err.status_code}: {err.message}") from err
    except anthropic.APIConnectionError as err:
        raise ModelError(f"connection to the API failed: {err}") from err
    except anthropic.AnthropicError as err:  # for example no key set at all
        raise ModelError(f"could not call the API (is ANTHROPIC_API_KEY set?): {err}") from err


def json_object_from(response: Any) -> dict[str, Any]:
    """The JSON object in the last text block of a finished response."""
    # Anything but a normal finish (cut off, refused, schema not met) has no usable JSON.
    if response.stop_reason != "end_turn":
        raise ModelError(f"model stopped with stop_reason={response.stop_reason}")
    text = next((b.text for b in reversed(response.content) if b.type == "text"), None)
    if not text:
        raise ModelError("model reply has no text")
    try:
        data = json.loads(text)
    except ValueError as err:
        raise ModelError(f"model reply is not valid JSON: {err}") from err
    if not isinstance(data, dict):
        raise ModelError("model reply is not a JSON object")
    return data


def tokens_of(response: Any) -> tuple[int, int, int]:
    """(input, output, cached) tokens of one response."""
    usage = response.usage
    cached = getattr(usage, "cache_read_input_tokens", 0) or 0
    written = getattr(usage, "cache_creation_input_tokens", 0) or 0
    # The API counts cached tokens apart; add them so "input" is the whole prompt size.
    return (usage.input_tokens or 0) + cached + written, usage.output_tokens or 0, cached


class AnthropicClient:
    def __init__(self, settings: Settings, sdk: Any = None):
        self._settings = settings
        self._sdk = sdk  # tests pass a fake here; live use builds the SDK client on first call

    def _client(self) -> Any:
        if self._sdk is None:
            import anthropic
            self._sdk = anthropic.Anthropic()  # takes the key from the environment
        return self._sdk

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any]) -> ModelReply:
        model = self._settings.models.get(role)
        if not model:
            raise ModelError(f"settings.json has no model for role '{role}'")
        output_config: dict[str, Any] = {"format": {"type": "json_schema", "schema": schema}}
        if role in self._settings.effort:
            output_config["effort"] = self._settings.effort[role]
        response = create_message(
            self._client(),
            model=model,
            max_tokens=self._settings.max_output_tokens.get(role, DEFAULT_MAX_TOKENS),
            # The system part is the same for every message of a business,
            # so it is marked for caching and costs far less after the first call.
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_config=output_config,
        )

        data = json_object_from(response)
        input_tokens, output_tokens, cached = tokens_of(response)
        return ModelReply(data=data, model=getattr(response, "model", model) or model,
                          input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached)
