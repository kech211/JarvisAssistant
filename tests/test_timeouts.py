"""One slow or failing model request must not block the worker for long,
and must leave nothing half-saved.

The `anthropic` package is not needed here: the client tells the kinds of
failure apart by the names of the SDK's exception classes, so stand-in
classes with the same names and the same family tree are enough.
"""

import json
import sys
from types import SimpleNamespace

import pytest

from jarvis import anthropic_client, reply_policy
from jarvis.anthropic_client import AnthropicClient, create_message, kind_of, send
from jarvis.models import ScriptedClient
from jarvis.settings import DEFAULT_API, Settings, load_settings
from jarvis.types import ModelError, ModelReply
from jarvis.websearch import AnthropicWebSearcher
from tests.conftest import ask, make, make_example, msg, new_task, reply


# --- stand-ins for the SDK's exception classes (same names, same parents) ---
class AnthropicError(Exception):
    pass


class APIError(AnthropicError):
    message = "nope"


class APIStatusError(APIError):
    status_code = 418

    def __init__(self, status_code=None, retry_after=None):
        super().__init__("nope")
        self.status_code = status_code or type(self).status_code
        # The real error carries the HTTP response; "retry-after" is how the API says how long to wait.
        self.response = SimpleNamespace(headers={} if retry_after is None else {"retry-after": retry_after})


class APIConnectionError(APIError):
    pass


class APITimeoutError(APIConnectionError):
    pass


class AuthenticationError(APIStatusError):
    status_code = 401


class PermissionDeniedError(APIStatusError):
    status_code = 403


class BadRequestError(APIStatusError):
    status_code = 400


class RateLimitError(APIStatusError):
    status_code = 429


class InternalServerError(APIStatusError):
    status_code = 500


class Clock:
    """A pretend clock: time passes only when something says so."""

    def __init__(self):
        self.now, self.waits = 1000.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


class Sdk:
    """A pretend SDK client. Each entry is an answer or an exception to
    raise. A timeout takes as long as the request allowed; anything else
    takes one second."""

    def __init__(self, *answers, clock=None):
        self.answers, self.sent, self.clock = list(answers), [], clock
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **request):
        self.sent.append(request)
        answer = self.answers.pop(0)
        if self.clock is not None:
            self.clock.now += request["timeout"] if isinstance(answer, APITimeoutError) else 1.0
        if isinstance(answer, BaseException):
            raise answer
        return answer


def answer(data, stop="end_turn"):
    usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    return SimpleNamespace(stop_reason=stop, usage=usage, model="model-the-api-reports",
                           content=[SimpleNamespace(type="text", text=json.dumps(data))])


API = dict(DEFAULT_API)


def sending(*answers, api=None):
    clock = Clock()
    sdk = Sdk(*answers, clock=clock)
    return sdk, clock, lambda: send(sdk, api or API, sleep=clock.sleep, clock=clock, model="m")


# --- settings ---------------------------------------------------------------
def test_the_api_limits_have_defaults_and_can_be_set_in_the_settings_file(tmp_path):
    assert load_settings(tmp_path).api == {"timeout_seconds": 240, "max_attempts": 3, "retry_wait_seconds": 2,
                                           "total_seconds": 500}
    assert Settings().api == load_settings(tmp_path).api
    (tmp_path / "settings.json").write_text('{"api": {"timeout_seconds": 30}}')
    assert load_settings(tmp_path).api == {"timeout_seconds": 30, "max_attempts": 3, "retry_wait_seconds": 2,
                                           "total_seconds": 500}


@pytest.mark.parametrize("block", ['{"timeout_seconds": 0}', '{"max_attempts": 0}', '{"max_attempts": 1.5}',
                                   '{"retry_wait_seconds": -1}', '{"total_seconds": "long"}', '{"timeout_seconds": true}'])
def test_a_wrong_api_limit_is_said_plainly(tmp_path, block):
    (tmp_path / "settings.json").write_text('{"api": %s}' % block)
    with pytest.raises(ValueError, match="settings.json: api"):
        load_settings(tmp_path)


def test_the_shipped_settings_file_names_the_api_limits():
    from tests.conftest import REPO
    assert json.loads((REPO / "settings.json").read_text())["api"] == DEFAULT_API
    # One request that runs to its time limit fits in the whole call. (A timeout is never tried again.)
    assert DEFAULT_API["timeout_seconds"] < DEFAULT_API["total_seconds"]


