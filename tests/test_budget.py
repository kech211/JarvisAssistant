"""The spending counter: one price table, the overall cap, and a limit per
business. The two businesses are the invented ones in tests/fixtures."""

import logging

import pytest

from jarvis import costs
from jarvis.models import ScriptedClient
from jarvis.pipeline import Jarvis
from jarvis.settings import Settings
from jarvis.store import Store
from jarvis.types import ModelError, ModelReply
from jarvis.whatsapp import budget as budgets
from jarvis.whatsapp.budget import Budget, BudgetedClient, BudgetedSearcher, charge, parse_limits
from jarvis.whatsapp.config import ConfigError
from jarvis.whatsapp.state import State
from tests.conftest import FIXTURES, NOW, msg, new_task, reply

TOKO, BAKERY = "demo-toko", "demo-bakery"
PRICES = {"small": {"input": 1.0, "output": 5.0, "cache_read": 0.1, "cache_write": 1.25},
          "big": {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5}}
AT = NOW.isoformat(timespec="seconds")


def settings(**more):
    return Settings(prices=PRICES, web_search_per_use=0.01, models={"assistant": "big", "router": "small"}, **more)


def answer(data=None, input_tokens=100_000, output_tokens=5_000, **more):
    """An Assistant answer that costs $0.25 at the "big" price."""
    return ModelReply(data=data if data is not None else reply(), model="big", input_tokens=input_tokens,
                      output_tokens=output_tokens, **more)


def call(client, role="assistant", system="s", user="u"):
    return client.complete(role=role, system=system, user=user, schema={})


def budget_on(db, limit=5.0, **more):
    return Budget(State(db), limit, settings=more.pop("settings", settings()), **more)


def toko(text="@Jarvis catat kirim cat", mid="m1"):
    return msg(text, sender="sim:hadi", group="sim:demo-toko", mid=mid, mentions_jarvis=True)


def bakery(text="@Jarvis catat pesan tepung", mid="b1"):
    return msg(text, sender="sim:rina", group="sim:demo-bakery", mid=mid, mentions_jarvis=True)


# --- prices: one table, the one in settings.json ----------------------------
def test_plain_input_cache_reads_and_output_are_charged_at_their_own_prices():
    s = settings()
    assert charge(s, model="big", input_tokens=1_000_000) == pytest.approx(2.0)  # plain input: the input price
    assert charge(s, model="small", output_tokens=1_000_000) == pytest.approx(5.0)
    assert charge(s, model="big", input_tokens=1_000_000, cached_tokens=1_000_000) == pytest.approx(0.2)
    assert charge(s, model="big-20261001", input_tokens=1_000_000) == pytest.approx(2.0)  # a dated id finds its price


def test_cache_writes_cost_the_five_minute_price_and_the_hour_price_only_for_an_hour_long_cache():
    s = settings()
    assert charge(s, model="big", role="assistant", input_tokens=1_000_000, cache_write_tokens=1_000_000) == pytest.approx(2.5)
    hour = settings(cache_ttl={"assistant": "1h"})
    assert charge(hour, model="big", role="assistant", input_tokens=1_000_000, cache_write_tokens=1_000_000) == pytest.approx(4.0)
    assert charge(hour, model="big", role="router", input_tokens=1_000_000, cache_write_tokens=1_000_000) == pytest.approx(2.5)
    named = Settings(prices={"big": {**PRICES["big"], "cache_write_1h": 3.0}}, cache_ttl={"assistant": "1h"})
    assert charge(named, model="big", role="assistant", input_tokens=1_000_000, cache_write_tokens=1_000_000) == pytest.approx(3.0)


def test_the_counter_and_the_report_price_a_call_with_the_same_function():
    s = settings(cache_ttl={"router": "1h"})
    for role, model in (("router", "small"), ("assistant", "big")):
        logged = {"model": model, "role": role, "input_tokens": 1_000_000, "output_tokens": 100_000,
                  "cached_tokens": 600_000, "cache_write_tokens": 100_000, "ok": 1}
        assert charge(s, model=model, role=role, input_tokens=1_000_000, output_tokens=100_000, cached_tokens=600_000,
                      cache_write_tokens=100_000) == pytest.approx(costs.cost_of(logged, s))
    assert not hasattr(budgets, "PRICES")  # no second price table


