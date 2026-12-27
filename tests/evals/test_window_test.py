"""The paid one-off test of `max_earlier_messages`: two arms on the same
cases, a hard money limit, and a result file without any chat text."""

import json
import re
import stat

import pytest

from jarvis.evals import adapter, runner, window_test
from jarvis.types import ModelError, ModelReply

CASES = str(adapter.REPO_ROOT / "evals" / "cases" / "example-cases.json")
BUSINESSES = str(adapter.REPO_ROOT / "businesses")
SONNET = "claude-sonnet-5-6"
SECRET = "RAHASIA"
QUIET = {"actions": [], "reply": {"kind": "none", "text": ""}}
DONE = {"actions": [{"type": "done_task", "task_id": "T2"}], "reply": {"kind": "ack", "text": f"Pak Bowo {SECRET}"}}


class Paid:
    """Stands in for the paid client. `answer(call number, user)` gives the
    data, a ModelReply or an exception to raise; usage is reported as set."""

    def __init__(self, answer=lambda n, user: QUIET, **usage):
        self.answer, self.calls = answer, []
        self.usage = usage or {"input_tokens": 5000, "cached_tokens": 3000, "cache_write_tokens": 500,
                               "output_tokens": 100}

    def complete(self, *, role, system, user, schema):
        self.calls.append({"role": role, "system": system, "user": user, "schema": schema})
        got = self.answer(len(self.calls), user)
        if isinstance(got, Exception):
            raise got
        return got if isinstance(got, ModelReply) else ModelReply(data=got, model=SONNET, **self.usage)


def go(tmp_path, client, only="E04", keep=2, rounds=1, cost="1.0", name="out", cases=CASES):
    out = tmp_path / name
    code = window_test.main(["--cases", str(cases), "--businesses", BUSINESSES, "--keep", str(keep), "--rounds",
                             str(rounds), "--only", only, "--max-cost", str(cost), "--out", str(out)], client=client)
    path = out / "results.json"
    return code, json.loads(path.read_text()) if path.exists() else None


def chat(user):
    return [json.loads(x) for x in user.split("<chat>")[1].split("</chat>")[0].strip().splitlines() if x[0] == "{"]


# --- the two arms --------------------------------------------------------------
def test_the_arms_differ_only_in_the_earlier_messages(tmp_path):
    client = Paid()
    code, result = go(tmp_path, client)
    base, keep = client.calls
    assert code == 0 and base["system"] == keep["system"] and base["schema"] == keep["schema"]
    note = re.compile(r"\(\d+ older chat messages are not shown here[^\n]*\)\n+")
    outside = lambda user: (note.sub("", user.split("<chat>")[0]), user.split("</chat>")[1])
    assert note.search(keep["user"]) and not note.search(base["user"])
    assert outside(base["user"]) == outside(keep["user"])
    assert len(chat(base["user"])) > 3 and len(chat(keep["user"])) == 3  # two earlier ones and the newest message
    assert chat(base["user"])[-3:] == chat(keep["user"])
    assert all(m["id"].startswith("E") for m in chat(base["user"])[:-1]), "earlier messages come from other cases"
    assert [r["prompt_chars"] for r in result["runs"]] == [len(base["user"]), len(keep["user"])]


def test_the_order_of_the_arms_turns_every_round_and_nothing_leaks_between_runs(tmp_path):
    client = Paid()
    _, result = go(tmp_path, client, only="E04,E06", rounds=2)
    assert [(r["round"], r["case"], r["arm"]) for r in result["runs"]] == [
        (1, "E04", "base"), (1, "E04", "keep"), (1, "E06", "base"), (1, "E06", "keep"),
        (2, "E04", "keep"), (2, "E04", "base"), (2, "E06", "keep"), (2, "E06", "base")]
    by = {(r["round"], r["case"], r["arm"]): c["user"] for r, c in zip(result["runs"], client.calls)}
    for case in ("E04", "E06"):
        for arm in ("base", "keep"):
            assert by[1, case, arm] == by[2, case, arm]


def test_a_reply_to_points_at_the_message_of_its_own_case(tmp_path):
    data = json.loads((adapter.REPO_ROOT / "evals/cases/example-cases.json").read_text())
    early = next(c for c in data["cases"] if c["id"] == "E01")
    early["chat"][0]["id"], early["chat"][2]["reply_to"] = "m1", "m1"
    file = tmp_path / "cases.json"
    file.write_text(json.dumps(data))
    client = Paid()
    go(tmp_path, client, cases=file)
    assert any(m.get("reply_to") == "E01m1" for m in chat(client.calls[0]["user"]))


