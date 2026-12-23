import pytest

from jarvis.settings import load_settings
from jarvis.types import MissingReply, ModelError
from tests.conftest import BETA, make, msg, new_task, reply, write_business


def test_unknown_group_is_ignored_and_not_stored(root):
    j, client = make(root, [])
    res = j.handle(msg(group="sim:elsewhere"))
    assert res.status == "ignored_unknown_group" and res.business is None
    assert client.calls == [] and j.ignored_unknown_groups == 1
    assert j.store.for_business("alpha").message("sim:alpha-group", "m1") is None


def test_unknown_sender_is_stored_with_attention_and_no_model_call(root):
    j, client = make(root, [])
    res = j.handle(msg("halo semua", sender="sim:stranger"))
    bs = j.store.for_business("alpha")
    assert res.status == "unknown_sender" and client.calls == []
    assert bs.message("sim:alpha-group", "m1")["sender"] is None
    assert bs.attention()[0]["kind"] == "unknown_sender"


def test_message_from_jarvis_is_stored_and_stops(root):
    j, client = make(root, [])
    res = j.handle(msg("sip", sender="sim:jarvis"))
    assert res.status == "from_jarvis" and client.calls == []
    assert j.store.for_business("alpha").message("sim:alpha-group", "m1")["sender"] == "Jarvis"


def test_one_specialist_and_mention_skips_the_router(root):
    j, client = make(root, [reply(kind="answer", text="kosong nih")])
    res = j.handle(msg("@Jarvis ada apa?", mentions_jarvis=True))
    assert [c["role"] for c in client.calls] == ["assistant"]
    assert res.status == "handled" and res.route == "assistant" and res.model_calls == 1


def test_unmentioned_goes_through_router_and_quiet_stops(root):
    j, client = make(root, [{"route": "quiet", "reason": "chatter"}])
    res = j.handle(msg("pagi semua"))
    assert [c["role"] for c in client.calls] == ["router"]
    assert res.status == "quiet" and res.route == "quiet" and res.reply.kind == "none"
    assert j.store.for_business("alpha").outbox() == []


def test_router_hands_over_then_specialist_acts(root):
    j, client = make(root, [{"route": "assistant", "reason": "task"}, reply([new_task("Antar cat", owner="di")])])
    res = j.handle(msg("di antar cat besok ya"))
    assert [c["role"] for c in client.calls] == ["router", "assistant"]
    assert res.status == "handled" and res.model_calls == 2 and res.actions[0].task.owner == "Adi"
    assert res.reply.kind == "none" and res.reply.reaction == "📝"


def test_reply_to_jarvis_counts_as_mention(root):
    j, client = make(root, [reply(kind="answer", text="oke")])
    j.handle(msg("yang mana nih?", sender="sim:jarvis", mid="j1"))
    res = j.handle(msg("yang kedua", reply_to="j1", mid="m2", minute=1))
    assert [c["role"] for c in client.calls] == ["assistant"] and res.reply.text == "oke"


def test_mentioned_with_two_specialists_never_ends_quiet(root, monkeypatch):
    from jarvis.specialists import base
    from jarvis.specialists.assistant import Assistant

    class Helper(Assistant):
        name = "helper"

    monkeypatch.setitem(base._REGISTRY, "helper", Helper())
    two = dict(BETA, key="gamma", name="Gamma", groups=[{"id": "sim:gamma-group", "name": "G"}],
               specialists=["assistant", "helper"])
    write_business(root, two, "g")
    j, client = make(root, [{"route": "quiet", "reason": "?"}, reply(kind="answer", text="hai")])
    res = j.handle(msg("@Jarvis hai", sender="sim:bima", group="sim:gamma-group", mentions_jarvis=True))
    assert [c["role"] for c in client.calls] == ["router", "assistant"] and res.route == "assistant"
    # Spoken to: "quiet" is not even offered, and a router that says it anyway is overruled.
    assert client.calls[0]["schema"]["properties"]["route"]["enum"] == ["assistant", "helper"]


def test_unknown_specialist_in_business_json_fails_at_start(root):
    write_business(root, dict(BETA, key="gamma", name="Gamma", groups=[{"id": "sim:g", "name": "G"}],
                              specialists=["wizard"]), "g")
    with pytest.raises(ValueError, match="wizard"):
        make(root, [])


def test_call_budget_is_enforced_in_code(root):
    settings = load_settings(root)
    settings.caps["max_model_calls_per_message"] = 1
    j, client = make(root, [{"route": "assistant", "reason": "task"}, reply([new_task()])], settings=settings)
    res = j.handle(msg("di antar cat besok ya"))
    bs = j.store.for_business("alpha")
    assert len(client.calls) == 1 and res.status == "error" and res.model_calls == 1
    assert bs.attention()[0]["kind"] == "budget_exceeded" and bs.tasks() == []


def test_model_error_becomes_attention_and_message_is_kept(root):
    j, _ = make(root, [ModelError("boom")])
    res = j.handle(msg("@Jarvis catat", mentions_jarvis=True))
    bs = j.store.for_business("alpha")
    assert res.status == "error" and "boom" in res.error
    assert bs.attention()[0]["kind"] == "model_error" and bs.message("sim:alpha-group", "m1")["text"] == "@Jarvis catat"