def test_a_model_without_a_price_is_charged_like_the_dearest_never_as_free():
    s = settings()
    known = max(charge(s, model=name, input_tokens=1_000_000, output_tokens=1_000_000) for name in PRICES)
    assert charge(s, model="some-new-model", input_tokens=1_000_000, output_tokens=1_000_000) > known
    assert charge(s, model="", input_tokens=1_000_000) == pytest.approx(budgets.UNKNOWN_MODEL["input"])
    # A settings file whose dearest model costs more than the fixed guess: the dearer of the two counts.
    costly = Settings(prices={"gold": {"input": 100.0, "output": 500.0, "cache_read": 10.0, "cache_write": 125.0}})
    assert charge(costly, model="some-new-model", input_tokens=1_000_000) == pytest.approx(100.0)
    assert charge(Settings(), model="anything", output_tokens=1_000_000) == pytest.approx(budgets.UNKNOWN_MODEL["output"])


class Search:
    """A pretend web search that reports what it used, as the real one does."""

    available = True
    last_usage = None

    def __init__(self, usage=None, error=None):
        self._usage, self._error = usage, error

    def search(self, query):
        self.last_usage = self._usage
        if self._error:
            raise self._error
        return []


def test_a_web_search_costs_its_fee_per_search_plus_its_tokens(tmp_path):
    budget = budget_on(tmp_path / "j.db")
    used = {"model": "small", "input_tokens": 1_000_000, "output_tokens": 0, "web_searches": 2,
            "requests": [{"input_tokens": 1_000_000, "output_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0,
                          "web_searches": 2, "ok": True}]}
    searcher = BudgetedSearcher(Search(used), budget)
    assert searcher.search("harga lem") == [] and searcher.last_usage["web_searches"] == 2 and searcher.available
    assert budget.spent() == pytest.approx(2 * 0.01 + 1.0)
    BudgetedSearcher(Search(None), budget).search("q")  # nothing reported: one fee, never nothing
    assert budget.spent() == pytest.approx(3 * 0.01 + 1.0)


def test_a_web_search_has_a_fee_even_when_settings_name_none(tmp_path):
    budget = budget_on(tmp_path / "j.db", settings=Settings(prices=PRICES))
    BudgetedSearcher(Search(None), budget).search("q")
    assert budget.spent() == pytest.approx(budgets.SEARCH_USD)


def test_a_web_search_that_timed_out_is_charged_a_generous_guess(tmp_path):
    budget = budget_on(tmp_path / "j.db")
    failed = {"model": "small", "input_tokens": 0, "output_tokens": 0, "web_searches": 0,
              "requests": [{"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0,
                            "web_searches": 0, "ok": False, "maybe_billed": True}]}
    with pytest.raises(ModelError):
        BudgetedSearcher(Search(failed, ModelError("the model did not answer within 90 seconds")), budget).search("q")
    guess = charge(settings(), model="small", role="searcher", input_tokens=budgets.GUESSED_SEARCH_INPUT_TOKENS,
                   output_tokens=budgets.GUESSED_OUTPUT_TOKENS)
    assert budget.spent() == pytest.approx(0.01 + guess) and guess > 0.05
    # A search request that was refused outright (not maybe billed) costs the one fee only.
    refused = {**failed, "requests": [{**failed["requests"][0], "maybe_billed": False}]}
    before = budget.spent()
    with pytest.raises(ModelError):
        BudgetedSearcher(Search(refused, ModelError("API error 500: nope")), budget).search("q")
    assert budget.spent() == pytest.approx(before + 0.01)


# --- calls that failed ------------------------------------------------------
def guess_for(system, user):
    size = (len(system) + len(user)) // 2
    return charge(settings(), model="big", role="assistant", input_tokens=size, cache_write_tokens=size,
                  output_tokens=budgets.GUESSED_OUTPUT_TOKENS)