def test_the_router_is_never_paid_and_no_other_role_gets_through(tmp_path):
    client = Paid()
    go(tmp_path, client, only="E03,E04,E09", rounds=1)
    assert client.calls and {c["role"] for c in client.calls} == {"assistant"}
    settings = runner.settings_for("anthropic")
    wrapped = window_test.AssistantOnly(Paid(), settings, 1.0)
    assert wrapped.complete(role="router", system="", user="", schema={}).data["route"] == "assistant"
    for role in ("judge", "sop_expert", "researcher", "researcher_query"):
        with pytest.raises(ModelError):
            wrapped.complete(role=role, system="", user="", schema={})
    assert wrapped.spent == 0 and wrapped.meter.inner.calls == []


# --- money -----------------------------------------------------------------------
def worst(settings, call):
    prompt = window_test.most_prompt_tokens(call["system"], call["user"], call["schema"])
    return ModelReply(data=QUIET, model=SONNET, input_tokens=prompt, cache_write_tokens=prompt,
                      output_tokens=settings.max_output_tokens["assistant"])


@pytest.mark.parametrize("cost", ["0.3", "0.5", "1.0"])
def test_the_total_never_passes_the_limit_even_when_every_reply_costs_the_worst_case(tmp_path, cost):
    settings, client = runner.settings_for("anthropic"), Paid()
    client.answer = lambda n, user: worst(settings, client.calls[-1])
    code, result = go(tmp_path, client, only="E03,E04,E06", rounds=5, cost=cost)
    s = result["summary"]
    assert code == 0 and s["stopped"] == "cap" and 0 < s["total_usd"] <= float(cost)
    assert len(result["runs"]) == len(client.calls) < 30, "the refused run is not on record as a run"
    assert s["total_usd"] == pytest.approx(sum(r["usd"] for r in result["runs"]))
    assert s["criteria"] == {"nothing_lost": "NOT KNOWN", "no_more_extras": "NOT KNOWN", "input_down": "NOT KNOWN"}


def test_a_limit_below_the_worst_case_of_one_call_pays_for_nothing(tmp_path):
    client = Paid()
    _, result = go(tmp_path, client, cost="0.05")
    assert client.calls == [] and result["runs"] == [] and result["summary"]["stopped"] == "cap"


def test_the_reserve_uses_the_dearest_way_the_prompt_can_be_billed():
    settings = runner.settings_for("anthropic")
    client = window_test.AssistantOnly(Paid(), settings, 1.0)
    out = settings.max_output_tokens["assistant"] * 10
    n = window_test.most_prompt_tokens("s" * 1000, "u" * 1000, {})
    assert n >= 2000 and client.reserve("s" * 1000, "u" * 1000, {}) == pytest.approx((n * 2.5 + out) / 1e6)
    settings.cache_ttl["assistant"] = "1h"
    assert client.reserve("s" * 1000, "u" * 1000, {}) == pytest.approx((n * 4 + out) / 1e6)
    settings.cache_ttl["assistant"], settings.prices[SONNET]["cache_write"] = "5m", 0.1
    assert client.reserve("s" * 1000, "u" * 1000, {}) == pytest.approx((n * 2 + out) / 1e6)


@pytest.mark.parametrize("reply", [ModelReply(data=QUIET, model=SONNET),
                                   ModelReply(data=QUIET, model=SONNET, input_tokens=900),
                                   ModelReply(data=QUIET, model="nobody-priced", input_tokens=900, output_tokens=9)])
def test_a_reply_whose_cost_cannot_be_counted_stops_the_run(tmp_path, reply):
    client = Paid(lambda n, user: reply)
    _, result = go(tmp_path, client, rounds=3)
    assert len(client.calls) == 1 and result["summary"]["stopped"] == "uncountable"
    assert len(result["runs"]) == 1 and result["summary"]["complete"] is False


def test_three_errors_in_a_row_stop_the_run_and_their_text_is_not_kept(tmp_path, capsys):
    client = Paid(lambda n, user: ModelError(f"{SECRET} {user}"))
    _, result = go(tmp_path, client, rounds=5)
    assert len(client.calls) == 3 and result["summary"]["stopped"] == "errors"
    assert [r["error"] for r in result["runs"]] == ["ModelError"] * 3
    assert SECRET not in json.dumps(result) + "".join(capsys.readouterr())


def test_an_answer_in_between_starts_the_count_of_errors_again(tmp_path):
    client = Paid(lambda n, user: QUIET if n % 3 == 0 else ModelError("x"))
    _, result = go(tmp_path, client, rounds=3)
    assert len(client.calls) == 6 and result["summary"]["stopped"] is None
    assert result["summary"]["complete"] is False, "a run that broke leaves the question open"
    assert set(result["summary"]["criteria"].values()) == {"NOT KNOWN"}


