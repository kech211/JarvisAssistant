"""The cost report: python -m jarvis.costs."""

from datetime import datetime, timedelta, timezone

import pytest

from jarvis import costs
from jarvis.settings import Settings, load_settings
from jarvis.store import Store
from tests.conftest import NOW, REPO, msg

PRICES = {"small": {"input": 1.0, "output": 5.0, "cache_read": 0.1, "cache_write": 1.25},
          "big": {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5}}
AT = NOW.isoformat(timespec="seconds")


def filled(path=":memory:"):
    store = Store(path)
    bs = store.for_business("alpha")
    bs.save_message(msg(mid="m1"), sender="Ana")
    bs.save_message(msg(mid="m2", minute=1), sender="Ana")
    bs.save_message(msg(mid="j1", minute=2), sender="Jarvis")  # Jarvis's own message is not an incoming one
    # input_tokens is the whole prompt: 1,000,000 = 600,000 read from cache + 100,000 written + 300,000 at full price
    bs.log_model_call(message_id="m1", role="router", model="small", input_tokens=1_000_000, output_tokens=100_000,
                      cached_tokens=600_000, cache_write_tokens=100_000, at=AT)
    bs.log_model_call(message_id="m1", role="assistant", model="big-20261001", input_tokens=500_000,
                      output_tokens=200_000, cached_tokens=0, at=AT)
    bs.log_model_call(message_id="m2", role="assistant", model="big", input_tokens=0, output_tokens=0,
                      cached_tokens=0, ok=False, at=AT)
    return store


def test_totals_per_role_and_the_estimated_cost():
    s = costs.summarize(filled(), Settings(prices=PRICES))
    router, assistant = s["roles"]["router"], s["roles"]["assistant"]
    assert {k: router[k] for k in costs.COUNTED} == {"calls": 1, "failed": 0, "input": 300_000,
                                                      "cache_read": 600_000, "cache_write": 100_000, "output": 100_000,
                                                      "web_searches": 0}
    assert router["usd"] == pytest.approx(0.3 * 1.0 + 0.6 * 0.1 + 0.1 * 1.25 + 0.1 * 5.0)
    assert (assistant["calls"], assistant["failed"]) == (2, 1)  # a failed call is counted
    assert assistant["usd"] == pytest.approx(0.5 * 2.0 + 0.2 * 10.0)  # a dated model id still finds its price
    assert s["total"]["usd"] == pytest.approx(router["usd"] + assistant["usd"]) and s["total"]["calls"] == 3
    assert s["messages"] == 2 and s["per_message"] == pytest.approx(s["total"]["usd"] / 2)


def test_a_model_without_a_price_is_named_and_not_guessed():
    s = costs.summarize(filled(), Settings(prices={"small": PRICES["small"]}))
    assert s["unpriced"] == ["big", "big-20261001"] and s["roles"]["assistant"]["usd"] == 0
    assert "Tokens NOT in the cost" in costs.report(s, "t") and "big-20261001" in costs.report(s, "t")


def test_a_web_search_by_a_model_without_a_price_still_has_its_fee_counted():
    store = filled()
    store.for_business("alpha").log_model_call(message_id="m2", role="searcher", model="unknown-search", input_tokens=1_000_000,
                                               output_tokens=0, cached_tokens=0, web_searches=3, at=AT)
    before = costs.summarize(filled(), Settings(prices=PRICES))["total"]["usd"]
    s = costs.summarize(store, Settings(prices=PRICES, web_search_per_use=0.01))
    assert s["unpriced"] == ["unknown-search"]
    assert s["roles"]["searcher"]["usd"] == pytest.approx(0.03) and s["total"]["usd"] == pytest.approx(before + 0.03)
    assert "Tokens NOT in the cost (no price in settings.json for): unknown-search" in costs.report(s, "t")


def test_an_hour_long_cache_is_priced_at_twice_the_input_price_for_writing():
    s = costs.summarize(filled(), Settings(prices=PRICES, cache_ttl={"router": "1h"}))
    assert s["roles"]["router"]["usd"] == pytest.approx(0.3 * 1.0 + 0.6 * 0.1 + 0.1 * 2.0 + 0.1 * 5.0)


def test_days_keeps_only_recent_calls_and_messages():
    store = filled()
    old = (NOW - timedelta(days=10)).isoformat(timespec="seconds")
    store.for_business("alpha").log_model_call(message_id="m0", role="router", model="small", input_tokens=5,
                                               output_tokens=5, cached_tokens=0, at=old)
    store.for_business("alpha").save_message(msg(mid="m0", minute=-10 * 24 * 60), sender="Ana")
    now = (NOW + timedelta(hours=1)).astimezone(timezone.utc)
    assert costs.summarize(store, Settings(prices=PRICES), days=7, now=now)["total"]["calls"] == 3
    assert costs.summarize(store, Settings(prices=PRICES), days=7, now=now)["messages"] == 2
    everything = costs.summarize(store, Settings(prices=PRICES))
    assert (everything["total"]["calls"], everything["messages"]) == (4, 3)


def test_the_command_prints_a_plain_report(tmp_path, capsys):
    (tmp_path / "settings.json").write_text('{"prices": {"small": {"input": 1, "output": 5, "cache_read": 0.1,'
                                            ' "cache_write": 1.25}, "big": {"input": 2, "output": 10}}}')
    filled(tmp_path / "j.db").close()
    assert costs.main(["--db", str(tmp_path / "j.db"), "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "all time" in out and "router" in out and "TOTAL" in out and "Cache write" in out
    assert "600,000" in out and "Incoming messages: 2" in out
    assert "Average cost per incoming message: $" in out and "check current prices" in out


def test_no_database_and_an_empty_one_are_said_plainly(tmp_path, capsys):
    assert costs.main(["--db", str(tmp_path / "none.db"), "--root", str(tmp_path)]) == 1
    assert "no database" in capsys.readouterr().out and not (tmp_path / "none.db").exists()
    Store(tmp_path / "empty.db").close()
    assert costs.main(["--db", str(tmp_path / "empty.db"), "--root", str(tmp_path), "--days", "7"]) == 0
    out = capsys.readouterr().out
    assert "last 7 days" in out and "No model calls" in out


def test_the_fee_per_web_search_is_added_to_the_searcher_row_and_the_total():
    store = filled()
    store.for_business("alpha").log_model_call(message_id="m2", role="searcher", model="small", input_tokens=1_000_000,
                                               output_tokens=0, cached_tokens=0, web_searches=3, at=AT)
    before = costs.summarize(filled(), Settings(prices=PRICES))["total"]["usd"]
    s = costs.summarize(store, Settings(prices=PRICES, web_search_per_use=0.01))
    assert s["roles"]["searcher"]["web_searches"] == 3 and s["total"]["web_searches"] == 3
    assert s["roles"]["searcher"]["usd"] == pytest.approx(1.0 + 3 * 0.01)
    assert s["total"]["usd"] == pytest.approx(before + 1.0 + 0.03)
    assert "Web searches" in costs.report(s, "t")
    assert costs.summarize(store, Settings(prices=PRICES))["roles"]["searcher"]["usd"] == pytest.approx(1.0)  # no fee set


def test_the_real_settings_file_prices_a_web_search():
    s = load_settings(REPO)
    assert s.web_search_per_use == 0.01 and "web_search_per_use" not in s.prices  # a fee, not a model


def test_the_real_settings_file_has_a_price_for_every_model_it_uses():
    s = load_settings(REPO)
    for model in set(s.models.values()):
        price = costs.price_for(model, s.prices)
        assert price and all(price[k] > 0 for k in ("input", "output", "cache_read", "cache_write")), model
