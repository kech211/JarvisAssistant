"""The detailed cost report: python -m jarvis.costs --detail.

Every number is checked on one small store built by hand. Its message
texts, names, group ids and message ids are easy to recognise, so one test
can make sure none of them reaches the report."""

from datetime import timedelta, timezone

import pytest

from jarvis import costs, reply_policy
from jarvis.settings import Settings
from jarvis.store import Store
from jarvis.types import Task
from tests.conftest import NOW, msg

PRICES = {"small": {"input": 1.0, "output": 5.0, "cache_read": 0.1, "cache_write": 1.25},
          "big": {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5}}
SETTINGS = Settings(prices=PRICES, web_search_per_use=0.01)
OFFICE, FIELD, BETA = "GROUP-OFFICE-ID", "GROUP-FIELD-ID", "GROUP-BETA-ID"


def at(minute):
    return (NOW + timedelta(minutes=minute)).isoformat(timespec="seconds")


def filled(path=":memory:"):
    """Two businesses. alpha has two groups, and the id MID-A1 is used in both.

    alpha, office (group 1)                              alpha, field (group 2)
      MID-A1   0  router + assistant -> task + reply       MID-A1 200  assistant -> a reaction only
      MID-A2   2  router -> quiet                          MID-F2 205  researcher (3 calls) -> reply only
      MID-A3   4  router + assistant -> reply only
      MID-A4  10  router + assistant -> neither          beta (group 1)
      MID-A5  70  assistant failed (apology)               MID-B1   0  assistant -> task
      MID-A6  71  answered by the free route               MID-B2  30  assistant -> neither
                                                           MID-GONE 45 assistant, message not on record
    A router or researcher_query call is 100,000 "small" input tokens ($0.10), an
    assistant or researcher call 100,000 "big" ones ($0.20), unless said otherwise."""
    store = Store(path)
    a, b = store.for_business("alpha"), store.for_business("beta")

    def message(bs, group, mid, minute, **more):
        bs.save_message(msg("SECRET-CHAT-TEXT", sender="sim:zebulon", sender_name="Zebulon-Name", group=group,
                            mid=mid, minute=minute, **more), sender="Zebulon-Member")

    def call(bs, mid, role, minute, model=None, seconds=1.0, **more):
        model = model or ("small" if role in ("router", "researcher_query", "searcher") else "big")
        tokens = {"input_tokens": 100_000, "output_tokens": 0, "cached_tokens": 0, **more}
        bs.log_model_call(message_id=mid, role=role, model=model, at=at(minute), seconds=seconds, **tokens)

    def task(bs, mid, minute):
        made = Task(id="", name="SECRET-TASK-NAME", owner=None, asked_by=None, deadline=None, deadline_time=None,
                    items=[], notes=[], status="open")
        return bs.create_task(made, by="Zebulon-Member", at=at(minute), source_message_id=mid)

    def say(bs, group, mid, minute, kind="text", text="SECRET-REPLY-TEXT"):
        bs.add_outbox(group_id=group, kind=kind, text=text, in_reply_to=mid, at=at(minute))

    for mid, minute in (("MID-A1", 0), ("MID-A2", 2), ("MID-A3", 4), ("MID-A4", 10), ("MID-A5", 70), ("MID-A6", 71)):
        message(a, OFFICE, mid, minute)
    for mid, minute in (("MID-A1", 200), ("MID-F2", 205)):
        message(a, FIELD, mid, minute)
    for mid, minute in (("MID-B1", 0), ("MID-B2", 30)):
        message(b, BETA, mid, minute)
    a.save_message(msg("SECRET-JARVIS-TEXT", sender="sim:jarvis", group=OFFICE, mid="MID-J1", minute=1), sender="Jarvis")

    for mid, minute in (("MID-A1", 0), ("MID-A2", 2), ("MID-A3", 4), ("MID-A4", 10)):
        call(a, mid, "router", minute)
    # 1,000,000 tokens: 600,000 read from the cache, 100,000 written, 300,000 plain; 100,000 written back = $1.97
    call(a, "MID-A1", "assistant", 0, input_tokens=1_000_000, cached_tokens=600_000, cache_write_tokens=100_000,
         output_tokens=100_000)
    call(a, "MID-A3", "assistant", 4)
    call(a, "MID-A4", "assistant", 10)
    call(a, "MID-A5", "assistant", 70, input_tokens=0, ok=False, attempts=2, seconds=182.0)
    call(a, "MID-A1", "assistant", 200)
    call(a, "MID-F2", "researcher_query", 205)
    call(a, "MID-F2", "searcher", 205, web_searches=1)  # $0.10 + one fee
    call(a, "MID-F2", "researcher", 205)
    call(b, "MID-B1", "assistant", 0, attempts=2, seconds=4.0)
    call(b, "MID-B2", "assistant", 30, seconds=2.0)
    call(b, "MID-GONE", "assistant", 45, seconds=None)  # as a row from before the column existed

    made = task(a, "MID-A1", 0)  # the office's MID-A1 made a task; the field's MID-A1 did not
    task(b, "MID-B1", 0)
    # Not chat: an edit on the owner's page, and a routine duty. Neither is a task outcome of a message.
    a.change_task(made, made, action="update_task", by="Zebulon-Owner", at=at(300), source_message_id="page:draw-1")
    a.change_task(made, made, action="update_task", by="routine", at=at(301), source_message_id="routine:open:2027-01-05")
    say(a, OFFICE, "MID-A1", 0)
    say(a, OFFICE, "MID-A3", 4)
    say(a, OFFICE, "MID-A5", 70, text=reply_policy.TROUBLE)  # the fixed apology is not a reply
    say(a, OFFICE, "MID-A6", 71)
    a.set_handled_note(OFFICE, "MID-A6", "free_route:open_tasks")
    say(a, FIELD, "MID-A1", 200, kind="reaction", text="📝")
    say(a, FIELD, "MID-F2", 205)
    return store


