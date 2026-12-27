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


def test_every_web_search_request_that_timed_out_is_charged_a_guess_also_when_one_was_answered(tmp_path):
    budget = budget_on(tmp_path / "j.db")
    guess = charge(settings(), model="small", role="searcher", input_tokens=budgets.GUESSED_SEARCH_INPUT_TOKENS,
                   output_tokens=budgets.GUESSED_OUTPUT_TOKENS)
    # Two tries ran into the timeout, the third was answered: its tokens, two guesses, and the fee.
    used = {"model": "small", "input_tokens": 1_000_000, "output_tokens": 0, "web_searches": 1,
            "requests": [{"input_tokens": 1_000_000, "output_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0,
                          "web_searches": 1, "ok": True, "attempts": 3, "timed_out_attempts": 2}]}
    BudgetedSearcher(Search(used), budget).search("q")
    assert budget.spent() == pytest.approx(0.01 + 1.0 + 2 * guess)
    # A lookup of two requests: the first answered after a timeout, the second timed out for good.
    before = budget.spent()
    two = {"model": "small", "input_tokens": 1_000_000, "output_tokens": 0, "web_searches": 1,
           "requests": [{"input_tokens": 1_000_000, "output_tokens": 0, "web_searches": 1, "ok": True,
                         "timed_out_attempts": 1},
                        {"input_tokens": 0, "output_tokens": 0, "web_searches": 0, "ok": False, "maybe_billed": True,
                         "timed_out_attempts": 1}]}
    with pytest.raises(ModelError):
        BudgetedSearcher(Search(two, ModelError("the model did not answer within 240 seconds")), budget).search("q")
    assert budget.spent() - before == pytest.approx(0.01 + 1.0 + 2 * guess)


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


def test_a_request_that_timed_out_is_charged_also_when_a_later_try_was_answered(tmp_path):
    budget = budget_on(tmp_path / "j.db")
    guess = guess_for("s" * 1000, "u" * 1000)
    late = answer(attempts=3, timed_out_attempts=2)  # two tries ran into the timeout, the third was answered
    client = BudgetedClient(ScriptedClient([late, answer()]), budget, {"assistant": "big"}).for_business(TOKO)
    call(client, system="s" * 1000, user="u" * 1000)
    assert budget.spent() == pytest.approx(0.25 + 2 * guess)
    assert budget.spent(TOKO) == pytest.approx(0.25 + 2 * guess)  # on the business's own total as well
    call(client, system="s" * 1000, user="u" * 1000)  # an ordinary answer: its own cost and nothing more
    assert budget.spent() == pytest.approx(0.50 + 2 * guess)


def test_a_failed_call_is_charged_one_guess_for_each_request_that_may_have_been_billed(tmp_path):
    budget = budget_on(tmp_path / "j.db")
    guess = guess_for("s" * 1000, "u" * 1000)

    def failing(words, **said):
        error = ModelError(words)
        for name, value in said.items():
            setattr(error, name, value)
        before = budget.spent()
        with pytest.raises(ModelError):
            call(BudgetedClient(ScriptedClient([error]), budget, {"assistant": "big"}), system="s" * 1000, user="u" * 1000)
        return (budget.spent() - before) / guess

    timeout = "the model did not answer within 240 seconds"
    assert failing(timeout, maybe_billed=True, timed_out_attempts=1) == pytest.approx(1)
    assert failing(timeout, maybe_billed=True, timed_out_attempts=3) == pytest.approx(3)
    # Timed out, tried again, and then refused: the request that timed out is still charged.
    assert failing("API error 500: nope", maybe_billed=True, timed_out_attempts=1) == pytest.approx(1)
    # Two timeouts and then an answer that could not be used (it was billed too): three.
    assert failing("model reply is not valid JSON", maybe_billed=True, timed_out_attempts=2,
                   usage=ModelReply(data={}, model="big", input_tokens=10)) == pytest.approx(3)
    # An unusable answer alone: one, as before.
    assert failing("model reply is not valid JSON", maybe_billed=True,
                   usage=ModelReply(data={}, model="big", input_tokens=10)) == pytest.approx(1)
    # A client that only says "may have been billed", with no count: one, as before.
    assert failing(timeout, maybe_billed=True) == pytest.approx(1)
    # Refused outright, nothing timed out: nothing.
    assert failing("API error 500: nope", maybe_billed=False) == 0
    # The spending limit itself is never charged for.
    assert failing("the spending limit of $5.00 is reached ($5.00 spent)", timed_out_attempts=2) == 0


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


