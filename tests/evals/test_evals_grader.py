"""The grader: pure checks, tested with hand-built Results."""

from __future__ import annotations

import copy

import pytest

from jarvis.evals.grader import derive_outcome, grade, items_match, names_match
from jarvis.types import AppliedAction, Reply, Result


def failed_names(g):
    return [c.name for c in g.failed_checks()]


# ------------------------------------------------------------ outcome rule

def _outcome_rule_misses(cases):
    wrong = []
    for case in cases:
        answers = [case["expected"]]
        alt = case.get("alternative")
        if alt and "actions" in alt and "reply" in alt:
            answers.append(alt)
        for exp in answers:
            got = derive_outcome([a["type"] for a in exp["actions"]], exp["reply"]["kind"])
            if got != exp["outcome"]:
                wrong.append((case["id"], exp["outcome"], got))
    return wrong


def test_outcome_rule_reproduces_every_example_case(all_cases):
    """PROOF: actions + reply.kind -> outcome, for all tracked cases (and their alternative answers)."""
    assert len(all_cases) == 31
    assert _outcome_rule_misses(all_cases) == []


def test_outcome_rule_reproduces_every_private_case(private_cases):
    """The same proof on the real test file, where it is present."""
    assert _outcome_rule_misses(private_cases) == []


@pytest.mark.parametrize("types,kind,outcome", [
    (["done_task", "new_task"], "ack", "done"),
    (["reopen_task", "done_task"], "ack", "done"),
    (["new_task"], "none", "new_task"),
    (["cancel_task"], "ack", "update"),
    (["reopen_task"], "ack", "update"),
    (["update_task"], "none", "update"),
    ([], "question", "ask"),
    ([], "answer", "answer"),
    ([], "ack", "answer"),
    ([], "none", "quiet"),
])
def test_outcome_rule_examples(types, kind, outcome):
    assert derive_outcome(types, kind) == outcome


# ------------------------------------------------------------ perfect results

def _assert_perfect_passes(cases, helpers):
    for case in cases:
        g = grade(case, helpers.perfect_result(case))
        assert g.passed, (case["id"], [(c.name, c.expected, c.got) for c in g.failed_checks()])
        assert g.check("handler").ok, case["id"]


def test_a_perfect_result_passes_every_example_case(all_cases, helpers):
    _assert_perfect_passes(all_cases, helpers)


def test_a_perfect_result_passes_every_private_case(private_cases, helpers):
    _assert_perfect_passes(private_cases, helpers)


def test_perfect_result_survives_sloppy_item_spelling(case_by_id, helpers):
    case = case_by_id["E02"]
    result = helpers.perfect_result(case)
    result.actions[0].task.items = [
        {"name": "mata  gergaji", "qty": 2.0, "unit": "PCS"},
        {"name": "lem pipa pvc", "qty": 3, "unit": "kaleng"},
        {"name": "amplas", "qty": 10, "unit": "Lembar"},
    ]
    result.actions[0].task.name = "BELI lem, amplas, mata gergaji"
    assert grade(case, result).passed


# ------------------------------------------------------------ each mismatch

def test_wrong_outcome_and_reply_kind(case_by_id, helpers):
    case = case_by_id["E01"]  # should stay quiet
    result = Result(status="handled", route="assistant", reply=Reply(kind="answer", text="wah selamat ya!"))
    g = grade(case, result)
    assert not g.passed
    assert failed_names(g) == ["outcome", "reply.kind"]
    assert g.check("outcome").expected == "quiet" and g.check("outcome").got == "answer"


def test_missing_action_fails_actions_check(case_by_id):
    case = case_by_id["E04"]
    g = grade(case, Result(status="quiet", route="quiet"))
    assert "actions" in failed_names(g)
    assert g.check("actions").expected == "done_task T2"
    assert g.check("actions").got == "(no actions)"


def test_wrong_task_id_fails_actions_check(case_by_id, helpers):
    case = case_by_id["E04"]
    result = helpers.perfect_result(case)
    result.actions[0].task_id = "T1"
    g = grade(case, result)
    assert failed_names(g) == ["actions"]
    assert g.check("actions").got == "done_task T1"


def test_extra_action_fails_actions_check(case_by_id, helpers):
    case = case_by_id["E04"]
    result = helpers.perfect_result(case)
    extra = helpers.make_task(id="T3", status="done")
    result.actions.append(AppliedAction(type="done_task", task_id="T3", task=extra))
    assert failed_names(grade(case, result)) == ["actions"]


