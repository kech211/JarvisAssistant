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
    # R01-R60: 30 quiet, 30 handed over. R61 onwards are the dangerous side (things that must not
    # be missed), so most of them are hand-overs.
    assert len(cases) == 76 and len({c["id"] for c in cases}) == 76
    assert [c["id"] for c in cases] == [f"R{n:02d}" for n in range(1, 77)]
    assert Counter(c["expect"] for c in cases[:60]) == {"quiet": 30, "assistant": 30}
    assert Counter(c["expect"] for c in cases) == {"quiet": 33, "assistant": 43}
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
    assert (result["right_quiet"], result["right_handed"]) == (len(quiet) - 2, len(handed) - 2)
    assert router_eval.main(["score", "--cases", str(CASES), "--answers", str(tmp_path)]) == 1  # one is unanswered
    said = capsys.readouterr().out
    assert f"wasted specialist call): 2 of {len(quiet)}" in said
    assert f"MISSED, the dangerous kind): 1 of {len(handed)}" in said
    assert f"  {handed[0]['id']}" in said and handed[0]["why"] in said and quiet[0]["why"] in said


def _answer_all_right(cases, folder):
    for case in cases:
        (folder / f"{case['id']}.answer.json").write_text(json.dumps({"route": case["expect"], "reason": "x"}))


def _score_exit(folder):
    return router_eval.main(["score", "--cases", str(CASES), "--answers", str(folder)])


@pytest.mark.parametrize("route", ["Quiet", "QUIET", " quiet", "silent", "none", "", None, "Assistant", "task-list", 0, ["quiet"]])
def test_a_route_that_is_not_an_allowed_value_is_never_a_hand_over(cases, tmp_path, capsys, route):
    """"Quiet" on a case that must be handed over would otherwise count as
    handed over, and hide a miss; on a quiet case it would be a wasted call
    that never happened."""
    quiet = next(c for c in cases if c["expect"] == "quiet")
    handed = next(c for c in cases if c["expect"] == "assistant")
    _answer_all_right(cases, tmp_path)
    for case in (quiet, handed):
        (tmp_path / f"{case['id']}.answer.json").write_text(json.dumps({"route": route, "reason": "x"}))
    result = router_eval.score(cases, tmp_path)
    assert [c["id"] for c in result["invalid"]] == [quiet["id"], handed["id"]]
    assert result["wasted"] == [] and result["missed"] == [] and result["unanswered"] == []
    assert result["right_quiet"] + result["right_handed"] == len(cases) - 2
    assert _score_exit(tmp_path) == 1
    said = capsys.readouterr().out
    assert f"Answered: {len(cases) - 2}." in said
    assert "Not an allowed route" in said
    assert f"  {quiet['id']}" in said and f"  {handed['id']}" in said and ("answered nothing" if route is None else f"answered {json.dumps(route)}") in said


def test_a_missing_route_is_invalid_and_a_missing_file_is_unanswered(cases, tmp_path, capsys):
    _answer_all_right(cases, tmp_path)
    (tmp_path / f"{cases[0]['id']}.answer.json").write_text('{"reason": "no route here"}')
    (tmp_path / f"{cases[1]['id']}.answer.json").write_text("not json")
    (tmp_path / f"{cases[2]['id']}.answer.json").unlink()
    result = router_eval.score(cases, tmp_path)
    assert [c["id"] for c in result["invalid"]] == [cases[0]["id"]]
    assert [c["id"] for c in result["unanswered"]] == [cases[1]["id"], cases[2]["id"]]
    assert _score_exit(tmp_path) == 1
    assert "answered nothing" in capsys.readouterr().out


def test_the_exit_code_is_1_for_a_missed_case_and_0_for_wasted_calls_alone(cases, tmp_path, capsys):
    quiet = [c for c in cases if c["expect"] == "quiet"]
    handed = [c for c in cases if c["expect"] == "assistant"]
    _answer_all_right(cases, tmp_path)
    assert _score_exit(tmp_path) == 0
    for case in quiet[:3]:  # wasted calls cost cents
        (tmp_path / f"{case['id']}.answer.json").write_text('{"route": "assistant", "reason": "unsure"}')
    assert _score_exit(tmp_path) == 0
    capsys.readouterr()
    (tmp_path / f"{handed[0]['id']}.answer.json").write_text('{"route": "quiet", "reason": "chatter"}')
    assert _score_exit(tmp_path) == 1  # a missed task or expense is lost for good
    said = capsys.readouterr().out  # and everything is still printed
    assert "MISSED, the dangerous kind): 1 of" in said and "wasted specialist call): 3 of" in said
    assert f"  {handed[0]['id']}" in said and all(f"  {c['id']}" in said for c in quiet[:3])


@pytest.mark.parametrize("expect", ["Quiet", "hand over", "handover", "silent", "", None, True])
def test_a_case_whose_expect_is_not_quiet_or_assistant_is_an_error(cases, tmp_path, expect):
    bad = {**cases[0], "expect": expect}
    with pytest.raises(ValueError, match="'expect' must be"):
        router_eval.check_case(bad)
    with pytest.raises(ValueError, match="'expect' must be"):
        router_eval.score([cases[1], bad], tmp_path)
    for good in ("quiet", "assistant"):
        router_eval.check_case({**cases[0], "expect": good})


def test_the_router_part_names_what_must_not_be_missed():
    part = (REPO / "prompts" / "parts" / "expense_router.md").read_text(encoding="utf-8")
    for said in ("by name anywhere in the text", "a question {{jarvis_name}} just asked",  # Jarvis named without a tag
                 "cannot tell whether money was spent or work was given, hand over",        # doubt
                 "in words", "in another person's bubble", "or missing",                    # the amount
                 "a shopping list", "still to pay", "nothing to do",                        # photos
                 "a refund", "news on a listed task",                                      # money and tasks
                 "A purchase or a correction without one is still open"):
        assert said in part, said
    # An un-noted chatty request is not a hand-over by itself (router.md: being done right now is quiet).
    assert "A purchase, a request or a correction" not in part and "and the round is handed over" not in part
    assert "with the amount stated" not in part


def test_the_router_part_no_longer_waves_chatter_through():
    part = (REPO / "prompts" / "parts" / "expense_router.md").read_text(encoding="utf-8")
    for said in ("a specialist call is not cheap here", 'in place of "lean towards handing over"',
                 "choose quiet when none is", "They come before every quiet list", "`handled_note`",
                 "together with what the same person sent just before it"):
        assert said in part, said
    # The base prompt still says what the part replaces, word for word.
    base_prompt = (REPO / "prompts" / "router.md").read_text(encoding="utf-8")
    assert "Lean towards handing over" in base_prompt and "hand over whenever you hesitate" in base_prompt