@pytest.fixture
def d():
    return costs.detail(filled(), SETTINGS)


def money(row):
    return pytest.approx(row["usd"])


def test_cost_and_tokens_by_business_and_overall(d):
    alpha, beta, total = d["by_business"]["alpha"], d["by_business"]["beta"], d["total"]
    assert (alpha["calls"], beta["calls"], total["calls"]) == (12, 3, 15)
    assert alpha["usd"] == pytest.approx(3.38) and beta["usd"] == pytest.approx(0.60)
    assert total["usd"] == pytest.approx(3.98)
    assert {k: alpha[k] for k in costs.COUNTED} == {
        "calls": 12, "failed": 1, "input": 300_000 + 10 * 100_000, "cache_read": 600_000, "cache_write": 100_000,
        "output": 100_000, "web_searches": 1}
    assert total["usd"] == pytest.approx(costs.summarize(filled(), SETTINGS)["total"]["usd"])  # the same sum as the table


def test_cost_by_group_names_groups_by_number_and_does_not_count_a_shared_id_twice(d):
    alpha, beta = d["by_group"]["alpha"], d["by_group"]["beta"]
    assert list(alpha) == ["group 1", "group 2"]  # in the order the groups first appeared
    assert (alpha["group 1"]["calls"], alpha["group 1"]["usd"]) == (8, pytest.approx(2.77))
    assert (alpha["group 2"]["calls"], alpha["group 2"]["usd"]) == (4, pytest.approx(0.61))
    assert (beta["group 1"]["calls"], beta["group 1"]["usd"]) == (2, pytest.approx(0.40))
    assert (beta[costs.NO_GROUP]["calls"], beta[costs.NO_GROUP]["usd"]) == (1, pytest.approx(0.20))
    for business, groups in d["by_group"].items():  # every call is in exactly one group row
        assert sum(row["calls"] for row in groups.values()) == d["by_business"][business]["calls"]
        assert sum(row["usd"] for row in groups.values()) == pytest.approx(d["by_business"][business]["usd"])


def test_cost_by_role_and_by_model(d):
    assert {role: (row["calls"], round(row["usd"], 2)) for role, row in d["by_role"].items()} == {
        "router": (4, 0.40), "assistant": (8, 3.17), "researcher_query": (1, 0.10), "searcher": (1, 0.11),
        "researcher": (1, 0.20)}
    assert {model: (row["calls"], round(row["usd"], 2)) for model, row in d["by_model"].items()} == {
        "small": (6, 0.61), "big": (9, 3.37)}
    assert d["by_role"]["assistant"]["failed"] == 1 and d["by_role"]["searcher"]["web_searches"] == 1


