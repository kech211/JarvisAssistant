"""The one-off model comparison on a server without a terminal: started by
a setting, run once, capped, and reported in the log without chat text."""

import json
import sys
from pathlib import Path

import pytest

from jarvis.whatsapp import bundle, compare

REPO = Path(__file__).resolve().parents[2]


def env(**more):
    return {"JARVIS_COMPARE_RUN": "first", "JARVIS_COMPARE_MODELS": "scripted-quiet", **more}


def run(tmp_path, settings, runner=None, root=REPO):
    lines = []
    compare.run(root, tmp_path / "data", settings, out=lines.append, pause=lambda seconds: None,
                **({"runner": runner} if runner else {}))
    return "\n".join(lines)


def test_without_the_setting_nothing_runs(tmp_path):
    assert run(tmp_path, {}) == "" and not (tmp_path / "data").exists()


def test_it_scores_the_invented_cases_by_default_and_logs_ids_and_numbers_only(tmp_path):
    out = run(tmp_path, env())
    assert "MODEL COMPARISON 'first'" in out and "scripted-quiet" in out
    assert "Decided cases checked in full: " in out
    assert "E01 " in out and "Cost of this run: $0.00" in out and "invented example cases" in out
    cases = json.loads((REPO / "evals" / "cases" / "example-cases.json").read_text())
    texts = [m["text"] for c in (cases["cases"] if isinstance(cases, dict) else cases)
             for m in c.get("messages", c.get("chat", [])) if isinstance(m, dict) and len(m.get("text", "")) > 12]
    assert texts and not any(t in out for t in texts), "no chat text in the log"


def test_a_restart_does_not_run_or_spend_again_but_shows_the_result_again(tmp_path):
    first = run(tmp_path, env())
    calls = []
    again = run(tmp_path, env(), runner=lambda *a, **k: calls.append(a))
    assert calls == [] and "already ran" in again and "Decided cases checked in full: " in again
    assert "Decided cases checked in full" in first
    new_label = run(tmp_path, env(JARVIS_COMPARE_RUN="second"))
    assert "MODEL COMPARISON 'second'" in new_label and "already ran" not in new_label


def test_a_run_that_was_cut_off_is_not_started_again(tmp_path):
    def dies(command, **kw):
        raise KeyboardInterrupt  # the container was stopped in the middle

    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, env(), runner=dies)
    calls = []
    again = run(tmp_path, env(), runner=lambda *a, **k: calls.append(a))
    assert calls == [] and "already ran" in again and "no result" in again


def test_every_model_gets_the_cap_and_the_judge(tmp_path):
    seen = []

    def fake(command, **kw):
        seen.append(command)
        if "jarvis.gemini_client" in command:
            return type("Done", (), {"returncode": 0, "stdout": "Worked", "stderr": ""})()
        return type("Done", (), {"returncode": 2, "stdout": "", "stderr": "Could not set up the model: no key"})()

    out = run(tmp_path, env(JARVIS_COMPARE_MODELS="anthropic, gemini:gemini-3.5-flash", JARVIS_COMPARE_MAX_USD="0.75"),
              runner=fake)
    evals = [c for c in seen if "jarvis.evals" in c]
    assert [c[c.index("--model") + 1] for c in evals] == ["anthropic", "gemini:gemini-3.5-flash"]
    assert all(c[c.index("--max-cost") + 1] == "0.75" and "--judge" in c for c in evals)
    assert any("jarvis.gemini_client" in c and "gemini-3.5-flash" in c for c in seen), "the Gemini key is checked first"
    assert out.count("did not run") == 2 and "Could not set up the model: no key" in out
    assert run(tmp_path / "x", env(JARVIS_COMPARE_MAX_USD="lots"), runner=fake).count("JARVIS_COMPARE_MAX_USD") == 1
    assert seen[-1] is evals[-1], "a cap that is not a number starts nothing"


