"""One business, two groups: messages are kept per group, tasks are shared."""

import pytest

from tests.conftest import ALPHA, make, msg, new_task, reply, write_business

OFFICE, FIELD = "sim:gamma-office", "sim:gamma-field"


@pytest.fixture
def two_groups(root):
    gamma = dict(ALPHA, key="gamma", name="Gamma",
                 groups=[{"id": OFFICE, "name": "Office"}, {"id": FIELD, "name": "Field"}])
    write_business(root, gamma, "g")
    return root


def test_same_message_id_in_two_groups_is_handled_in_both(two_groups):
    j, client = make(two_groups, [reply([new_task("Dari kantor")], "ack", "sip"),
                                  reply([new_task("Dari lapangan")], "ack", "oke")])
    first = j.handle(msg("@Jarvis catat a", group=OFFICE, mid="m1", mentions_jarvis=True))
    second = j.handle(msg("@Jarvis catat b", group=FIELD, mid="m1", mentions_jarvis=True))
    again = j.handle(msg("@Jarvis catat b", group=FIELD, mid="m1", mentions_jarvis=True))
    bs = j.store.for_business("gamma")
    assert (first.status, second.status, again.status) == ("handled", "handled", "quiet") and len(client.calls) == 2
    assert bs.message(OFFICE, "m1")["text"] == "@Jarvis catat a" and bs.message(FIELD, "m1")["text"] == "@Jarvis catat b"
    assert (bs.message(OFFICE, "m1")["handled_note"], bs.message(FIELD, "m1")["handled_note"]) == \
        ("saved as T1", "saved as T2")
    assert [(o["group_id"], o["text"]) for o in bs.outbox()] == [(OFFICE, "sip"), (FIELD, "oke")]
    assert [(t.name, t.group_id) for t in bs.tasks()] == [("Dari kantor", OFFICE), ("Dari lapangan", FIELD)]


def test_marks_on_a_message_stay_in_its_group(two_groups):
    j, _ = make(two_groups, [])
    j.store_only(msg("a", group=OFFICE, mid="m1"))
    j.store_only(msg("b", group=FIELD, mid="m1"))
    bs = j.store.for_business("gamma")
    bs.mark_decided(OFFICE, "m1")
    bs.set_handled_note(OFFICE, "m1", "saved as T1")
    assert (bs.message(OFFICE, "m1")["decided"], bs.message(FIELD, "m1")["decided"]) == (1, 0)
    assert bs.message(FIELD, "m1")["handled_note"] is None and bs.message(OFFICE, "nope") is None


def test_a_reply_only_counts_as_reply_to_jarvis_inside_its_own_group(two_groups):
    j, client = make(two_groups, [{"route": "quiet", "reason": "chatter"}])
    j.handle(msg("yang mana?", sender="sim:jarvis", group=OFFICE, mid="j1"))
    res = j.handle(msg("yang kedua", group=FIELD, reply_to="j1", mid="m2", minute=1))
    assert [c["role"] for c in client.calls] == ["router"] and res.status == "quiet"  # not treated as spoken to
    assert "mentioned or replied to: no" in client.calls[0]["user"]


def test_sources_and_recent_chat_are_per_group_but_tasks_are_shared(two_groups):
    j, client = make(two_groups, [reply([new_task("Beli lem", source_message_ids=["m1"])], "ack", "sip"),
                                  reply(kind="answer", text="ada 1")])
    j.store_only(msg("rahasia kantor", group=OFFICE, mid="m1"))
    j.handle(msg("@Jarvis catat", group=FIELD, mid="m2", minute=1, mentions_jarvis=True))
    bs = j.store.for_business("gamma")
    assert bs.tasks()[0].source_message_ids == ["m2"]  # office's m1 is not a message of this group
    assert bs.message(OFFICE, "m1")["handled_note"] is None
    j.handle(msg("@Jarvis apa yang belum beres?", group=OFFICE, mid="m3", minute=2, mentions_jarvis=True))
    user = client.calls[1]["user"]
    assert "Beli lem" in user and "rahasia kantor" in user  # one task list for the whole business
    assert "@Jarvis catat" not in user  # the other group's chat is not shown