@pytest.mark.parametrize("bad", [RuntimeError("crash"), {"nonsense": 1}, {"actions": "x", "reply": None}])
def test_message_is_stored_even_when_everything_after_fails(root, bad):
    j, _ = make(root, [bad])
    res = j.handle(msg("@Jarvis catat", mentions_jarvis=True))
    bs = j.store.for_business("alpha")
    assert res.status == "error" and bs.message("sim:alpha-group", "m1") is not None and len(bs.attention()) == 1


def test_model_calls_and_tokens_are_recorded(root):
    from jarvis.types import ModelReply
    j, _ = make(root, [ModelReply(data=reply(kind="answer", text="hai"), model="m", input_tokens=100, output_tokens=7, cached_tokens=80)])
    res = j.handle(msg("@Jarvis hai", mentions_jarvis=True))
    row = j.store.for_business("alpha").model_calls()[0]
    assert (res.input_tokens, res.output_tokens) == (100, 7)
    assert (row["role"], row["cached_tokens"], row["message_id"]) == ("assistant", 80, "m1")
    assert (row["cache_write_tokens"], row["ok"]) == (0, 1)


def test_a_failed_call_that_was_paid_for_is_logged_with_its_tokens(root):
    from jarvis.types import ModelReply
    cut_off = ModelError("model stopped with stop_reason=max_tokens")
    cut_off.usage = ModelReply(data={}, model="m", input_tokens=900, output_tokens=50, cached_tokens=100,
                               cache_write_tokens=700)
    j, _ = make(root, [cut_off])
    res = j.handle(msg("@Jarvis hai", mentions_jarvis=True))
    row = j.store.for_business("alpha").model_calls()[0]
    assert res.status == "error" and (res.model_calls, res.input_tokens, res.output_tokens) == (1, 900, 50)
    assert (row["ok"], row["model"], row["input_tokens"], row["cached_tokens"], row["cache_write_tokens"]) == (
        0, "m", 900, 100, 700)


def test_same_message_delivered_twice_is_decided_once(root):
    j, client = make(root, [reply([new_task()]), reply([new_task()])])
    m = msg("@Jarvis catat", mentions_jarvis=True)
    j.handle(m)
    again = j.handle(m)
    assert len(client.calls) == 1 and again.status == "quiet"
    assert len(j.store.for_business("alpha").tasks()) == 1


def test_store_only_then_handle_still_decides(root):
    j, client = make(root, [reply(kind="answer", text="hai")])
    m = msg("@Jarvis hai", mentions_jarvis=True)
    j.store_only(m)
    assert client.calls == [] and j.handle(m).status == "handled"


def test_output_only_ever_goes_to_outbox(root):
    j, _ = make(root, [reply(kind="answer", text="hai Bu")])
    j.handle(msg("@Jarvis hai", mentions_jarvis=True))
    out = j.store.for_business("alpha").outbox()
    assert [(o["kind"], o["text"], o["in_reply_to"], o["status"]) for o in out] == [("text", "hai Bu", "m1", "pending")]


@pytest.mark.parametrize("failure", [ModelError("boom"), MissingReply("abc123"), RuntimeError("crash")])
def test_spoken_to_and_the_model_fails_gets_one_fixed_line(root, failure):
    j, _ = make(root, [failure])
    res = j.handle(msg("@Jarvis catat", mentions_jarvis=True))
    bs = j.store.for_business("alpha")
    line = "Maaf, aku lagi ada gangguan sebentar. Coba ulangi ya 🙏"
    assert res.status == "error" and (res.reply.kind, res.reply.text, res.reply.reaction) == ("answer", line, None)
    assert [(o["kind"], o["text"], o["in_reply_to"], o["group_id"]) for o in bs.outbox()] == \
        [("text", line, "m1", "sim:alpha-group")]
    assert len(bs.attention()) == 1 and bs.attention()[0]["message_id"] == "m1"


def test_a_reply_to_jarvis_counts_as_spoken_to_when_the_model_fails(root):
    j, _ = make(root, [ModelError("boom")])
    j.handle(msg("yang mana nih?", sender="sim:jarvis", mid="j1"))
    res = j.handle(msg("yang kedua", reply_to="j1", mid="m2", minute=1))
    assert res.reply.kind == "answer" and len(j.store.for_business("alpha").outbox()) == 1


def test_not_spoken_to_and_the_model_fails_stays_silent(root):
    j, _ = make(root, [ModelError("boom")])
    res = j.handle(msg("pagi semua"))
    bs = j.store.for_business("alpha")
    assert res.status == "error" and res.reply.kind == "none" and bs.outbox() == []
    assert [a["kind"] for a in bs.attention()] == ["model_error"]


def test_model_calls_are_logged_even_when_the_message_fails(root):
    j, _ = make(root, [{"route": "assistant", "reason": "task"}, ModelError("boom")])
    j.handle(msg("di antar cat besok ya"))
    calls = j.store.for_business("alpha").model_calls()
    # The call that failed is on record too, marked not ok, with the model it was meant for.
    assert [(c["role"], c["ok"], c["model"]) for c in calls] == [("router", 1, "scripted"),
                                                                 ("assistant", 0, "test-big-model")]
