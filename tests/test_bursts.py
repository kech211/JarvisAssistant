"""A burst: several bubbles sent in a row. The WhatsApp connection stores
every bubble but the last with store_only and calls handle once, on the last.
A mention in any of those bubbles counts for the whole burst."""

from tests.conftest import make, msg, reply

QUIET = {"route": "quiet", "reason": ""}
TO_ASSISTANT = {"route": "assistant", "reason": ""}


def test_a_mention_in_an_early_bubble_counts_for_the_whole_burst(root):
    j, client = make(root, [reply(kind="answer", text="siap Bu")])
    j.store_only(msg("@Jarvis", mid="b1", mentions_jarvis=True))
    j.store_only(msg("besok adi antar keramik", mid="b2", minute=1))
    res = j.handle(msg("ke ruko ya", mid="b3", minute=1))
    assert [c["role"] for c in client.calls] == ["assistant"]  # one specialist + spoken to: no router call
    assert "Jarvis was mentioned or replied to: yes" in client.calls[0]["user"]
    assert (res.status, res.reply.kind, res.reply.text) == ("handled", "answer", "siap Bu")
    bs = j.store.for_business("alpha")
    assert [(o["kind"], o["in_reply_to"]) for o in bs.outbox()] == [("text", "b3")]
    # The earlier bubbles were decided with the last one: delivered again, they do nothing.
    again = j.handle(msg("@Jarvis", mid="b1", mentions_jarvis=True))
    assert again.status == "quiet" and len(client.calls) == 1 and len(bs.outbox()) == 1


def test_an_early_bubble_that_replies_to_jarvis_counts_too(root):
    j, client = make(root, [reply(kind="answer", text="oke")])
    j.handle(msg("sip, aku catat", sender="sim:jarvis", mid="j1"))
    j.store_only(msg("eh salah", mid="b1", minute=1, reply_to="j1"))
    res = j.handle(msg("maksudku lusa", mid="b2", minute=1))
    assert res.reply.text == "oke" and "mentioned or replied to: yes" in client.calls[0]["user"]


def test_without_a_mention_anywhere_the_burst_is_not_mentioned(root):
    j, client = make(root, [TO_ASSISTANT, reply(kind="answer", text="ikut nimbrung")])
    j.store_only(msg("besok adi antar keramik", mid="b1"))
    res = j.handle(msg("ke ruko ya", mid="b2", minute=1))
    assert [c["role"] for c in client.calls] == ["router", "assistant"]
    assert "mentioned or replied to: no" in client.calls[1]["user"]
    assert res.reply.kind == "none" and j.store.for_business("alpha").outbox() == []


def test_a_mention_from_before_the_last_decision_does_not_count(root):
    j, client = make(root, [reply(kind="answer", text="hai Bu"), QUIET])
    assert j.handle(msg("@Jarvis hai", mid="m1", mentions_jarvis=True)).reply.text == "hai Bu"
    j.store_only(msg("cuaca panas ya", mid="m2", minute=1))
    res = j.handle(msg("iya banget", sender="sim:adi", mid="m3", minute=2))
    assert client.calls[1]["role"] == "router" and "mentioned or replied to: no" in client.calls[1]["user"]
    assert res.status == "quiet" and len(j.store.for_business("alpha").outbox()) == 1


def test_mentions_by_jarvis_itself_or_by_a_stranger_do_not_count(root):
    j, client = make(root, [QUIET])
    j.handle(msg("@Jarvis ini aku sendiri", sender="sim:jarvis", mid="j1", mentions_jarvis=True))
    j.handle(msg("@Jarvis halo", sender="sim:nobody", mid="x1", minute=1, mentions_jarvis=True))
    res = j.handle(msg("pagi", mid="m1", minute=2))
    assert res.status == "quiet" and "mentioned or replied to: no" in client.calls[0]["user"]


def test_a_mention_older_than_the_chat_the_model_is_shown_does_not_count(root):
    j, client = make(root, [QUIET])
    j.store_only(msg("@Jarvis kemarin", mid="old", minute=-13 * 60, mentions_jarvis=True))  # the window is 12 hours
    res = j.handle(msg("pagi", mid="m1"))
    assert res.status == "quiet" and "mentioned or replied to: no" in client.calls[0]["user"]


def test_a_failed_burst_is_not_marked_decided_and_can_come_again(root):
    from jarvis.types import ModelError
    j, client = make(root, [ModelError("boom"), reply(kind="answer", text="siap")])
    j.store_only(msg("@Jarvis", mid="b1", mentions_jarvis=True))
    assert j.handle(msg("catat ya", mid="b2", minute=1)).status == "error"
    bs = j.store.for_business("alpha")
    assert not bs.message("sim:alpha-group", "b1")["decided"] and not bs.message("sim:alpha-group", "b2")["decided"]
    assert j.handle(msg("catat ya", mid="b2", minute=1)).reply.text == "siap"
    assert bs.message("sim:alpha-group", "b1")["decided"] and bs.message("sim:alpha-group", "b2")["decided"]


def test_latest_message_at_is_the_newest_message_of_people_in_any_group(root):
    j, _ = make(root, [QUIET, QUIET])
    bs = j.store.for_business("alpha")
    assert bs.latest_message_at() is None
    j.handle(msg("pagi", mid="m1"))
    j.handle(msg("siang", mid="m2", minute=30))
    j.handle(msg("aku Jarvis", sender="sim:jarvis", mid="j1", minute=45))  # Jarvis's own message is not counted
    assert bs.latest_message_at() == "2027-01-05T03:30:00+00:00"  # stored in UTC, like sent_at
    assert j.store.for_business("beta").latest_message_at() is None  # another business sees nothing of it