# --- which failures are worth another try -----------------------------------
@pytest.mark.parametrize("error, kind, again", [
    (APITimeoutError(), "timeout", False),  # never: the same long answer would time out again, and may be billed twice
    (TimeoutError(), "timeout", False),
    (APIConnectionError(), "connection", True),
    (RateLimitError(), "rate_limit", True),
    (InternalServerError(), "server", True),
    (InternalServerError(529), "server", True),  # "overloaded"
    (APIStatusError(503), "server", True),
    (APIStatusError(429), "rate_limit", True),
    (AuthenticationError(), "auth", False),
    (PermissionDeniedError(), "status", False),
    (BadRequestError(), "bad_request", False),
    (APIStatusError(404), "status", False),
    (AnthropicError("odd"), "other", False),
    (TypeError("Could not resolve authentication method"), "auth", False),
    (TypeError("unsupported operand"), None, False),  # a bug: not ours to name
    (RuntimeError("boom"), None, False),
])
def test_failures_are_told_apart_by_class_name_without_the_sdk(error, kind, again):
    assert kind_of(error) == kind
    assert (kind in anthropic_client.TRY_AGAIN) == again


@pytest.mark.parametrize("error", [APITimeoutError(), TimeoutError()])
def test_a_timeout_is_never_tried_again(error):
    sdk, clock, go = sending(error, "never reached")
    with pytest.raises(ModelError, match="the model did not answer within 240 seconds") as caught:
        go()
    assert len(sdk.sent) == 1 and clock.waits == [] and sdk.sent[0]["timeout"] == 240
    problem = caught.value
    assert (problem.attempts, problem.timed_out_attempts, problem.maybe_billed) == (1, 1, True)
    assert problem.seconds == (240.0 if isinstance(error, APITimeoutError) else 1.0)


@pytest.mark.parametrize("error", [APIConnectionError(), RateLimitError(), InternalServerError(), InternalServerError(529)])
def test_passing_trouble_is_tried_again_after_2_and_then_4_seconds(error):
    sdk, clock, go = sending(error, error, "the answer")
    sent = go()
    assert (sent.response, sent.attempts, sent.timed_out_attempts) == ("the answer", 3, 0)
    assert clock.waits == [2, 4] and sent.seconds == 1 + 2 + 1 + 4 + 1
    assert [r["timeout"] for r in sdk.sent] == [240, 240, 240]  # every request carries the timeout
    assert sdk.sent[0] == sdk.sent[2] and sdk.sent[0]["model"] == "m"  # the very same request


@pytest.mark.parametrize("error", [APIConnectionError(), RateLimitError(), InternalServerError(), InternalServerError(529)])
def test_passing_trouble_is_tried_at_most_max_attempts_times(error):
    sdk, clock, go = sending(error, error, error, "never reached")
    with pytest.raises(ModelError) as caught:
        go()
    assert len(sdk.sent) == 3 and clock.waits == [2, 4]
    problem = caught.value
    assert (problem.attempts, problem.seconds, problem.maybe_billed, problem.timed_out_attempts) == (3, 9.0, False, 0)


def test_a_timeout_after_another_failure_ends_the_call_and_is_counted():
    sdk, clock, go = sending(InternalServerError(), APITimeoutError(), "never reached")
    with pytest.raises(ModelError, match="did not answer within 240 seconds") as caught:
        go()
    problem = caught.value
    assert len(sdk.sent) == 2 and clock.waits == [2]
    assert (problem.attempts, problem.timed_out_attempts, problem.maybe_billed, problem.seconds) == (2, 1, True, 243.0)


@pytest.mark.parametrize("error, words", [
    (AuthenticationError(), "ANTHROPIC_API_KEY"), (BadRequestError(), "rejected the request"),
    (PermissionDeniedError(), "API error 403"), (APIStatusError(404), "API error 404"),
    (AnthropicError("odd"), "could not call the API"),
])
def test_a_refusal_is_never_tried_again(error, words):
    sdk, clock, go = sending(error, "never reached")
    with pytest.raises(ModelError, match=words) as caught:
        go()
    assert len(sdk.sent) == 1 and clock.waits == []
    assert (caught.value.attempts, caught.value.maybe_billed, caught.value.timed_out_attempts) == (1, False, 0)


@pytest.mark.parametrize("error, words", [(RateLimitError(), "rate limit"), (InternalServerError(), "API error 500"),
                                          (APIConnectionError("line down"), "connection to the API failed")])