def test_real_cases_are_off_unless_switched_on_and_come_from_the_sealed_file(tmp_path):
    pytest.importorskip("cryptography")
    root = tmp_path / "app"
    (root / "deploy").mkdir(parents=True)
    (root / "local" / "businesses").mkdir(parents=True)
    seen = []

    opened = []

    def fake(command, **kw):
        seen.append(command)
        if "--cases" in command and "compare" in command[command.index("--cases") + 1]:
            opened.append(json.loads(Path(command[command.index("--cases") + 1]).read_text())[0]["id"])
        return type("Done", (), {"returncode": 2, "stdout": "", "stderr": "stopped here"})()

    private = tmp_path / "real-cases.json"
    private.write_text(json.dumps([{"id": "W01", "chat": "RAHASIA pelanggan"}]))
    sealed, key = bundle.seal_file(private)
    assert b"RAHASIA" not in sealed
    (root / compare.SEALED_CASES).write_bytes(sealed)

    run(tmp_path, env(JARVIS_BUNDLE_KEY=key), runner=fake, root=root)          # switch off: invented cases
    assert "example-cases.json" in seen[-1][seen[-1].index("--cases") + 1]
    out = run(tmp_path, env(JARVIS_COMPARE_RUN="real", JARVIS_COMPARE_REAL_CASES="yes", JARVIS_BUNDLE_KEY=key),
              runner=fake, root=root)
    cases = Path(seen[-1][seen[-1].index("--cases") + 1])
    assert opened == ["W01"] and "REAL cases" in out and "RAHASIA" not in out
    assert not cases.exists(), "the opened cases are removed when the run ends"
    assert Path(seen[-1][seen[-1].index("--businesses") + 1]) == root / "local" / "businesses"
    assert str(tmp_path / "data") in str(cases), "unpacked into the data folder, not into the code"

    n = len(seen)
    out = run(tmp_path, env(JARVIS_COMPARE_RUN="nokey", JARVIS_COMPARE_REAL_CASES="yes", JARVIS_BUNDLE_KEY="wrong"),
              runner=fake, root=root)
    assert len(seen) == n and "could not be opened" in out
    (root / compare.SEALED_CASES).unlink()
    out = run(tmp_path, env(JARVIS_COMPARE_RUN="nofile", JARVIS_COMPARE_REAL_CASES="yes", JARVIS_BUNDLE_KEY=key),
              runner=fake, root=root)
    assert len(seen) == n and "no sealed cases file" in out


def test_the_comparison_never_stops_jarvis(tmp_path):
    def broken(command, **kw):
        raise OSError("cannot start a program")

    assert "did not finish (OSError)" in run(tmp_path, env(), runner=broken)


def test_titles_and_other_free_text_of_the_cases_never_reach_the_log(tmp_path):
    def fake(command, **kw):
        folder = Path(command[command.index("--out") + 1])
        folder.mkdir(parents=True)
        case = {"id": "W01 RAHASIA", "title": "RAHASIA nota pelanggan", "state": "passed\nRAHASIA", "usd": 0.01,
                "reply_text": "RAHASIA", "error": "RAHASIA"}
        summary = {"decided": {"passed": 1, "ran": 1, "percent": 100.0, "unjudged": 0},
                   "by_source": {"RAHASIA sumber": {"passed": 1, "ran": 1, "percent": 100}},
                   "undecided": [{"id": "W02", "title": "RAHASIA judul"}], "handler": {"wrong_ids": ["RAHASIA id"]},
                   "counts": {"passed": "RAHASIA"}, "error_ids": ["W03"]}
        (folder / "results.json").write_text(json.dumps({"cases": [case], "summary": summary,
                                                         "info": {"stopped_at_cap": ["W09"]}}))
        return type("Done", (), {"returncode": 0, "stdout": "RAHASIA", "stderr": "Traceback\nRAHASIA di sini"})()

    out = run(tmp_path, env(JARVIS_COMPARE_MODELS="anthropic"), runner=fake)
    assert "nota" not in out and "judul" not in out and "RAHASIA di sini" not in out, "titles, replies, errors"
    assert "\nRAHASIA" not in out, "an id or state is one safe word, it cannot break out into a line of its own"
    assert "W01_RAHASIA" in out and "1 of 1 passed (100%)" in out and "W09" in out and "W03" in out
    assert "Undecided cases in the file: 1" in out and "Cost of this run: $0.01" in out


def test_error_output_that_is_not_a_known_set_up_message_stays_out_of_the_log(tmp_path):
    def fake(command, **kw):
        return type("Done", (), {"returncode": 1, "stdout": "", "stderr": "Traceback (most recent call last):\n"
                                 "ValueError: RAHASIA isi chat"})()

    out = run(tmp_path, env(JARVIS_COMPARE_MODELS="anthropic"), runner=fake)
    assert "RAHASIA" not in out and "2 lines of error output, kept out of the log" in out


