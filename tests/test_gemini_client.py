"""The Gemini client, tested against a fake transport. No network, no real key."""

import json

import pytest

from jarvis import gemini_client
from jarvis.gemini_client import GeminiClient
from jarvis.settings import Settings
from jarvis.types import ModelError

SCHEMA = {"type": "object", "properties": {"route": {"type": ["string", "null"], "enum": ["quiet", None]}},
          "required": ["route"], "additionalProperties": False}
FAKE_KEY = "fake-key-for-tests"
SETTINGS = Settings(models={"router": "gemini-test-small"}, max_output_tokens={"router": 2000},
                    effort={"router": "low"})
USAGE = {"promptTokenCount": 100, "cachedContentTokenCount": 40, "candidatesTokenCount": 5, "thoughtsTokenCount": 7}


def answer(text='{"route": "quiet"}', finish="STOP", parts=None, usage=USAGE):
    return 200, {"candidates": [{"content": {"parts": parts or [{"text": text}]}, "finishReason": finish}],
                 "usageMetadata": usage}


def refusal(status, message="bad request"):
    return status, {"error": {"code": status, "message": message}}


class FakeTransport:
    """Answers from a list, one entry per request, and keeps what was sent."""

    def __init__(self, *answers):
        self.sent, self._answers = [], list(answers)

    def __call__(self, url, headers, body):
        self.sent.append({"url": url, "headers": headers, "body": body})
        reply = self._answers.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)


def ask(client):
    return client.complete(role="router", system="SYS", user="USR", schema=SCHEMA)


def test_the_request_is_what_the_documentation_describes():
    transport = FakeTransport(answer())
    out = ask(GeminiClient(SETTINGS, transport))
    sent = transport.sent[0]
    assert sent["url"] == "https://generativelanguage.googleapis.com/v1beta/models/gemini-test-small:generateContent"
    assert sent["headers"] == {"x-goog-api-key": FAKE_KEY, "Content-Type": "application/json"}
    assert sent["body"] == {
        "systemInstruction": {"parts": [{"text": "SYS"}]},
        "contents": [{"role": "user", "parts": [{"text": "USR"}]}],
        "generationConfig": {"maxOutputTokens": 2000, "responseMimeType": "application/json",
                             "responseJsonSchema": SCHEMA},  # the schema goes unchanged
    }
    assert "thinking" not in json.dumps(sent["body"]).lower()  # effort is for Claude only
    assert out.data == {"route": "quiet"} and out.model == "gemini-test-small"


def test_usage_counts_the_prompt_once_and_thinking_as_output():
    out = ask(GeminiClient(SETTINGS, FakeTransport(answer())))
    assert (out.input_tokens, out.cached_tokens, out.output_tokens, out.cache_write_tokens) == (100, 40, 12, 0)


def test_a_400_on_the_first_spelling_tries_the_second_once_and_remembers_it():
    transport = FakeTransport(refusal(400, "Unknown name responseJsonSchema"), answer(), answer())
    client = GeminiClient(SETTINGS, transport)
    assert ask(client).data == {"route": "quiet"}
    second = transport.sent[1]["body"]["generationConfig"]
    assert second == {"maxOutputTokens": 2000,
                      "responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": SCHEMA}}}
    assert client.json_form == "B" and client.requests == 2
    ask(client)
    assert client.requests == 3 and "responseFormat" in transport.sent[2]["body"]["generationConfig"]


def test_once_a_spelling_worked_a_later_400_is_not_retried():
    transport = FakeTransport(answer(), refusal(400, "prompt too long"))
    client = GeminiClient(SETTINGS, transport)
    ask(client)
    assert client.json_form == "A"
    with pytest.raises(ModelError, match="prompt too long"):
        ask(client)
    assert client.requests == 2


def test_when_both_spellings_are_refused_the_error_carries_both_reasons():
    client = GeminiClient(SETTINGS, FakeTransport(refusal(400, "first reason"), refusal(400, "second reason")))
    with pytest.raises(ModelError, match="first reason.*second reason"):
        ask(client)
    assert client.json_form is None and client.requests == 2


