"""A model client for Google's Gemini models, on the standard library only.

It has the same contract as AnthropicClient, so Jarvis and the tests cannot
tell them apart. The API key is read only from the environment variable
GEMINI_API_KEY. It travels in a request header, never in a web address, and
is never printed or written to a file.

First thing to run on a new server (sends one tiny request):

    python -m jarvis.gemini_client --check [model]

Privacy: real chat and private documents may only go to Google when the
owner has agreed and the key is a paid-tier key. The programs that use this
client check that first (gemini_guard in live_client.py); see "Other model
providers" in DESIGN.md.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Callable

from jarvis.settings import Settings
from jarvis.types import ModelError, ModelReply

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
KEY_VARIABLE = "GEMINI_API_KEY"
NO_KEY = f"the Gemini API key is missing or was refused: set {KEY_VARIABLE} in the environment"
TIMEOUT_SECONDS = 180  # a model that thinks hard can take minutes
DEFAULT_MAX_TOKENS = 8000  # thinking is part of the output, so leave room for it
# Thinking is spent from the output limit before the answer starts. A role's
# limit below this (the router's 2000) is raised to it.
MIN_MAX_TOKENS = 4000
# How hard the model thinks: the role's `effort` in settings.json -> Gemini's
# thinkingLevel. Left alone, a Gemini 3.x Flash model thinks at "high", which
# is slow and billed as output. An effort not listed here sends no setting.
THINKING_LEVELS = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
# A 400 that names the thinking setting: try once without it.
THINKING_HINTS = ("thinkingconfig", "thinkinglevel", "thinking_config", "thinking_level", "thinking level")
# One call sends at most this many requests: the first, one without the
# thinking setting, and one with the other JSON spelling.
MAX_REQUESTS_PER_CALL = 3
ODD_SHAPE = "Gemini's reply has an unexpected shape"
# A 400 that names one of these is about how JSON output was asked for: try the other spelling.
JSON_FIELD_HINTS = ("responsejsonschema", "responsemimetype", "unknown name", "cannot find field")
BAD_KEY_HINTS = ("api_key_invalid", "api key not valid")
CHECK_MODEL = "gemini-3.5-flash-lite"  # the cheapest one in settings.json

# A transport sends one request and returns (HTTP status, the JSON answer).
Transport = Callable[[str, dict[str, str], dict[str, Any]], tuple[int, dict[str, Any]]]


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed: the key header must not be sent again
    to another address. The redirect comes back as an HTTP error instead."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def open_without_redirects(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.build_opener(NoRedirects).open(request, timeout=timeout)


def send_over_https(url: str, headers: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """The real transport: one POST, no retries, no redirects. An HTTP error
    comes back as its status and JSON body; a timeout or a broken connection
    raises OSError (or http.client.HTTPException)."""
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with open_without_redirects(request, timeout=TIMEOUT_SECONDS) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as err:
        status, raw = err.code, err.read()
    try:
        answer = json.loads(raw)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):  # for example an HTML error page from a proxy
        answer = {"error": {"message": raw.decode("utf-8", "replace")[:300]}}
    return status, answer


def json_settings(form: str, schema: dict[str, Any]) -> dict[str, Any]:
    """How to ask for JSON output. Google's documentation shows two
    spellings; the client tries "A" first and falls back to "B"."""
    if form == "A":
        return {"responseMimeType": "application/json", "responseJsonSchema": schema}
    return {"responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": schema}}}


def usage_of(answer: dict[str, Any]) -> dict[str, int]:
    """What one answer cost, in the names the call log uses."""
    usage = answer.get("usageMetadata") if isinstance(answer, dict) else None

    def count(name: str) -> int:  # 0 when the number is missing or is not a number
        value = usage.get(name) if isinstance(usage, dict) else None
        return value if isinstance(value, int) else 0

    return {
        # promptTokenCount is the whole prompt, the cached part included.
        "input_tokens": count("promptTokenCount"),
        "cached_tokens": count("cachedContentTokenCount"),
        # Thinking is billed as output.
        "output_tokens": count("candidatesTokenCount") + count("thoughtsTokenCount"),
        "cache_write_tokens": 0,  # Gemini caches by itself; there is no fee for writing
    }


def json_object_from(answer: dict[str, Any]) -> dict[str, Any]:
    """The JSON object in the text of a finished answer."""
    blocked = (answer.get("promptFeedback") or {}).get("blockReason")
    if blocked:
        raise ModelError(f"Gemini blocked the prompt: {blocked}")
    candidates = answer.get("candidates") or []
    if not candidates:
        raise ModelError("Gemini gave no answer (no candidates in the reply)")
    finish = candidates[0].get("finishReason")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts if not part.get("thought")).strip()
    if text.startswith("```"):  # tolerate ```json ... ``` around the object
        text = text.strip("`").removeprefix("json").strip()
    try:
        data = json.loads(text)
    except ValueError as err:
        if finish == "MAX_TOKENS":
            raise ModelError("Gemini hit the output limit before finishing its answer "
                             "(max_output_tokens in settings.json)") from err
        if not text:
            raise ModelError(f"Gemini's reply has no text (finishReason={finish})") from err
        raise ModelError(f"Gemini's reply is not valid JSON: {err}") from err
    if not isinstance(data, dict):
        raise ModelError("Gemini's reply is not a JSON object")
    return data


class GeminiClient:
    def __init__(self, settings: Settings, transport: Transport | None = None):
        self._settings = settings
        self._send = transport or send_over_https  # tests pass a fake here
        self.json_form: str | None = None  # "A" or "B", once the server has accepted one
        self.no_thinking: set[tuple[str, str]] = set()  # (model, level) refused, then answered without it
        self.requests = 0  # every HTTP request sent, the fallback ones included

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any]) -> ModelReply:
        model = self._settings.models.get(role)
        if not model:
            raise ModelError(f"settings.json has no model for role '{role}'")
        key = os.environ.get(KEY_VARIABLE, "").strip()
        if not key:
            raise ModelError(NO_KEY)
        max_tokens = max(self._settings.max_output_tokens.get(role, DEFAULT_MAX_TOKENS), MIN_MAX_TOKENS)
        thinking = THINKING_LEVELS.get(self._settings.effort.get(role, ""))
        answer = self._post(model, key, system, user, schema, max_tokens, thinking)
        # The id from settings is kept as the model name, so the price table always finds it.
        used = ModelReply(data={}, model=model, **usage_of(answer))
        try:
            used.data = json_object_from(answer)
        except (AttributeError, TypeError) as err:  # for example a candidate that is not an object
            problem = ModelError(ODD_SHAPE)
            problem.usage = used
            raise problem from err
        except ModelError as err:
            err.usage = used  # an unusable answer was still paid for: the meter logs it as a failed call
            raise
        return used

    def _post(self, model: str, key: str, system: str, user: str, schema: dict[str, Any], max_tokens: int,
              thinking: str | None = None) -> dict[str, Any]:
        """Send the request. An HTTP 400 is followed by another try in two
        cases only, each at most once in a call:
        - it points at the thinking setting and one was sent: the same
          request without it. When that works, this model is remembered
          as one that does not take this level, and one line says so on stderr.
        - it points at the JSON fields, spelling A was sent and no spelling
          is known to work yet: the same request with spelling B."""
        headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
        form = self.json_form or "A"
        if (model, thinking) in self.no_thinking:
            thinking = None
        dropped_level = None
        refusals: list[str] = []
        for _ in range(MAX_REQUESTS_PER_CALL):
            config = {"maxOutputTokens": max_tokens, **json_settings(form, schema)}
            if thinking:
                config["thinkingConfig"] = {"thinkingLevel": thinking}
            body = {"systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}],
                    "generationConfig": config}
            self.requests += 1
            try:
                status, answer = self._send(API.format(model=model), headers, body)
            except (OSError, http.client.HTTPException, ValueError) as err:  # timeouts, connection problems, a bad address
                if isinstance(err, TimeoutError) or isinstance(getattr(err, "reason", None), TimeoutError):
                    raise ModelError(f"the Gemini model {model} took longer than {TIMEOUT_SECONDS} seconds "
                                     "to answer") from None
                raise ModelError(f"connection to the Gemini API failed: {err}".replace(key, "***")) from None
            if status == 200:
                self.json_form = form
                if dropped_level:
                    self.no_thinking.add((model, dropped_level))
                    print(f"Gemini: {model} refused thinking level '{dropped_level}'; going on without it.",
                          file=sys.stderr)
                return answer
            error = answer.get("error") if isinstance(answer, dict) else None
            message = str(error.get("message") if isinstance(error, dict) and error.get("message") else answer)
            message = message.replace(key, "***")
            if status == 400 and _mentions(error, BAD_KEY_HINTS):
                raise ModelError(f"{NO_KEY} (HTTP 400: {message})")
            if status != 400:
                break
            refusals.append(message)
            if thinking and _mentions(error, THINKING_HINTS):
                thinking, dropped_level = None, thinking
            elif form == "A" and not self.json_form and _mentions(error, JSON_FIELD_HINTS):
                form = "B"
            else:
                break
        if status == 400:
            raise ModelError("the Gemini API rejected the request: " + " / next try: ".join(refusals))
        if status in (401, 403):
            raise ModelError(f"{NO_KEY} (HTTP {status}: {message})")
        if status == 429:
            raise ModelError(f"Gemini rate limit or quota reached: {message}")
        raise ModelError(f"Gemini API error {status}: {message}")


def _mentions(error: Any, hints: tuple[str, ...]) -> bool:
    """Whether the error object of a refusal says one of the hints, anywhere in it."""
    said = json.dumps(error).lower() if error is not None else ""
    return any(hint in said for hint in hints)


def main(argv: list[str] | None = None, transport: Transport | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.gemini_client",
                                     description="Check that the Gemini key and model work (one tiny request).")
    parser.add_argument("--check", nargs="?", const=CHECK_MODEL, default=CHECK_MODEL, metavar="MODEL",
                        help=f"the model id to try (default {CHECK_MODEL})")
    model = parser.parse_args(argv).check
    client = GeminiClient(Settings(models={"check": model}, max_output_tokens={"check": 2000},
                                   effort={"check": "low"}), transport)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
              "additionalProperties": False}
    try:
        reply = client.complete(role="check", system="You answer with JSON only.",
                                user='Reply with {"ok": true}', schema=schema)
    except ModelError as problem:
        print(f"Did NOT work with {model}: {problem}")
        print(f"Requests sent: {client.requests}.")
        return 1
    print(f"Worked: {model} answered {json.dumps(reply.data)}.")
    print(f"JSON output: the server accepted form {client.json_form} "
          f"({'responseMimeType + responseJsonSchema' if client.json_form == 'A' else 'responseFormat'}).")
    print(f"Tokens: {reply.input_tokens} in, {reply.output_tokens} out; "
          f"{client.requests} request{'s' if client.requests != 1 else ''} sent.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