def test_two_new_tasks_instead_of_one_fails_on_count(case_by_id, helpers):
    case = case_by_id["E02"]
    result = helpers.perfect_result(case)
    result.actions.append(copy.deepcopy(result.actions[0]))
    g = grade(case, result)
    assert "actions" in failed_names(g)
    assert g.check("actions").got == "new_task x2"


def test_new_task_wrong_owner(case_by_id, helpers):
    case = case_by_id["E02"]
    result = helpers.perfect_result(case)
    result.actions[0].task.owner = "Wulan"
    g = grade(case, result)
    assert failed_names(g) == ["new_task.owner"]
    assert (g.check("new_task.owner").expected, g.check("new_task.owner").got) == ("Dimas", "Wulan")


def test_new_task_wrong_deadline(case_by_id, helpers):
    case = case_by_id["G01"]
    result = helpers.perfect_result(case)
    result.actions[0].task.deadline = "2027-03-05"
    assert failed_names(grade(case, result)) == ["new_task.deadline"]


def test_new_task_deadline_any_of(case_by_id, helpers):
    case = case_by_id["G02"]  # no date, the Friday or the Monday after are all fine
    for ok in (None, "2027-03-05", "2027-03-08"):
        result = helpers.perfect_result(case)
        result.actions[0].task.deadline = ok
        assert grade(case, result).passed, ok
    result = helpers.perfect_result(case)
    result.actions[0].task.deadline = "2027-03-06"
    assert failed_names(grade(case, result)) == ["new_task.deadline"]


def test_new_task_deadline_time(case_by_id, helpers):
    case = case_by_id["G03"]
    result = helpers.perfect_result(case)
    result.actions[0].task.deadline_time = None
    assert failed_names(grade(case, result)) == ["new_task.deadline_time"]


@pytest.mark.parametrize("items", [
    [{"name": "Lem pipa", "qty": 3, "unit": "kaleng"}, {"name": "Amplas", "qty": 10, "unit": "lembar"}],  # one lost
    [{"name": "Lem pipa", "qty": 3, "unit": "kaleng"}, {"name": "Amplas", "qty": 10, "unit": "lembar"},
     {"name": "Mata gergaji", "qty": 3, "unit": "pcs"}],  # wrong qty
    [{"name": "Lem pipa", "qty": 3, "unit": "kaleng"}, {"name": "Amplas", "qty": 10, "unit": "lembar"},
     {"name": "Mata gergaji", "qty": 2, "unit": "set"}],  # wrong unit
    [{"name": "Lem pipa", "qty": 3, "unit": "kaleng"}, {"name": "Amplas", "qty": 10, "unit": "lembar"},
     {"name": "Cat tembok", "qty": 2, "unit": "pcs"}],  # wrong thing
    [],
])
def test_new_task_wrong_items(case_by_id, helpers, items):
    case = case_by_id["E02"]
    result = helpers.perfect_result(case)
    result.actions[0].task.items = items
    assert failed_names(grade(case, result)) == ["new_task.items"]


def test_new_task_missing_name_keyword(case_by_id, helpers):
    case = case_by_id["E02"]
    result = helpers.perfect_result(case)
    result.actions[0].task.name = "Wulan standby ya"
    g = grade(case, result)
    assert failed_names(g) == ["new_task.name_keywords"]
    assert "missing: beli" in g.check("new_task.name_keywords").got


def test_new_task_wrong_certainty(all_cases, helpers):
    sure = next(c for c in all_cases if any(a.get("task", {}).get("certainty") == "sure" for a in c["expected"]["actions"]))
    maybe = next(c for c in all_cases if any(a.get("task", {}).get("certainty") == "maybe" for a in c["expected"]["actions"]))
    for case, wrong in ((sure, "maybe"), (maybe, "open")):
        result = helpers.perfect_result(case)
        new = next(a for a in result.actions if a.type == "new_task")
        new.task.status = wrong
        assert any(n.endswith(".certainty") for n in failed_names(grade(case, result))), case["id"]


def test_two_new_tasks_are_paired_by_name_not_by_order(case_by_id, helpers):
    case = case_by_id["G04"]
    result = helpers.perfect_result(case)
    result.actions.reverse()
    assert grade(case, result).passed
    result.actions[0].task.owner = "Santi"  # this is now the "Cek stok keran" task = expected task 2
    assert failed_names(grade(case, result)) == ["new_task 2.owner"]


