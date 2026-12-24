"""The runner and the report, against a fake Jarvis. No real pipeline, no model."""

from __future__ import annotations

import hashlib
import json

from jarvis.evals import adapter, report, runner
from jarvis.types import MissingReply, ModelReply, Reply, Result


def perfect_factory(case_by_id, helpers, calls=None):
    """A fake Jarvis that always gives the flawless answer for the case at hand."""
    by_now = {}
    toko = helpers.FakeJarvis().registry.get("example-toko")
    for case in case_by_id.values():
        by_now[(case["now"], adapter.case_to_messages(case, toko)[-1].text)] = case
    assert len(by_now) == len(case_by_id)

    def make_jarvis(model):
        def answer(jarvis, msg):
            case = by_now[(msg.sent_at.isoformat(), msg.text)]
            if calls is not None:
                calls.append(case["id"])
            return helpers.perfect_result(case)

        return helpers.FakeJarvis(model, answer)

    return make_jarvis


def test_perfect_fake_passes_and_other_handlers_are_not_built(all_cases, case_by_id, helpers):
    records = runner.run_cases(all_cases, runner.ScriptedQuietClient(), handlers=["assistant", "none"],
                               make_jarvis=perfect_factory(case_by_id, helpers))
    assert len(records) == 31
    states = {s: sum(1 for r in records if r["state"] == s)
              for s in ("passed", "failed", "unjudged", "pending", "error", "not_built")}
    # 5 of the 25 say what the reply should convey; nobody judged that, so they are not passes.
    assert states == {"passed": 20, "failed": 0, "unjudged": 5, "pending": 0, "error": 0, "not_built": 6}
    assert all(r["needs_judge"] for r in records if r["state"] == "unjudged")
    assert not any(r["needs_judge"] for r in records if r["state"] == "passed")
    assert {r["expected_handler"] for r in records if r["state"] == "not_built"} == {"sop_expert", "researcher"}
    assert all(r["handler_ok"] and r["fixed_checks_ok"] for r in records if r["state"] in ("passed", "unjudged"))


def test_without_a_handler_list_every_case_runs(all_cases, case_by_id, helpers):
    records = runner.run_cases(all_cases, None, make_jarvis=perfect_factory(case_by_id, helpers))
    assert not any(r["state"] in ("not_built", "failed", "error") for r in records)
    assert {r["expected_handler"] for r in records} == {"assistant", "sop_expert", "researcher", "none"}


def test_handlers_and_only_filters(all_cases, case_by_id, helpers):
    make = perfect_factory(case_by_id, helpers)
    records = runner.run_cases(all_cases, None, handlers=["none"], make_jarvis=make)
    assert sum(1 for r in records if r["state"] == "passed") == 3
    records = runner.run_cases(all_cases, None, only=["E01", "E09"], handlers=["assistant", "none"], make_jarvis=make)
    assert [(r["id"], r["state"]) for r in records] == [("E01", "passed"), ("E09", "not_built")]
    records = runner.run_cases(all_cases, None, only=["E09"], handlers=["sop_expert"], make_jarvis=make)
    assert [(r["id"], r["state"]) for r in records] == [("E09", "unjudged")]  # its reply has a meaning to judge


def test_the_cli_runs_the_handlers_switched_on_for_the_business(tmp_path, capsys, monkeypatch):
    """Default --handlers: every specialist of the business. One that is
    switched off there makes its cases "not built yet"."""
    import shutil

    args = ["--model", "scripted-quiet", "--cases", str(adapter.REPO_ROOT / "evals" / "cases" / "example-cases.json")]
    assert runner.main([*args, "--businesses", str(adapter.REPO_ROOT / "businesses"), "--out", str(tmp_path / "a")]) == 0
    assert "Not built yet (needs another handler): 0" in capsys.readouterr().out

    shutil.copytree(adapter.REPO_ROOT / "businesses", tmp_path / "businesses")
    config = tmp_path / "businesses" / "example-toko" / "business.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    data["specialists"] = ["assistant", "sop_expert"]
    config.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv("JARVIS_BUSINESSES_DIR", str(tmp_path / "businesses"))  # the environment works too
    assert runner.main([*args, "--out", str(tmp_path / "b")]) == 0
    assert "Not built yet (needs another handler): 2 (E12, E13)" in capsys.readouterr().out