@pytest.mark.parametrize("cap", ["inf", "nan", "0", "-1", "1000"])
def test_a_cap_that_is_no_cap_starts_nothing_and_does_not_use_up_the_label(tmp_path, cap):
    calls = []
    out = run(tmp_path, env(JARVIS_COMPARE_MAX_USD=cap), runner=lambda *a, **k: calls.append(a))
    assert calls == [] and "JARVIS_COMPARE_MAX_USD" in out
    assert "starts" in run(tmp_path, env(JARVIS_COMPARE_MAX_USD="0.5"))


def test_odd_labels_and_model_names_cannot_point_outside_the_data_folder(tmp_path):
    (tmp_path / "keep.txt").write_text("x")
    seen = []

    def fake(command, **kw):
        seen.append(command)
        return type("Done", (), {"returncode": 2, "stdout": "", "stderr": ""})()

    run(tmp_path, env(JARVIS_COMPARE_RUN="..", JARVIS_COMPARE_MODELS="../.."), runner=fake)
    out_folder = Path(seen[-1][seen[-1].index("--out") + 1]).resolve()
    assert (tmp_path / "data" / "compare").resolve() in out_folder.parents and (tmp_path / "keep.txt").exists()
    assert "names the same model twice" in run(tmp_path, env(JARVIS_COMPARE_RUN="b", JARVIS_COMPARE_MODELS="a/b,a b"))


