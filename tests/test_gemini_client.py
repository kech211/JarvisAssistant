"""The Gemini client, tested against a fake transport. No network, no real key."""

import http.client
import json
import urllib.error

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
        # The router's 2000 is raised to 4000: a thinking model spends output tokens before it answers.
        "generationConfig": {"maxOutputTokens": 4000, "responseMimeType": "application/json",
                             "responseJsonSchema": SCHEMA,  # the schema goes unchanged
                             "thinkingConfig": {"thinkingLevel": "low"}},  # the router's effort in settings
    }
    assert out.data == {"route": "quiet"} and out.model == "gemini-test-small"


def test_usage_counts_the_prompt_once_and_thinking_as_output():
    out = ask(GeminiClient(SETTINGS, FakeTransport(answer())))
    assert (out.input_tokens, out.cached_tokens, out.output_tokens, out.cache_write_tokens) == (100, 40, 12, 0)


def test_a_400_on_the_first_spelling_tries_the_second_once_and_remembers_it():
    transport = FakeTransport(refusal(400, "Unknown name responseJsonSchema"), answer(), answer())
    client = GeminiClient(SETTINGS, transport)
    assert ask(client).data == {"route": "quiet"}
    second = transport.sent[1]["body"]["generationConfig"]
    assert second == {"maxOutputTokens": 4000, "thinkingConfig": {"thinkingLevel": "low"},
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
    client = GeminiClient(SETTINGS, FakeTransport(refusal(400, "Cannot find field responseMimeType"),
                                                  refusal(400, "second reason")))
    with pytest.raises(ModelError, match="Cannot find field.*second reason"):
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


@pytest.mark.parametrize("problem", [OSError("no route to host"),
                                     http.client.IncompleteRead(b"half"), http.client.InvalidURL("bad address"),
                                     ValueError("unknown url type")])
def test_a_timeout_or_a_broken_connection_is_a_model_error(problem):
    with pytest.raises(ModelError, match="connection to the Gemini API failed"):
        ask(GeminiClient(SETTINGS, FakeTransport(problem)))


@pytest.mark.parametrize("problem", [TimeoutError("timed out"), urllib.error.URLError(TimeoutError("timed out"))])
def test_a_timeout_says_the_model_took_longer_than_the_limit(problem):
    with pytest.raises(ModelError, match="gemini-test-small took longer than 180 seconds"):
        ask(GeminiClient(SETTINGS, FakeTransport(problem)))


def test_the_key_is_masked_when_the_connection_fails():
    with pytest.raises(ModelError, match="connection to the Gemini API failed") as caught:
        ask(GeminiClient(SETTINGS, FakeTransport(OSError(f"proxy refused header x-goog-api-key: {FAKE_KEY}"))))
    assert FAKE_KEY not in str(caught.value) and "***" in str(caught.value)


def test_the_key_is_masked_when_the_request_is_rejected_with_400():
    client = GeminiClient(SETTINGS, FakeTransport(refusal(400, f"prompt too long (key {FAKE_KEY})")))
    with pytest.raises(ModelError, match="rejected the request") as caught:
        ask(client)
    assert FAKE_KEY not in str(caught.value) and "***" in str(caught.value) and client.requests == 1


@pytest.mark.parametrize("message", ["prompt too long", "Invalid value at 'contents'"])
def test_a_400_that_is_not_about_the_json_fields_is_not_tried_again(message):
    client = GeminiClient(SETTINGS, FakeTransport(refusal(400, message)))
    with pytest.raises(ModelError, match="rejected the request"):
        ask(client)
    assert client.requests == 1 and client.json_form is None


@pytest.mark.parametrize("message", ['Invalid JSON payload received. Unknown name "responseJsonSchema"',
                                     "Cannot find field.", "responseMimeType is not supported here"])
def test_a_400_about_the_json_fields_tries_the_second_spelling(message):
    client = GeminiClient(SETTINGS, FakeTransport(refusal(400, message), answer()))
    assert ask(client).data == {"route": "quiet"} and client.requests == 2 and client.json_form == "B"


@pytest.mark.parametrize("error", [
    {"code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT"},
    {"code": 400, "message": "bad", "details": [{"reason": "API_KEY_INVALID"}]},
])
def test_a_400_for_a_key_that_is_not_valid_is_the_key_error_and_is_not_tried_again(error):
    client = GeminiClient(SETTINGS, FakeTransport((400, {"error": error})))
    with pytest.raises(ModelError, match="GEMINI_API_KEY in the environment"):
        ask(client)
    assert client.requests == 1


@pytest.mark.parametrize("reply", [
    (200, {"candidates": ["not a dict"], "usageMetadata": USAGE}),
    (200, {"candidates": [{"content": {"parts": ["not a dict"]}}], "usageMetadata": USAGE}),
    (200, {"candidates": [{"content": {"parts": [{"text": None}]}}], "usageMetadata": USAGE}),
    (200, {"candidates": [{"content": "not a dict"}], "usageMetadata": USAGE}),
])
def test_an_answer_of_an_odd_shape_is_a_model_error_that_carries_what_it_cost(reply):
    with pytest.raises(ModelError, match="Gemini's reply has an unexpected shape") as caught:
        ask(GeminiClient(SETTINGS, FakeTransport(reply)))
    assert (caught.value.usage.input_tokens, caught.value.usage.output_tokens) == (100, 12)


@pytest.mark.parametrize("reply", [(200, ["a list"]), (200, {"candidates": [{}], "usageMetadata": "odd"}),
                                   (200, {"candidates": 7, "usageMetadata": {"promptTokenCount": "many"}})])
def test_an_answer_with_odd_usage_is_still_a_model_error(reply):
    with pytest.raises(ModelError):
        ask(GeminiClient(SETTINGS, FakeTransport(reply)))


def thinking_sent(transport):
    """The thinkingConfig of every request sent (None where there was none)."""
    return [sent["body"]["generationConfig"].get("thinkingConfig") for sent in transport.sent]


@pytest.mark.parametrize("effort, level", [("low", "low"), ("medium", "medium"), ("high", "high"),
                                           ("xhigh", "high"), ("max", "high")])
def test_the_thinking_level_comes_from_the_effort_of_the_role(effort, level):
    transport = FakeTransport(answer())
    ask(GeminiClient(Settings(models={"router": "gemini-test-small"}, effort={"router": effort}), transport))
    assert thinking_sent(transport) == [{"thinkingLevel": level}]


@pytest.mark.parametrize("effort", [{}, {"assistant": "low"}, {"router": "minimal"}, {"router": ""}])
def test_a_role_without_a_known_effort_sends_no_thinking_setting(effort):
    transport = FakeTransport(answer())
    ask(GeminiClient(Settings(models={"router": "gemini-test-small"}, effort=effort), transport))
    assert "thinking" not in json.dumps(transport.sent[0]["body"]).lower()


@pytest.mark.parametrize("message", ['Unknown name "thinkingConfig" at \'generation_config\': Cannot find field.',
                                     "Invalid value at thinkingLevel", "Thinking level low is not supported"])
def test_a_400_about_thinking_is_tried_once_without_it_and_remembered_for_the_model(message):
    transport = FakeTransport(refusal(400, message), answer(), answer())
    client = GeminiClient(SETTINGS, transport)
    assert ask(client).data == {"route": "quiet"}
    assert thinking_sent(transport) == [{"thinkingLevel": "low"}, None]
    assert client.requests == 2 and client.json_form == "A"  # same JSON spelling: this was not about JSON
    assert client.no_thinking == {("gemini-test-small", "low")}
    ask(client)
    assert client.requests == 3 and thinking_sent(transport)[2] is None


def test_only_the_model_that_refused_thinking_goes_without_it():
    settings = Settings(models={"router": "gemini-test-small", "assistant": "gemini-test-big"},
                        effort={"router": "low", "assistant": "medium"})
    transport = FakeTransport(refusal(400, "thinkingLevel is not supported"), answer(), answer())
    client = GeminiClient(settings, transport)
    ask(client)
    client.complete(role="assistant", system="SYS", user="USR", schema=SCHEMA)
    assert thinking_sent(transport) == [{"thinkingLevel": "low"}, None, {"thinkingLevel": "medium"}]


def test_a_refused_level_does_not_drop_the_other_levels_of_that_model(capsys):
    settings = Settings(models={"router": "gemini-test-small", "assistant": "gemini-test-small"},
                        effort={"router": "low", "assistant": "medium"})
    transport = FakeTransport(refusal(400, "Thinking level medium is not supported"), answer(), answer(), answer())
    client = GeminiClient(settings, transport)
    for role in ("assistant", "router", "assistant"):
        client.complete(role=role, system="SYS", user="USR", schema=SCHEMA)
    assert thinking_sent(transport) == [{"thinkingLevel": "medium"}, None, {"thinkingLevel": "low"}, None]
    assert client.no_thinking == {("gemini-test-small", "medium")}
    printed = capsys.readouterr()
    assert printed.out == "" and len(printed.err.splitlines()) == 1  # said once, when it is dropped
    assert "gemini-test-small" in printed.err and "medium" in printed.err
    assert "SYS" not in printed.err and "USR" not in printed.err


@pytest.mark.parametrize("message", ["THINKINGCONFIG is wrong", "Invalid thinking_config",
                                     "thinking_level is not supported"])
def test_every_spelling_of_the_thinking_setting_is_recognised(message):
    transport = FakeTransport(refusal(400, message), answer())
    ask(GeminiClient(SETTINGS, transport))
    assert thinking_sent(transport) == [{"thinkingLevel": "low"}, None]


def test_a_400_that_only_says_thinking_keeps_the_setting(capsys):
    client = GeminiClient(SETTINGS, FakeTransport(refusal(400, "the model was still thinking")))
    with pytest.raises(ModelError, match="rejected the request"):
        ask(client)
    assert client.requests == 1 and client.no_thinking == set() and capsys.readouterr().err == ""


def test_a_400_about_thinking_when_none_was_sent_is_not_tried_again():
    client = GeminiClient(Settings(models={"router": "gemini-test-small"}), FakeTransport(refusal(400, "thinkingConfig failed")))
    with pytest.raises(ModelError, match="rejected the request"):
        ask(client)
    assert client.requests == 1


def test_when_the_try_without_thinking_fails_too_nothing_is_remembered():
    transport = FakeTransport(refusal(400, "thinkingConfig is wrong"), refusal(400, "prompt too long"))
    client = GeminiClient(SETTINGS, transport)
    with pytest.raises(ModelError, match="thinkingConfig is wrong.*prompt too long"):
        ask(client)
    assert client.requests == 2 and client.no_thinking == set()


@pytest.mark.parametrize("first, second, sent_second", [
    ("thinkingLevel is not supported", 'Unknown name "responseJsonSchema"', ("responseJsonSchema", None)),
    ('Unknown name "responseJsonSchema"', "thinkingLevel is not supported", ("responseFormat", {"thinkingLevel": "low"})),
])
def test_both_fallbacks_in_one_call_make_three_requests(first, second, sent_second):
    transport = FakeTransport(refusal(400, first), refusal(400, second), answer())
    client = GeminiClient(SETTINGS, transport)
    assert ask(client).data == {"route": "quiet"}
    assert client.requests == 3 and client.json_form == "B" and client.no_thinking == {("gemini-test-small", "low")}
    middle = transport.sent[1]["body"]["generationConfig"]
    assert sent_second[0] in middle and middle.get("thinkingConfig") == sent_second[1]
    last = transport.sent[2]["body"]["generationConfig"]
    assert "responseFormat" in last and "thinkingConfig" not in last


def test_a_server_that_refuses_everything_gets_at_most_three_requests():
    stubborn = [refusal(400, 'Unknown name "responseJsonSchema" near thinkingConfig')] * 6
    client = GeminiClient(SETTINGS, FakeTransport(*stubborn))
    with pytest.raises(ModelError, match="rejected the request"):
        ask(client)
    assert client.requests == 3 and client.json_form is None and client.no_thinking == set()


def test_a_role_with_a_big_output_limit_keeps_it():
    settings = Settings(models={"router": "gemini-test-small"}, max_output_tokens={"router": 8000})
    transport = FakeTransport(answer())
    ask(GeminiClient(settings, transport))
    assert transport.sent[0]["body"]["generationConfig"]["maxOutputTokens"] == 8000


def test_the_real_transport_posts_json_with_a_180_second_timeout(monkeypatch):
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

    monkeypatch.setattr(gemini_client, "open_without_redirects", fake_urlopen)
    assert gemini_client.send_over_https("https://example.invalid/x", {"X-Test": "1"}, {"a": 1}) == (200, {"ok": True})
    assert (seen["method"], seen["timeout"], seen["body"]) == ("POST", 180, {"a": 1})
    assert gemini_client.TIMEOUT_SECONDS == 180
    assert seen["headers"]["X-test"] == "1"


def test_the_real_transport_hands_back_an_http_error_as_status_and_json(monkeypatch):
    import io
    import urllib.error

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error": {"message": "no"}}'))

    monkeypatch.setattr(gemini_client, "open_without_redirects", fake_urlopen)
    assert gemini_client.send_over_https("https://example.invalid/x", {}, {}) == (400, {"error": {"message": "no"}})


def test_the_real_transport_does_not_follow_a_redirect(monkeypatch):
    """A redirect would send the key header to another address. Checked on a web server on this machine."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.headers.get("x-goog-api-key")))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(302)  # urllib would follow this one, key header and all
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
        do_GET = do_POST

        def log_message(self, *args):
            pass

    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, _ = gemini_client.send_over_https(f"http://127.0.0.1:{server.server_port}/start",
                                                  {"x-goog-api-key": FAKE_KEY}, {"a": 1})
    finally:
        server.shutdown()
        server.server_close()
    assert status == 302 and seen == [("/start", FAKE_KEY)]


def test_the_check_command_says_what_worked(capsys):
    transport = FakeTransport(refusal(400, 'Unknown name "responseJsonSchema"'), answer('{"ok": true}'))
    assert gemini_client.main(["--check", "gemini-test-small"], transport=transport) == 0
    printed = capsys.readouterr().out
    assert "Worked" in printed and "gemini-test-small" in printed and "form B" in printed
    assert "100 in" in printed and "12 out" in printed and "2 requests" in printed and FAKE_KEY not in printed
    assert transport.sent[0]["body"]["generationConfig"]["maxOutputTokens"] > 0
    # A tiny check must not wait for a model that thinks hard by default.
    assert [s["body"]["generationConfig"]["thinkingConfig"] for s in transport.sent] == [{"thinkingLevel": "low"}] * 2


def test_the_check_command_says_what_went_wrong(capsys, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    assert gemini_client.main(["--check"], transport=FakeTransport()) == 1
    assert "Did NOT work" in capsys.readouterr().out
