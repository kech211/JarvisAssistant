"""The real model client, on the official `anthropic` SDK.

The API key is read by the SDK from the environment variable
ANTHROPIC_API_KEY. It is never passed in code and never written to a file.

Time limits. Jarvis has one worker, so a request that hangs holds up every
message behind it. Left alone the SDK waits up to ten minutes and tries
again by itself, out of sight. Here both are switched off and done in the
open instead, with the numbers from settings.json ("api"):

- every request has a timeout. A request that runs into it is NEVER tried
  again: the same long answer would run into it again, and the model may
  have been working, and been charged, both times. It is counted as a
  request that may have been billed (`timed_out_attempts`).
- trouble that passes (the connection failed before an answer, "slow
  down", a busy server) is tried again after a pause: 2 seconds, then 4.
  When the API itself says how long to wait (its `retry-after` header),
  that is what is waited. No pause is longer than 30 seconds.
- the whole call, with every try and pause, stays within `total_seconds`.
- a refused key or a rejected request is never tried again: the answer
  would be the same.
- a role can have numbers of its own ("api_overrides" in settings.json,
  `Settings.api_for`). Only the photo reader has: it runs inside the
  WhatsApp worker, so one read is short and is tried once. Every other
  role is sent exactly as before, within exactly the limits above.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Callable

from jarvis.settings import DEFAULT_API, Settings
from jarvis.types import ModelError, ModelReply

log = logging.getLogger("jarvis")

NO_KEY = "the API key is missing or was refused: set ANTHROPIC_API_KEY in the environment"
DEFAULT_MAX_TOKENS = 8000  # these models think before answering; leave room for that
# The kinds of failure (see kind_of) where the same request may work a moment later.
# A timeout is not one of them: see the top of this file.
TRY_AGAIN = ("connection", "rate_limit", "server")
MAX_WAIT_SECONDS = 30  # no pause between two tries is longer, whatever the API asks for


@dataclass
class Sent:
    """What one call to the API came to."""

    response: Any
    attempts: int  # how many requests were made
    seconds: float  # from the first request to the answer, pauses included
    # How many of those requests ran into the timeout: each may have been billed
    # although nothing came back. Always 0 today (a timeout ends the call), but
    # carried, so that such a request can never go uncharged if that changes.
    timed_out_attempts: int = 0


def new_sdk(settings: Settings) -> Any:
    """The SDK's client, with its own hidden retries off and our timeout on.
    It takes the key from the environment."""
    import anthropic
    return anthropic.Anthropic(max_retries=0, timeout=float(settings.api["timeout_seconds"]))


def kind_of(err: BaseException) -> str | None:
    """Which kind of failure this is, or None when it is not a failure of
    the API at all (a bug, which is not dressed up as a model error).

    The SDK's exception classes are told apart by their names, looked up
    along the family tree of the error's class. That way this file needs no
    `import anthropic` to decide, and can be tested where the SDK is not
    installed. The order matters: the more exact name is asked first."""
    names = {cls.__name__ for cls in type(err).__mro__}
    status = getattr(err, "status_code", None)
    if isinstance(err, TypeError):
        # With no key at all the SDK raises a bare TypeError ("Could not
        # resolve authentication method"). Any other TypeError is a real bug.
        return "auth" if "authentication method" in str(err) else None
    if "AuthenticationError" in names:
        return "auth"
    if "RateLimitError" in names or ("APIStatusError" in names and status == 429):
        return "rate_limit"
    if "BadRequestError" in names:
        return "bad_request"
    if "InternalServerError" in names or ("APIStatusError" in names and isinstance(status, int) and status >= 500):
        return "server"  # 500 and up, with 529 "overloaded"
    if "APIStatusError" in names:
        return "status"
    if "APITimeoutError" in names or isinstance(err, TimeoutError):
        return "timeout"
    if "APIConnectionError" in names:
        return "connection"
    if "AnthropicError" in names:  # for example no key set at all
        return "other"
    return None


def _plain(err: BaseException, kind: str, waited: float) -> ModelError:
    """The failure as one plain sentence."""
    message = getattr(err, "message", None) or str(err)
    if kind == "auth":
        return ModelError(NO_KEY)
    if kind == "timeout":
        return ModelError(f"the model did not answer within {waited:g} seconds")
    if kind == "rate_limit":
        return ModelError("rate limit reached: the API asked Jarvis to slow down")
    if kind == "bad_request":
        return ModelError(f"the API rejected the request: {message}")
    if kind in ("server", "status"):
        return ModelError(f"API error {getattr(err, 'status_code', '?')}: {message}")
    if kind == "connection":
        return ModelError(f"connection to the API failed: {err}")
    return ModelError(f"could not call the API (is ANTHROPIC_API_KEY set?): {err}")


def asked_wait(err: BaseException) -> float | None:
    """How many seconds the API asked us to wait before trying again (the
    `retry-after` header of its answer), or None when it did not say. Only
    a plain number of seconds is understood; a date is not, and then our
    own pause is used."""
    try:
        seconds = float(err.response.headers.get("retry-after"))  # type: ignore[attr-defined]
    except Exception:  # no response, no such header, or not a number
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def send(client: Any, api: dict[str, Any] | None = None, *, sleep: Callable[[float], Any] = time.sleep,
         clock: Callable[[], float] = time.monotonic, **request: Any) -> Sent:
    """One `messages.create` call inside the time limits of `api` (the "api"
    block of settings.json), with how many requests it took and how long.

    Every way the SDK can fail becomes a ModelError with a plain sentence,
    so callers handle one kind of error. The error carries `attempts`,
    `seconds`, `timed_out_attempts` and `maybe_billed`: True when a request
    timed out, because the model may have run, and been charged, although
    no answer came back."""
    api = {**DEFAULT_API, **(api or {})}
    timeout, total = float(api["timeout_seconds"]), float(api["total_seconds"])
    first_wait, most = float(api["retry_wait_seconds"]), int(api["max_attempts"])
    started, attempts, timed_out = clock(), 0, 0
    while True:
        attempts += 1
        allowed = min(timeout, max(total - (clock() - started), 0.001))  # a later try only gets what is left
        if allowed == int(allowed):
            allowed = int(allowed)
        try:
            response = client.messages.create(timeout=allowed, **request)
            return Sent(response, attempts, round(clock() - started, 3), timed_out)
        except Exception as err:
            kind = kind_of(err)
            if kind is None:
                raise
            timed_out += kind == "timeout"
            problem = _plain(err, kind, allowed)
            spent = clock() - started
            wait = asked_wait(err)
            if wait is None:
                wait = first_wait * 2 ** (attempts - 1)  # 2 seconds, then 4, ...
            wait = min(wait, MAX_WAIT_SECONDS)
            if kind in TRY_AGAIN and attempts < most and spent + wait < total:
                log.warning("The model API did not answer properly (%s). Waiting %g seconds, then trying again"
                            " (try %d of at most %d).", kind, wait, attempts + 1, most)
                sleep(wait)
                continue
            problem.attempts, problem.seconds = attempts, round(spent, 3)
            problem.timed_out_attempts, problem.maybe_billed = timed_out, timed_out > 0
            raise problem from err


def create_message(client: Any, api: dict[str, Any] | None = None, **request: Any) -> Any:
    """`send`, for a caller that only wants the response."""
    return send(client, api, **request).response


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


def usage_of(response: Any) -> dict[str, int]:
    """What one response cost, in the names the call log uses."""
    usage = response.usage
    cached = getattr(usage, "cache_read_input_tokens", 0) or 0
    written = getattr(usage, "cache_creation_input_tokens", 0) or 0
    # The API counts cached tokens apart; add them so "input" is the whole prompt size.
    return {"input_tokens": (usage.input_tokens or 0) + cached + written, "output_tokens": usage.output_tokens or 0,
            "cached_tokens": cached, "cache_write_tokens": written}


def web_searches_of(response: Any) -> int:
    """How many web searches the server ran for this response (each has a
    fee of its own). The API reports it as usage.server_tool_use.web_search_requests;
    a response without that field counts as none."""
    tools = getattr(getattr(response, "usage", None), "server_tool_use", None)
    return int(getattr(tools, "web_search_requests", 0) or 0)


def tokens_of(response: Any) -> tuple[int, int, int]:
    """(input, output, cached) tokens of one response."""
    used = usage_of(response)
    return used["input_tokens"], used["output_tokens"], used["cached_tokens"]


def cached_system(text: str, ttl: str) -> list[dict[str, Any]]:
    """The system prompt as a block, marked for caching as settings say:
    "5m" (the API's default lifetime), "1h" (writing costs about double,
    worth it when messages come 5 to 60 minutes apart), or "off".
    Note: a prompt shorter than the model's minimum is silently NOT cached,
    with no error; `cache_write_tokens` just stays 0. The minimum differs
    per model (512 tokens on the current models, up to 4096 on some older
    ones): check the prompt caching docs before relying on it."""
    block: dict[str, Any] = {"type": "text", "text": text}
    if ttl == "1h":
        block["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
    elif ttl != "off":
        block["cache_control"] = {"type": "ephemeral"}
    return [block]


IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")  # the kinds of picture the API reads


def with_images(text: str, images: list[tuple[str, bytes]]) -> list[dict[str, Any]]:
    """The user turn of a request with pictures: each picture as a base64
    image block, then the text (the API reads pictures best before the
    words about them). A kind of file the API does not read is refused
    here, before anything is sent, so it is never billed."""
    blocks: list[dict[str, Any]] = []
    for kind, data in images:
        if kind not in IMAGE_TYPES or not isinstance(data, (bytes, bytearray)) or not data:
            problem = ModelError(f"a picture of kind {kind!r} cannot be sent: use one of {', '.join(IMAGE_TYPES)}")
            problem.maybe_billed = False
            raise problem
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": kind,
                                                   "data": base64.standard_b64encode(bytes(data)).decode("ascii")}})
    return [*blocks, {"type": "text", "text": text}]


class AnthropicClient:
    def __init__(self, settings: Settings, sdk: Any = None, sleep: Callable[[float], Any] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self._settings = settings
        self._sdk = sdk  # tests pass a fake here; live use builds the SDK client on first call
        self._sleep, self._clock = sleep, clock  # tests pass a pretend clock, so none of them waits

    def _client(self) -> Any:
        if self._sdk is None:
            self._sdk = new_sdk(self._settings)
        return self._sdk

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any],
                 images: list[tuple[str, bytes]] | None = None) -> ModelReply:
        model = self._settings.models.get(role)
        if not model:
            raise ModelError(f"settings.json has no model for role '{role}'")
        # Without pictures the request is exactly what it always was: the text alone.
        content = with_images(user, images) if images else user
        output_config: dict[str, Any] = {"format": {"type": "json_schema", "schema": schema}}
        if role in self._settings.effort:
            output_config["effort"] = self._settings.effort[role]
        sent = send(
            # The limits of this role: "api" for every role but the ones with numbers of their own.
            self._client(), self._settings.api_for(role), sleep=self._sleep, clock=self._clock,
            model=model,
            max_tokens=self._settings.max_output_tokens.get(role, DEFAULT_MAX_TOKENS),
            # The system part is the same for every message of a business,
            # so it is marked for caching and costs far less after the first call.
            system=cached_system(system, self._settings.cache_ttl.get(role, "5m")),
            messages=[{"role": "user", "content": content}],
            output_config=output_config,
        )

        response = sent.response
        used = ModelReply(data={}, model=getattr(response, "model", model) or model, attempts=sent.attempts,
                          seconds=sent.seconds, timed_out_attempts=sent.timed_out_attempts, **usage_of(response))
        try:
            used.data = json_object_from(response)
        except ModelError as err:
            err.usage = used  # an unusable answer was still paid for: the meter logs it as a failed call
            err.attempts, err.seconds, err.maybe_billed = sent.attempts, sent.seconds, True
            err.timed_out_attempts = sent.timed_out_attempts
            raise
        return used