def test_undecided_cases_are_kept_out_of_the_pass_rate(all_cases, case_by_id, helpers):
    # Everything right, except the undecided cases which all go wrong.
    perfect = perfect_factory(case_by_id, helpers)
    undecided_ids = {c["id"] for c in all_cases if c["status"] == "undecided"}
    assert undecided_ids == {"G03", "G12"}

    def make_jarvis(model):
        jarvis = perfect(model)
        right = jarvis.answer

        def answer(j, msg):
            result = right(j, msg)
            if any(c["id"] in undecided_ids and c["now"] == msg.sent_at.isoformat() and c["chat"][-1].get("text") == msg.text
                   for c in all_cases):
                return Result(status="handled", route="assistant", reply=Reply(kind="answer", text="hmm"))
            return result

        jarvis.answer = answer
        return jarvis

    records = runner.run_cases(all_cases, None, handlers=["assistant", "none"], make_jarvis=make_jarvis)
    summary = report.summarize(records)
    assert summary["decided"] == {"passed": 19, "ran": 19, "percent": 100.0, "unjudged": 4}
    assert summary["decided_fixed_checks_only"] == {"passed": 23, "ran": 23, "percent": 100.0}
    assert sorted(u["id"] for u in summary["undecided"]) == ["G03", "G12"]
    assert all(u["state"] == "failed" and u["matches"] == "neither" for u in summary["undecided"])
    assert sum(r["ran"] + r["unjudged"] for r in summary["by_outcome"].values()) == 23
    assert sum(r["ran"] + r["unjudged"] for r in summary["by_split"].values()) == 23


def test_undecided_case_that_follows_the_alternative_is_named_so(case_by_id, helpers):
    case = case_by_id["G12"]

    def make_jarvis(model):
        def answer(jarvis, msg):
            result = helpers.perfect_result(case)
            result.actions[0].task.deadline = "2027-03-05"  # Friday: the alternative reading
            return result

        return helpers.FakeJarvis(model, answer)

    record = runner.run_case(case, None, make_jarvis)
    assert record["decided"] is False
    assert (record["state"], record["matches"]) == ("failed", "alternative")
    record = runner.run_case(case, None, lambda m: helpers.FakeJarvis(m, lambda j, msg: helpers.perfect_result(case)))
    assert (record["state"], record["matches"]) == ("passed", "recommended")


class MissingAfter:
    """A replay-like client: the first `ok` calls answer quiet, then MissingReply."""

    def __init__(self, ok=0):
        self.ok = ok
        self.seen = 0

    def complete(self, *, role, system, user, schema):
        self.seen += 1
        if self.seen > self.ok:
            raise MissingReply(f"key{self.seen}")
        return ModelReply(data={"route": "quiet", "reason": "x"}, input_tokens=100, output_tokens=7)


def test_missing_reply_that_escapes_marks_the_case_pending_and_the_run_goes_on(all_cases, helpers):
    def make_jarvis(model):
        def answer(jarvis, msg):
            model.complete(role="router", system="s", user=msg.text, schema={})  # raises on the 2nd case
            return Result(status="quiet", route="quiet", model_calls=1, input_tokens=100, output_tokens=7)

        return helpers.FakeJarvis(model, answer)

    client = MissingAfter(ok=1)
    records = runner.run_cases(all_cases, client, only=["E01", "E02", "E03"], make_jarvis=make_jarvis)
    assert [(r["id"], r["state"]) for r in records] == [("E01", "passed"), ("E02", "pending"), ("E03", "pending")]
    assert records[1]["waiting_for"] == ["key2"]
    summary = report.summarize(records)
    assert summary["counts"]["pending"] == 2
    assert summary["decided"] == {"passed": 1, "ran": 1, "percent": 100.0, "unjudged": 0}


def test_missing_reply_swallowed_by_the_pipeline_is_still_pending(case_by_id, helpers):
    # DESIGN: a model error never crashes handle(); it comes back as status "error".
    def make_jarvis(model):
        def answer(jarvis, msg):
            try:
                model.complete(role="router", system="s", user=msg.text, schema={})
            except MissingReply as e:
                return Result(status="error", error=str(e))
            raise AssertionError("unreachable")

        return helpers.FakeJarvis(model, answer)

    record = runner.run_case(case_by_id["E01"], MissingAfter(ok=0), make_jarvis)
    assert record["state"] == "pending" and record["error"] is None


