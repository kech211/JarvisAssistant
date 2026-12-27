"""A trial setting, off unless set: `max_earlier_messages` limits how many
chat messages Jarvis has ALREADY looked at are shown to a specialist again.
Messages not yet looked at (the burst being decided) and the newest message
are always shown, and so is an older message that a shown one quotes.
The router's prompt is never changed."""

import json

import pytest

from jarvis import prompt_parts
from jarvis.settings import load_settings
from tests.conftest import TOKO_GROUP, make, make_toko, msg, reply, toko_msg, write_settings

GROUP = "sim:alpha-group"
NOT_SHOWN = "older chat messages are not shown here"


def chat_ids(user):
    lines = user.split("<chat>")[1].split("</chat>")[0].strip().splitlines()
    return [json.loads(line)["id"] for line in lines]


def with_caps(root, **caps):
    settings = load_settings(root)
    settings.caps.update(caps)
    return settings


def chat(root, decided=6, waiting=2, **trigger_fields):
    """A group where Jarvis has already looked at d0..d<n>, and w0..w<n>
    plus the newest message "t" are the burst now being decided."""
    j, _ = make(root, [])
    for n in range(decided):
        j.store_only(msg(f"sudah dibaca {n}", mid=f"d{n}", minute=n))
    bs = j.store.for_business("alpha")
    if decided:
        bs.mark_decided(GROUP, f"d{decided - 1}")
    for n in range(waiting):
        j.store_only(msg(f"baru masuk {n}", mid=f"w{n}", minute=20 + n, sender="sim:adi"))
    trigger = msg("@Jarvis tolong ya", mid="t", minute=30, mentions_jarvis=True, **trigger_fields)
    j.store_only(trigger)
    return j, bs, trigger


def prompt(j, bs, trigger, brief=False, **caps):
    business = j.registry.resolve(trigger.group_id, trigger.sender_id).business
    return prompt_parts.user_prompt(business, bs, trigger, True, with_caps(j.root, **caps), brief=brief)


ALL = ["d0", "d1", "d2", "d3", "d4", "d5", "w0", "w1", "t"]


def test_without_the_cap_the_prompt_is_what_it_always_was(root):
    j, bs, trigger = chat(root)
    plain = prompt(j, bs, trigger)
    assert "max_earlier_messages" not in load_settings(root).caps  # off unless someone sets it
    assert plain == prompt(j, bs, trigger, max_earlier_messages=None)
    assert chat_ids(plain) == ALL and NOT_SHOWN not in plain


def test_with_the_cap_only_the_newest_earlier_messages_are_shown(root):
    j, bs, trigger = chat(root)
    user = prompt(j, bs, trigger, max_earlier_messages=2)
    assert chat_ids(user) == ["d4", "d5", "w0", "w1", "t"]  # oldest first, the burst and the trigger whole
    assert f"(4 {NOT_SHOWN}, to keep this short.)" in user and user.count(NOT_SHOWN) == 1


def test_a_cap_of_zero_shows_only_the_burst_and_the_trigger(root):
    j, bs, trigger = chat(root)
    user = prompt(j, bs, trigger, max_earlier_messages=0)
    assert chat_ids(user) == ["w0", "w1", "t"] and f"(6 {NOT_SHOWN}" in user


def test_a_cap_that_leaves_nothing_out_changes_nothing(root):
    j, bs, trigger = chat(root)
    assert prompt(j, bs, trigger, max_earlier_messages=6) == prompt(j, bs, trigger)
    assert prompt(j, bs, trigger, max_earlier_messages=50) == prompt(j, bs, trigger)


def test_the_trigger_is_shown_even_when_it_was_already_decided(root):
    j, bs, trigger = chat(root)
    bs.mark_decided(GROUP, "t")  # the same message delivered a second time
    user = prompt(j, bs, trigger, max_earlier_messages=1)
    assert chat_ids(user) == ["w1", "t"] and f"(7 {NOT_SHOWN}" in user