def test_the_plain_sentences_are_kept(error, words):
    with pytest.raises(ModelError, match=words):
        sending(error, error, error)[2]()


# --- how long it waits ------------------------------------------------------
@pytest.mark.parametrize("header, waits", [
    ("7", [7.0, 7.0]),  # the API says how long: that is what is waited, each time
    ("0.5", [0.5, 0.5]),
    ("120", [30, 30]),  # never longer than 30 seconds
    ("soon", [2, 4]),  # not a number of seconds: our own waits
    ("-3", [2, 4]), ("nan", [2, 4]), ("inf", [2, 4]),
    (None, [2, 4]),
])
def test_the_wait_the_api_asks_for_is_honoured_up_to_30_seconds(header, waits):
    error = RateLimitError(retry_after=header)
    sdk, clock, go = sending(error, error, "the answer")
    assert go().attempts == 3 and clock.waits == waits


def test_a_busy_server_may_ask_for_a_wait_too_and_an_error_without_a_response_is_fine():
    sdk, clock, go = sending(InternalServerError(529, retry_after="9"), APIConnectionError(), "the answer")
    assert go().attempts == 3 and clock.waits == [9.0, 4]


def test_our_own_wait_is_capped_at_30_seconds_as_well():
    api = {"timeout_seconds": 240, "max_attempts": 4, "retry_wait_seconds": 20, "total_seconds": 500}
    error = InternalServerError()
    sdk, clock, go = sending(error, error, error, "the answer", api=api)
    assert go().attempts == 4 and clock.waits == [20, 30, 30]


def test_the_whole_call_never_runs_past_total_seconds():
    # 60 allowed in all. A wait that would reach the end is not started: it is not tried again.
    api = {"timeout_seconds": 40, "max_attempts": 5, "retry_wait_seconds": 20, "total_seconds": 60}
    error = APIConnectionError()
    sdk, clock, go = sending(error, error, error, "never reached", api=api)
    with pytest.raises(ModelError) as caught:
        go()
    assert clock.waits == [20, 30] and caught.value.attempts == 3 and caught.value.seconds == 53.0
    assert [r["timeout"] for r in sdk.sent] == [40, 39, 8]  # a later try only gets the time that is left
    # The same for a wait the API asked for.
    sdk, clock, go = sending(RateLimitError(retry_after="25"), "never reached", api={**api, "total_seconds": 20})
    with pytest.raises(ModelError, match="rate limit"):
        go()
    assert len(sdk.sent) == 1 and clock.waits == []
    # A request that runs into the end of the whole call counts as timed out, and may have been billed.
    sdk, clock, go = sending(error, APITimeoutError(), api={**api, "retry_wait_seconds": 30})
    with pytest.raises(ModelError, match="did not answer within 29 seconds") as caught:
        go()
    assert caught.value.seconds == 60 and (caught.value.timed_out_attempts, caught.value.maybe_billed) == (1, True)


def test_one_attempt_means_no_second_try():
    sdk, clock, go = sending(InternalServerError(), "never reached", api={**API, "max_attempts": 1})
    with pytest.raises(ModelError):
        go()
    assert len(sdk.sent) == 1


def test_a_bug_is_not_dressed_up_as_a_model_error():
    with pytest.raises(RuntimeError):
        sending(RuntimeError("boom"))[2]()


def test_create_message_still_returns_the_response_and_uses_the_default_limits():
    sdk = Sdk("the answer")
    assert create_message(sdk, model="m") == "the answer"
    assert sdk.sent == [{"model": "m", "timeout": 240}]


# --- the clients ------------------------------------------------------------
def test_the_sdk_client_is_built_without_hidden_retries_and_with_the_timeout(monkeypatch, tmp_path):
    made = []
    fake = SimpleNamespace(Anthropic=lambda **kwargs: made.append(kwargs) or Sdk(answer({"route": "quiet"})))
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    settings = Settings(models={"router": "m", "searcher": "m"}, api={**API, "timeout_seconds": 33})
    out = AnthropicClient(settings).complete(role="router", system="s", user="u", schema={})
    assert made == [{"max_retries": 0, "timeout": 33.0}] and out.data == {"route": "quiet"}
    AnthropicWebSearcher(settings).search("q")
    assert made[1] == {"max_retries": 0, "timeout": 33.0}


