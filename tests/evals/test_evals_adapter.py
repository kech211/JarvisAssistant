"""The adapter: a case becomes seeded tasks, stored history and one handled message."""

from __future__ import annotations

from datetime import datetime

import pytest

from jarvis.evals import adapter
from jarvis.types import IncomingMessage
from jarvis.websearch import FixedSearcher


def test_messages_carry_group_sender_ids_and_text(case_by_id, toko):
    msgs = adapter.case_to_messages(case_by_id["E01"], toko)
    assert all(isinstance(m, IncomingMessage) for m in msgs)
    assert {m.group_id for m in msgs} == {"sim:example-toko"}  # the business's first group
    assert [m.sender_id for m in msgs] == ["sim:wulan", "sim:santi", "sim:dimas"]  # each member's first id
    assert [m.message_id for m in msgs] == ["m1", "m2", "m3"]
    first = msgs[0]
    assert first.kind == "photo"
    assert first.text.startswith("akhirnya lunas")  # the caption
    assert first.image_shows == "bukti transfer bank"
    assert first.mentions_jarvis is False
    assert first.sent_at == datetime.fromisoformat("2027-03-02T09:10:00+07:00")


def test_last_message_is_sent_exactly_at_now(all_cases, toko):
    for case in all_cases:
        msgs = adapter.case_to_messages(case, toko)
        now = datetime.fromisoformat(case["now"])
        assert msgs[-1].sent_at == now, case["id"]
        assert msgs[-1].sent_at.tzinfo is not None
        assert all(m.sent_at <= now for m in msgs), case["id"]
        assert len({m.message_id for m in msgs}) == len(msgs), case["id"]


def test_a_time_later_than_now_belongs_to_the_day_before(toko):
    case = {"now": "2027-01-05T08:05:00+07:00", "chat": [
        {"time": "21.30", "from": "Santi", "type": "text", "text": "besok ya"},
        {"time": "08.00", "from": "Wulan", "type": "text", "text": "pagi"},
        {"time": "08.05", "from": "Santi", "type": "text", "text": "@Jarvis catat", "mentions": ["Jarvis"]},
    ]}
    msgs = adapter.case_to_messages(case, toko)
    assert msgs[0].sent_at == datetime.fromisoformat("2027-01-04T21:30:00+07:00")
    assert msgs[1].sent_at == datetime.fromisoformat("2027-01-05T08:00:00+07:00")
    assert msgs[2].sent_at == datetime.fromisoformat("2027-01-05T08:05:00+07:00")
    assert msgs[2].mentions_jarvis is True


def test_voice_reply_to_ids_forwarded_and_jarvis_sender(case_by_id, toko):
    voice = adapter.case_to_messages(case_by_id["G05"], toko)[0]
    assert voice.kind == "voice" and voice.text.startswith("Dim, tolong ya hari Kamis")

    quote = adapter.case_to_messages(case_by_id["G13"], toko)
    assert [m.message_id for m in quote] == ["k1", "m2"]
    assert quote[1].reply_to == "k1"

    forwarded = adapter.case_to_messages(case_by_id["G01"], toko)
    assert [m.forwarded for m in forwarded] == [True, False, False]

    with_jarvis = adapter.case_to_messages(case_by_id["G14"], toko)
    assert with_jarvis[0].sender_id == "sim:jarvis" and with_jarvis[0].message_id == "j1"

    photo_without_caption = adapter.case_to_messages(case_by_id["G15"], toko)[1]
    assert photo_without_caption.kind == "photo" and photo_without_caption.text == ""
    assert photo_without_caption.image_shows == "tabel rekap penjualan harian"


def test_a_name_that_is_not_on_the_roster_arrives_as_an_unknown_sender(toko):
    case = {"now": "2027-01-05T08:05:00+07:00", "chat": [{"time": "08.05", "from": "Tamu Baru", "text": "halo"}]}
    assert adapter.case_to_messages(case, toko)[0].sender_id == "sim:unknown-tamu-baru"


def test_the_business_comes_from_the_case_file_not_from_code(tmp_path, helpers):
    import json

    from jarvis.evals import runner

    assert adapter.business_key_of({"business": "Toko Maju"}) == "toko maju"  # the name, lower-cased
    assert adapter.business_key_of({"business": "Toko Contoh", "business_key": "example-toko"}) == "example-toko"
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"business": "EXAMPLE-TOKO", "cases": [{"id": "X1"}, {"id": "X2", "business_key": "other"}]}))
    assert [c["business_key"] for c in runner.load_cases(path)] == ["example-toko", "other"]

    jarvis = helpers.FakeJarvis()
    assert adapter.business_for(jarvis, {"business_key": "example-toko"}).key == "example-toko"
    assert adapter.business_for(jarvis, {}).key == "example-toko"  # the only business there is
    with pytest.raises(ValueError, match="nowhere"):
        adapter.business_for(jarvis, {"business_key": "nowhere"})


