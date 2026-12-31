"""The router test set and its harness (jarvis/evals/router_eval.py):
the invented cases are well formed, a rendered prompt is exactly what the
pipeline sends the router and never holds the answer, and the score counts
the two kinds of mistake apart."""

from __future__ import annotations

import json
from collections import Counter, defaultdict

import pytest

from jarvis import prompt_parts
from jarvis.context import Registry
from jarvis.evals import adapter, router_eval
from jarvis.evals.runner import load_cases
from jarvis.knowledge import Knowledge
from jarvis.specialists import base
from tests.conftest import REPO, TEKNIK

CASES = REPO / "evals" / "cases" / "example-router-cases.json"


@pytest.fixture(scope="module")
def cases():
    return load_cases(CASES)


def test_the_set_is_balanced_and_well_formed(cases):
    assert len(cases) == 60 and len({c["id"] for c in cases}) == 60
    assert Counter(c["expect"] for c in cases) == {"quiet": 30, "assistant": 30}
    for case in cases:
        router_eval.check_case(case)
        assert not any(entry.get("mentions") == ["Jarvis"] or entry.get("reply_to") for entry in case["chat"])
        assert all(entry["from"] != "Jarvis" for entry in case["chat"][-case["burst"]:])


def test_there_are_at_least_8_near_miss_pairs_one_of_each_kind(cases):
    pairs = defaultdict(list)
    for case in cases:
        if case.get("pair"):
            pairs[case["pair"]].append(case["expect"])
    assert len(pairs) >= 8
    assert all(sorted(kinds) == ["assistant", "quiet"] for kinds in pairs.values()), pairs


def test_a_rendered_prompt_is_the_same_every_time_and_holds_no_expectation(cases, tmp_path):
    some = [c for c in cases if c["id"] in ("R04", "R07", "R24", "R37")]  # saved expense, burst of 3, photo, swapped thing
    first = router_eval.render(some, tmp_path / "one", TEKNIK)
    second = router_eval.render(some, tmp_path / "two", TEKNIK)
    assert [p.name for p in first] == [f"{c['id']}.prompt.md" for c in some]
    for case, a, b in zip(some, first, second):
        text = a.read_text(encoding="utf-8")
        assert text == b.read_text(encoding="utf-8")
        assert case["why"] not in text and case["title"] not in text
        for word in ('"expect"', '"why"', '"pair"', '"tags"', "expected"):
            assert word not in text
        assert text.count(router_eval.SEPARATOR) == 1
        assert text.endswith('Answer with JSON only: {"route": "quiet" | "assistant", "reason": "..."}\n')
        assert '"trigger": true' in text.split(router_eval.SEPARATOR)[1]
    saved = first[0].read_text(encoding="utf-8")
    assert '"handled_note": "saved as E1"' in saved  # how the router sees that something is already written down
    assert "<expenses>" not in saved  # the router's short user prompt has no expense book


def test_the_system_prompt_is_the_one_router_choose_builds(cases):
    """Built a second way, straight from prompt_parts with the routes line
    as router.choose writes it: the same text, and it has the expense part."""
    call = router_eval.router_call(cases[0], adapter.make_jarvis_from(TEKNIK))
    business = Registry.load(REPO, TEKNIK, local_ids=False).get("demo-teknik")
    routes = "\n".join(f"- {name}: {base.get(name).route_description}" for name in business.specialists)
    assert call["system"] == prompt_parts.system_prompt(REPO, "router", business, Knowledge(business), routes=routes)
    assert call["schema"]["properties"]["route"]["enum"] == ["quiet", "assistant"]
    part = (REPO / "prompts" / "parts" / "expense_router.md").read_text(encoding="utf-8").strip()
    assert part.replace("{{jarvis_name}}", "Jarvis") in call["system"]


def test_a_case_that_is_not_a_router_case_is_refused(cases):
    make = adapter.make_jarvis_from(TEKNIK)
    two_senders = {**cases[0], "chat": [{"time": "08.00", "from": "Bayu", "text": "pagi"},
                                        {"time": "08.01", "from": "Rini", "text": "pagi pak"}], "burst": 2}
    with pytest.raises(ValueError, match="one sender"):
        router_eval.router_call(two_senders, make)
    to_jarvis = {**cases[0], "chat": [{"time": "08.00", "from": "Rini", "text": "@Jarvis ada tugas apa?",
                                       "mentions": ["Jarvis"]}], "burst": 1}
    with pytest.raises(ValueError, match="called 0 times"):
        router_eval.router_call(to_jarvis, make)  # one specialist and someone waiting: no router call is made


def test_the_score_tells_wasted_calls_from_missed_ones(cases, tmp_path, capsys):
    quiet = [c for c in cases if c["expect"] == "quiet"]
    handed = [c for c in cases if c["expect"] == "assistant"]
    for case in cases:  # everything right ...
        (tmp_path / f"{case['id']}.answer.json").write_text(json.dumps({"route": case["expect"], "reason": "x"}))
    # ... except two wasted, one missed, one written inside a code fence (fine) and one not answered
    for case in quiet[:2]:
        (tmp_path / f"{case['id']}.answer.json").write_text('{"route": "assistant", "reason": "unsure"}')
    (tmp_path / f"{handed[0]['id']}.answer.json").write_text('{"route": "quiet", "reason": "chatter"}')
    (tmp_path / f"{handed[1]['id']}.answer.json").write_text('```json\n{"route": "assistant", "reason": "money"}\n```')
    (tmp_path / f"{handed[2]['id']}.answer.json").unlink()
    result = router_eval.score(cases, tmp_path)
    assert [c["id"] for c in result["wasted"]] == [c["id"] for c in quiet[:2]]
    assert [c["id"] for c in result["missed"]] == [handed[0]["id"]]
    assert [c["id"] for c in result["unanswered"]] == [handed[2]["id"]]
    assert (result["right_quiet"], result["right_handed"]) == (28, 28)
    assert router_eval.main(["score", "--cases", str(CASES), "--answers", str(tmp_path)]) == 1  # one is unanswered
    said = capsys.readouterr().out
    assert "wasted specialist call): 2 of 30" in said and "MISSED, the dangerous kind): 1 of 30" in said
    assert f"  {handed[0]['id']}" in said and handed[0]["why"] in said and quiet[0]["why"] in said


def test_the_router_part_no_longer_waves_chatter_through():
    part = (REPO / "prompts" / "parts" / "expense_router.md").read_text(encoding="utf-8")
    for said in ("a specialist call is not cheap here", 'in place of "lean towards handing over"',
                 "choose quiet when none is", "They come before every quiet list", "`handled_note`",
                 "together with what the same person sent just before it"):
        assert said in part, said
    # The base prompt still says what the part replaces, word for word.
    base_prompt = (REPO / "prompts" / "router.md").read_text(encoding="utf-8")
    assert "Lean towards handing over" in base_prompt and "hand over whenever you hesitate" in base_prompt
