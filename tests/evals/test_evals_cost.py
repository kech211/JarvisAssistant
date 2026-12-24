"""Eval runs on a paid model: which provider answers, what it cost, and the cost cap."""

from __future__ import annotations

import pytest

from jarvis.evals import adapter, report, runner
from jarvis.live_client import LiveClient
from jarvis.settings import Settings
from jarvis.types import ModelError, ModelReply

EXAMPLE = ["--cases", str(adapter.REPO_ROOT / "evals" / "cases" / "example-cases.json"),
           "--businesses", str(adapter.REPO_ROOT / "businesses")]
REAL = {"make_jarvis": adapter.make_jarvis_from(str(adapter.REPO_ROOT / "businesses"))}  # the real pipeline
PRICED = Settings(prices={"priced-model": {"input": 1.0, "output": 2.0, "cache_read": 0.1}})


class QuietAt:
    """Always stays quiet, and reports the usage of a paid model: 1,000,000 input tokens per call."""

    def __init__(self, model="priced-model"):
        self.model, self.roles = model, []

    def complete(self, *, role, system, user, schema):
        self.roles.append(role)
        reply = runner.ScriptedQuietClient().complete(role=role, system=system, user=user, schema=schema)
        return ModelReply(data=reply.data, model=self.model, input_tokens=1_000_000)


def test_the_spend_meter_prices_every_call_also_a_failed_one_that_was_paid_for():
    def answers(role, system, user, schema):
        if role == "assistant":
            problem = ModelError("cut off")
            problem.usage = ModelReply(data={}, model="priced-model-20261001", output_tokens=500_000)
            raise problem
        if role == "judge":
            return ModelReply(data={}, model="model-nobody-priced", input_tokens=5)
        return ModelReply(data={}, model="priced-model", input_tokens=1_000_000, cached_tokens=400_000)

    from jarvis.models import ScriptedClient
    meter = runner.SpendMeter(ScriptedClient(answers), PRICED)
    ask = lambda role: meter.complete(role=role, system="s", user="u", schema={})
    ask("router")
    assert meter.usd == pytest.approx(0.6 * 1.0 + 0.4 * 0.1)
    with pytest.raises(ModelError):
        ask("assistant")
    assert meter.usd == pytest.approx(0.64 + 1.0)
    ask("judge")
    assert meter.usd == pytest.approx(1.64) and meter.unpriced == {"model-nobody-priced"}


def test_a_run_stops_before_a_new_case_once_the_cap_is_reached(example_cases):
    meter = runner.SpendMeter(QuietAt(), PRICED, max_cost=2.5)
    records = runner.run_cases(example_cases, meter, handlers=["assistant", "none"], spend=meter, **REAL)
    ran = [r for r in records if r["model_calls"]]
    spent = [r["usd"] for r in ran]
    assert sum(spent) == pytest.approx(meter.usd) and meter.usd >= 2.5
    assert sum(spent[:-1]) < 2.5  # the case that crossed the cap was started under it, and was finished
    assert meter.not_run and len(records) + len(meter.not_run) == len(example_cases)
    assert meter.not_run[0] not in {r["id"] for r in records}


def test_without_a_cap_every_case_runs_and_gets_its_dollars(example_cases):
    meter = runner.SpendMeter(QuietAt(), PRICED)
    records = runner.run_cases(example_cases, meter, handlers=["assistant", "none"], spend=meter, **REAL)
    assert len(records) == len(example_cases) and meter.not_run == []
    summary = report.summarize(records)["model_use"]
    assert summary["usd"] == pytest.approx(meter.usd) and summary["usd"] > 0
    assert summary["usd_per_message"] == pytest.approx(meter.usd / summary["messages"])
    assert f"Estimated cost: ${meter.usd:.4f}" in report.summary_text(report.summarize(records))


def test_a_run_without_priced_calls_shows_no_dollars(example_cases):
    records = runner.run_cases(example_cases, runner.ScriptedQuietClient(), handlers=["none"])
    summary = report.summarize(records)
    assert summary["model_use"]["usd"] is None and "Estimated cost" not in report.summary_text(summary)


