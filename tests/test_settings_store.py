import json

from jarvis.settings import DEFAULT_CAPS, load_settings
from jarvis.store import Store
from tests.conftest import REPO, TEST_SETTINGS, msg, write_settings


def test_settings_are_read_from_the_file(tmp_path):
    s = load_settings(write_settings(tmp_path, max_open_tasks=7))
    assert s.models == TEST_SETTINGS["models"] and s.effort == TEST_SETTINGS["effort"]
    assert s.max_output_tokens == TEST_SETTINGS["max_output_tokens"]
    assert s.caps["max_open_tasks"] == 7 and s.caps["max_reply_chars"] == 600
    # Caps the file leaves out get a default, so a short file still works.
    assert s.caps["max_message_chars"] == 1500 and s.caps["max_user_prompt_chars"] == 24000
    assert s.caps["max_items_shown_per_task"] == 30 and s.caps["max_notes_shown_per_task"] == 3
    assert load_settings(tmp_path / "nowhere").models == {}


def test_cache_lifetime_and_prices_are_optional_and_checked(tmp_path):
    import pytest
    s = load_settings(write_settings(tmp_path))
    assert s.cache_ttl == {} and s.prices == {} and s.caps["sqlite_busy_timeout_ms"] == 5000
    (tmp_path / "settings.json").write_text(json.dumps(
        {"cache_ttl": {"router": "1h", "assistant": "off"}, "prices": {"m": {"input": 1, "output": 2}}}))
    s = load_settings(tmp_path)
    assert s.cache_ttl == {"router": "1h", "assistant": "off"} and s.prices["m"]["output"] == 2
    (tmp_path / "settings.json").write_text(json.dumps({"cache_ttl": {"router": "2h"}}))
    with pytest.raises(ValueError, match="cache_ttl"):
        load_settings(tmp_path)


def test_the_web_lookup_caps_have_defaults_and_are_checked(tmp_path):
    import pytest
    s = load_settings(write_settings(tmp_path))
    assert s.caps["max_web_searches_per_lookup"] == 1 and s.caps["max_web_lookups_per_day"] == 10
    assert s.web_search_per_use == 0
    assert load_settings(write_settings(tmp_path, max_web_searches_per_lookup=3, max_web_lookups_per_day=0))
    for name, bad in (("max_web_searches_per_lookup", 0), ("max_web_searches_per_lookup", 4),
                      ("max_web_searches_per_lookup", 1.5), ("max_web_lookups_per_day", -1),
                      ("max_web_lookups_per_day", "10")):
        with pytest.raises(ValueError, match=name):
            load_settings(write_settings(tmp_path, **{name: bad}))


def test_an_older_database_gets_the_web_search_count_column(tmp_path):
    import sqlite3
    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("CREATE TABLE model_calls (id INTEGER PRIMARY KEY, business TEXT NOT NULL, message_id TEXT, role TEXT,"
                " model TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER, at TEXT)")
    old.execute("INSERT INTO model_calls (business, role) VALUES ('alpha', 'searcher')")
    old.commit()
    old.close()
    bs = Store(tmp_path / "old.db").for_business("alpha")
    bs.log_model_call(message_id="m", role="searcher", model="x", input_tokens=1, output_tokens=1, cached_tokens=0,
                      at="2027-01-05T10:00:00+07:00")  # the old way of calling still works
    bs.log_model_call(message_id="m", role="searcher", model="x", input_tokens=1, output_tokens=1, cached_tokens=0,
                      at="2027-01-05T10:00:00+07:00", web_searches=2)
    assert [c["web_searches"] for c in bs.model_calls()] == [0, 0, 2]