def outcome(found):
    return {name: (cell["calls"], round(cell["usd"], 2)) for name, cell in found.items()}


def test_what_each_specialist_call_led_to(d):
    assert outcome(d["outcomes"]["by_role"]["assistant"]) == {
        "task change": (2, 2.17), "reply only": (2, 0.40), "neither": (3, 0.60), "failed": (1, 0.0)}
    assert outcome(d["outcomes"]["by_role"]["researcher"]) == {
        "task change": (0, 0.0), "reply only": (1, 0.20), "neither": (0, 0.0), "failed": (0, 0.0)}
    assert "router" not in d["outcomes"]["by_role"] and "searcher" not in d["outcomes"]["by_role"]
    # Per business. The office's MID-A1 changed a task; the field's message with the same id only got a reaction.
    assert outcome(d["outcomes"]["by_business"]["alpha"]["assistant"]) == {
        "task change": (1, 1.97), "reply only": (2, 0.40), "neither": (1, 0.20), "failed": (1, 0.0)}
    assert outcome(d["outcomes"]["by_business"]["beta"]["assistant"]) == {
        "task change": (1, 0.20), "reply only": (0, 0.0), "neither": (2, 0.40), "failed": (0, 0.0)}


def test_the_headline_is_the_share_of_assistant_calls_that_led_to_nothing(d):
    idle = d["assistant_neither"]
    assert (idle["calls"], idle["of"]) == (3, 8) and idle["share"] == pytest.approx(3 / 8)
    assert idle["usd"] == pytest.approx(0.60) and idle["of_usd"] == pytest.approx(3.17)
    assert idle["usd_share"] == pytest.approx(0.60 / 3.17)


def test_the_router_went_on_to_a_specialist_or_stayed_quiet(d):
    assert d["router"] == {"calls": 4, "went_on": 3, "quiet": 1, "failed": 0}


def test_cost_per_message_that_changed_a_task(d):
    useful = d["useful"]
    assert useful["messages"] == 2 and useful["usd_per"] == pytest.approx(3.98 / 2)
    assert useful["by_business"]["alpha"] == {"messages": 1, "usd": pytest.approx(3.38), "usd_per": pytest.approx(3.38)}
    assert useful["by_business"]["beta"] == {"messages": 1, "usd": pytest.approx(0.60), "usd_per": pytest.approx(0.60)}


def test_gaps_between_calls_of_the_same_role(d):
    assistant = d["gaps"]["alpha"]["assistant"]  # at minutes 0, 4, 10, 70, 200: gaps of 4, 6, 60 and 130 minutes
    assert assistant == {"gaps": 4, "within_5m": pytest.approx(1 / 4), "within_60m": pytest.approx(3 / 4),
                         "median_seconds": pytest.approx(33 * 60)}
    assert d["gaps"]["alpha"]["router"] == {"gaps": 3, "within_5m": pytest.approx(2 / 3), "within_60m": pytest.approx(1.0),
                                            "median_seconds": pytest.approx(120)}
    assert d["gaps"]["beta"]["assistant"] == {"gaps": 2, "within_5m": 0.0, "within_60m": 1.0,
                                              "median_seconds": pytest.approx(22.5 * 60)}
    assert d["gaps"]["alpha"]["researcher"] == {"gaps": 0, "within_5m": None, "within_60m": None, "median_seconds": None}


def clocked(*calls):
    """A store with one business and the given calls: (message id, role, minute of the message, moment of
    the call in seconds after NOW, or None for a call logged before that moment was recorded)."""
    store = Store(":memory:")
    bs = store.for_business("alpha")
    for mid, role, minute, second in calls:
        moment = None if second is None else (NOW + timedelta(seconds=second)).astimezone(timezone.utc).isoformat(timespec="seconds")
        bs.log_model_call(message_id=mid, role=role, model="big", input_tokens=1, output_tokens=0, cached_tokens=0,
                          at=at(minute), called_at=moment)
    return store