def test_models_without_a_price_are_named_in_the_report(example_cases):
    meter = runner.SpendMeter(QuietAt("model-nobody-priced"), PRICED)
    records = runner.run_cases(example_cases, meter, handlers=["none"], spend=meter, **REAL)
    text = report.summary_text(report.summarize(records))
    assert "no price in settings.json for): model-nobody-priced" in text and "Estimated cost" not in text


def test_gemini_runs_every_jarvis_role_and_leaves_the_judge_alone():
    settings = runner.settings_for("gemini:gemini-test-model")
    shipped = runner.settings_for("anthropic")
    for role in ("router", "assistant", "sop_expert", "researcher_query", "researcher"):
        assert settings.models[role] == "gemini-test-model"
    assert settings.models["judge"] == shipped.models["judge"] and not shipped.models["judge"].startswith("gemini-")
    assert settings.models["searcher"] == shipped.models["searcher"]
    client, folder = runner.build_client("gemini:gemini-test-model")
    assert isinstance(client, LiveClient) and folder is None
    assert isinstance(runner.build_client("anthropic")[0], LiveClient)


def test_a_gemini_model_id_must_look_like_one(capsys, tmp_path):
    assert runner.main([*EXAMPLE, "--model", "gemini:some-other-model", "--out", str(tmp_path / "o")]) == 2
    assert "gemini-" in capsys.readouterr().err


@pytest.mark.parametrize("spec, model", [("anthropic", "claude-haiku-5-5"), ("gemini:gemini-3.5-flash-lite", "gemini-3.5-flash-lite")])
def test_the_cli_stops_at_the_cap_and_reports_dollars_for_both_providers(spec, model, monkeypatch, tmp_path, capsys):
    fake = QuietAt(model)
    monkeypatch.setattr(runner, "build_client", lambda spec, settings=None: (fake, None))
    price = runner.settings_for(spec).prices[model]["input"]  # one call = 1,000,000 input tokens
    out = tmp_path / "out"
    code = runner.main([*EXAMPLE, "--model", spec, "--max-cost", str(price * 1.5), "--out", str(out)])
    printed = capsys.readouterr().out
    assert code == 0 and "judge" not in fake.roles
    assert "Stopped at the cost cap" in printed and f"Estimated cost: ${price * 2:.4f}" in printed
    assert f"${price:.4f} per message" in printed
    written = (out / "report.md").read_text(encoding="utf-8")
    assert "Stopped at the cost cap" in written and "Estimated cost" in written


def test_a_cap_is_refused_when_a_model_of_the_run_has_no_price(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(runner, "build_client", lambda spec, settings=None: pytest.fail("nothing may be set up"))
    args = [*EXAMPLE, "--max-cost", "1", "--out", str(tmp_path / "out")]
    assert runner.main([*args, "--model", "gemini:gemini-model-nobody-priced"]) == 2
    said = capsys.readouterr().err
    assert "gemini-model-nobody-priced" in said and "prices" in said and not (tmp_path / "out").exists()
    assert runner.main([*args, "--model", "anthropic", "--max-cost", "0"]) == 2
    assert "more than 0" in capsys.readouterr().err


def test_the_real_settings_file_prices_the_gemini_models():
    from jarvis import costs
    from jarvis.settings import load_settings

    settings = load_settings(adapter.REPO_ROOT)
    call = {"model": "gemini-3.5-flash-lite", "role": "assistant", "ok": 1, "input_tokens": 1_000_000,
            "cached_tokens": 400_000, "cache_write_tokens": 0, "output_tokens": 100_000}
    # 600,000 at the input price, 400,000 at the cache-read price, thinking and answer at the output price
    assert costs.cost_of(call, settings) == pytest.approx(0.6 * 0.30 + 0.4 * 0.03 + 0.1 * 2.50)
    assert costs.cost_of({**call, "model": "gemini-3.8-flash"}, settings) == pytest.approx(0.6 * 0.75 + 0.4 * 0.075 + 0.1 * 3.75)
    assert costs.cost_of({**call, "model": "gemini-helium"}, settings) == pytest.approx(0.6 * 1.50 + 0.4 * 0.075 + 0.1 * 7.50)