def test_the_client_reports_attempts_and_seconds_on_the_reply():
    clock = Clock()
    sdk = Sdk(InternalServerError(), answer({"route": "quiet"}), clock=clock)
    client = AnthropicClient(Settings(models={"router": "m"}), sdk=sdk, sleep=clock.sleep, clock=clock)
    out = client.complete(role="router", system="s", user="u", schema={})
    assert (out.attempts, out.seconds, out.timed_out_attempts, out.data) == (2, 4.0, 0, {"route": "quiet"})
    blank = ModelReply(data={})
    assert (blank.attempts, blank.seconds, blank.timed_out_attempts) == (1, 0.0, 0)
    assert (ModelError("x").attempts, ModelError("x").timed_out_attempts, ModelError("x").maybe_billed) == (1, 0, None)


def test_the_client_passes_on_how_many_requests_timed_out(monkeypatch):
    # `send` ends a call at the first timeout today. The count is carried all the same, so that
    # a request that timed out can never go uncharged if that rule is ever changed.
    monkeypatch.setattr(anthropic_client, "send", lambda *a, **k: anthropic_client.Sent(
        answer({"route": "quiet"}), attempts=3, seconds=250.0, timed_out_attempts=2))
    client = AnthropicClient(Settings(models={"router": "m"}), sdk=object())
    out = client.complete(role="router", system="s", user="u", schema={})
    assert (out.attempts, out.timed_out_attempts) == (3, 2)
    monkeypatch.setattr(anthropic_client, "send", lambda *a, **k: anthropic_client.Sent(
        answer({}, stop="max_tokens"), attempts=2, seconds=250.0, timed_out_attempts=1))
    with pytest.raises(ModelError) as caught:
        client.complete(role="router", system="s", user="u", schema={})
    assert (caught.value.attempts, caught.value.timed_out_attempts, caught.value.maybe_billed) == (2, 1, True)


def test_an_unusable_answer_was_billed_and_says_so():
    client = AnthropicClient(Settings(models={"router": "m"}), sdk=Sdk(answer({}, stop="max_tokens")))
    with pytest.raises(ModelError) as caught:
        client.complete(role="router", system="s", user="u", schema={})
    assert caught.value.maybe_billed is True and caught.value.attempts == 1 and caught.value.usage.input_tokens == 10
    assert caught.value.timed_out_attempts == 0


def test_the_web_search_step_has_the_same_timeout_and_the_same_tries():
    clock = Clock()
    sdk = Sdk(InternalServerError(), answer({"results": [{"source": "a.example", "says": "satu"}]}), clock=clock)
    searcher = AnthropicWebSearcher(Settings(models={"searcher": "m"}), sdk=sdk, sleep=clock.sleep, clock=clock)
    assert searcher.search("harga lem") == [{"source": "a.example", "says": "satu"}]
    assert [r["timeout"] for r in sdk.sent] == [240, 240]
    (request,) = searcher.last_usage["requests"]
    assert (request["attempts"], request["seconds"], request["ok"], request["input_tokens"]) == (2, 4.0, True, 10)
    assert request["timed_out_attempts"] == 0
    # A timeout is not tried again: the request is on record as failed, timed out once, and maybe billed.
    sdk = Sdk(APITimeoutError(), "never reached", clock=clock)
    searcher = AnthropicWebSearcher(Settings(models={"searcher": "m"}), sdk=sdk, sleep=clock.sleep, clock=clock)
    with pytest.raises(ModelError, match="did not answer"):
        searcher.search("harga lem")
    (request,) = searcher.last_usage["requests"]
    assert len(sdk.sent) == 1
    assert (request["attempts"], request["ok"], request["maybe_billed"], request["timed_out_attempts"]) == (1, False, True, 1)


def test_the_web_search_step_passes_on_requests_that_timed_out_before_an_answer(monkeypatch):
    monkeypatch.setattr(anthropic_client, "send", lambda *a, **k: anthropic_client.Sent(
        answer({"results": []}), attempts=2, seconds=250.0, timed_out_attempts=1))
    searcher = AnthropicWebSearcher(Settings(models={"searcher": "m"}), sdk=object())
    assert searcher.search("harga lem") == []
    (request,) = searcher.last_usage["requests"]
    assert (request["ok"], request["attempts"], request["timed_out_attempts"]) == (True, 2, 1)


# --- the whole way through Jarvis -------------------------------------------
def live(root, j, *answers):
    """Put the real client, on a pretend SDK and a pretend clock, into a Jarvis."""
    clock = Clock()
    sdk = Sdk(*answers, clock=clock)
    j.model = AnthropicClient(load_settings(root), sdk=sdk, sleep=clock.sleep, clock=clock)
    return sdk