def test_a_missing_key_is_said_plainly_and_nothing_is_sent(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    transport = FakeTransport()
    with pytest.raises(ModelError, match="GEMINI_API_KEY"):
        ask(GeminiClient(SETTINGS, transport))
    assert transport.sent == []


def test_a_role_without_a_model_is_said_plainly():
    with pytest.raises(ModelError, match="no model for role 'judge'"):
        GeminiClient(SETTINGS, FakeTransport()).complete(role="judge", system="s", user="u", schema=SCHEMA)


def test_thinking_parts_are_skipped_and_text_parts_joined():
    parts = [{"text": "let me think", "thought": True}, {"text": '{"route": '}, {"text": '"quiet"}'}]
    assert ask(GeminiClient(SETTINGS, FakeTransport(answer(parts=parts)))).data == {"route": "quiet"}


def test_a_json_fence_around_the_answer_is_tolerated():
    fenced = '```json\n{"route": "quiet"}\n```'
    assert ask(GeminiClient(SETTINGS, FakeTransport(answer(fenced)))).data == {"route": "quiet"}


@pytest.mark.parametrize("reply, words", [
    ((200, {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": USAGE}), "blocked.*SAFETY"),
    ((200, {"candidates": [], "usageMetadata": USAGE}), "no answer"),
    (answer('{"route": "qui', finish="MAX_TOKENS"), "output limit"),
    (answer("not json at all"), "not valid JSON"),
    (answer("[1, 2]"), "not a JSON object"),
    (answer("", finish="SAFETY"), "no text.*SAFETY"),
])
def test_an_unusable_answer_is_a_model_error_that_still_carries_what_it_cost(reply, words):
    with pytest.raises(ModelError, match=words) as caught:
        ask(GeminiClient(SETTINGS, FakeTransport(reply)))
    used = caught.value.usage
    assert (used.model, used.input_tokens, used.output_tokens) == ("gemini-test-small", 100, 12)


@pytest.mark.parametrize("status, words", [(401, "GEMINI_API_KEY"), (403, "GEMINI_API_KEY"), (429, "rate limit"),
                                           (500, "API error 500"), (503, "API error 503")])
def test_http_errors_become_model_errors_without_a_retry(status, words):
    client = GeminiClient(SETTINGS, FakeTransport(refusal(status, f"the key {FAKE_KEY} is no good")))
    with pytest.raises(ModelError, match=words) as caught:
        ask(client)
    assert client.requests == 1 and FAKE_KEY not in str(caught.value)  # the key is never repeated


@pytest.mark.parametrize("problem", [TimeoutError("timed out"), OSError("no route to host")])
def test_a_timeout_or_a_broken_connection_is_a_model_error(problem):
    with pytest.raises(ModelError, match="connection to the Gemini API failed"):
        ask(GeminiClient(SETTINGS, FakeTransport(problem)))


def test_the_real_transport_posts_json_with_a_60_second_timeout(monkeypatch):
    seen = {}

    class Reply:
        status = 200
        def read(self): return b'{"ok": true}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(request, timeout):
        seen.update(url=request.full_url, method=request.get_method(), timeout=timeout,
                    body=json.loads(request.data), headers=dict(request.header_items()))
        return Reply()

    monkeypatch.setattr(gemini_client.urllib.request, "urlopen", fake_urlopen)
    assert gemini_client.send_over_https("https://example.invalid/x", {"X-Test": "1"}, {"a": 1}) == (200, {"ok": True})
    assert (seen["method"], seen["timeout"], seen["body"]) == ("POST", 60, {"a": 1})
    assert seen["headers"]["X-test"] == "1"


def test_the_real_transport_hands_back_an_http_error_as_status_and_json(monkeypatch):
    import io
    import urllib.error

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error": {"message": "no"}}'))

    monkeypatch.setattr(gemini_client.urllib.request, "urlopen", fake_urlopen)
    assert gemini_client.send_over_https("https://example.invalid/x", {}, {}) == (400, {"error": {"message": "no"}})


def test_the_check_command_says_what_worked(capsys):
    transport = FakeTransport(refusal(400, "unknown field"), answer('{"ok": true}'))
    assert gemini_client.main(["--check", "gemini-test-small"], transport=transport) == 0
    printed = capsys.readouterr().out
    assert "Worked" in printed and "gemini-test-small" in printed and "form B" in printed
    assert "100 in" in printed and "12 out" in printed and "2 requests" in printed and FAKE_KEY not in printed
    assert transport.sent[0]["body"]["generationConfig"]["maxOutputTokens"] > 0


def test_the_check_command_says_what_went_wrong(capsys, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    assert gemini_client.main(["--check"], transport=FakeTransport()) == 1
    assert "Did NOT work" in capsys.readouterr().out