def test_an_unusable_answer_is_charged_a_generous_guess_and_a_refused_key_nothing(tmp_path):
    budget = budget_on(tmp_path / "j.db")
    refused = ModelError("the API key is missing or was refused: set ANTHROPIC_API_KEY in the environment")
    refused.maybe_billed = False
    client = BudgetedClient(ScriptedClient([refused, ModelError("model stopped with stop_reason=max_tokens")]),
                            budget, {"assistant": "big"})
    with pytest.raises(ModelError):
        call(client, system="s" * 1000, user="u" * 1000)
    assert budget.spent() == 0
    with pytest.raises(ModelError):
        call(client, system="s" * 1000, user="u" * 1000)
    assert budget.spent() == pytest.approx(guess_for("s" * 1000, "u" * 1000)) and budget.spent() > 0.08


def test_a_timed_out_call_is_charged_a_generous_guess_not_treated_as_never_run(tmp_path):
    budget = budget_on(tmp_path / "j.db")
    # The words alone ("API error", "connection") would say "never ran"; what the client knows counts.
    for words in ("the model did not answer within 90 seconds", "API error 500: nope",
                  "connection to the API failed: line down"):
        timed_out = ModelError(words)
        timed_out.attempts, timed_out.seconds, timed_out.maybe_billed = 2, 182.0, True
        before = budget.spent()
        with pytest.raises(ModelError):
            call(BudgetedClient(ScriptedClient([timed_out]), budget, {"assistant": "big"}), system="s" * 1000,
                 user="u" * 1000)
        assert budget.spent() - before == pytest.approx(guess_for("s" * 1000, "u" * 1000))
    # And without the client's word, a timeout sentence is still not on the "never ran" list.
    with pytest.raises(ModelError):
        call(BudgetedClient(ScriptedClient([ModelError("the model did not answer within 90 seconds")]), budget,
                            {"assistant": "big"}))
    assert budget.spent() > 3 * guess_for("s" * 1000, "u" * 1000)


def test_a_failure_that_never_reached_a_model_costs_nothing(tmp_path):
    budget = budget_on(tmp_path / "j.db")
    for words in ("rate limit reached: the API asked Jarvis to slow down", "the API rejected the request: nope",
                  "API error 500: nope", "connection to the API failed: line down",
                  "settings.json has no model for role 'poet'"):
        for known in (False, None):  # the client said so, or it said nothing and the words decide
            error = ModelError(words)
            error.maybe_billed = known
            with pytest.raises(ModelError):
                call(BudgetedClient(ScriptedClient([error]), budget))
    assert budget.spent() == 0


# --- the overall cap --------------------------------------------------------
def test_the_overall_cap_stops_every_business(tmp_path, caplog):
    budget = budget_on(tmp_path / "j.db", limit=0.50)
    client = BudgetedClient(ScriptedClient(lambda *a: answer()), budget)
    a, b = client.for_business(TOKO), client.for_business(BAKERY)
    call(a), call(b)  # $0.25 each
    for view in (a, b, client):
        with pytest.raises(ModelError, match="spending limit"):
            call(view)
    with pytest.raises(ModelError, match="spending limit"):
        BudgetedSearcher(Search(None), budget).for_business(BAKERY).search("q")
    assert "SPENDING LIMIT REACHED" in caplog.text and budget.spent() == pytest.approx(0.50)


# --- a limit per business ---------------------------------------------------
def test_a_business_at_its_own_limit_is_stopped_while_the_other_keeps_working(tmp_path, root, caplog):
    db = tmp_path / "j.db"
    scripted = ScriptedClient(lambda *a: answer(reply([new_task("Pesanan")], "ack", "sip")))
    j = Jarvis(root=root, db_path=db, model=scripted, businesses_dir=FIXTURES)
    budget = budget_on(db, limits={TOKO: 0.40}, businesses=[TOKO, BAKERY])
    j.model = BudgetedClient(scripted, budget, j.settings.models)
    assert j.handle(toko(mid="m1")).status == "handled"  # $0.25
    assert j.handle(toko(mid="m2")).status == "handled"  # $0.50: over its $0.40
    stopped = j.handle(toko(mid="m3"))
    assert stopped.status == "error" and "spending limit" in stopped.error and len(scripted.calls) == 2
    assert j.handle(bakery(mid="b1")).status == "handled" and len(scripted.calls) == 3  # the other business works
    assert len(j.store.for_business(TOKO).tasks()) == 2 and len(j.store.for_business(BAKERY).tasks()) == 1
    assert [n["kind"] for n in j.store.for_business(TOKO).attention()] == ["model_error"]
    assert j.store.for_business(BAKERY).attention() == []
    assert budget.spent(TOKO) == pytest.approx(0.50) and budget.spent(BAKERY) == pytest.approx(0.25)
    assert budget.spent() == pytest.approx(0.75)
    assert "SPENDING LIMIT REACHED" in caplog.text
    # What another module reads: exactly this shape, and the old keys as they were.
    notes = State(db).status()
    assert notes["business_spend"] == {TOKO: {"spent": pytest.approx(0.50), "limit": 0.40},
                                       BAKERY: {"spent": pytest.approx(0.25), "limit": None}}
    assert notes["spent_usd"] == pytest.approx(0.75) and notes["spend_limit_usd"] == 5.0