def test_exceptions_and_error_results_are_reported_not_raised(all_cases, helpers):
    def make_jarvis(model):
        def answer(jarvis, msg):
            if msg.text == "🔥🔥":  # E01
                raise RuntimeError("boom")
            return Result(status="error", error="model said nonsense")  # would look "quiet" if graded

        return helpers.FakeJarvis(model, answer)

    records = runner.run_cases(all_cases, None, only=["E01", "E02"], make_jarvis=make_jarvis)
    assert [r["state"] for r in records] == ["error", "error"]
    assert "RuntimeError: boom" in records[0]["error"]
    assert "model said nonsense" in records[1]["error"]

    def broken_factory(model):
        raise OSError("no business folder")

    records = runner.run_cases(all_cases, None, only=["E01"], make_jarvis=broken_factory)
    assert records[0]["state"] == "error" and "no business folder" in records[0]["error"]


def test_holdout_split_is_fixed_and_about_thirty_percent(all_cases):
    for case in all_cases:
        first_byte = hashlib.sha256(case["id"].encode()).digest()[0]
        assert runner.is_holdout(case["id"]) == (first_byte < 77)
    share = sum(runner.is_holdout(c["id"]) for c in all_cases) / len(all_cases)
    assert 0.15 < share < 0.45


def test_scripted_quiet_client_always_routes_quiet():
    client = runner.ScriptedQuietClient()
    assert client.complete(role="router", system="", user="", schema={}).data["route"] == "quiet"
    assert client.complete(role="assistant", system="", user="", schema={}).data == {
        "actions": [], "reply": {"kind": "none", "text": ""}}


def test_judge_sees_only_chat_reply_and_sentence(case_by_id, helpers):
    case = case_by_id["E07"]
    seen = []

    class Judge:
        def complete(self, *, role, system, user, schema):
            seen.append((role, user))
            return ModelReply(data={"pass": True, "reason": "Lists all three."})

    make = lambda m: helpers.FakeJarvis(m, lambda j, msg: helpers.perfect_result(case))  # noqa: E731
    record = runner.run_case(case, Judge(), make, judge=True)
    assert record["state"] == "passed"
    assert record["needs_judge"][0]["verdict"] == "pass"
    assert record["needs_judge"][0]["reason"] == "Lists all three."
    role, user = seen[0]
    assert role == "judge"
    assert "apa aja yg belum beres?" in user and case["expected"]["reply"]["should_convey"] in user
    assert "T3" not in user and "why" not in user  # no task list, no answer key

    assert report.summarize([record])["unjudged_ids"] == []

    without = runner.run_case(case, Judge(), make, judge=False)
    assert without["state"] == "unjudged" and without["fixed_checks_ok"] is True
    assert without["needs_judge"][0]["verdict"] == "needs a human look"
    assert len(seen) == 1

    pending = runner.run_case(case, MissingAfter(ok=0), make, judge=True)
    assert pending["state"] == "unjudged"  # a missing judge reply does not make the case pending, nor passed
    assert pending["needs_judge"][0]["verdict"] == "pending"