def test_update_owner_and_deadline(case_by_id, helpers):
    case = case_by_id["G06"]
    result = helpers.perfect_result(case)
    result.actions[0].task.owner = "Wulan"
    assert failed_names(grade(case, result)) == ["update T3.owner"]

    case = case_by_id["G07"]
    result = helpers.perfect_result(case)
    result.actions[0].task.deadline = "2027-03-12"
    assert failed_names(grade(case, result)) == ["update T1.deadline"]


def test_update_remove_items_checked_on_resulting_task(case_by_id, helpers):
    case = case_by_id["G08"]
    result = helpers.perfect_result(case)
    assert len(result.actions[0].task.items) == 2
    result.actions[0].task.items.append({"name": "lem Pipa", "qty": 2, "unit": "kaleng"})
    assert failed_names(grade(case, result)) == ["update T4.rest_unchanged", "update T4.remove_items"]


def test_update_add_items_checked_on_resulting_task(case_by_id, helpers):
    case = case_by_id["G09"]
    result = helpers.perfect_result(case)
    result.actions[0].task.items[-1]["name"] = "spidol permanen hitam besar"
    assert grade(case, result).passed
    result.actions[0].task.items[-1]["qty"] = 3
    assert failed_names(grade(case, result)) == ["update T4.rest_unchanged", "update T4.add_items"]
    result.actions[0].task.items.pop()
    assert failed_names(grade(case, result)) == ["update T4.rest_unchanged", "update T4.add_items"]


def test_update_note_only_needs_some_note(case_by_id, helpers):
    case = case_by_id["G10"]
    result = helpers.perfect_result(case)
    result.actions[0].task.notes = ["pickup mogok, nunggu bengkel"]
    result.actions[0].changes = {"note": "pickup mogok, nunggu bengkel"}
    assert grade(case, result).passed
    result.actions[0].task.notes = []
    result.actions[0].changes = {"note": "  "}
    assert failed_names(grade(case, result)) == ["update T1.note"]


def test_reply_must_include_and_must_not_include(case_by_id, helpers):
    case = case_by_id["G11"]
    ok = helpers.perfect_result(case, reply_text="punya Mas Dimas: antar semen PAK TARNO, cek stok  pipa")
    assert grade(case, ok).passed
    missing = helpers.perfect_result(case, reply_text="cuma cek stok pipa")
    g = grade(case, missing)
    assert failed_names(g) == ["reply.must_include"]
    assert g.check("reply.must_include").got == "missing: Pak Tarno"
    leak = helpers.perfect_result(case, reply_text="Pak Tarno, stok pipa, dan Arsip Nota februari")
    g = grade(case, leak)
    assert failed_names(g) == ["reply.must_not_include"]
    assert g.check("reply.must_not_include").got == "found: arsip nota"


# ------------------------------------------------------------ soft parts

def test_should_convey_is_collected_not_checked(case_by_id, helpers):
    case = case_by_id["E07"]
    result = helpers.perfect_result(case, reply_text="Bu Yuli, Pak Bowo, rekap piutang")
    g = grade(case, result)
    assert g.passed
    assert g.needs_judge == [{"should_convey": case["expected"]["reply"]["should_convey"],
                              "reply_text": "Bu Yuli, Pak Bowo, rekap piutang"}]
    assert grade(case_by_id["E01"], helpers.perfect_result(case_by_id["E01"])).needs_judge == []


def test_wrong_handler_is_reported_but_does_not_fail_the_case(case_by_id, helpers):
    case = case_by_id["E04"]
    result = helpers.perfect_result(case)
    result.route = "researcher"
    g = grade(case, result)
    assert g.passed
    h = g.check("handler")
    assert (h.ok, h.hard, h.expected, h.got) == (False, False, "assistant", "researcher")


def test_handler_quiet_means_null_and_sop_expert_matches(case_by_id, helpers):
    g = grade(case_by_id["E01"], Result(status="quiet", route="quiet"))
    assert g.passed and g.check("handler").ok and g.check("handler").expected == "quiet"
    sop_case = next(c for c in case_by_id.values() if c["expected"]["handler"] == "sop_expert")
    result = helpers.perfect_result(sop_case)
    assert result.route == "sop_expert"
    assert grade(sop_case, result).check("handler").ok
    # the router skipped a quiet case to the assistant, which then did nothing: case passes, handler is off
    g = grade(case_by_id["E01"], Result(status="handled", route="assistant"))
    assert g.passed and not g.check("handler").ok


