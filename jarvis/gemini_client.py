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
import re
import sys
import time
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
# thinking setting, one with the other JSON spelling, and MAX_RETRIES more
# after a wait (too many requests, a busy server) or a timeout.
MAX_REQUESTS_PER_CALL = 5
MAX_RETRIES = 2
RATE_LIMIT_WAIT = 20  # seconds after an HTTP 429 that does not say how long to wait
MAX_WAIT = 60  # asked to wait longer (a per-day quota, say): no retry, the error is raised at once
BUSY_STATUSES = (500, 503, 504)
BUSY_WAITS = (5, 15)  # seconds before the first and the second retry of a busy server
MESSAGE_LIMIT = 300  # characters of Google's own message kept in an error text

# Every ModelError of this client starts with "Gemini [<kind>]", so a log can
# count failures by kind without printing anything else. Besides the kinds
# below there is "http_<status>" for an HTTP status that has no kind of its own.
ERROR_KINDS = ("rate_limit",  # HTTP 429
               "busy",  # HTTP 500, 503, 504
               "timeout", "key", "rejected", "blocked", "no_text", "output_limit", "bad_json", "shape",
               "connection")
_LABEL = re.compile(r"Gemini \[([a-z_]+|http_\d{3})\]")
ODD_SHAPE = "Gemini [shape] the reply has an unexpected shape"
# A reply that ends for one of these reasons was stopped by Google, not by the model.
BLOCKED_FINISHES = ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "LANGUAGE")
# A 400 that names one of these is about how JSON output was asked for: try the other spelling.
JSON_FIELD_HINTS = ("responsejsonschema", "responsemimetype", "unknown name", "cannot find field")
BAD_KEY_HINTS = ("api_key_invalid", "api key not valid")
CHECK_MODEL = "gemini-3.5-flash-lite"  # the cheapest one in settings.json

# A transport sends one request and returns (HTTP status, the JSON answer) or
# (HTTP status, the JSON answer, the response headers).
Transport = Callable[[str, dict[str, str], dict[str, Any]], tuple[Any, ...]]


def error_kind(text: str) -> str | None:
    """The kind in an error text of this client ("rate_limit", "busy",
    "http_404", ...), also when other words stand before the label. None when
    the text has no such label."""
    found = _LABEL.search(text or "")
    kind = found.group(1) if found else None
    return kind if kind in ERROR_KINDS or (kind or "").startswith("http_") else None


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed: the key header must not be sent again
    to another address. The redirect comes back as an HTTP error instead."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def open_without_redirects(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.build_opener(NoRedirects).open(request, timeout=timeout)


def send_over_https(url: str, headers: dict[str, str],
                    body: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, str]]:
    """The real transport: one POST, no retries, no redirects. An HTTP error
    comes back as its status and JSON body; a timeout or a broken connection
    raises OSError (or http.client.HTTPException). The third value holds the
    Retry-After response header, when there is one."""
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with open_without_redirects(request, timeout=TIMEOUT_SECONDS) as response:
            status, raw, sent_back = response.status, response.read(), getattr(response, "headers", None)
    except urllib.error.HTTPError as err:
        status, raw, sent_back = err.code, err.read(), err.headers
    retry_after = sent_back.get("Retry-After") if sent_back is not None else None
    try:
        answer = json.loads(raw)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):  # for example an HTML error page from a proxy
        answer = {"error": {"message": raw.decode("utf-8", "replace")[:300]}}
    return status, answer, ({"Retry-After": retry_after} if retry_after else {})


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
        raise ModelError(f"Gemini [blocked] the prompt was blocked: {blocked}")
    candidates = answer.get("candidates") or []
    if not candidates:
        raise ModelError("Gemini [no_text] no answer (no candidates in the reply)")
    finish = candidates[0].get("finishReason")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts if not part.get("thought")).strip()
    if text.startswith("```"):  # tolerate ```json ... ``` around the object
        text = text.strip("`").removeprefix("json").strip()
    try:
        data = json.loads(text)
    except ValueError as err:
        if finish == "MAX_TOKENS":
            raise ModelError("Gemini [output_limit] the output limit was reached before the answer was finished "
                             "(max_output_tokens in settings.json)") from err
        if not text and finish in BLOCKED_FINISHES:
            raise ModelError(f"Gemini [blocked] the reply was blocked (finishReason={finish})") from err
        if not text:
            raise ModelError(f"Gemini [no_text] the reply has no text (finishReason={finish})") from err
        raise ModelError(f"Gemini [bad_json] the reply is not valid JSON: {err}") from err
    if not isinstance(data, dict):
        raise ModelError("Gemini [bad_json] the reply is not a JSON object")
    return data