def test_web_lookups_are_counted_per_business_since_a_moment():
    from datetime import datetime, timedelta, timezone
    store = Store(":memory:")
    alpha, beta = store.for_business("alpha"), store.for_business("beta")
    wib = timezone(timedelta(hours=7))
    midnight = datetime(2027, 1, 5, 0, 0, tzinfo=wib)

    def log(bs, mid, at, role="searcher"):
        bs.log_model_call(message_id=mid, role=role, model="x", input_tokens=1, output_tokens=1, cached_tokens=0, at=at)

    log(alpha, "y1", "2027-01-04T23:59:00+07:00")  # yesterday
    log(alpha, "m1", "2027-01-05T00:00:00+07:00")
    log(alpha, "m1", "2027-01-05T00:00:00+07:00")  # every searcher row counts: a resumed lookup is 2
    log(alpha, "m2", "2027-01-04T18:30:00+00:00")  # the same day, written in another timezone
    log(alpha, "m3", "2027-01-05T09:00:00+07:00", role="researcher")  # not a search
    log(beta, "b1", "2027-01-05T09:00:00+07:00")  # another business
    log(alpha, "t1", "2027-01-06T00:00:00+07:00")  # tomorrow
    day = (midnight, midnight + timedelta(days=1))
    assert alpha.web_lookups_between(*day) == 3 and beta.web_lookups_between(*day) == 1


def test_the_real_settings_file_names_a_model_per_role_and_every_cap():
    """Says nothing about WHICH model: swapping one must not fail a test."""
    s = load_settings(REPO)
    assert all(isinstance(s.models.get(role), str) and s.models[role] for role in ("router", "assistant", "judge"))
    raw = json.loads((REPO / "settings.json").read_text(encoding="utf-8"))["caps"]
    assert set(raw) == set(DEFAULT_CAPS) and all(isinstance(v, (int, float)) and v > 0 for v in raw.values())


def test_store_survives_reopening_a_file(tmp_path):
    path = tmp_path / "sub" / "j.db"
    bs = Store(path).for_business("alpha")
    bs.seed_task(name="Tahan lama", items=[{"name": "Cat", "qty": 1.5, "unit": "pail"}])
    assert bs.save_message(msg(), sender="Ana") is True
    assert bs.save_message(msg(), sender="Ana") is False  # same id twice is kept once
    again = Store(path).for_business("alpha")
    assert again.tasks()[0].items == [{"name": "Cat", "qty": 1.5, "unit": "pail"}]
    assert again.message("sim:alpha-group", "m1")["sender"] == "Ana"


def test_tasks_filter_by_status():
    bs = Store(":memory:").for_business("alpha")
    bs.seed_task(name="A")
    bs.seed_task(name="B", status="done")
    assert [t.name for t in bs.tasks()] == ["A", "B"]
    assert [t.name for t in bs.tasks(status="done")] == ["B"]
    assert [t.name for t in bs.tasks(status=["open", "maybe"])] == ["A"]


def test_an_older_database_without_the_knowledge_box_opens_and_keeps_its_tasks(tmp_path):
    path = tmp_path / "old.db"
    Store(path).for_business("alpha").seed_task(name="Kirim cat", owner="Adi")
    import sqlite3
    old = sqlite3.connect(path)
    old.execute("DROP TABLE box_notes")  # the file as it was before the box existed
    old.commit()
    old.close()
    bs = Store(path).for_business("alpha")
    assert [t.name for t in bs.tasks()] == ["Kirim cat"] and bs.box_notes() == []


def test_box_notes_are_replaced_whole_and_stay_with_their_business(tmp_path):
    store = Store(tmp_path / "j.db")
    alpha, beta = store.for_business("alpha"), store.for_business("beta")
    assert alpha.replace_box_notes([("Retur", "10 hari"), ("Ongkir", "gratis \ud83d")], "2027-01-05T03:00:00+00:00")
    assert beta.replace_box_notes([("Retur", "3 hari")], "2027-01-05T03:00:00+00:00")
    assert alpha.box_notes() == [("Retur", "10 hari"), ("Ongkir", "gratis ?")]  # half an emoji is still stored
    assert not alpha.replace_box_notes([("Retur", "10 hari"), ("Ongkir", "gratis ?")], "2027-01-06T03:00:00+00:00")
    assert alpha._rows("SELECT DISTINCT updated_at FROM box_notes WHERE business='alpha'") == [
        {"updated_at": "2027-01-05T03:00:00+00:00"}]  # unchanged: not written again
    assert alpha.replace_box_notes([("Ongkir", "gratis")], "2027-01-06T03:00:00+00:00")
    assert alpha.box_notes() == [("Ongkir", "gratis")] and beta.box_notes() == [("Retur", "3 hari")]
    assert alpha.replace_box_notes([], "2027-01-07T03:00:00+00:00") and alpha.box_notes() == []
    assert Store(tmp_path / "j.db").for_business("beta").box_notes() == [("Retur", "3 hari")]