def test_a_busy_server_then_an_answer_gives_one_task_one_reply_and_one_logged_call(root):
    j, _ = make(root, [])
    sdk = live(root, j, InternalServerError(529), answer(reply([new_task("Kirim barang")], "ack", "sip")))
    res = j.handle(msg("@Jarvis catat kirim barang", mentions_jarvis=True))
    bs = j.store.for_business("alpha")
    assert res.status == "handled" and len(sdk.sent) == 2
    assert [t.name for t in bs.tasks()] == ["Kirim barang"] and len(bs.task_history()) == 1
    assert len(bs.outbox()) == 1 and bs.attention() == []
    (call,) = bs.model_calls()
    assert (call["role"], call["ok"], call["attempts"], call["seconds"]) == ("assistant", 1, 2, 4.0)


def test_when_the_model_times_out_nothing_is_saved_and_a_second_delivery_adds_nothing(root):
    j, _ = make(root, [])
    sdk = live(root, j, APITimeoutError(), APITimeoutError(), "never reached")
    first = j.handle(msg("@Jarvis catat kirim barang", mentions_jarvis=True))
    bs = j.store.for_business("alpha")
    assert first.status == "error" and "did not answer within 240 seconds" in first.error
    assert first.reply.text == reply_policy.TROUBLE and len(sdk.sent) == 1  # one request: a timeout is not tried again
    again = j.handle(msg("@Jarvis catat kirim barang", mentions_jarvis=True))
    assert again.status == "error" and again.reply.kind == "none" and len(sdk.sent) == 2
    assert bs.tasks() == [] and bs.task_history() == []
    assert [o["text"] for o in bs.outbox()] == [reply_policy.TROUBLE]  # one apology
    assert [n["kind"] for n in bs.attention()] == ["model_error"]  # one note
    assert bs.message("sim:alpha-group", "m1")["text"] and not bs.message("sim:alpha-group", "m1")["decided"]
    assert [(c["ok"], c["attempts"], c["seconds"]) for c in bs.model_calls()] == [(0, 1, 240.0)] * 2  # both logged


def test_a_failure_nobody_spoke_to_jarvis_about_gets_a_note_but_no_apology(root):
    j, _ = make(root, [])
    live(root, j, InternalServerError(), InternalServerError(), InternalServerError())
    res = j.handle(msg("besok kirim barang ya"))
    bs = j.store.for_business("alpha")
    assert res.status == "error" and res.reply.kind == "none"
    assert bs.outbox() == [] and bs.tasks() == [] and [n["kind"] for n in bs.attention()] == ["model_error"]
    (call,) = bs.model_calls()
    assert (call["role"], call["ok"], call["attempts"]) == ("router", 0, 3)


def test_a_failing_message_delivered_again_leaves_one_note_spoken_to_or_not(root):
    """The connection hands a failed message to Jarvis again. Whether or not
    Jarvis was spoken to, the owner's page gets one note about it, not one per try."""
    for text, mentioned, apologies in (("besok kirim barang ya", False, 0), ("@Jarvis catat kirim barang", True, 1)):
        j, _ = make(root, [])
        live(root, j, *[InternalServerError()] * 12)  # four deliveries of three tries each
        bs = j.store.for_business("alpha")
        for _ in range(3):
            res = j.handle(msg(text, mentions_jarvis=mentioned))
            assert res.status == "error" and "API error 500" in res.error
        notes = bs.attention()
        assert [(n["kind"], n["message_id"]) for n in notes] == [("model_error", "m1")]
        assert [o["text"] for o in bs.outbox()] == [reply_policy.TROUBLE] * apologies
        assert len(bs.model_calls()) == 3 and bs.tasks() == []  # every try is still in the call log
        # Another message that fails gets its own note.
        j.handle(msg(text, mid="m2", minute=1, mentions_jarvis=mentioned))
        assert [(n["kind"], n["message_id"]) for n in bs.attention()] == [("model_error", "m1"), ("model_error", "m2")]


