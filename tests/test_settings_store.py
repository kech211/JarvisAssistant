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