def test_a_failed_call_that_may_have_been_billed_holds_its_reserve_and_a_refused_one_does_not():
    settings = runner.settings_for("anthropic")
    lost = window_test.AssistantOnly(Paid(lambda n, u: ModelError("timed out")), settings, 1.0)
    refused = ModelError("rate limit")
    refused.__cause__ = type("Status", (Exception,), {"status_code": 429})()
    billed = ModelError("not JSON")
    billed.usage = ModelReply(data={}, model=SONNET, input_tokens=1000, output_tokens=100)
    for client, spent, held in ((lost, 0, True), (window_test.AssistantOnly(Paid(lambda n, u: refused), settings, 1.0), 0, False),
                                (window_test.AssistantOnly(Paid(lambda n, u: billed), settings, 1.0), 0.003, False)):
        with pytest.raises(ModelError):
            client.complete(role="assistant", system="s", user="u", schema={})
        assert client.spent == pytest.approx(spent) and (client.held > 0) is held


# --- the arguments ---------------------------------------------------------------
@pytest.mark.parametrize("bad", [dict(cost="0"), dict(cost="-1"), dict(cost="1.01"), dict(cost="nan"), dict(cost="inf"),
                                 dict(rounds=0), dict(rounds=6), dict(keep=-1), dict(only=""), dict(only="E04,E99")])
def test_values_out_of_range_start_nothing(tmp_path, bad):
    client = Paid()
    code, result = go(tmp_path, client, **bad)
    assert code == 2 and result is None and client.calls == []


def test_an_assistant_on_a_gemini_model_is_refused(tmp_path, monkeypatch):
    settings = runner.settings_for("anthropic")
    settings.models["assistant"] = "gemini-3.8-flash"
    monkeypatch.setattr(runner, "settings_for", lambda spec: settings)
    client = Paid()
    assert go(tmp_path, client)[0] == 2 and client.calls == []


# --- the result file --------------------------------------------------------------
def test_what_was_paid_for_is_on_disk_when_the_program_dies_and_is_not_overwritten(tmp_path):
    def answer(n, user):
        if n == 3:
            raise KeyboardInterrupt
        return QUIET

    with pytest.raises(KeyboardInterrupt):
        go(tmp_path, Paid(answer), rounds=3)
    path = tmp_path / "out" / "results.json"
    result = json.loads(path.read_text())
    assert len(result["runs"]) == 2 and result["summary"]["complete"] is False
    assert result["summary"]["planned_runs"] == 6 and stat.S_IMODE(path.stat().st_mode) == 0o600
    client = Paid()
    assert go(tmp_path, client)[0] == 2 and client.calls == [], "paid results are never written over"
    assert json.loads(path.read_text()) == result


def test_no_text_of_a_case_or_a_reply_is_written_or_printed(tmp_path, capsys):
    new = {"actions": [{"type": "new_task", "name": f"{SECRET} tugas", "certainty": "sure"}],
           "reply": {"kind": "answer", "text": f"{SECRET} jawaban"}}
    _, result = go(tmp_path, Paid(lambda n, user: new), only="E03,E04,E06")
    text = json.dumps(result, ensure_ascii=False) + "".join(capsys.readouterr())
    assert SECRET not in text and "Traceback" not in text
    cases = runner.load_cases(CASES)
    words = [m["text"] for c in cases for m in c["chat"] if len(m.get("text") or "") > 5]
    words += [c["title"] for c in cases] + [t["name"] for c in cases for t in c["open_tasks"]]
    assert not [w for w in words if w in text]
    assert result["runs"][0]["failed_checks"], "the names of the failed checks are there"


def test_token_counts_and_cost_of_each_run(tmp_path, capsys):
    client = Paid(lambda n, user: ModelReply(data=DONE, model=SONNET, input_tokens=5000 if n == 1 else 4000,
                                             cached_tokens=2500, cache_write_tokens=500, output_tokens=100))
    _, result = go(tmp_path, client)
    first, s = result["runs"][0], result["summary"]
    assert [first[k] for k in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "calls")] == [
        5000, 2500, 500, 100, 1]
    assert first["usd"] == pytest.approx((2000 * 2 + 2500 * .1 + 500 * 2.5 + 100 * 10) / 1e6)
    assert s["arms"]["base"]["avg_uncached_input"] == 2000 and s["arms"]["keep"]["avg_uncached_input"] == 1000
    assert first["correct"] and s["complete"] and set(s["criteria"].values()) == {"PASS"}
    assert "PASS" in capsys.readouterr().out


