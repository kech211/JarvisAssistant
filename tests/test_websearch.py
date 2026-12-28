"""The searchers. The real one is tested with a fake SDK object only: no network."""

from types import SimpleNamespace

import anthropic
import pytest

from jarvis.settings import Settings
from jarvis.types import ModelError
from jarvis.websearch import AnthropicWebSearcher, FixedSearcher, NoSearcher, tidy


class FakeSDK:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.requests = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **request):
        self.requests.append(request)
        answer = self._responses.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def response(text='{"results": []}', stop="end_turn", tokens=(40, 9), container=None, web_searches=None):
    usage = SimpleNamespace(input_tokens=tokens[0], output_tokens=tokens[1], cache_read_input_tokens=0,
                            cache_creation_input_tokens=0)
    if web_searches is not None:  # the API reports paid web searches here; older answers have no such field
        usage.server_tool_use = SimpleNamespace(web_search_requests=web_searches)
    content = [SimpleNamespace(type="server_tool_use", name="web_search"),
               SimpleNamespace(type="web_search_tool_result"), SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(stop_reason=stop, content=content, usage=usage, model="model-the-api-reports",
                           container=SimpleNamespace(id=container) if container else None)


def searcher(*responses, **caps):
    sdk = FakeSDK(*responses)
    settings = Settings(models={"searcher": "test-search-model"}, max_output_tokens={"searcher": 1234})
    settings.caps.update(caps)
    # A clock that stands still and a pause that takes no time: no test waits, and every request takes 0 seconds.
    return AnthropicWebSearcher(settings, sdk=sdk, sleep=lambda seconds: None, clock=lambda: 0.0), sdk


def test_fixed_and_no_searcher():
    fixed = FixedSearcher([{"source": "a.example", "says": "satu"}])
    assert fixed.search("q1") == [{"source": "a.example", "says": "satu"}] and fixed.queries == ["q1"]
    assert fixed.available and NoSearcher().available is False and NoSearcher().search("q") == []


def test_the_real_search_sends_only_the_query_and_uses_the_server_side_tool():
    s, sdk = searcher(response('{"results": [{"source": "a.example", "says": "Rp 16.250"}]}'))
    assert s.search("kurs dolar ke rupiah hari ini") == [{"source": "a.example", "says": "Rp 16.250"}]
    (request,) = sdk.requests
    assert request["messages"] == [{"role": "user", "content": "kurs dolar ke rupiah hari ini"}]  # nothing else
    assert request["model"] == "test-search-model" and request["max_tokens"] == 1234
    assert request["tools"] == [{"type": "web_search_20260318", "name": "web_search", "max_uses": 1}]
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert isinstance(request["system"], str) and "search query" in request["system"]  # fixed text, no business in it
    assert "container" not in request
    assert s.last_usage == {"model": "model-the-api-reports", "input_tokens": 40, "output_tokens": 9,
                            "web_searches": 0, "requests": [used(40, 9)]}


def used(input_tokens, output_tokens, ok=True, web_searches=0):
    """One API request as the searcher records it for the call log."""
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, "cached_tokens": 0,
            "cache_write_tokens": 0, "web_searches": web_searches, "ok": ok, "attempts": 1, "seconds": 0.0,
            "timed_out_attempts": 0}


def test_the_number_of_searches_per_lookup_comes_from_settings_and_the_model_is_told_to_search_once():
    s, sdk = searcher(response(), max_web_searches_per_lookup=2)
    s.search("q")
    assert sdk.requests[0]["tools"][0]["max_uses"] == 2
    assert "Search once" in sdk.requests[0]["system"] and "at most 4 findings" in sdk.requests[0]["system"]


def test_paid_web_searches_are_counted_from_the_usage_of_every_request():
    paused = response("", stop="pause_turn", tokens=(30, 5), web_searches=1)
    s, _ = searcher(paused, response(tokens=(50, 7), web_searches=2), max_web_searches_per_lookup=3)
    s.search("q")
    assert s.last_usage["web_searches"] == 3
    assert s.last_usage["requests"] == [used(30, 5, web_searches=1), used(50, 7, web_searches=2)]
    s, _ = searcher(response())  # no such field in the usage: counted as none
    s.search("q")
    assert s.last_usage["web_searches"] == 0


def test_a_resumed_search_may_only_use_what_is_left_of_the_cap():
    paused = response("", stop="pause_turn", tokens=(30, 5), web_searches=1)
    s, sdk = searcher(paused, response(tokens=(50, 7), web_searches=2), max_web_searches_per_lookup=3)
    s.search("q")
    assert [r["tools"][0]["max_uses"] for r in sdk.requests] == [3, 2]  # 1 of the 3 was used before the pause
    s, sdk = searcher(paused, response())  # the cap of 1 is used up: no second request
    with pytest.raises(ModelError, match="no web searches left"):
        s.search("q")
    assert len(sdk.requests) == 1
    assert s.last_usage["web_searches"] == 1 and s.last_usage["requests"] == [used(30, 5, ok=False, web_searches=1)]


