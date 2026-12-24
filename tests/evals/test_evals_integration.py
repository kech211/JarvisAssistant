"""One run of the real thing: the eval adapter, the real pipeline and the
grader on the invented example cases, with a scripted model.
"""

from __future__ import annotations

from jarvis import locations
from jarvis.evals import adapter, grader
from jarvis.models import ScriptedClient

EXAMPLE = adapter.make_jarvis_from(adapter.REPO_ROOT / "businesses")  # the tracked example business


def _answer_from(case, business):
    """The assistant reply a flawless model would give for a new-task case."""
    last = adapter.case_to_messages(case, business)[-1].message_id
    actions = []
    for a in case["expected"]["actions"]:
        t = a["task"]
        actions.append({"type": "new_task", "task_id": None, "name": t["name"], "owner": t["owner"],
                        "deadline": t["deadline"], "deadline_time": t.get("deadline_time"), "items": t["items"],
                        "add_items": [], "remove_items": [], "note": None, "certainty": t["certainty"],
                        "source_message_ids": [last]})
    return {"actions": actions, "reply": {"kind": "none", "text": ""}}


def test_a_quiet_case_and_a_new_task_case_run_end_to_end(case_by_id, toko):
    quiet = case_by_id["E01"]
    client = ScriptedClient([{"route": "quiet", "reason": "chatter"}])
    result = adapter.play_case(quiet, client, EXAMPLE)
    assert (result.status, result.route, result.model_calls) == ("quiet", "quiet", 1)
    assert grader.grade(quiet, result).passed
    assert "akhirnya lunas" in client.calls[0]["user"]  # the chat reached the prompt

    task_case = case_by_id["E02"]
    client = ScriptedClient([{"route": "assistant", "reason": "a list to buy"}, _answer_from(task_case, toko)])
    result = adapter.play_case(task_case, client, EXAMPLE)
    graded = grader.grade(task_case, result)
    assert graded.passed, [(c.name, c.expected, c.got) for c in graded.failed_checks()]
    assert [c["role"] for c in client.calls] == ["router", "assistant"]
    assert (result.status, result.reply.kind, result.reply.reaction) == ("handled", "none", "📝")
    assert grader.final_state(graded.passed, []) == "passed" and not graded.needs_judge


def test_a_research_case_gets_its_web_results_and_a_sop_case_its_documents(case_by_id):
    research = case_by_id["E12"]
    said = "dari internet: Rp 16.250 (kurs-contoh-a.example) sampai Rp 16.310 (kurs-contoh-b.example) Bu"
    client = ScriptedClient([{"route": "researcher", "reason": "asked to look up"},
                             {"search_query": "kurs dolar ke rupiah hari ini", "refuse_reason": None},
                             {"actions": [], "reply": {"kind": "answer", "text": said}}])
    result = adapter.play_case(research, client, EXAMPLE)
    assert (result.route, result.model_calls, result.reply.text) == ("researcher", 3, said)
    assert "kurs-contoh-b.example" in client.calls[2]["user"] and grader.grade(research, result).passed

    sop = case_by_id["E11"]
    client = ScriptedClient([{"route": "sop_expert", "reason": "a rule"},
                             {"actions": [], "reply": {"kind": "answer", "text": "ada dua: 300 ribu dan 500 ribu"},
                              "knowledge_gap": "two minimums"}])
    result = adapter.play_case(sop, client, EXAMPLE)
    assert result.route == "sop_expert" and grader.grade(sop, result).passed
    system = client.calls[1]["user"]  # the documents lead the SOP expert's user message
    assert "Rp 300.000 or more" in system and "Rp 500.000 or more" in system  # both documents are in the prompt


def test_default_places_prefer_private_then_fall_back_to_the_example(tmp_path, monkeypatch):
    monkeypatch.delenv(locations.BUSINESSES_DIR_ENV, raising=False)
    assert locations.businesses_dir(tmp_path) == tmp_path / "businesses"
    assert locations.cases_file(tmp_path) == tmp_path / "evals" / "cases" / "example-cases.json"
    (tmp_path / "private" / "businesses").mkdir(parents=True)
    (tmp_path / "private" / "cases").mkdir()
    (tmp_path / "private" / "cases" / "toko-understanding-cases-v2.json").write_text("{}")  # an older copy: not it
    assert locations.cases_file(tmp_path) == tmp_path / "evals" / "cases" / "example-cases.json"
    (tmp_path / "private" / "cases" / "toko-understanding-cases.json").write_text("{}")
    assert locations.businesses_dir(tmp_path) == tmp_path / "private" / "businesses"
    assert locations.cases_file(tmp_path) == tmp_path / "private" / "cases" / "toko-understanding-cases.json"
    monkeypatch.setenv(locations.BUSINESSES_DIR_ENV, str(tmp_path / "elsewhere"))
    assert locations.businesses_dir(tmp_path) == tmp_path / "elsewhere"  # the environment wins


def test_the_adapter_reads_businesses_from_the_environment(monkeypatch):
    from tests.conftest import FIXTURES
    monkeypatch.setenv("JARVIS_BUSINESSES_DIR", str(FIXTURES))
    jarvis = adapter.default_make_jarvis(ScriptedClient([]))
    assert sorted(b.key for b in jarvis.registry.all()) == ["demo-bakery", "demo-toko"]


def test_a_case_answered_by_the_free_route_runs_and_grades_with_no_model_call(case_by_id):
    from jarvis.evals import runner
    case = dict(case_by_id["E01"], id="F01", title="Asked for the list",
                open_tasks=[{"id": "T1", "name": "Antar cat", "owner": "Dimas"}],
                chat=[{"time": "09.12", "from": "Santi", "type": "text", "text": "@Jarvis list tugas",
                       "mentions": ["Jarvis"]}],
                expected={"outcome": "answer", "actions": [], "reply": {"kind": "answer"}, "handler": "free_route"})
    client = ScriptedClient([])  # no replies: a model call would fail
    result = adapter.play_case(case, client, EXAMPLE)
    assert (result.status, result.route, result.model_calls) == ("handled", "free_route", 0)
    assert client.calls == [] and "Antar cat" in result.reply.text
    graded = grader.grade(case, result)
    assert graded.check("handler").ok and graded.check("handler").got == "free_route"
    record = runner.run_case(case, ScriptedClient([]), make_jarvis=EXAMPLE)
    assert record["state"] != "error" and record["handler_ok"] is True and record["model_calls"] == 0