def test_the_child_program_gets_the_model_keys_and_none_of_jarvis_other_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("WAHA_API_KEY", "waha-secret")
    monkeypatch.setenv("JARVIS_BUNDLE_KEY", "bundle-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "claude-key")
    seen = []

    def fake(command, **kw):
        seen.append(kw)
        return type("Done", (), {"returncode": 2, "stdout": "", "stderr": ""})()

    run(tmp_path, env(JARVIS_COMPARE_MODELS="anthropic"), runner=fake)
    assert seen[0]["env"].get("ANTHROPIC_API_KEY") == "claude-key"
    assert "WAHA_API_KEY" not in seen[0]["env"] and "JARVIS_BUNDLE_KEY" not in seen[0]["env"]


def test_a_refusal_to_send_private_data_to_google_is_said_plainly(tmp_path):
    def fake(command, **kw):
        if "jarvis.gemini_client" in command:
            return type("Done", (), {"returncode": 0, "stdout": "Worked", "stderr": ""})()
        return type("Done", (), {"returncode": 2, "stdout": "", "stderr":
                                 "Refused: this would send private data to Google.\nReal chat ... more lines"})()

    out = run(tmp_path, env(JARVIS_COMPARE_MODELS="gemini:gemini-3.8-flash"), runner=fake)
    assert "did not run (exit 2): Refused: this would send private data to Google." in out


# --- on a server: the live program's own files must not get in the way ---------
def server_copy(tmp_path):
    """The code as it sits on the server: with the ids Jarvis learned for the
    real business in local/, and the real business folder under local/businesses."""
    import shutil
    app = tmp_path / "app"
    for name in ("jarvis", "prompts", "businesses", "evals/cases"):
        shutil.copytree(REPO / name, app / name, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(REPO / "settings.json", app / "settings.json")
    (app / "local").mkdir()
    (app / "local" / "ids.json").write_text(json.dumps({"cke": {
        "groups": {"Taktis": ["120363000000000001@g.us"]}, "jarvis": ["2@lid"], "members": {"Kevin": ["3@lid"]}}}))
    return app


def test_the_ids_the_live_jarvis_learned_do_not_stop_the_comparison(tmp_path):
    app = server_copy(tmp_path)
    out = run(tmp_path, env(), root=app)
    assert "RESULT for 15 cases" in out and "did not run" not in out, out
    assert (app / "local" / "ids.json").exists() and not list(app.glob("evals/runs/*")), "the live folder is untouched"


def test_real_cases_run_against_the_real_business_folder_without_the_learned_ids(tmp_path):
    pytest.importorskip("cryptography")
    import shutil
    app = server_copy(tmp_path)
    # the "real" business: the example one under another key, where the server keeps real ones
    real = app / "local" / "businesses" / "cke"
    shutil.copytree(REPO / "businesses" / "example-toko", real)
    data = json.loads((real / "business.json").read_text())
    data.update(key="cke", groups=[{"id": "sim:cke-taktis", "name": "Taktis"}])
    (real / "business.json").write_text(json.dumps(data))
    cases = json.loads((REPO / "evals" / "cases" / "example-cases.json").read_text())
    text = json.dumps(cases).replace("example-toko", "cke")
    private = tmp_path / "cases.json"
    private.write_text(text)
    sealed, key = bundle.seal_file(private)
    (app / "deploy").mkdir()
    (app / compare.SEALED_CASES).write_bytes(sealed)
    out = run(tmp_path, env(JARVIS_COMPARE_REAL_CASES="yes", JARVIS_BUNDLE_KEY=key), root=app)
    assert "RESULT for 15 cases" in out and "did not run" not in out, out


def test_a_set_up_message_about_the_businesses_is_shown_without_ids(tmp_path):
    def fake(command, **kw):
        return type("Done", (), {"returncode": 2, "stdout": "", "stderr":
                                 "Could not load the businesses: group id 120363000000000001@g.us is claimed by both a and b"})()

    out = run(tmp_path, env(JARVIS_COMPARE_MODELS="anthropic"), runner=fake)
    assert "Could not load the businesses: group id <id> is claimed by both a and b" in out and "120363" not in out


def test_a_gemini_key_check_that_fails_is_tried_again_and_then_the_model_is_skipped(tmp_path):
    seen = []

    def fake(command, **kw):
        seen.append(command)
        if "jarvis.gemini_client" in command:
            slow = "slow" in command[-1] or len([c for c in seen if "jarvis.gemini_client" in c and c[-1] == command[-1]]) < 2
            return type("Done", (), {"returncode": 1 if slow else 0, "stderr": "",
                                     "stdout": "Did NOT work: The read operation timed out" if slow else "Worked"})()
        return type("Done", (), {"returncode": 2, "stdout": "", "stderr": ""})()

    out = run(tmp_path, env(JARVIS_COMPARE_MODELS="gemini:gemini-ok,gemini:gemini-slow"), runner=fake)
    checks = [c[-1] for c in seen if "jarvis.gemini_client" in c]
    assert checks == ["gemini-ok"] * 2 + ["gemini-slow"] * 3, "one retry was enough for the first, three tries for the second"
    evals = [c[c.index("--model") + 1] for c in seen if "jarvis.evals" in c]
    assert evals == ["gemini:gemini-ok"], "a model whose key check keeps failing is not run (and not paid for)"
    assert "key check failed 3 times" in out and "try 2" in out


def test_a_model_that_hangs_does_not_cost_the_others_their_run(tmp_path):
    import subprocess
    ran = []

    def fake(command, **kw):
        if "gemini-hangs" in " ".join(command):
            raise subprocess.TimeoutExpired(command, 1)
        ran.append(command[command.index("--model") + 1] if "--model" in command else "check")
        return type("Done", (), {"returncode": 2, "stdout": "", "stderr": ""})()

    out = run(tmp_path, env(JARVIS_COMPARE_MODELS="gemini:gemini-hangs,anthropic"), runner=fake)
    assert ran == ["anthropic"] and "no answer within 5 minutes" in out and "is finished" in out


def test_what_a_killed_run_left_behind_is_cleared_at_the_next_start(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    stale = tmp_path / (compare.TEMP_PREFIX + "old")
    stale.mkdir()
    left = tmp_path / "data" / "compare" / "first" / "cases.json"
    left.parent.mkdir(parents=True)
    left.write_text("real cases, opened")
    (left.parent / "started.json").write_text("{}")
    out = run(tmp_path, env())
    assert "already ran" in out and not left.exists() and not stale.exists()


def test_phone_numbers_written_with_spaces_are_masked_too():
    assert compare._no_ids("member +62 812-3456-7890 and 120363000000000001@g.us") == "member <id> and <id>"


def test_a_broken_case_shows_what_kind_of_error_it_was_and_nothing_of_its_text(tmp_path):
    quota = ("ModelError: Gemini rate limit or quota reached: You exceeded your current quota. Quota exceeded for metric: "
             "generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 15, model: gemini-3.5-flash-lite. "
             "Please retry in 23.4s. RESOURCE_EXHAUSTED RAHASIA isi chat")
    assert compare.error_kind(quota) == ("rate limit or quota, HTTP 429, RESOURCE_EXHAUSTED, quota "
                                         "generativelanguage.googleapis.com/generate_content_free_tier_requests, retry in 23s")
    for hostile in ("x +6281234567890/per_day y", "https://host/secret/path/per_day/Budi_utang_5jt?x",
                    "Budi.bilang.rahasia.per_day.ini", "retry in 6281234567890s", "retry in " + "9" * 400 + "s"):
        assert compare.error_kind(hostile) == "other error", hostile
    import time
    started = time.time()
    compare.error_kind("per_day" + "a" * 300_000)
    assert time.time() - started < 1
    assert compare.error_kind("ModelError: Gemini API error 503: The model is currently experiencing high demand. "
                              "UNAVAILABLE") == "API error, HTTP 503, UNAVAILABLE"
    assert compare.error_kind("ModelError: connection to the Gemini API failed: The read operation timed out") == "timeout"
    assert compare.error_kind("ModelError: the Gemini API rejected the request: unknown name responseJsonSchema "
                              "INVALID_ARGUMENT") == "request rejected, INVALID_ARGUMENT"
    assert compare.error_kind("ValueError: RAHASIA pelanggan bilang ...") == "other error"

    def fake(command, **kw):
        folder = Path(command[command.index("--out") + 1])
        folder.mkdir(parents=True)
        cases = [{"id": "E05", "state": "error", "error": quota}, {"id": "E08", "state": "error", "error": quota},
                 {"id": "E09", "state": "error", "error": "ModelError: Gemini's reply is not valid JSON: RAHASIA"},
                 {"id": "E01", "state": "passed", "error": None}]
        (folder / "results.json").write_text(json.dumps({"cases": cases, "summary": {"error_ids": ["E05", "E08", "E09"]}}))
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    out = run(tmp_path, env(JARVIS_COMPARE_MODELS="anthropic"), runner=fake)
    assert "why broken: rate limit or quota, HTTP 429, RESOURCE_EXHAUSTED, quota generativelanguage" in out
    assert "retry in 23s: E05 E08" in out and "why broken: unusable reply: E09" in out
    assert "RAHASIA" not in out and "exceeded your current" not in out


def test_the_gemini_clients_own_error_labels_are_understood():
    text = ("ModelError: Gemini [rate_limit] HTTP 429 RESOURCE_EXHAUSTED "
            "quota=GenerateRequestsPerMinutePerProjectPerModel-FreeTier,Other.Quota_Id: RAHASIA retry in 40s")
    assert compare.error_kind(text) == ("rate limit or quota, HTTP 429, RESOURCE_EXHAUSTED, quota "
                                        "GenerateRequestsPerMinutePerProjectPerModel-FreeTier, retry in 40s")
    assert compare.error_kind("ModelError: Gemini [busy] HTTP 503 UNAVAILABLE: high demand") == "server busy, HTTP 503, UNAVAILABLE"
    assert compare.error_kind("ModelError: Gemini [timeout] no answer") == "timeout"
    assert compare.error_kind("ModelError: Gemini [http_404] HTTP 404 NOT_FOUND") == "http_404, HTTP 404, NOT_FOUND"
    assert compare.error_kind("x quota=+6281234567890,Budi_5 y") == "other error"


def free_tier_run(tmp_path, monkeypatch, key):
    monkeypatch.setenv("GEMINI_API_KEY", key)

    def fake(command, **kw):
        if "jarvis.gemini_client" in command:
            return type("Done", (), {"returncode": 0, "stdout": "Worked", "stderr": ""})()
        folder = Path(command[command.index("--out") + 1])
        folder.mkdir(parents=True)
        error = "ModelError: Gemini [rate_limit] HTTP 429 RESOURCE_EXHAUSTED quota=GenerateRequestsPerDay-FreeTier"
        (folder / "results.json").write_text(json.dumps({"cases": [{"id": "E01", "state": "error", "error": error}],
                                                         "summary": {}}))
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    return run(tmp_path, env(JARVIS_COMPARE_MODELS="gemini:gemini-3.5-flash-lite", GEMINI_API_KEY=key), runner=fake)


def test_a_key_seen_on_the_free_tier_never_gets_the_real_chats(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    out = free_tier_run(tmp_path, monkeypatch, "free-key")
    assert "THIS GEMINI KEY IS ON THE FREE TIER" in out
    assert "free-key" not in (tmp_path / "data" / "compare" / "free-tier-keys.json").read_text()
    calls = []
    real = dict(JARVIS_COMPARE_REAL_CASES="yes", JARVIS_GEMINI_PAID_KEY="yes", JARVIS_BUNDLE_KEY="k")
    out = run(tmp_path, env(JARVIS_COMPARE_RUN="real1", JARVIS_COMPARE_MODELS="anthropic,gemini:gemini-3.5-flash-lite",
                            GEMINI_API_KEY="free-key", **real), runner=lambda *a, **k: calls.append(a))
    assert calls == [] and "FREE tier" in out, "refused although the guard variable says yes"
    # the label was not used up, and another key (billing switched on) is not held back by the old finding
    monkeypatch.setenv("GEMINI_API_KEY", "paid-key")
    out = run(tmp_path, env(JARVIS_COMPARE_RUN="real1", JARVIS_COMPARE_MODELS="gemini:gemini-3.5-flash-lite",
                            GEMINI_API_KEY="paid-key", **real), runner=lambda *a, **k: calls.append(a))
    assert "FREE tier" not in out
    # showing the old result again after the key changed must not mark the new key
    again = run(tmp_path, env(JARVIS_COMPARE_MODELS="gemini:gemini-3.5-flash-lite", GEMINI_API_KEY="paid-key"))
    assert "already ran" in again
    assert not compare.known_free_tier(tmp_path / "data" / "compare", "paid-key")
    assert compare.known_free_tier(tmp_path / "data" / "compare", "free-key")


def test_the_pause_between_cases_is_passed_on(tmp_path):
    seen = []

    def fake(command, **kw):
        seen.append(command)
        return type("Done", (), {"returncode": 2, "stdout": "", "stderr": ""})()

    run(tmp_path, env(JARVIS_COMPARE_MODELS="anthropic", JARVIS_COMPARE_PAUSE="5"), runner=fake)
    assert seen[-1][seen[-1].index("--pause") + 1] == "5"
    run(tmp_path, env(JARVIS_COMPARE_RUN="b", JARVIS_COMPARE_MODELS="anthropic"), runner=fake)
    assert "--pause" not in seen[-1]
    n = len(seen)
    assert "JARVIS_COMPARE_PAUSE" in run(tmp_path, env(JARVIS_COMPARE_RUN="c", JARVIS_COMPARE_PAUSE="forever"), runner=fake)
    assert len(seen) == n


@pytest.mark.parametrize("text", [
    'Anthropic reply was not valid JSON: {"text": "quota=Ivan.Petrov-Main_Street,free_tier"}',
    "quota=AIzaSyDabcdefghijklmnopqrstuvwxyzABCDEF_-x",
    "Gemini [call_me_at_home] reply was",
    "Gemini [rate_limit] HTTP 429 quota=Ivan.Petrov-Main_Street",
])
def test_words_that_only_look_like_a_label_or_a_quota_are_not_printed(text):
    kind = compare.error_kind(text)
    for word in ("Ivan", "Petrov", "AIza", "call_me", "free_tier"):
        assert word not in kind


def test_a_claude_run_never_marks_the_gemini_key_and_a_damaged_note_is_harmless(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "paid-key")
    folder = tmp_path / "data" / "compare" / "x" / "anthropic"
    folder.mkdir(parents=True)
    error = "ModelError: Gemini [rate_limit] HTTP 429 quota=GenerateRequestsPerDay-FreeTier"
    (folder / "results.json").write_text(json.dumps({"cases": [{"id": "E01", "state": "error", "error": error}],
                                                     "summary": {}}))
    lines = []
    compare._show(folder, "anthropic", lines.append, fresh=True, key="paid-key")
    assert not any("FREE TIER" in line for line in lines)
    assert not compare.known_free_tier(tmp_path / "data" / "compare", "paid-key")
    note = tmp_path / "data" / "compare" / "free-tier-keys.json"
    for damaged in ('{"keys": 5}', '{"keys": [{"a": 1}]}', '{"keys": {"x": 5}}', "not json"):
        note.write_text(damaged)
        assert not compare.known_free_tier(note.parent, "paid-key")
        compare._remember_free_tier(note.parent, "free-key", "gemini:m")
        assert compare.known_free_tier(note.parent, "free-key")


def clean_run(tmp_path, label, cases=12, stderr="", broken=0, calls=2, **settings):
    def fake(command, **kw):
        if "jarvis.gemini_client" in command:
            return type("Done", (), {"returncode": 0, "stdout": "Worked", "stderr": ""})()
        folder = Path(command[command.index("--out") + 1])
        folder.mkdir(parents=True)
        rows = [{"id": f"E{n:02}", "state": "pass", "model_calls": calls} for n in range(cases)]
        for row in rows[:broken]:
            row.update(state="error", error="ModelError: Gemini [busy] HTTP 503 UNAVAILABLE")
        (folder / "results.json").write_text(json.dumps({"cases": rows, "summary": {}}))
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": stderr})()

    return run(tmp_path, env(JARVIS_COMPARE_RUN=label, GEMINI_API_KEY="free-key", **settings), runner=fake)


def test_the_free_tier_note_goes_only_after_a_run_the_free_tier_would_not_survive(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    lite, where = "gemini:gemini-3.5-flash-lite", tmp_path / "data" / "compare"
    free_tier_run(tmp_path, monkeypatch, "free-key")
    out = clean_run(tmp_path, "nobody said so", JARVIS_COMPARE_MODELS=lite)
    assert "note for this key stays" in out and compare.known_free_tier(where, "free-key")
    monkeypatch.setenv("JARVIS_GEMINI_BILLING_ON", "yes")
    waited = "Gemini: gemini-3.5-flash-lite answered HTTP 429; waiting 20 seconds, then trying again."
    for label, kw in (("paused", dict(JARVIS_COMPARE_MODELS=lite, JARVIS_COMPARE_PAUSE="5")),
                      ("few", dict(JARVIS_COMPARE_MODELS=lite, cases=5)),
                      ("broken", dict(JARVIS_COMPARE_MODELS=lite, broken=1)),
                      ("retried", dict(JARVIS_COMPARE_MODELS=lite, stderr=waited)),
                      ("no calls", dict(JARVIS_COMPARE_MODELS=lite, calls=0)),
                      ("other", dict(JARVIS_COMPARE_MODELS="gemini:gemini-3.8-flash"))):
        out = clean_run(tmp_path, label, **kw)
        assert compare.known_free_tier(where, "free-key"), label
        assert ("note for this key stays" in out) == (label != "other"), label
    out = clean_run(tmp_path, "clean", JARVIS_COMPARE_MODELS=lite)
    assert "taken off" in out and not compare.known_free_tier(where, "free-key")


def test_a_note_in_its_first_form_still_blocks_and_can_be_cleared(tmp_path, monkeypatch):
    where = tmp_path / "data" / "compare"
    where.mkdir(parents=True)
    (where / "free-tier-keys.json").write_text(json.dumps({"keys": [compare._key_mark("free-key")]}))
    assert compare.known_free_tier(where, "free-key")
    monkeypatch.setenv("GEMINI_API_KEY", "free-key")
    monkeypatch.setenv("JARVIS_GEMINI_BILLING_ON", "yes")
    out = clean_run(tmp_path, "clean", JARVIS_COMPARE_MODELS="gemini:gemini-3.8-flash")
    assert "taken off" in out and not compare.known_free_tier(where, "free-key")


# --- the trial of showing a specialist fewer earlier messages (window:...) --------
WINDOW = "window:8x3:E03+E04"


def window_result(**summary):
    arm = {"runs": 6, "correct": 5, "missed": 1, "extra": 0, "no_call": 0, "errors": 0, "avg_uncached_input": 1500.5,
           "avg_output": 80, "usd": 0.2}
    return {"plan": {"keep": 8, "rounds": 3}, "runs": [{"note": "RAHASIA"}], "summary": {
        "arms": {"base": arm, "keep": {**arm, "avg_uncached_input": 1000}}, "undecided": {}, "complete": True,
        "cases": [{"case": "E03 RAHASIA\nx", "decided": True, "base": {"runs": 3, "correct": 3, "missed": 0, "extra": 0},
                   "keep": {"runs": 3, "correct": 2, "missed": 1, "extra": 0}}],
        "criteria": {"nothing_lost": "FAIL", "no_more_extras": "PASS", "input_down": "RAHASIA kata"},
        "lost_cases": ["E03"], "planned_runs": 12, "finished_runs": 12, "stopped": None, "total_usd": 0.41, **summary}}


def window_child(seen, result=None, code=0):
    def fake(command, **kw):
        seen.append((command, kw))
        if result is not None:
            folder = Path(command[command.index("--out") + 1])
            folder.mkdir(parents=True)
            (folder / "results.json").write_text(json.dumps(result))
        return type("Done", (), {"returncode": code, "stdout": "RAHASIA keluar", "stderr": "RAHASIA salah"})()
    return fake


def test_a_window_value_runs_the_window_test_once_and_shows_its_numbers(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "claude-key")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    seen, settings = [], env(JARVIS_COMPARE_MODELS=WINDOW, JARVIS_COMPARE_MAX_USD="0.9")
    out = run(tmp_path, settings, runner=window_child(seen, window_result()))
    (command, kw), = seen
    value = lambda name: command[command.index(name) + 1]
    assert "jarvis.evals.window_test" in command and "jarvis.evals" not in command
    assert [value(n) for n in ("--keep", "--rounds", "--only", "--max-cost")] == ["8", "3", "E03,E04", "0.9"]
    assert value("--cases").endswith("example-cases.json") and Path(value("--out")).name == "window"
    assert kw["env"].get("ANTHROPIC_API_KEY") == "claude-key" and not [k for k in kw["env"] if "GEMINI" in k]
    assert kw["timeout"] and kw["preexec_fn"] is compare._give_way and kw["cwd"].endswith("app")
    assert "$0.41" in out and "FAIL" in out and "1500" in out and "E03" in out and "is finished" in out
    assert "RAHASIA k" not in out and "RAHASIA s" not in out and "\nx" not in out
    again = run(tmp_path, settings, runner=window_child(seen))
    assert len(seen) == 1 and "already ran" in again and "$0.41" in again


@pytest.mark.parametrize("value", [
    "window:", "window:8", "window:8x3", "window:8x3:", "window:x3:E03", "window:-1x3:E03", "window:8x0:E03",
    "window:8x6:E03", "window:8x3:E03+", "window:8x3:E03 E04", "window:8x3:../x", "window:8x3:E03+E99", "Window:8x3:E03",
    "window:8x3:E03,anthropic", "window:8x3:E03,window:4x3:E03", "window=8x3:E03"])
def test_a_window_value_that_is_not_right_starts_nothing_and_does_not_use_up_the_label(tmp_path, value):
    seen = []
    out = run(tmp_path, env(JARVIS_COMPARE_MODELS=value), runner=window_child(seen))
    assert seen == [] and out.count("not started") == 1 and len(out.splitlines()) == 1
    assert "already ran" not in run(tmp_path, env(JARVIS_COMPARE_MODELS=WINDOW), runner=window_child(seen)) and seen


def test_a_window_run_may_not_have_more_than_one_dollar(tmp_path):
    seen = []
    out = run(tmp_path, env(JARVIS_COMPARE_MODELS=WINDOW, JARVIS_COMPARE_MAX_USD="1.5"), runner=window_child(seen))
    assert seen == [] and "JARVIS_COMPARE_MAX_USD" in out and "starts" not in out


def test_a_window_run_that_gave_no_result_or_was_cut_off_says_so_without_its_output(tmp_path):
    import subprocess
    out = run(tmp_path, env(JARVIS_COMPARE_MODELS=WINDOW), runner=window_child([], code=2))
    assert "did not run (exit 2)" in out and "RAHASIA" not in out

    def hangs(command, **kw):
        window_child([], window_result(complete=False, stopped="cap", finished_runs=5))(command, **kw)
        raise subprocess.TimeoutExpired(command, 1)

    out = run(tmp_path, env(JARVIS_COMPARE_RUN="b", JARVIS_COMPARE_MODELS=WINDOW), runner=hangs)
    assert "was stopped after" in out and "5 of 12" in out and "COST CAP" in out


def test_the_real_child_program_starts_and_writes_its_result(tmp_path, monkeypatch):
    # a limit below the worst case of one call: the real program runs, and pays for nothing
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    out = run(tmp_path, env(JARVIS_COMPARE_MODELS=WINDOW, JARVIS_COMPARE_MAX_USD="0.01"))
    assert "COST CAP" in out and "0 of 12" in out and "$0.00" in out and "NOT KNOWN" in out