def test_an_older_message_that_a_shown_message_quotes_stays_readable(root):
    j, bs, trigger = chat(root, reply_to="d1")
    user = prompt(j, bs, trigger, max_earlier_messages=1)
    assert chat_ids(user) == ["d1", "d5", "w0", "w1", "t"] and f"(4 {NOT_SHOWN}" in user
    assert '"reply_to": "d1"' in user and "sudah dibaca 1" in user


def test_a_quote_of_a_message_that_was_not_fetched_adds_nothing(root):
    j, bs, trigger = chat(root, reply_to="not-in-the-store")
    assert chat_ids(prompt(j, bs, trigger, max_earlier_messages=1)) == ["d5", "w0", "w1", "t"]


def test_the_size_limit_still_works_after_the_cap_and_gives_one_total(root):
    j, _ = make(root, [])
    for n in range(8):
        j.store_only(msg(f"lama {n} " + "x" * 300, mid=f"d{n}", minute=n))
    bs = j.store.for_business("alpha")
    bs.mark_decided(GROUP, "d7")
    trigger = msg("@Jarvis ringkas dong", mid="t", minute=20, mentions_jarvis=True)
    j.store_only(trigger)
    user = prompt(j, bs, trigger, max_earlier_messages=5, max_user_prompt_chars=3000)
    kept = chat_ids(user)
    assert len(user) <= 3000 and kept[-1] == "t" and 1 < len(kept) < 6
    assert kept[:-1] == [f"d{n}" for n in range(9 - len(kept), 8)]  # the newest stay
    assert f"({9 - len(kept)} {NOT_SHOWN}" in user and user.count(NOT_SHOWN) == 1


def test_the_routers_prompt_is_the_same_with_and_without_the_cap(root):
    j, bs, trigger = chat(root)
    brief = prompt(j, bs, trigger, brief=True)
    assert brief == prompt(j, bs, trigger, brief=True, max_earlier_messages=0)
    assert chat_ids(brief) == ALL and NOT_SHOWN not in brief


@pytest.mark.parametrize("bad", [-1, 1.5, "3", True])
def test_a_cap_that_is_not_a_whole_number_from_zero_up_is_refused(tmp_path, bad):
    write_settings(tmp_path, max_earlier_messages=bad)
    with pytest.raises(ValueError, match="max_earlier_messages"):
        load_settings(tmp_path)


def test_the_settings_file_may_set_the_cap_or_say_null(tmp_path):
    assert load_settings(write_settings(tmp_path, max_earlier_messages=4)).caps["max_earlier_messages"] == 4
    assert load_settings(write_settings(tmp_path, max_earlier_messages=None)).caps["max_earlier_messages"] is None


def _brain(role, system, user, schema):
    return {"route": "assistant", "reason": ""} if role == "router" else reply()


def _turns(root, **caps):
    """Three messages decided one by one, then a burst of two and the newest."""
    j, client = make_toko(root, _brain, settings=with_caps(root, free_route=False, **caps))
    for n in range(3):
        j.handle(toko_msg(f"pesanan nomor {n} sudah dikirim", mid=f"d{n}", minute=n))
    bs = j.store.for_business("demo-toko")
    assert all(bs.message(TOKO_GROUP, f"d{n}")["decided"] for n in range(3))
    j.store_only(toko_msg("oh iya satu lagi", mid="w0", minute=10))
    del client.calls[:]
    j.handle(toko_msg("yang itu ak antar besok", mid="t", minute=11))
    return {c["role"]: c["user"] for c in client.calls}


def test_through_a_whole_turn_the_specialist_sees_fewer_earlier_messages_and_the_router_sees_the_same(root):
    plain, capped = _turns(root), _turns(root, max_earlier_messages=1)
    assert set(plain) == set(capped) == {"router", "assistant"}
    assert chat_ids(plain["assistant"]) == ["d0", "d1", "d2", "w0", "t"]
    assert chat_ids(capped["assistant"]) == ["d2", "w0", "t"] and f"(2 {NOT_SHOWN}" in capped["assistant"]
    assert capped["router"] == plain["router"] and chat_ids(capped["router"]) == ["d0", "d1", "d2", "w0", "t"]