# ------------------------------------------------------------ loose matching

def test_loose_name_matching():
    assert names_match("Sekrup gipsum 6mm", "sekrup gipsum 6 mm")
    assert names_match("Kuas K3", "kuas k-3")
    assert names_match("Selotip kertas", "Selotip Kertas 2 inci")
    assert not names_match("Dempul Sand", "Dempul Stone")
    assert not names_match("Amplas 240", "Masking tape")
    assert not names_match("", "")


def test_items_match_keeps_similar_items_apart():
    want = [{"name": "Dempul Sand", "qty": 3, "unit": "pail"}, {"name": "Dempul Stone", "qty": 2, "unit": "pail"}]
    assert items_match(want, [{"name": "dempul stone", "qty": 2, "unit": "pail"}, {"name": "dempul sand", "qty": 3, "unit": "pail"}])
    assert not items_match(want, [{"name": "dempul stone", "qty": 3, "unit": "pail"}, {"name": "dempul sand", "qty": 2, "unit": "pail"}])
    assert items_match([], [])


@pytest.mark.parametrize("a, b", [
    ("Paku 5cm", "Paku 7cm"),  # a number differs
    ("Dempul Sand 5kg", "Dempul Stone 5kg"),  # a variant differs
    ("Cat putih 5 kg", "Cat hitam 5 kg"),  # a colour differs
    ("Cat putih", "Kuas"),
    ("5", "5 kg"),  # numbers alone name nothing
])
def test_names_of_different_items_do_not_match(a, b):
    assert not names_match(a, b) and not names_match(b, a)
    assert not items_match([{"name": a, "qty": 1, "unit": "pcs"}], [{"name": b, "qty": 1, "unit": "pcs"}])


def test_a_shorter_name_matches_its_longer_form_both_ways():
    assert names_match("selotip kertas 2 inci", "Selotip kertas") and names_match("Paku", "paku 7cm")
    assert names_match("Cat putih 5 kg", "cat  PUTIH 5kg")


# ------------------------------------------------------------ nothing else may change

def test_update_must_leave_unnamed_fields_alone(case_by_id, helpers):
    case = case_by_id["G06"]  # expected: only the owner of T3 changes

    def broken(**changes):
        result = helpers.perfect_result(case)
        for name, value in changes.items():
            setattr(result.actions[0].task, name, value)
        return failed_names(grade(case, result))

    assert broken() == []
    assert broken(name="Faktur pajak") == ["update T3.rest_unchanged"]
    assert broken(deadline="2027-03-20") == ["update T3.rest_unchanged"]
    assert broken(deadline_time="09:00") == ["update T3.rest_unchanged"]
    assert broken(items=[{"name": "Kuas", "qty": 1, "unit": "pcs"}]) == ["update T3.rest_unchanged"]
    assert broken(notes=["catatan yang tidak diminta"]) == ["update T3.rest_unchanged"]
    got = grade(case, helpers.perfect_result(case)).check("update T3.rest_unchanged")
    assert got.ok and got.expected == "nothing else changed"

    owner_untouched = case_by_id["G07"]  # expected: only the deadline of T1 changes
    result = helpers.perfect_result(owner_untouched)
    result.actions[0].task.owner = "Wulan"
    assert failed_names(grade(owner_untouched, result)) == ["update T1.rest_unchanged"]


def test_a_note_may_be_added_only_when_one_is_expected(case_by_id, helpers):
    case = case_by_id["G10"]  # expected: a note on T1
    result = helpers.perfect_result(case)
    assert grade(case, result).passed
    result.actions[0].task.owner = None
    assert failed_names(grade(case, result)) == ["update T1.rest_unchanged"]


def test_new_task_with_a_time_nobody_asked_for_fails(case_by_id, helpers):
    case = case_by_id["G05"]  # the expected task has a date and no time
    result = helpers.perfect_result(case)
    result.actions[0].task.deadline_time = "09:00"
    assert failed_names(grade(case, result)) == ["new_task.deadline_time"]


def test_a_rejected_action_fails_the_case(case_by_id, helpers):
    case = case_by_id["E02"]
    result = helpers.perfect_result(case)
    assert grade(case, result).check("no_rejected_actions").ok
    result.rejected = [{"type": "done_task", "task_id": "T9", "reason": "no task 'T9' in this business"}]
    g = grade(case, result)
    assert failed_names(g) == ["no_rejected_actions"] and "T9" in g.check("no_rejected_actions").got