def test_the_start_names_the_models_in_the_call_log_that_have_no_price_and_what_they_were_counted_as(tmp_path, caplog):
    """A recount takes the call log's word for it. Calls of a model without a
    price are in that sum at the dearest price: the log says which and how much."""
    db = tmp_path / "j.db"
    store = logged(db)
    for bs, model, tokens in ((TOKO, "retired-model", 1_000_000), (BAKERY, "retired-model", 200_000),
                              (BAKERY, "", 100_000), (TOKO, "never-used-model", 0)):
        store.for_business(bs).log_model_call(message_id="x", role="assistant", model=model, input_tokens=tokens,
                                              output_tokens=0, cached_tokens=0, at=AT)
    with caplog.at_level(logging.INFO):
        budget = budget_on(db, calls=store.all_model_calls, businesses=[TOKO, BAKERY], recount="after-update")
    lines = [r.getMessage() for r in caplog.records if "no price" in r.getMessage()]
    assert len(lines) == 1 and lines[0].startswith("The call log holds calls of models that have no price in settings.json")
    assert "(no model name) ($1.25), retired-model ($15.00)" in lines[0]  # 12.50 per million, the dearest
    assert "never-used-model" not in lines[0]  # it cost nothing, so there is nothing to say
    assert budget.spent() == pytest.approx(2.51 + 16.25)  # still counted on the safe side
    # A log in which every model has a price says nothing about it.
    caplog.clear()
    other = tmp_path / "k.db"
    with caplog.at_level(logging.INFO):
        budget_on(other, calls=logged(other).all_model_calls)
    assert "no price" not in caplog.text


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
    for wrong in ("lots", "nan", "inf", "-inf", "-1", "NaN", "Infinity", "1e999"):
        with pytest.raises(ConfigError, match="JARVIS_SPEND_LIMIT_USD must be a number"):
            spending_limits({"JARVIS_SPEND_LIMIT_USD": wrong})
    assert spending_limits({"JARVIS_SPEND_LIMIT_USD": " 0 "}) == (0.0, {})  # zero is a real choice: no model calls at all
    assert spending_limits({"JARVIS_SPEND_LIMIT_USD": "2.5"}) == (2.5, {})
    with pytest.raises(ConfigError, match="does not exist"):
        put_under_budget(j, str(db), {"JARVIS_SPEND_LIMITS_USD": "no-such-shop=1"})


# --- a price entry that is not complete --------------------------------------
HALF = {**PRICES, "no-input": {"output": 4.0}, "no-output": {"input": 3.0, "cache_read": 0.3},
        "empty": {}, "words": {"input": "cheap", "output": None}}


@pytest.fixture
def said_nothing_yet(monkeypatch):
    monkeypatch.setattr(costs, "_SAID_INCOMPLETE", set())  # the line is said once per run of the program