class GeminiClient:
    def __init__(self, settings: Settings, transport: Transport | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self._settings = settings
        self._send = transport or send_over_https  # tests pass a fake here
        self._sleep = sleep  # tests pass one that does not wait
        self.json_form: str | None = None  # "A" or "B", once the server has accepted one
        self.no_thinking: set[tuple[str, str]] = set()  # (model, level) refused, then answered without it
        self.requests = 0  # every HTTP request sent, the fallback ones and the retries included

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any],
                 images: list[tuple[str, bytes]] | None = None) -> ModelReply:
        model = self._settings.models.get(role)
        if not model:
            raise ModelError(f"settings.json has no model for role '{role}'")
        if images:
            # Not built, on purpose: a photo of a receipt is private data, and this client has no
            # request shape for pictures. Name a Claude model for the role in settings.json.
            from jarvis.models import no_pictures
            raise no_pictures(f"the Gemini client (role '{role}')")
        key = os.environ.get(KEY_VARIABLE, "").strip()
        if not key:
            raise ModelError(f"Gemini [key] {NO_KEY}")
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
        """Send the request, at most MAX_REQUESTS_PER_CALL times.

        An HTTP 400 is followed by another try in two cases only, each at
        most once in a call:
        - it points at the thinking setting and one was sent: the same
          request without it. When that works, this model is remembered
          as one that does not take this level, and one line says so on stderr.
        - it points at the JSON fields, spelling A was sent and no spelling
          is known to work yet: the same request with spelling B.

        At most MAX_RETRIES times in a call the same request is sent again:
        - after an HTTP 429, once the time Google asks for has passed
          (RATE_LIMIT_WAIT seconds when it names none; no retry when it asks
          for more than MAX_WAIT seconds);
        - after an HTTP 500, 503 or 504, once BUSY_WAITS seconds have passed;
        - after a timeout, at once, and only one time in a call."""
        headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
        form = self.json_form or "A"
        if (model, thinking) in self.no_thinking:
            thinking = None
        dropped_level = None
        refusals: list[str] = []
        retries, timed_out = 0, False
        problem = ModelError("Gemini [connection] no request was sent")
        for _ in range(MAX_REQUESTS_PER_CALL):
            config = {"maxOutputTokens": max_tokens, **json_settings(form, schema)}
            if thinking:
                config["thinkingConfig"] = {"thinkingLevel": thinking}
            body = {"systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}],
                    "generationConfig": config}
            self.requests += 1
            try:
                status, answer, *more = self._send(API.format(model=model), headers, body)
            except (OSError, http.client.HTTPException, ValueError) as err:  # timeouts, connection problems, a bad address
                if not (isinstance(err, TimeoutError) or isinstance(getattr(err, "reason", None), TimeoutError)):
                    raise ModelError("Gemini [connection] connection to the Gemini API failed: "
                                     + str(err).replace(key, "***")) from None
                problem = ModelError(f"Gemini [timeout] the model {model} took longer than {TIMEOUT_SECONDS} "
                                     "seconds to answer")
                if timed_out or retries >= MAX_RETRIES:
                    raise problem from None
                retries, timed_out = retries + 1, True
                continue
            if status == 200:
                self.json_form = form
                if dropped_level:
                    self.no_thinking.add((model, dropped_level))
                    print(f"Gemini: {model} refused thinking level '{dropped_level}'; going on without it.",
                          file=sys.stderr)
                return answer
            error = answer.get("error") if isinstance(answer, dict) else None
            error = error if isinstance(error, dict) else {}
            message = str(error.get("message") or answer).replace(key, "***")[:MESSAGE_LIMIT]
            said = _http_words(status, error)
            if status in (401, 403) or (status == 400 and _mentions(error, BAD_KEY_HINTS)):
                raise ModelError(f"Gemini [key] {said}: {message}. {NO_KEY[0].upper()}{NO_KEY[1:]}")
            if status == 400:
                refusals.append(message)
                problem = ModelError(f"Gemini [rejected] {said}: " + " / next try: ".join(refusals))
                if thinking and _mentions(error, THINKING_HINTS):
                    thinking, dropped_level = None, thinking
                elif form == "A" and not self.json_form and _mentions(error, JSON_FIELD_HINTS):
                    form = "B"
                else:
                    raise problem
                continue
            wait = None
            if status == 429:
                problem = ModelError(f"Gemini [rate_limit] {said}: {message}")
                wait = _wait_asked(error, more[0] if more else None)
                wait = RATE_LIMIT_WAIT if wait is None else wait
            elif status in BUSY_STATUSES:
                problem = ModelError(f"Gemini [busy] {said}: {message}")
                wait = BUSY_WAITS[min(retries, len(BUSY_WAITS) - 1)]
            else:
                raise ModelError(f"Gemini [http_{status}] {said}: {message}")
            if retries >= MAX_RETRIES or wait > MAX_WAIT:
                raise problem
            retries += 1
            print(f"Gemini: {model} answered HTTP {status}; waiting {wait:g} seconds, then trying again.",
                  file=sys.stderr)
            self._sleep(wait)
        raise problem  # the cap on requests was reached