# --- what a run counts as ----------------------------------------------------------
def record(checks=(), got=(), state="failed", decided=True):
    return {"state": state, "decided": decided, "error": None, "actions_got": [{"type": t} for t in got],
            "checks": [{"name": n, "ok": ok, "hard": hard} for n, ok, hard in checks]}


def case(*types):
    return {"id": "X", "expected": {"actions": [{"type": t} for t in types]}}


def test_correct_leaves_out_the_handler_check_only():
    judge = window_test.classify
    assert judge(case(), record([("outcome", True, True), ("handler", False, True)]))["correct"]
    wrong = judge(case(), record([("outcome", False, True), ("update Budi utang 5jt.owner", False, True)]))
    assert not wrong["correct"] and wrong["failed_checks"] == ["outcome", "update.owner"]


@pytest.mark.parametrize("want, got, missed, extra", [
    ((), (), [], False), ((), ("new_task",), [], True), (("new_task",), (), ["new_task"], False),
    (("new_task",), ("new_task", "new_task"), [], True), (("done_task",), ("update_task",), ["done_task"], False),
    (("new_task", "update_task"), ("update_task",), ["new_task"], False)])
def test_missed_and_extra(want, got, missed, extra):
    result = window_test.classify(case(*want), record(got=got))
    assert (result["missed"], result["extra"]) == (missed, extra)


def test_a_run_that_broke_is_neither_correct_nor_missed():
    broken = record(state="error")
    broken["error"] = f"Jarvis did not get to decide (status 'error'): ValueError: {SECRET}"
    result = window_test.classify(case("new_task"), broken)
    assert result["error"] == "ValueError" and not result["correct"] and result["missed"] == [] and not result["extra"]


def runs(base, keep, uncached=(1000, 800), decided=True, name="A"):
    """base / keep: one (missed, extra) per round."""
    rows = []
    for arm, rounds, tokens in (("base", base, uncached[0]), ("keep", keep, uncached[1])):
        for n, (missed, extra) in enumerate(rounds, start=1):
            rows.append({"case": name, "arm": arm, "round": n, "decided": decided, "error": None, "calls": 1,
                         "correct": not missed and not extra, "missed": ["new_task"] if missed else [], "extra": extra,
                         "expected": {"new_task": 1}, "input_tokens": tokens + 500, "cached_tokens": 300,
                         "cache_write_tokens": 200, "output_tokens": 10, "usd": 0.01})
    return rows


OK, MISS, EXTRA = (False, False), (True, False), (False, True)


@pytest.mark.parametrize("base, keep, uncached, verdict", [
    ([OK, OK, OK], [OK, OK, OK], (1000, 850), ("PASS", "PASS", "PASS")),
    ([OK, OK, OK], [OK, OK, OK], (1000, 851), ("PASS", "PASS", "FAIL")),
    ([OK, OK, MISS], [OK, MISS, OK], (1000, 800), ("FAIL", "PASS", "PASS")),
    ([OK, MISS, MISS], [MISS, MISS, MISS], (1000, 800), ("PASS", "PASS", "PASS")),
    ([OK, OK, EXTRA], [EXTRA, OK, OK], (1000, 800), ("PASS", "PASS", "PASS")),
    ([OK, OK, OK], [EXTRA, OK, OK], (1000, 800), ("PASS", "FAIL", "PASS"))])
def test_the_criteria(base, keep, uncached, verdict):
    rows = runs(base, keep, uncached)
    s = window_test.summarize(rows, planned=len(rows), stopped=None, total=0.06)
    assert tuple(s["criteria"][k] for k in ("nothing_lost", "no_more_extras", "input_down")) == verdict
    assert s["complete"] and s["lost_cases"] == (["A"] if verdict[0] == "FAIL" else [])
    short = window_test.summarize(rows, planned=len(rows) + 1, stopped=None, total=0.06)
    assert not short["complete"] and set(short["criteria"].values()) == {"NOT KNOWN"}


def test_undecided_cases_are_reported_apart():
    rows = runs([OK], [OK]) + runs([OK], [EXTRA], (10, 9000), decided=False, name="U")
    s = window_test.summarize(rows, planned=4, stopped=None, total=0.04)
    assert s["arms"]["keep"]["runs"] == 1 and s["arms"]["keep"]["extra"] == 0 and s["undecided"]["keep"]["extra"] == 1
    assert set(s["criteria"].values()) == {"PASS"}
    assert [(c["case"], c["decided"]) for c in s["cases"]] == [("A", True), ("U", False)]
