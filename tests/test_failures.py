"""What is left behind when a turn fails: the specialist's notes survive,
a second delivery does not apologise twice, a missing key is said plainly."""

import logging
from types import SimpleNamespace

from jarvis import reply_policy
from jarvis.anthropic_client import AnthropicClient
from jarvis.settings import load_settings
from jarvis.types import ModelError
from jarvis.websearch import FixedSearcher
from tests.conftest import ask, make, make_example, msg, reply

TO_RESEARCH = {"route": "researcher", "reason": ""}
TO_SOP = {"route": "sop_expert", "reason": ""}


def kinds(bs):
    return [n["kind"] for n in bs.attention()]


def test_search_not_configured_survives_a_failing_answer_call(root):
    j, _ = make_example(root, [TO_RESEARCH, ModelError("boom")])
    res = j.handle(ask("@Jarvis cariin kurs dolar"))
    assert res.status == "error" and kinds(j.store.for_business("example-toko")) == ["model_error", "search_not_configured"]


def test_search_blocked_survives_a_failure_while_saving(root, monkeypatch):
    j, _ = make_example(root, [TO_RESEARCH, {"search_query": "alamat santi", "refuse_reason": None}],
                        searcher=FixedSearcher([]))
    monkeypatch.setattr(reply_policy, "apply", lambda **kw: 1 / 0)  # a bug inside the save step
    res = j.handle(ask("@Jarvis cariin"))
    bs = j.store.for_business("example-toko")
    assert res.status == "error" and kinds(bs) == ["internal_error", "search_blocked"]
    assert [o["text"] for o in bs.outbox()] == [reply_policy.TROUBLE]


def test_knowledge_too_large_survives_a_failing_model_call(root):
    settings = load_settings(root)
    settings.caps["max_knowledge_chars"] = 10
    j, _ = make_example(root, [TO_SOP, ModelError("boom")], settings=settings)
    j.handle(ask("@Jarvis aturan retur?"))
    assert kinds(j.store.for_business("example-toko")) == ["model_error", "knowledge_too_large"]


def test_a_failing_mentioned_message_delivered_again_apologises_once(root):
    j, _ = make(root, [ModelError("boom"), ModelError("boom again")])
    first = j.handle(msg("@Jarvis hai", mentions_jarvis=True))
    second = j.handle(msg("@Jarvis hai", mentions_jarvis=True))
    bs = j.store.for_business("alpha")
    assert first.status == second.status == "error" and first.reply.text == reply_policy.TROUBLE
    assert second.reply.kind == "none"  # nothing new is posted
    assert [o["text"] for o in bs.outbox()] == [reply_policy.TROUBLE] and kinds(bs) == ["model_error"]
    assert not bs.message("sim:alpha-group", "m1")["decided"]  # still open: a third delivery may succeed


def test_a_missing_api_key_is_a_plain_model_error_without_a_traceback(root, caplog):
    def no_key(**request):
        raise TypeError('"Could not resolve authentication method. Expected either api_key or auth_token to be set."')

    sdk = SimpleNamespace(messages=SimpleNamespace(create=no_key))
    j, _ = make(root, [])
    j.model = AnthropicClient(load_settings(root), sdk=sdk)
    with caplog.at_level(logging.ERROR):
        res = j.handle(msg("@Jarvis hai", mentions_jarvis=True))
    assert res.status == "error" and "ANTHROPIC_API_KEY" in res.error and res.error.startswith("ModelError")
    assert kinds(j.store.for_business("alpha")) == ["model_error"]
    assert not any(record.exc_info for record in caplog.records)  # no traceback for the simulator to print


def test_another_type_error_is_still_a_bug(root):
    import pytest
    from jarvis.anthropic_client import create_message

    def broken(**request):
        raise TypeError("unsupported operand")

    with pytest.raises(TypeError):
        create_message(SimpleNamespace(messages=SimpleNamespace(create=broken)))
