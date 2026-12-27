"""The real client, tested against a fake SDK object. No network, no key."""

from types import SimpleNamespace

import anthropic
import httpx2 as httpx
import pytest

from jarvis.anthropic_client import AnthropicClient
from jarvis.settings import load_settings
from jarvis.types import ModelError
from tests.conftest import TEST_SETTINGS, write_settings

SCHEMA = {"type": "object", "properties": {"route": {"type": "string"}}, "required": ["route"],
          "additionalProperties": False}


class FakeSDK:
    def __init__(self, response=None, error=None):
        self.sent, self._response, self._error = [], response, error
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.sent.append(kwargs)
        if self._error:
            raise self._error
        return self._response


def response(text='{"route": "quiet"}', stop="end_turn", blocks=None):
    usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=90, cache_creation_input_tokens=0)
    content = blocks or [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(stop_reason=stop, content=content, usage=usage, model="model-the-api-reports")


@pytest.fixture
def client(tmp_path):
    """A client on the test settings file, so the real settings.json can change freely."""
    settings = load_settings(write_settings(tmp_path))
    return lambda sdk: AnthropicClient(settings, sdk=sdk, sleep=lambda seconds: None)  # no test waits for a retry


def test_request_shape_follows_the_current_api(client):
    sdk = FakeSDK(response())
    out = client(sdk).complete(role="router", system="SYS", user="USR", schema=SCHEMA)
    sent = sdk.sent[0]
    assert sent["model"] == TEST_SETTINGS["models"]["router"] and sent["max_tokens"] == 2000
    assert sent["system"] == [{"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}]
    assert sent["messages"] == [{"role": "user", "content": "USR"}]
    assert sent["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}, "effort": "low"}
    assert sent["max_tokens"] > 0
    for banned in ("temperature", "top_p", "thinking", "budget_tokens"):
        assert banned not in sent
    assert out.data == {"route": "quiet"} and out.model == "model-the-api-reports"
    assert (out.input_tokens, out.output_tokens, out.cached_tokens) == (100, 5, 90)


def test_cache_writes_are_reported_too(client):
    answer = response()
    answer.usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0,
                                   cache_creation_input_tokens=700)
    out = client(FakeSDK(answer)).complete(role="router", system="SYS", user="USR", schema=SCHEMA)
    assert (out.input_tokens, out.cached_tokens, out.cache_write_tokens) == (710, 0, 700)


@pytest.mark.parametrize("ttl, block", [
    (None, {"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}),  # left out: as before
    ("5m", {"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}),
    ("1h", {"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral", "ttl": "1h"}}),
    ("off", {"type": "text", "text": "SYS"}),
])
def test_cache_lifetime_comes_from_settings_per_role(tmp_path, ttl, block):
    settings = load_settings(write_settings(tmp_path))
    if ttl:
        settings.cache_ttl["router"] = ttl
    sdk = FakeSDK(response())
    c = AnthropicClient(settings, sdk=sdk)
    c.complete(role="router", system="SYS", user="USR", schema=SCHEMA)
    c.complete(role="assistant", system="SYS", user="USR", schema=SCHEMA)
    assert sdk.sent[0]["system"] == [block]
    assert sdk.sent[1]["system"][0]["cache_control"] == {"type": "ephemeral"}  # another role keeps the default


def test_an_unusable_answer_carries_what_it_cost(client):
    with pytest.raises(ModelError) as caught:
        client(FakeSDK(response(stop="max_tokens"))).complete(role="router", system="s", user="u", schema=SCHEMA)
    used = caught.value.usage
    assert (used.model, used.input_tokens, used.output_tokens, used.cached_tokens) == ("model-the-api-reports", 100, 5, 90)


def test_model_and_effort_come_from_settings_per_role(client):
    sdk = FakeSDK(response())
    c = client(sdk)
    c.complete(role="assistant", system="s", user="u", schema=SCHEMA)
    c.complete(role="judge", system="s", user="u", schema=SCHEMA)
    assert sdk.sent[0]["model"] == "test-big-model" and sdk.sent[0]["output_config"]["effort"] == "medium"
    assert sdk.sent[1]["model"] == "test-judge-model" and "effort" not in sdk.sent[1]["output_config"]
    assert sdk.sent[1]["max_tokens"] > 0  # a role without a ceiling in the file gets the default


@pytest.mark.parametrize("stop", ["max_tokens", "refusal", "schema_enforcement_failed", "tool_use", None])
def test_any_stop_reason_but_end_turn_is_an_error(client, stop):
    with pytest.raises(ModelError, match="stop_reason"):
        client(FakeSDK(response(stop=stop))).complete(role="router", system="s", user="u", schema=SCHEMA)


@pytest.mark.parametrize("text", ["not json", "[1, 2]", ""])
def test_unusable_text_is_an_error(client, text):
    with pytest.raises(ModelError):
        client(FakeSDK(response(text=text))).complete(role="router", system="s", user="u", schema=SCHEMA)


def test_no_text_block_is_an_error(client):
    with pytest.raises(ModelError):
        client(FakeSDK(response(blocks=[SimpleNamespace(type="thinking", thinking="")]))).complete(
            role="router", system="s", user="u", schema=SCHEMA)


def _status_error(cls, code):
    req = httpx.Request("POST", "https://example.invalid/v1/messages")
    return cls("nope", response=httpx.Response(code, request=req), body=None)


@pytest.mark.parametrize("error, hint", [
    (_status_error(anthropic.AuthenticationError, 401), "ANTHROPIC_API_KEY"),
    (_status_error(anthropic.RateLimitError, 429), "rate"),
    (_status_error(anthropic.BadRequestError, 400), "request"),
    (_status_error(anthropic.InternalServerError, 500), "500"),
    (anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid")), "connection"),
])
def test_sdk_errors_become_model_errors(client, error, hint):
    with pytest.raises(ModelError, match=hint):
        client(FakeSDK(error=error)).complete(role="router", system="s", user="u", schema=SCHEMA)


class Flaky:
    """A fake SDK that gives its answers in order; an exception in the list is raised."""

    def __init__(self, *answers):
        self.sent, self._answers = [], list(answers)
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.sent.append(kwargs)
        answer = self._answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _timeout():
    return anthropic.APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))


def test_every_request_carries_the_timeout_from_settings(client):
    sdk = FakeSDK(response())
    client(sdk).complete(role="router", system="s", user="u", schema=SCHEMA)
    assert sdk.sent[0]["timeout"] == 240


def test_the_sdk_client_is_built_with_its_own_retries_off_and_our_timeout(tmp_path, monkeypatch):
    made = []
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: made.append(kwargs) or FakeSDK(response()))
    AnthropicClient(load_settings(write_settings(tmp_path))).complete(role="router", system="s", user="u", schema=SCHEMA)
    assert made == [{"max_retries": 0, "timeout": 240.0}]


@pytest.mark.parametrize("error", [
    _status_error(anthropic.RateLimitError, 429), _status_error(anthropic.InternalServerError, 500),
    _status_error(anthropic.InternalServerError, 529),
    anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid")),
])
def test_passing_trouble_is_tried_again_and_the_reply_says_so(client, error):
    sdk = Flaky(error, error, response())
    out = client(sdk).complete(role="router", system="s", user="u", schema=SCHEMA)
    assert len(sdk.sent) == 3 and out.attempts == 3 and out.data == {"route": "quiet"}
    assert sdk.sent[0] == sdk.sent[1] == sdk.sent[2]  # the very same request
    assert out.timed_out_attempts == 0


def test_the_wait_the_api_asks_for_is_read_from_the_real_error(tmp_path):
    from jarvis.anthropic_client import asked_wait

    req = httpx.Request("POST", "https://example.invalid/v1/messages")
    busy = anthropic.RateLimitError("nope", response=httpx.Response(429, request=req, headers={"retry-after": "7"}),
                                    body=None)
    assert asked_wait(busy) == 7.0
    assert asked_wait(_status_error(anthropic.RateLimitError, 429)) is None  # no such header
    assert asked_wait(anthropic.APIConnectionError(request=req)) is None  # no response at all
    waits = []
    c = AnthropicClient(load_settings(write_settings(tmp_path)), sdk=Flaky(busy, response()), sleep=waits.append)
    assert c.complete(role="router", system="s", user="u", schema=SCHEMA).attempts == 2 and waits == [7.0]


@pytest.mark.parametrize("error", [
    _status_error(anthropic.AuthenticationError, 401), _status_error(anthropic.PermissionDeniedError, 403),
    _status_error(anthropic.BadRequestError, 400), _status_error(anthropic.NotFoundError, 404),
])
def test_a_refusal_is_never_tried_again(client, error):
    sdk = Flaky(error, response())
    with pytest.raises(ModelError) as caught:
        client(sdk).complete(role="router", system="s", user="u", schema=SCHEMA)
    assert len(sdk.sent) == 1 and caught.value.attempts == 1 and caught.value.maybe_billed is False


def test_a_timeout_is_never_tried_again_is_said_plainly_and_may_have_been_billed(client):
    sdk = Flaky(_timeout(), response())
    with pytest.raises(ModelError, match="the model did not answer within 240 seconds") as caught:
        client(sdk).complete(role="router", system="s", user="u", schema=SCHEMA)
    assert len(sdk.sent) == 1 and caught.value.attempts == 1  # the same long answer would time out again
    assert caught.value.maybe_billed is True and caught.value.timed_out_attempts == 1


def test_the_real_sdk_accepts_how_jarvis_builds_it_and_how_jarvis_calls_it(tmp_path):
    """Every other test here hands Jarvis a fake SDK object, which takes any
    keyword. This one builds the real `anthropic.Anthropic` the way
    new_sdk() does (its own retries off, our timeout) and sends one real
    `messages.create(..., timeout=...)` through it, for a model call and
    for the web search step. Nothing leaves the machine: the HTTP layer is
    a pretend one. A keyword the installed SDK does not know fails here.

    NOT RUN where this was written: the `anthropic` package is not
    installed there. If it fails on its first run, check the line that
    reads the timeout off the request first (it depends on the HTTP library)."""
    import json

    seen = []

    def api(request):
        seen.append(request)
        return httpx.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant", "model": "model-the-api-reports",
            "content": [{"type": "text", "text": '{"route": "quiet"}'}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5}})

    settings = load_settings(write_settings(tmp_path))
    limit = settings.api["timeout_seconds"]
    sdk = anthropic.Anthropic(api_key="x", max_retries=0, timeout=float(limit),
                              http_client=httpx.Client(transport=httpx.MockTransport(api)))
    out = AnthropicClient(settings, sdk=sdk).complete(role="router", system="SYS", user="USR", schema=SCHEMA)
    assert out.data == {"route": "quiet"} and out.model == "model-the-api-reports"
    assert (out.input_tokens, out.output_tokens, out.attempts, out.timed_out_attempts) == (10, 5, 1, 0)
    assert len(seen) == 1 and seen[0].url.path.endswith("/v1/messages")
    body = json.loads(seen[0].content)
    assert body["model"] == TEST_SETTINGS["models"]["router"] and body["max_tokens"] == 2000
    assert body["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}, "effort": "low"}
    assert body["system"] == [{"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}]
    assert "timeout" not in body  # the time limit is for the HTTP request; it is not a field of the API
    assert seen[0].extensions["timeout"]["read"] == limit  # and it reached the HTTP request

    # The web search step goes through the same door, with its tool.
    from jarvis.websearch import AnthropicWebSearcher
    assert AnthropicWebSearcher(settings, sdk=sdk).search("harga lem kayu") == []  # the pretend answer has no results
    body = json.loads(seen[1].content)
    assert body["tools"][0]["name"] == "web_search" and body["messages"] == [{"role": "user", "content": "harga lem kayu"}]
    assert seen[1].extensions["timeout"]["read"] == limit


def test_the_real_sdk_errors_are_told_apart_by_name():
    from jarvis.anthropic_client import kind_of
    assert kind_of(_timeout()) == "timeout"  # asked before "connection": a timeout is a kind of connection error
    assert kind_of(anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))) == "connection"
    assert kind_of(_status_error(anthropic.RateLimitError, 429)) == "rate_limit"
    assert kind_of(_status_error(anthropic.InternalServerError, 529)) == "server"
    assert kind_of(_status_error(anthropic.AuthenticationError, 401)) == "auth"
    assert kind_of(_status_error(anthropic.BadRequestError, 400)) == "bad_request"
    assert kind_of(_status_error(anthropic.PermissionDeniedError, 403)) == "status"


def test_unknown_role_is_an_error(client):
    with pytest.raises(ModelError, match="settings"):
        client(FakeSDK(response())).complete(role="poet", system="s", user="u", schema=SCHEMA)


def test_no_key_lives_in_the_client_module():
    import inspect
    import jarvis.anthropic_client as mod
    source = inspect.getsource(mod)
    assert "api_key=" not in source and "sk-ant" not in source