def test_a_paused_search_is_resumed_once_in_the_same_container():
    paused = response("", stop="pause_turn", tokens=(30, 5), container="cont_1")
    s, sdk = searcher(paused, response('{"results": [{"source": "b.example", "says": "buka 08.00"}]}', tokens=(50, 7)))
    assert s.search("jam buka kantor pajak sabtu") == [{"source": "b.example", "says": "buka 08.00"}]
    assert len(sdk.requests) == 2
    assert sdk.requests[1]["messages"] == [{"role": "user", "content": "jam buka kantor pajak sabtu"},
                                           {"role": "assistant", "content": paused.content}]
    assert sdk.requests[1]["container"] == "cont_1"  # the server goes on where it paused
    assert s.last_usage["input_tokens"] == 80 and s.last_usage["output_tokens"] == 12
    assert s.last_usage["requests"] == [used(30, 5), used(50, 7)]


def test_one_search_is_at_most_two_requests_and_every_one_is_counted():
    s, sdk = searcher(*[response("", stop="pause_turn", tokens=(30, 5))] * 4)
    with pytest.raises(ModelError, match="pause_turn"):
        s.search("q")
    assert len(sdk.requests) == 2  # the first try and one resume, then it gives up
    assert len(s.last_usage["requests"]) == 2 and s.last_usage["input_tokens"] == 60  # recorded although it failed


def test_a_search_that_fails_is_a_model_error_and_its_cost_is_still_known():
    s, _ = searcher(response("not json", tokens=(40, 9)))
    with pytest.raises(ModelError, match="JSON"):
        s.search("q")
    assert s.last_usage["requests"] == [used(40, 9, ok=False)]  # answered and paid for, but unusable
    s, sdk = searcher(*[anthropic.APIConnectionError(request=None)] * 3)
    with pytest.raises(ModelError, match="connection"):
        s.search("q")
    assert len(sdk.requests) == 3 and sdk.requests[0]["timeout"] == 240  # tried three times, each time with the timeout
    assert s.last_usage == {"model": "test-search-model", "input_tokens": 0, "output_tokens": 0, "web_searches": 0,
                            "requests": [{**used(0, 0, ok=False), "attempts": 3, "maybe_billed": False}]}  # the request was made
    s, sdk = searcher(anthropic.APITimeoutError(request=None), response())
    with pytest.raises(ModelError, match="did not answer within 240 seconds"):
        s.search("q")
    assert len(sdk.requests) == 1  # a timeout is not tried again: it may have been billed, and is charged a guess
    assert s.last_usage["requests"] == [{**used(0, 0, ok=False), "maybe_billed": True, "timed_out_attempts": 1}]
    s, _ = searcher(response("", stop="pause_turn", tokens=(30, 5)), RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        s.search("q")
    assert [(r["input_tokens"], r["ok"]) for r in s.last_usage["requests"]] == [(30, True), (0, False)]
    broken = AnthropicWebSearcher(Settings(), sdk=FakeSDK())
    with pytest.raises(ModelError, match="searcher"):
        broken.search("q")
    assert broken.last_usage is None  # nothing was sent


def test_failed_search_requests_show_in_the_result_and_the_call_log(root):
    from tests.conftest import ask, make_example

    web, sdk = searcher(response("", stop="pause_turn", tokens=(30, 5), web_searches=1),
                        response("", stop="pause_turn", tokens=(50, 7)), max_web_searches_per_lookup=2)
    j, client = make_example(root, [{"route": "researcher", "reason": ""},
                                    {"search_query": "kurs dolar ke rupiah hari ini", "refuse_reason": None}], searcher=web)
    res = j.handle(ask("@Jarvis cariin kurs dolar"))
    bs = j.store.for_business("example-toko")
    assert res.status == "error" and len(sdk.requests) == 2
    assert res.model_calls == 4 and (res.input_tokens, res.output_tokens) == (80, 12)  # 2 model calls + 2 search requests
    assert [(c["role"], c["input_tokens"]) for c in bs.model_calls()] == [
        ("router", 0), ("researcher_query", 0), ("searcher", 30), ("searcher", 50)]
    assert [c["web_searches"] for c in bs.model_calls()] == [0, 0, 1, 0]  # the paid search is on its request's row
    assert [n["kind"] for n in bs.attention()] == ["model_error"]


def test_tidy_keeps_few_short_well_formed_results():
    raw = [{"source": "a.example", "says": "x" * 50}, "junk", {"says": "tanpa sumber"}, {"source": "c", "says": ""},
           {"source": "d\n.example", "says": "baris\nbaru"}, {"source": "e", "says": "lima"}]
    assert tidy(raw, max_results=3, max_chars=10) == [
        {"source": "a.example", "says": "x" * 10}, {"source": "unknown source", "says": "tanpa sumb"},
        {"source": "d .example", "says": "baris baru"}]
    assert tidy(None, 5, 500) == [] and tidy({"results": 1}, 5, 500) == []