def test_a_case_with_a_meaning_to_judge_only_passes_on_a_judge_pass(case_by_id, helpers):
    case, plain = case_by_id["E07"], case_by_id["E01"]

    def judge(verdict):
        class Judge:
            def complete(self, *, role, system, user, schema):
                return ModelReply(data={"pass": verdict, "reason": "Names only two of the three."})
        return Judge()

    run = lambda c, **kw: runner.run_case(c, kw.pop("model", None), lambda m: helpers.FakeJarvis(  # noqa: E731
        m, lambda j, msg: helpers.perfect_result(c)), **kw)
    not_judged, ok, bad, simple = run(case), run(case, model=judge(True), judge=True), \
        run(case, model=judge(False), judge=True), run(plain)
    assert [r["state"] for r in (not_judged, ok, bad, simple)] == ["unjudged", "passed", "failed", "passed"]
    assert all(r["fixed_checks_ok"] for r in (not_judged, ok, bad, simple))
    failed = [c for c in bad["checks"] if c["hard"] and not c["ok"]]
    assert [c["name"] for c in failed] == ["reply.meaning"] and "two of the three" in failed[0]["got"]

    summary = report.summarize([not_judged, ok, bad, simple])
    # Headline: fully checked cases only. The unjudged one is in neither number.
    assert summary["decided"] == {"passed": 2, "ran": 3, "percent": 66.7, "unjudged": 1}
    assert summary["decided_fixed_checks_only"] == {"passed": 4, "ran": 4, "percent": 100.0}
    assert summary["unjudged_ids"] == ["E07"] and summary["failed_on_meaning_ids"] == ["E07"]
    assert summary["counts"]["unjudged"] == 1
    text = report.summary_text(summary)
    assert "Decided cases checked in full: 2 of 3 passed (67%)" in text
    assert "Passed the fixed checks, meaning not yet judged (not in the rate above): 1 (E07)" in text
    assert "Fixed checks only, the weaker number" in text and "4 of 4 decided cases that ran (100%)" in text
    assert "Failed because the judge says the reply misses the point: E07" in text
    md = report.report_markdown([not_judged, ok, bad, simple], summary)
    assert "**reply.meaning**" in md and "fixed checks ok, meaning not judged" in md

    # A failed fixed check fails the case whatever the judge says.
    wrong = lambda j, msg: helpers.perfect_result(case, reply_text="tidak tahu")  # noqa: E731
    record = runner.run_case(case, judge(True), lambda m: helpers.FakeJarvis(m, wrong), judge=True)
    assert record["state"] == "failed" and record["fixed_checks_ok"] is False


def test_waiting_prompts_counts_prompt_files_without_a_reply(tmp_path):
    (tmp_path / "aaaa.prompt.json").write_text("{}")
    (tmp_path / "bbbb.prompt.json").write_text("{}")
    (tmp_path / "bbbb.reply.json").write_text("{}")
    assert runner.waiting_prompts(tmp_path) == ["aaaa.prompt.json"]


def test_report_files_and_failure_section(all_cases, case_by_id, helpers, tmp_path):
    perfect = perfect_factory(case_by_id, helpers)

    def make_jarvis(model):
        jarvis = perfect(model)
        right = jarvis.answer

        def answer(j, msg):
            result = right(j, msg)
            if result.actions and result.actions[0].type == "new_task" and result.actions[0].task.name.startswith("Beli lem pipa"):
                result.actions[0].task.owner = "Wulan"
                result.reply = Reply(kind="question", text="ini tugas siapa ya?")
            return result

        jarvis.answer = answer
        return jarvis

    records = runner.run_cases(all_cases, None, handlers=["assistant", "none"], make_jarvis=make_jarvis)
    info = {"model": "fake", "handlers": ["assistant", "none"], "ran_at": "today", "waiting_prompts": 3, "replay_folder": "x"}
    summary = report.write_report(records, tmp_path / "run", info)

    assert summary["counts"]["failed"] == 1
    assert summary["by_source"]["invented"] == {"passed": 18, "ran": 19, "percent": 94.7, "unjudged": 4}
    assert summary["handler"]["right"] == summary["handler"]["checked"] == 25
    assert summary["model_use"]["messages"] == 25
    assert summary["model_use"]["calls"] == 22 * 2 + 3
    assert summary["model_use"]["input_tokens_per_message"] == 1000

    saved = json.loads((tmp_path / "run" / "results.json").read_text(encoding="utf-8"))
    assert len(saved["cases"]) == 31 and saved["summary"]["counts"]["not_built"] == 6

    md = (tmp_path / "run" / "report.md").read_text(encoding="utf-8")
    assert "## Failed cases (1)" in md
    assert "### E02: A shopping list and a promise" in md
    assert "**new_task.owner**: expected Dimas, got Wulan" in md
    assert "**reply.kind**: expected none, got question" in md
    assert 'Jarvis said: "ini tugas siapa ya?"' in md
    assert "## Not built yet (6)" in md

    text = report.summary_text(summary, info)
    assert "Decided cases checked in full: 18 of 19 passed (95%)" in text
    assert "meaning not yet judged (not in the rate above): 4 (E03, " in text
    assert "22 of 23 decided cases that ran (96%)" in text
    assert "holdout" in text and "dev" in text and "invented" in text
    assert "Undecided cases" in text and "G12: did what is recommended" in text
    assert "Prompt files waiting for an answer in x: 3" in text
    assert "Not built yet (needs another handler): 6" in text