def test_one_business_spending_never_moves_the_other_counter(tmp_path):
    budget = budget_on(tmp_path / "j.db", limits={TOKO: 1.0, BAKERY: 1.0}, businesses=[TOKO, BAKERY])
    client = BudgetedClient(ScriptedClient(lambda *a: answer()), budget)
    for _ in range(3):
        call(client.for_business(BAKERY))
    assert budget.spent(TOKO) == 0 and budget.spent(BAKERY) == pytest.approx(0.75)
    call(client.for_business(BAKERY))  # at $1.00 now
    with pytest.raises(ModelError, match="spending limit"):
        call(client.for_business(BAKERY))
    call(client.for_business(TOKO))  # still free to work
    assert budget.spent(TOKO) == pytest.approx(0.25) and budget.spent(BAKERY) == pytest.approx(1.0)
    # A failed call of one business is charged to that business only.
    with pytest.raises(ModelError):
        call(BudgetedClient(ScriptedClient([ModelError("model reply is not valid JSON")]), budget,
                            {"assistant": "big"}).for_business(TOKO))
    assert budget.spent(BAKERY) == pytest.approx(1.0) and budget.spent(TOKO) > 0.25


def test_a_business_without_a_limit_has_only_the_overall_cap(tmp_path):
    budget = budget_on(tmp_path / "j.db", limit=1.0, limits={TOKO: 0.25}, businesses=[TOKO, BAKERY])
    client = BudgetedClient(ScriptedClient(lambda *a: answer()), budget)
    for _ in range(4):
        call(client.for_business(BAKERY))  # far past the other business's $0.25
    with pytest.raises(ModelError, match=r"spending limit of \$1.00"):
        call(client.for_business(BAKERY))


def test_web_searches_stop_at_the_business_limit_too(tmp_path):
    budget = budget_on(tmp_path / "j.db", limits={TOKO: 0.02}, businesses=[TOKO, BAKERY])
    searcher = BudgetedSearcher(Search(None), budget)
    a, b = searcher.for_business(TOKO), searcher.for_business(BAKERY)
    a.search("q"), a.search("q")  # 2 fees: at its limit
    with pytest.raises(ModelError, match="spending limit"):
        a.search("q")
    assert b.search("q") == [] and b.available is True  # the view shows the brain what the searcher shows
    assert budget.spent(TOKO) == pytest.approx(0.02) and budget.spent(BAKERY) == pytest.approx(0.01)


def test_jarvis_binds_the_model_and_the_search_to_the_business_of_the_message(tmp_path, root):
    seen = []

    class Bound:
        def __init__(self, key=None):
            self.key = key

        def for_business(self, key):
            return Bound(key)

        def complete(self, **request):
            seen.append(self.key)
            return ModelReply(data=reply(), model="scripted")

    j = Jarvis(root=root, db_path=":memory:", model=Bound(), businesses_dir=FIXTURES)
    j.handle(toko()), j.handle(bakery())
    assert seen == [TOKO, BAKERY]