def test_play_case_seeds_tasks_stores_history_and_handles_the_last(case_by_id, helpers):
    case = case_by_id["G14"]  # has one task already done
    made = []

    def make_jarvis(model):
        made.append(helpers.FakeJarvis(model))
        return made[-1]

    result = adapter.play_case(case, model="the-model", make_jarvis=make_jarvis)
    j = made[0]
    assert len(made) == 1 and j.model == "the-model"
    assert set(j.store.asked_for) == {"example-toko"}
    seeded = j.store.business_store.seeded
    assert [(t["id"], t["status"]) for t in seeded] == [("T1", "done"), ("T6", "open")]
    assert set(seeded[0]) == {"id", "name", "owner", "deadline", "items", "status"}
    assert seeded[0]["items"] == [{"name": "Semen Contoh", "qty": 15, "unit": "sak"}]
    assert [m.message_id for m in j.stored] == ["j1", "m2"]
    assert [m.message_id for m in j.handled] == ["m3"]
    assert result.status == "quiet"


def test_the_web_answers_with_what_the_case_file_says(case_by_id, helpers):
    made = []

    def make_jarvis(model):
        made.append(helpers.FakeJarvis(model))
        return made[-1]

    adapter.play_case(case_by_id["E12"], None, make_jarvis)
    adapter.play_case(case_by_id["E01"], None, make_jarvis)
    with_results, without = made[0].searcher, made[1].searcher
    assert isinstance(with_results, FixedSearcher) and isinstance(without, FixedSearcher)
    assert [r["source"] for r in with_results.search("x")] == ["kurs-contoh-a.example", "kurs-contoh-b.example"]
    assert without.search("x") == []


def test_a_fresh_jarvis_is_made_for_every_case(case_by_id, helpers):
    made = []

    def make_jarvis(model):
        made.append(helpers.FakeJarvis(model))
        return made[-1]

    adapter.play_case(case_by_id["E01"], None, make_jarvis)
    adapter.play_case(case_by_id["E02"], None, make_jarvis)
    assert len(made) == 2 and made[0] is not made[1]


def test_a_history_line_from_nobody_on_the_roster_makes_the_case_an_error(helpers):
    from jarvis.evals import runner
    case = {"id": "H1", "now": "2027-01-05T08:05:00+07:00", "open_tasks": [], "business_key": "example-toko",
            "chat": [{"time": "08.00", "from": "Santy", "text": "besok antar ya"},  # a typo in the name
                     {"time": "08.05", "from": "Dimas", "text": "siap bu"}],
            "expected": {"outcome": "quiet", "actions": [], "reply": {"kind": "none"}, "handler": None}}
    record = runner.run_case(case, runner.ScriptedQuietClient(), lambda model: helpers.FakeJarvis(model))
    assert record["state"] == "error" and "Santy" in record["error"] and "roster" in record["error"]
    case["chat"][0]["from"] = "Jarvis"  # Jarvis's own lines are fine
    assert runner.run_case(case, runner.ScriptedQuietClient(), lambda model: helpers.FakeJarvis(model))["state"] == "passed"


def test_history_that_jarvis_already_answered_is_not_an_open_burst(case_by_id):
    """In live use a message Jarvis answered was decided. The adapter says
    the same of the history, so an old mention does not count as spoken-to."""
    from jarvis.evals import runner
    from jarvis.models import ScriptedClient
    case = {"id": "H2", "now": "2027-01-05T09:00:00+07:00", "open_tasks": [], "business_key": "example-toko",
            "chat": [{"time": "08.00", "from": "Santi", "text": "@Jarvis hai", "mentions": ["Jarvis"]},
                     {"time": "08.01", "from": "Jarvis", "text": "hai Bu"},
                     {"time": "09.00", "from": "Dimas", "text": "panas ya hari ini"}]}
    client = ScriptedClient([{"route": "quiet", "reason": ""}])
    result = adapter.play_case(case, client, runner.adapter.make_jarvis_from(adapter.REPO_ROOT / "businesses"))
    assert result.status == "quiet" and "mentioned or replied to: no" in client.calls[0]["user"]
    # Without a Jarvis line in between, the mention and the last bubble are one burst.
    del case["chat"][1]
    client = ScriptedClient([{"route": "assistant", "reason": ""}, {"actions": [], "reply": {"kind": "answer", "text": "iya Mas"}}])
    result = adapter.play_case(case, client, runner.adapter.make_jarvis_from(adapter.REPO_ROOT / "businesses"))
    assert result.reply.text == "iya Mas" and "mentioned or replied to: yes" in client.calls[0]["user"]
