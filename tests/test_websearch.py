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


def response(text='{"results": []}', stop="end_turn", tokens=(40, 9)):
    usage = SimpleNamespace(input_tokens=tokens[0], output_tokens=tokens[1], cache_read_input_tokens=0,
                            cache_creation_input_tokens=0)
    content = [SimpleNamespace(type="server_tool_use", name="web_search"),
               SimpleNamespace(type="web_search_tool_result"), SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(stop_reason=stop, content=content, usage=usage, model="model-the-api-reports")


def searcher(*responses):
    sdk = FakeSDK(*responses)
    settings = Settings(models={"searcher": "test-search-model"}, max_output_tokens={"searcher": 1234})
    return AnthropicWebSearcher(settings, sdk=sdk), sdk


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
    assert request["tools"] == [{"type": "web_search_20260318", "name": "web_search", "max_uses": 3}]
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert isinstance(request["system"], str) and "search query" in request["system"]  # fixed text, no business in it
    assert s.last_usage == {"model": "model-the-api-reports", "input_tokens": 40, "output_tokens": 9}


def test_a_paused_search_is_resumed_with_the_answer_handed_back_unchanged():
    paused = response("", stop="pause_turn", tokens=(30, 5))
    s, sdk = searcher(paused, response('{"results": [{"source": "b.example", "says": "buka 08.00"}]}', tokens=(50, 7)))
    assert s.search("jam buka kantor pajak sabtu") == [{"source": "b.example", "says": "buka 08.00"}]
    assert len(sdk.requests) == 2
    assert sdk.requests[1]["messages"] == [{"role": "user", "content": "jam buka kantor pajak sabtu"},
                                           {"role": "assistant", "content": paused.content}]
    assert s.last_usage["input_tokens"] == 80 and s.last_usage["output_tokens"] == 12


def test_a_search_that_never_finishes_or_fails_is_a_model_error():
    s, sdk = searcher(*[response("", stop="pause_turn")] * 4)
    with pytest.raises(ModelError, match="pause_turn"):
        s.search("q")
    assert len(sdk.requests) == 4  # the first try and three resumes, then it gives up
    s, _ = searcher(response("not json"))
    with pytest.raises(ModelError, match="JSON"):
        s.search("q")
    s, _ = searcher(anthropic.APIConnectionError(request=None))
    with pytest.raises(ModelError, match="connection"):
        s.search("q")
    with pytest.raises(ModelError, match="searcher"):
        AnthropicWebSearcher(Settings(), sdk=FakeSDK()).search("q")


def test_tidy_keeps_few_short_well_formed_results():
    raw = [{"source": "a.example", "says": "x" * 50}, "junk", {"says": "tanpa sumber"}, {"source": "c", "says": ""},
           {"source": "d\n.example", "says": "baris\nbaru"}, {"source": "e", "says": "lima"}]
    assert tidy(raw, max_results=3, max_chars=10) == [
        {"source": "a.example", "says": "x" * 10}, {"source": "unknown source", "says": "tanpa sumb"},
        {"source": "d .example", "says": "baris baru"}]
    assert tidy(None, 5, 500) == [] and tidy({"results": 1}, 5, 500) == []