# --- restarts, the recount and the first start ------------------------------
def test_the_totals_survive_a_restart(tmp_path):
    db = tmp_path / "j.db"
    first = budget_on(db, limits={TOKO: 0.50}, businesses=[TOKO, BAKERY])
    client = BudgetedClient(ScriptedClient(lambda *a: answer()), first)
    call(client.for_business(TOKO)), call(client.for_business(TOKO)), call(client.for_business(BAKERY))
    again = budget_on(db, limits={TOKO: 0.50}, businesses=[TOKO, BAKERY])  # a new start on the same file
    assert again.spent() == pytest.approx(0.75) and again.spent(TOKO) == pytest.approx(0.50)
    assert again.spent(BAKERY) == pytest.approx(0.25)
    with pytest.raises(ModelError, match="spending limit"):
        call(BudgetedClient(ScriptedClient(lambda *a: answer()), again).for_business(TOKO))
    raised = budget_on(db, limits={TOKO: 2.0}, businesses=[TOKO, BAKERY])  # the owner raised the limit
    call(BudgetedClient(ScriptedClient(lambda *a: answer()), raised).for_business(TOKO))
    assert State(db).status()["business_spend"][TOKO] == {"spent": pytest.approx(0.75), "limit": 2.0}
    lifted = budget_on(db, businesses=[TOKO, BAKERY])  # and took it away: the spending stays, the limit goes
    assert State(db).status()["business_spend"][TOKO] == {"spent": pytest.approx(0.75), "limit": None}
    assert lifted.spent(TOKO) == pytest.approx(0.75)


def logged(db):
    """A call log worth $2.00 for the toko and $0.50 for the bakery, plus a web search fee."""
    store = Store(db)
    store.for_business(TOKO).log_model_call(message_id="m1", role="assistant", model="big", input_tokens=1_000_000,
                                            output_tokens=0, cached_tokens=0, at=AT)
    store.for_business(BAKERY).log_model_call(message_id="b1", role="router", model="small", input_tokens=0,
                                              output_tokens=100_000, cached_tokens=0, at=AT)
    store.for_business(BAKERY).log_model_call(message_id="b1", role="searcher", model="small", input_tokens=0,
                                              output_tokens=0, cached_tokens=0, web_searches=1, at=AT)
    return store


def test_the_first_start_seeds_each_business_from_the_call_log_and_leaves_the_total_alone(tmp_path, caplog):
    db = tmp_path / "j.db"
    store = logged(db)
    State(db).set_status(spent_usd=3.0)  # the counter of the version before this one
    with caplog.at_level(logging.INFO):
        budget = budget_on(db, calls=store.all_model_calls, businesses=[TOKO, BAKERY, "new-shop"])
    assert budget.spent() == pytest.approx(3.0)  # never changed silently
    assert budget.spent(TOKO) == pytest.approx(2.0) and budget.spent(BAKERY) == pytest.approx(0.51)
    assert budget.spent("new-shop") == 0
    assert "The spending counter says $3.00. The call log adds up to $2.51." in caplog.text
    # The seed happens once: later starts keep what the counter has, whatever the log says.
    call(BudgetedClient(ScriptedClient(lambda *a: answer()), budget).for_business(TOKO))
    again = budget_on(db, calls=store.all_model_calls, businesses=[TOKO, BAKERY])
    assert again.spent(TOKO) == pytest.approx(2.25) and again.spent() == pytest.approx(3.25)


def test_a_call_in_the_log_without_a_price_is_seeded_like_the_dearest(tmp_path):
    db = tmp_path / "j.db"
    store = Store(db)
    store.for_business(TOKO).log_model_call(message_id="m1", role="assistant", model="some-new-model",
                                            input_tokens=1_000_000, output_tokens=0, cached_tokens=0, at=AT)
    assert budget_on(db, calls=store.all_model_calls).spent(TOKO) == pytest.approx(budgets.UNKNOWN_MODEL["input"])


def test_the_recount_happens_only_when_asked_and_once_per_label(tmp_path, caplog):
    db = tmp_path / "j.db"
    store = logged(db)
    State(db).set_status(spent_usd=3.0, business_spend={TOKO: {"spent": 9.0, "limit": None}})
    plain = budget_on(db, calls=store.all_model_calls, businesses=[TOKO, BAKERY])
    assert plain.spent() == pytest.approx(3.0) and plain.spent(TOKO) == pytest.approx(9.0)  # nothing asked, nothing recounted
    with caplog.at_level(logging.INFO):
        first = budget_on(db, calls=store.all_model_calls, businesses=[TOKO, BAKERY], recount="2026-12-fix")
    assert first.spent() == pytest.approx(2.51) and first.spent(TOKO) == pytest.approx(2.0)
    assert first.spent(BAKERY) == pytest.approx(0.51)
    assert "RECOUNT '2026-12-fix': the spending counter was $3.00 and is now $2.51" in caplog.text
    assert State(db).status()["spend_recount_label"] == "2026-12-fix"
    # The same label on the next start does nothing, even though the counter has moved on.
    call(BudgetedClient(ScriptedClient(lambda *a: answer()), first).for_business(TOKO))  # not in the call log here
    same = budget_on(db, calls=store.all_model_calls, businesses=[TOKO, BAKERY], recount="2026-12-fix")
    assert same.spent() == pytest.approx(2.76) and same.spent(TOKO) == pytest.approx(2.25)
    # A new label recounts once more.
    other = budget_on(db, calls=store.all_model_calls, businesses=[TOKO, BAKERY], recount="second")
    assert other.spent() == pytest.approx(2.51) and other.spent(TOKO) == pytest.approx(2.0)