def test_gaps_are_measured_between_the_moments_of_the_calls_not_the_times_of_the_messages():
    # Three messages written within one minute, but handled late and far apart (a backlog after an outage):
    # the calls were made 0, 400 and 4,400 seconds after NOW. The cache cares about the calls.
    store = clocked(("MID-1", "assistant", 0, 0), ("MID-2", "assistant", 0, 400), ("MID-3", "assistant", 1, 4400))
    found = costs.detail(store, SETTINGS)
    assert found["gaps"]["alpha"]["assistant"] == {"gaps": 2, "within_5m": 0.0, "within_60m": 0.5,
                                                   "median_seconds": pytest.approx(2200)}
    assert found["gap_basis"] == {"call_times": 2, "message_times": 0}


def test_two_calls_for_one_message_are_a_gap_only_when_their_own_moments_are_known():
    # The same message handled twice (it failed and was delivered again 90 seconds later): with the
    # moments of the calls on record that is a real gap of 90 seconds between two calls.
    store = clocked(("MID-1", "assistant", 0, 5), ("MID-1", "assistant", 0, 95), ("MID-2", "assistant", 10, 605))
    found = costs.detail(store, SETTINGS)
    assert found["gaps"]["alpha"]["assistant"] == {"gaps": 2, "within_5m": 0.5, "within_60m": 1.0,
                                                   "median_seconds": pytest.approx(300)}
    assert found["gap_basis"] == {"call_times": 2, "message_times": 0}
    # Rows from before the moment was recorded only have the time of their message. Two calls for one
    # message would look like "two messages 0 seconds apart": that pair is not counted as a gap at all.
    old = clocked(("MID-1", "assistant", 0, None), ("MID-1", "assistant", 0, None), ("MID-2", "assistant", 10, None))
    found = costs.detail(old, SETTINGS)
    assert found["gaps"]["alpha"]["assistant"] == {"gaps": 1, "within_5m": 0.0, "within_60m": 1.0,
                                                   "median_seconds": pytest.approx(600)}
    assert found["gap_basis"] == {"call_times": 0, "message_times": 1}


def test_old_rows_fall_back_to_the_time_of_their_message_and_the_report_says_how_many():
    # Two old calls (message times: minute 0 and minute 10), then two new ones made at 1,500 and 1,560 seconds.
    store = clocked(("MID-1", "router", 0, None), ("MID-2", "router", 10, None),
                    ("MID-3", "router", 20, 1500), ("MID-4", "router", 20, 1560))
    found = costs.detail(store, SETTINGS)
    assert found["gaps"]["alpha"]["router"] == {"gaps": 3, "within_5m": pytest.approx(1 / 3), "within_60m": 1.0,
                                                "median_seconds": pytest.approx(600)}  # 600, 900 and 60 seconds
    assert found["gap_basis"] == {"call_times": 1, "message_times": 2}
    text = costs.detail_report(found)
    assert "Measured between the moments two calls in a row were made" in text
    assert "2 of the 3 gaps" in text and "the time of its message" in text
    # With every moment on record the second sentence is not needed.
    text = costs.detail_report(costs.detail(clocked(("MID-1", "router", 0, 0), ("MID-2", "router", 1, 30)), SETTINGS))
    assert "Measured between the moments two calls in a row were made" in text and "gaps had to be" not in text


def test_the_hand_built_store_has_no_call_moments_so_all_its_gaps_are_between_message_times(d):
    assert d["gap_basis"] == {"call_times": 0, "message_times": 9}
    assert "9 of the 9 gaps" in costs.detail_report(d)


def test_retries_and_speed_leave_untimed_rows_unknown_not_zero(d):
    assistant = d["speed"]["assistant"]
    assert (assistant["calls"], assistant["retried"], assistant["failed"]) == (8, 2, 1)
    assert (assistant["timed"], assistant["untimed"]) == (7, 1)
    assert assistant["avg_seconds"] == pytest.approx(192 / 7) and assistant["max_seconds"] == 182.0
    assert d["speed"]["router"] == {"calls": 4, "retried": 0, "failed": 0, "timed": 4, "untimed": 0,
                                    "avg_seconds": 1.0, "max_seconds": 1.0}
    store = Store(":memory:")
    store.for_business("alpha").log_model_call(message_id="m", role="router", model="small", input_tokens=1,
                                               output_tokens=1, cached_tokens=0, at=at(0))
    old = costs.detail(store, SETTINGS)
    assert old["speed"]["router"]["avg_seconds"] is None and old["speed"]["router"]["max_seconds"] is None
    assert "unknown" in costs.detail_report(old) and "0.0 s" not in costs.detail_report(old)


