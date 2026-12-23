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
    return lambda sdk: AnthropicClient(settings, sdk=sdk)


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


def test_unknown_role_is_an_error(client):
    with pytest.raises(ModelError, match="settings"):
        client(FakeSDK(response())).complete(role="poet", system="s", user="u", schema=SCHEMA)


def test_no_key_lives_in_the_client_module():
    import inspect
    import jarvis.anthropic_client as mod
    source = inspect.getsource(mod)
    assert "api_key=" not in source and "sk-ant" not in source