def test_a_recount_without_a_call_log_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="JARVIS_SPEND_RECOUNT"):
        budget_on(tmp_path / "j.db", recount="label")


def test_a_budget_made_the_old_way_still_works(tmp_path):
    budget = Budget(State(tmp_path / "j.db"), 0.50)  # the shipped settings.json, no businesses, no call log
    assert (budget.limit, budget.spent()) == (0.50, 0.0)
    assert State(tmp_path / "j.db").status()["business_spend"] == {}


# --- JARVIS_SPEND_LIMITS_USD ------------------------------------------------
def test_the_limits_are_read_from_one_line():
    assert parse_limits("alpha=3,beta=1.5") == {"alpha": 3.0, "beta": 1.5}
    assert parse_limits(" alpha = 3 , beta=0 ,") == {"alpha": 3.0, "beta": 0.0}
    assert parse_limits("") == {} and parse_limits(None) == {} and parse_limits("  ") == {}
    assert parse_limits("alpha=3", known=["alpha", "beta"]) == {"alpha": 3.0}


@pytest.mark.parametrize("text", ["alpha", "alpha=", "=3", "alpha=three", "alpha=-1", "alpha=3;beta=1", "alpha=3,alpha=4",
                                  "alpha=nan", "alpha=inf", "alpha=1=2"])
def test_a_malformed_limit_stops_the_start_with_a_plain_sentence(text):
    with pytest.raises(ConfigError, match="JARVIS_SPEND_LIMITS_USD"):
        parse_limits(text)


def test_a_limit_for_a_business_that_does_not_exist_is_refused():
    with pytest.raises(ConfigError, match="JARVIS_SPEND_LIMITS_USD names a business that does not exist"):
        parse_limits("alpha=3,gamma=1", known=["alpha", "beta"])


# --- how the live program sets it up ----------------------------------------
def test_the_live_start_reads_both_limits_from_the_environment_and_wraps_jarvis(tmp_path, root):
    from jarvis.whatsapp.__main__ import put_under_budget, spending_limits

    db = tmp_path / "j.db"
    scripted = ScriptedClient(lambda *a: answer())
    j = Jarvis(root=root, db_path=db, model=scripted, businesses_dir=FIXTURES)
    j.store.for_business(BAKERY).log_model_call(message_id="b0", role="assistant", model="test-big-model",
                                                input_tokens=0, output_tokens=0, cached_tokens=0, at=AT)
    env = {"JARVIS_SPEND_LIMIT_USD": "7", "JARVIS_SPEND_LIMITS_USD": f"{TOKO}=0", "JARVIS_SPEND_RECOUNT": "first"}
    budget = put_under_budget(j, str(db), env)
    assert (budget.limit, budget.limits) == (7.0, {TOKO: 0.0}) and budget.settings is j.settings
    assert j.handle(toko()).status == "error" and scripted.calls == []  # a limit of 0 switches a business off
    assert j.handle(bakery()).status == "handled"
    notes = State(db).status()
    assert set(notes["business_spend"]) == {TOKO, BAKERY} and notes["spend_recount_label"] == "first"
    assert spending_limits({}) == (5.0, {})
    with pytest.raises(ConfigError, match="JARVIS_SPEND_LIMIT_USD must be a number"):
        spending_limits({"JARVIS_SPEND_LIMIT_USD": "lots"})
    with pytest.raises(ConfigError, match="does not exist"):
        put_under_budget(j, str(db), {"JARVIS_SPEND_LIMITS_USD": "no-such-shop=1"})