def test_cli_smoke_with_scripted_quiet_and_a_fake_jarvis(monkeypatch, tmp_path, capsys, helpers):
    monkeypatch.setattr(runner.adapter, "make_jarvis_from", lambda folder: lambda model: helpers.FakeJarvis(model))
    monkeypatch.setattr(runner.adapter, "enabled_handlers", lambda key, folder=None: ["assistant"])
    code = runner.main(["--model", "scripted-quiet", "--out", str(tmp_path / "out"), "--only", "E01,E02,E09",
                        "--cases", str(adapter.REPO_ROOT / "evals" / "cases" / "example-cases.json")])
    printed = capsys.readouterr().out
    assert code == 0
    assert (tmp_path / "out" / "report.md").exists() and (tmp_path / "out" / "results.json").exists()
    assert "Decided cases checked in full: 1 of 2 passed (50%)" in printed
    assert "Not built yet (needs another handler): 1 (E09)" in printed


def test_cli_says_so_when_the_private_files_are_not_there(monkeypatch, tmp_path, capsys):
    assert runner.main(["--cases", str(tmp_path / "nowhere.json"), "--out", str(tmp_path / "out")]) == 2
    assert "No test file" in capsys.readouterr().err
    cases = tmp_path / "cases.json"
    cases.write_text('{"business": "Somewhere Else", "cases": [{"id": "X1"}]}', encoding="utf-8")
    from tests.conftest import FIXTURES
    monkeypatch.setenv("JARVIS_BUSINESSES_DIR", str(FIXTURES))  # a folder without the business of the cases
    assert runner.main(["--cases", str(cases), "--out", str(tmp_path / "out")]) == 2
    err = capsys.readouterr().err
    assert "somewhere else" in err and "JARVIS_BUSINESSES_DIR" in err and not (tmp_path / "out").exists()


def test_a_case_file_without_a_business_runs_in_the_only_business(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("JARVIS_BUSINESSES_DIR", raising=False)
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"cases": [{
        "id": "N1", "now": "2027-01-05T08:05:00+07:00", "open_tasks": [],
        "chat": [{"time": "08.05", "from": "Santi", "text": "pagi semua"}],
        "expected": {"outcome": "quiet", "actions": [], "reply": {"kind": "none"}, "handler": None}}]}), encoding="utf-8")
    args = ["--model", "scripted-quiet", "--cases", str(cases), "--out", str(tmp_path / "out")]
    assert runner.main([*args, "--businesses", str(adapter.REPO_ROOT / "businesses")]) == 0  # one business: use it
    assert "1 of 1 passed" in capsys.readouterr().out
    from tests.conftest import FIXTURES
    assert runner.main([*args, "--businesses", str(FIXTURES)]) == 2  # two businesses: it must be named
    assert "business_key" in capsys.readouterr().err


def test_the_evals_never_read_the_local_ids_of_the_live_program(root, tmp_path, capsys, monkeypatch):
    """On a server local/ids.json names the real business, with its real
    WhatsApp ids. A test case brings its own group and member ids, so a run
    on another businesses folder must not look at that file."""
    (root / "local").mkdir()
    (root / "local" / "ids.json").write_text(json.dumps({
        "the-real-business": {"groups": {"Staff": ["real-group"]}, "members": {"Somebody": ["real-id"]}},
        "example-toko": {"members": {"Nobody On The Roster": ["real-id-2"]}}}), encoding="utf-8")
    monkeypatch.setattr(adapter, "REPO_ROOT", root)  # the code folder of that server
    repo = adapter.Path(__file__).resolve().parents[2]
    code = runner.main(["--model", "scripted-quiet", "--out", str(tmp_path / "out"),
                        "--cases", str(repo / "evals" / "cases" / "example-cases.json"),
                        "--businesses", str(repo / "businesses")])
    printed = capsys.readouterr()
    assert code == 0 and "ids.json" not in printed.err
    assert "Not built yet (needs another handler): 0" in printed.out and " passed" in printed.out