def _details(error: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    """The entries of `error.details` of one type (google.rpc.<kind>)."""
    details = error.get("details")
    wanted = f"type.googleapis.com/google.rpc.{kind}"
    return [d for d in details if isinstance(d, dict) and d.get("@type") == wanted] if isinstance(details, list) else []


def _http_words(status: int, error: dict[str, Any]) -> str:
    """What stands right after the label of an HTTP error: "HTTP 429
    RESOURCE_EXHAUSTED quota=<quotaId>,...". Only plain names are taken over
    from Google's answer."""
    words = f"HTTP {status}"
    named = error.get("status")
    if isinstance(named, str) and re.fullmatch(r"[A-Z_]+", named):
        words += f" {named}"
    if status == 429:
        quotas = []
        for failure in _details(error, "QuotaFailure"):
            violations = failure.get("violations")
            for violation in violations if isinstance(violations, list) else []:
                quota = violation.get("quotaId") if isinstance(violation, dict) else None
                if isinstance(quota, str) and re.fullmatch(r"[\w.\-]+", quota) and quota not in quotas:
                    quotas.append(quota)
        if quotas:
            words += " quota=" + ",".join(quotas)
    return words


def _wait_asked(error: dict[str, Any], reply_headers: Any) -> float | None:
    """How many seconds Google asks to wait after an HTTP 429: the retryDelay
    of a RetryInfo detail ("17s", "17.5s") or the Retry-After header (seconds),
    the longer one when both are there. None when it names no time."""
    asked = []
    for info in _details(error, "RetryInfo"):
        delay = info.get("retryDelay")
        if isinstance(delay, str) and re.fullmatch(r"\d+(\.\d+)?s", delay.strip()):
            asked.append(float(delay.strip()[:-1]))
    if isinstance(reply_headers, dict):
        for name, value in reply_headers.items():
            if str(name).lower() == "retry-after" and re.fullmatch(r"\d+(\.\d+)?", str(value).strip()):
                asked.append(float(str(value).strip()))
    return max(asked) if asked else None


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
