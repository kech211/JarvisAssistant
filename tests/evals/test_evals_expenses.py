"""The invented expense cases: the grader's expense checks, and the cases
played end to end through the real pipeline with a scripted model."""

from __future__ import annotations

import json

import pytest

from jarvis.evals import adapter, runner
from jarvis.evals.grader import derive_outcome, grade
from jarvis.context import Registry
from jarvis.types import AppliedAction, Expense, Reply, Result
from tests.conftest import REPO, TEKNIK

CASES = REPO / "evals" / "cases" / "example-expense-cases.json"


@pytest.fixture(scope="module")
def cases():
    return runner.load_cases(CASES)


def _model_actions(expected):
    """What a model that reads every case right would propose."""
    out = []
    for a in expected["actions"]:
        if a["type"] == "new_expense":
            want = a["expense"]
            out.append({"type": "new_expense", "what": " ".join(want.get("what_keywords") or ["belanja"]),
                        **{k: v for k, v in want.items() if k != "what_keywords"}})
        elif a["type"] == "update_expense":
            out.append({"type": "update_expense", "expense_id": a["expense_id"], **a["changes"]})
        elif a["type"] == "new_task":
            out.append({"type": "new_task", **{k: v for k, v in a["task"].items() if k != "name_keywords"}})
        else:
            out.append({k: v for k, v in a.items()})
    return out


def play(case, right=True):
    expected = case["expected"]

    def model(role, system, user, schema):
        if role == "router":
            return {"route": expected["handler"] or "quiet", "reason": ""}
        said = (expected["reply"].get("example") or "sip") if expected["reply"]["kind"] != "none" else ""
        actions = _model_actions(expected) if right else []
        return {"actions": actions, "reply": {"kind": expected["reply"]["kind"], "text": said}}

    from jarvis.models import ScriptedClient
    return adapter.play_case(case, ScriptedClient(model), adapter.make_jarvis_from(TEKNIK))


def test_the_expense_cases_fit_the_fixture_business(cases):
    data = json.loads(CASES.read_text(encoding="utf-8"))
    business = Registry.load(REPO, TEKNIK).get(data["business_key"])
    assert "expenses" in business.features
    people = {m.name for m in business.members} | {"Jarvis"}
    assert len(cases) == 8 and len({c["id"] for c in cases}) == 8
    for case in cases:
        assert {line["from"] for line in case["chat"]} <= people, case["id"]
        got = derive_outcome([a["type"] for a in case["expected"]["actions"]], case["expected"]["reply"]["kind"])
        assert got == case["expected"]["outcome"], case["id"]


def test_a_model_that_reads_every_case_right_passes_all_fixed_checks(cases):
    for case in cases:
        result = play(case)
        g = grade(case, result)
        assert g.passed, (case["id"], [(c.name, c.expected, c.got) for c in g.failed_checks()])
        assert result.rejected == []


def test_a_model_that_records_nothing_fails_the_cases_that_expect_an_expense(cases):
    failed = {case["id"] for case in cases if not grade(case, play(case, right=False)).passed}
    assert failed == {"X01", "X02", "X03", "X05", "X06", "X07", "X08"}  # X04 expects nothing


def _result(*expenses, kind="none", types=None):
    actions = [AppliedAction(type=(types or ["new_expense"] * len(expenses))[n], expense_id=e.id, expense=e)
               for n, e in enumerate(expenses)]
    return Result(status="handled", route="assistant", actions=actions, reply=Reply(kind=kind))


def test_a_wrong_amount_day_or_payer_fails_its_own_check(cases):
    by_id = {c["id"]: c for c in cases}
    right = Expense(id="E1", spent_on="2027-03-02", amount=85000, what="solar genset", paid_by="Joko")
    assert grade(by_id["X01"], _result(right)).passed
    for change, name in (({"amount": 85}, "new_expense.amount"), ({"spent_on": "2027-03-01"}, "new_expense.spent_on"),
                         ({"paid_by": "Rini"}, "new_expense.paid_by"), ({"what": "bensin"}, "new_expense.what_keywords")):
        wrong = Expense(**{**right.__dict__, **change})
        assert [c.name for c in grade(by_id["X01"], _result(wrong)).failed_checks()] == [name]


def test_an_update_is_checked_on_the_expense_as_it_ended_up_and_on_its_id(cases):
    case = {c["id"]: c for c in cases}["X05"]
    fixed = Expense(id="E2", spent_on="2027-03-02", amount=275000, what="kabel power 20 m")
    assert grade(case, _result(fixed, types=["update_expense"])).passed
    still = Expense(id="E2", spent_on="2027-03-02", amount=250000, what="kabel power 20 m")
    assert [c.name for c in grade(case, _result(still, types=["update_expense"])).failed_checks()] == ["update E2.amount"]
    other = Expense(id="E1", spent_on="2027-03-01", amount=275000, what="makan siang tim")
    assert "actions" in [c.name for c in grade(case, _result(other, types=["update_expense"])).failed_checks()]


@pytest.mark.parametrize("types, kind, outcome", [
    (["new_expense"], "none", "expense"), (["void_expense"], "ack", "expense"), (["update_expense"], "none", "expense"),
    (["done_task", "new_expense"], "ack", "done"), (["new_task", "new_expense"], "none", "new_task"),
    (["update_task", "new_expense"], "none", "expense"),
])
def test_the_outcome_word_for_expense_actions(types, kind, outcome):
    assert derive_outcome(types, kind) == outcome