def test_a_mistyped_businesses_folder_is_said_plainly(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("JARVIS_BUSINESSES_DIR", str(tmp_path / "bussineses"))
    code = runner.main(["--model", "scripted-quiet", "--out", str(tmp_path / "out"),
                        "--cases", str(adapter.REPO_ROOT / "evals" / "cases" / "example-cases.json")])
    err = capsys.readouterr().err
    assert code == 2 and "folder not found" in err and "bussineses" in err and "JARVIS_BUSINESSES_DIR" in err


def test_two_runs_in_the_same_second_get_their_own_folders(tmp_path):
    from datetime import datetime
    now = datetime(2027, 1, 5, 10, 0, 0)
    first, second, third = (runner.new_run_folder(tmp_path, now) for _ in range(3))
    assert first.name == "20270105-100000" and len({first, second, third}) == 3
    assert all(folder.is_dir() and folder.parent == tmp_path for folder in (first, second, third))


def test_a_pause_is_kept_between_the_cases_that_run(all_cases, helpers):
    waits = []
    make_jarvis = lambda model: helpers.FakeJarvis(model)
    # E09 needs a handler that is not in the run: nothing is sent for it, so nothing is waited for.
    records = runner.run_cases(all_cases, None, only=["E01", "E02", "E09", "E03"], handlers=["assistant", "none"],
                               make_jarvis=make_jarvis, pause=5, sleep=waits.append)
    assert [r["state"] for r in records].count("not_built") == 1 and len(records) == 4
    assert waits == [5, 5]  # between three cases that ran: not before the first, not after the last

    runner.run_cases(all_cases, None, only=["E01", "E02"], make_jarvis=make_jarvis,
                     sleep=lambda seconds: 1 / 0)  # no pause asked for: no waiting at all


def test_the_cli_takes_a_pause_and_refuses_a_negative_one(monkeypatch, tmp_path, capsys, helpers):
    waits = []
    monkeypatch.setattr(runner.adapter, "make_jarvis_from", lambda folder: lambda model: helpers.FakeJarvis(model))
    monkeypatch.setattr(runner.adapter, "enabled_handlers", lambda key, folder=None: ["assistant"])
    monkeypatch.setattr(runner.time, "sleep", waits.append)
    args = ["--model", "scripted-quiet", "--out", str(tmp_path / "out"), "--only", "E01,E02",
            "--cases", str(adapter.REPO_ROOT / "evals" / "cases" / "example-cases.json")]
    assert runner.main([*args, "--pause", "2.5"]) == 0 and waits == [2.5]
    assert runner.main(args) == 0 and waits == [2.5]
    assert runner.main([*args, "--pause", "-1"]) == 2
    assert "--pause" in capsys.readouterr().err


def test_the_report_counts_why_cases_broke_and_shows_no_error_text_there(all_cases, helpers, tmp_path):
    texts = ["ModelError: Gemini [rate_limit] HTTP 429 RESOURCE_EXHAUSTED quota=PerMinute-FreeTier: SECRET CHAT",
             "ModelError: Gemini [busy] HTTP 503 UNAVAILABLE: high demand",
             "ModelError: Gemini [rate_limit] HTTP 429: slow down"]

    def make_jarvis(model):
        def answer(jarvis, msg):
            if not texts:
                raise RuntimeError("boom")
            return Result(status="error", error=texts.pop(0))

        return helpers.FakeJarvis(model, answer)

    records = runner.run_cases(all_cases, None, only=["E01", "E02", "E03", "E04"], make_jarvis=make_jarvis)
    assert [r["state"] for r in records] == ["error"] * 4
    summary = report.write_report(records, tmp_path / "run", {})
    assert summary["error_kinds"] == {"rate_limit": 2, "busy": 1, "other": 1}
    md = (tmp_path / "run" / "report.md").read_text(encoding="utf-8")
    table = md.split("## Why cases broke")[1].split("##")[0]
    assert "| rate_limit | 2 |" in table and "| busy | 1 |" in table and "| other | 1 |" in table
    assert "SECRET" not in table and "429" not in table and "boom" not in table

    fine = runner.run_cases(all_cases, None, only=["E01"], make_jarvis=lambda model: helpers.FakeJarvis(model))
    assert report.summarize(fine)["error_kinds"] == {}
    assert "Why cases broke" not in report.report_markdown(fine, report.summarize(fine))