def test_a_failure_in_the_middle_of_a_message_leaves_nothing_half_saved(root):
    j, _ = make_example(root, [])
    live(root, j, answer({"route": "assistant", "reason": ""}), APITimeoutError(), "never reached")
    res = j.handle(ask("@Jarvis catat kirim barang besok"))
    bs = j.store.for_business("example-toko")
    assert res.status == "error" and res.route == "assistant" and res.actions == []
    assert bs.tasks() == [] and bs.task_history() == []
    assert [o["text"] for o in bs.outbox()] == [reply_policy.TROUBLE]
    assert not bs.message("sim:example-toko", "m1")["decided"] and bs.message("sim:example-toko", "m1")["handled_note"] is None
    assert [(c["role"], c["ok"], c["attempts"]) for c in bs.model_calls()] == [("router", 1, 1), ("assistant", 0, 1)]
    # Delivered again with a model that works, the message is handled once, from a clean start.
    live(root, j, answer({"route": "assistant", "reason": ""}), answer(reply([new_task("Kirim barang")], "ack", "sip")))
    assert j.handle(ask("@Jarvis catat kirim barang besok")).status == "handled"
    assert [t.name for t in bs.tasks()] == ["Kirim barang"] and len(bs.task_history()) == 1
    assert [o["text"] for o in bs.outbox()].count(reply_policy.TROUBLE) == 1


def test_old_call_logs_get_the_new_columns_on_opening(tmp_path):
    import sqlite3

    from jarvis.store import Store
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE model_calls (id INTEGER PRIMARY KEY, business TEXT NOT NULL, message_id TEXT, role TEXT,"
                 " model TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER, at TEXT)")
    conn.execute("INSERT INTO model_calls (business, message_id, role, model, input_tokens, output_tokens,"
                 " cached_tokens, at) VALUES ('alpha', 'm1', 'router', 'm', 1, 1, 0, '2027-01-05T10:00:00+07:00')")
    conn.commit()
    conn.close()
    store = Store(db)
    (old,) = store.for_business("alpha").model_calls()
    # How long an old call took, and the moment it was made, are not known: that is not the same as zero.
    assert (old["attempts"], old["seconds"], old["called_at"]) == (1, None, None)
    store.for_business("alpha").log_model_call(message_id="m2", role="router", model="m", input_tokens=1,
                                               output_tokens=1, cached_tokens=0, at="x", attempts=2, seconds=3.5,
                                               called_at="2027-01-05T03:00:07+00:00")
    assert [(c["attempts"], c["seconds"], c["called_at"]) for c in store.for_business("alpha").model_calls()] == [
        (1, None, None), (2, 3.5, "2027-01-05T03:00:07+00:00")]


def test_the_call_log_keeps_the_moment_of_each_call_on_the_real_clock(root, monkeypatch):
    """`at` is the time of the message. `called_at` is when the call was
    really made (UTC), which is what the time between calls is measured on."""
    from datetime import datetime, timedelta, timezone

    from jarvis import pipeline
    from jarvis.websearch import FixedSearcher
    from tests.conftest import NOW

    real = [NOW + timedelta(hours=2, seconds=7)]  # a backlog: handled two hours after it was written
    monkeypatch.setattr(pipeline, "_wall_clock", lambda: real[0])
    j, _ = make_example(root, [{"route": "assistant", "reason": ""}, ModelError("model reply is not valid JSON")])
    j.handle(ask("@Jarvis catat kirim barang besok"))
    real[0] += timedelta(seconds=90)
    j.model = ScriptedClient([{"route": "assistant", "reason": ""}, reply([new_task("Kirim barang")], "ack", "sip")])
    j.handle(ask("@Jarvis catat kirim barang besok"))
    calls = j.store.for_business("example-toko").model_calls()
    assert [(c["role"], c["ok"]) for c in calls] == [("router", 1), ("assistant", 0), ("router", 1), ("assistant", 1)]
    assert {c["at"] for c in calls} == {NOW.isoformat(timespec="seconds")}  # the message's own time, as before
    assert [c["called_at"] for c in calls] == ["2027-01-05T05:00:07+00:00"] * 2 + ["2027-01-05T05:01:37+00:00"] * 2
    assert all(datetime.fromisoformat(c["called_at"]).tzinfo == timezone.utc for c in calls)

    # The web search step is logged with the moment the lookup started.
    class Searching(FixedSearcher):
        last_usage = {"model": "m", "requests": [{"input_tokens": 5, "output_tokens": 1}, {"input_tokens": 6, "output_tokens": 1}]}

    bs = j.store.for_business("example-toko")
    meter = pipeline._SearchMeter(Searching([]), bs, "m9", 1, NOW.isoformat(timespec="seconds"))
    meter.search("harga lem")
    assert [c["called_at"] for c in bs.model_calls() if c["role"] == "searcher"] == ["2027-01-05T05:01:37+00:00"] * 2