def test_a_price_entry_without_input_or_output_is_charged_at_the_dearest_rate_for_what_is_missing(said_nothing_yet, caplog):
    s = Settings(prices=HALF)
    top = budgets.dearest(s)
    assert top["input"] == 12.50 and top["output"] == 50.0  # nothing in the file is dearer than the fixed guess
    with caplog.at_level(logging.WARNING):
        assert charge(s, model="no-input", input_tokens=1_000_000, output_tokens=1_000_000) == pytest.approx(12.50 + 4.0)
        assert charge(s, model="no-output", input_tokens=1_000_000, output_tokens=1_000_000) == pytest.approx(3.0 + 50.0)
        assert charge(s, model="no-output", input_tokens=1_000_000, cached_tokens=1_000_000) == pytest.approx(0.3)
        assert charge(s, model="empty", input_tokens=1_000_000) == pytest.approx(12.50)
        assert charge(s, model="words", input_tokens=1_000_000, output_tokens=1_000_000) == pytest.approx(62.50)
        for _ in range(3):
            charge(s, model="no-input-20270101", input_tokens=5)  # a dated id finds the same entry
    said = [r.getMessage() for r in caplog.records if "settings.json" in r.getMessage()]
    assert len(said) == 4 and len(set(said)) == 4  # once for each of the four entries, not once per call
    assert any('"no-input"' in line and "no input price" in line for line in said)
    assert any('"no-output"' in line and "no output price" in line for line in said)
    # The report prices such a call with the same function, and does not fail either.
    logged_call = {"model": "no-input", "role": "assistant", "input_tokens": 1_000_000, "output_tokens": 0,
                   "cached_tokens": 0, "cache_write_tokens": 0, "ok": 1}
    assert costs.cost_of(logged_call, s) == pytest.approx(12.50)
    assert costs.price_for("big", s.prices) == PRICES["big"]  # a complete entry is used as it is written


def test_the_cap_still_holds_for_a_model_whose_price_entry_is_not_complete(tmp_path, said_nothing_yet):
    budget = budget_on(tmp_path / "j.db", limit=20.0, settings=Settings(prices=HALF))
    reply_of = ModelReply(data=reply(), model="no-input", input_tokens=1_000_000, output_tokens=0)
    client = BudgetedClient(ScriptedClient(lambda *a: reply_of), budget)
    call(client), call(client)  # $12.50 each
    assert budget.spent() == pytest.approx(25.0)
    with pytest.raises(ModelError, match="spending limit"):
        call(client)


def test_the_start_works_with_such_a_model_in_the_call_log_and_in_the_settings_file(tmp_path, root, said_nothing_yet):
    import json

    from jarvis.settings import load_settings
    from jarvis.whatsapp.__main__ import cost_report, put_under_budget

    settings_file = root / "settings.json"
    data = json.loads(settings_file.read_text())
    data["prices"] = {"web_search_per_use": 0.01, "test-big-model": {"output": 10.0}, "test-small-model": {"input": 1.0},
                      "odd": 7}
    settings_file.write_text(json.dumps(data))
    assert load_settings(root).prices["test-big-model"] == {"output": 10.0}  # read as written; filled in when used
    db = tmp_path / "j.db"
    scripted = ScriptedClient(lambda *a: ModelReply(data=reply([new_task("Pesanan")], "ack", "sip"),
                                                    model="test-big-model", input_tokens=100_000))
    j = Jarvis(root=root, db_path=db, model=scripted, businesses_dir=FIXTURES)
    for model in ("test-big-model", "test-small-model", "odd"):
        j.store.for_business(TOKO).log_model_call(message_id="m0", role="assistant", model=model,
                                                  input_tokens=1_000_000, output_tokens=1_000_000, cached_tokens=0, at=AT)
    budget = put_under_budget(j, str(db), {"JARVIS_SPEND_LIMIT_USD": "500", "JARVIS_SPEND_RECOUNT": "first"})
    # big: dearest input + its own output; small: its own input + dearest output; odd: no usable entry, all dearest.
    assert budget.spent(TOKO) == pytest.approx((12.50 + 10.0) + (1.0 + 50.0) + (12.50 + 50.0))
    assert j.handle(toko()).status == "handled"  # the worker prices the new call without failing
    assert budget.spent(TOKO) == pytest.approx(22.50 + 51.0 + 62.50 + 1.25)
    text = cost_report(root, str(db))  # the daily cost log
    assert "could not be made" not in text and "By business" in text