def test_free_route_answers_are_counted_per_business(d):
    assert d["free_route"] == {"alpha": 1}


def test_days_keeps_only_the_recent_part():
    now = (NOW + timedelta(hours=3)).astimezone(timezone.utc)
    recent = costs.detail(filled(), SETTINGS, days=2 / 24, now=now)  # from minute 60 on
    assert recent["total"]["calls"] == 5 and list(recent["by_business"]) == ["alpha"]
    assert recent["by_group"]["alpha"]["group 1"]["calls"] == 1 and recent["by_group"]["alpha"]["group 2"]["calls"] == 4
    assert recent["router"]["calls"] == 0 and recent["free_route"] == {"alpha": 1}
    assert recent["useful"]["messages"] == 0 and recent["useful"]["usd_per"] is None
    assert outcome(recent["outcomes"]["by_role"]["assistant"]) == {
        "task change": (0, 0.0), "reply only": (1, 0.20), "neither": (0, 0.0), "failed": (1, 0.0)}
    text = costs.detail_report(recent)
    assert "n/a" in text


def test_the_report_reads_as_plain_text_sections(d):
    text = costs.detail_report(d)
    for words in ("By business", "By group", "By role", "By model", "What the specialist calls led to", "Router",
                  "Cost per message that changed a task", "Time between calls", "Retries and speed",
                  "Answered without a model call", "group 1", "group 2", "alpha", "beta", "task change", "reply only",
                  "neither", "This is an estimate"):
        assert words in text, words
    assert ("Assistant calls that led to neither a task change nor a reply: 3 of 8 (38%), $0.6000 of $3.1700 (19%)."
            in text)
    assert "Went on to a specialist: 3. Stayed quiet: 1. Failed: 0." in text
    assert "$1.9900" in text  # the cost per message that changed a task


def test_the_report_holds_no_chat_text_names_group_ids_or_message_ids(d):
    text = costs.detail_report(d) + repr(d)
    for secret in ("SECRET", "Zebulon", "zebulon", "GROUP-", "MID-", "sim:", "📝", reply_policy.TROUBLE, "page:",
                   "routine:"):
        assert secret not in text, secret


def test_an_empty_store_says_so():
    empty = costs.detail(Store(":memory:"), SETTINGS)
    assert empty["total"]["calls"] == 0 and empty["assistant_neither"]["share"] is None
    assert "No model calls are on record" in costs.detail_report(empty)


def test_a_model_without_a_price_is_named_and_left_out_of_the_cost():
    d = costs.detail(filled(), Settings(prices={"small": PRICES["small"]}))
    assert d["unpriced"] == ["big"] and d["by_model"]["big"]["usd"] == 0 and d["by_model"]["big"]["calls"] == 9
    assert "Tokens NOT in the cost (no price in settings.json for): big" in costs.detail_report(d)


def test_the_command_prints_the_detail_when_asked(tmp_path, capsys):
    (tmp_path / "settings.json").write_text('{"prices": {"small": {"input": 1, "output": 5}, "big": {"input": 2, "output": 10}}}')
    filled(tmp_path / "j.db").close()
    assert costs.main(["--db", str(tmp_path / "j.db"), "--root", str(tmp_path)]) == 0
    plain = capsys.readouterr().out
    assert "By business" not in plain
    assert costs.main(["--db", str(tmp_path / "j.db"), "--root", str(tmp_path), "--detail"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(plain.rstrip("\n")) and "By business" in out  # the table first, unchanged, then the detail
    assert "SECRET" not in out and "GROUP-" not in out and "MID-" not in out


def test_the_daily_cost_log_prints_the_table_then_the_detail(tmp_path):
    import shutil

    from jarvis.settings import load_settings
    from jarvis.whatsapp import __main__ as cli
    from tests.conftest import REPO

    shutil.copy(REPO / "settings.json", tmp_path / "settings.json")
    db = str(tmp_path / "j.db")
    filled(db).close()
    store = Store(db)
    table = costs.report(costs.summarize(store, load_settings(tmp_path)), "Jarvis model costs, all time")
    store.close()
    text = cli.cost_report(tmp_path, db)
    assert text.startswith(table + "\n\n") and "By business" in text and "could not be made" not in text
    assert "SECRET" not in text and "GROUP-" not in text and "MID-" not in text and "Zebulon" not in text
