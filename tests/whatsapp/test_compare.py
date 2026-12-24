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
    compare.run(root, tmp_path / "data", settings, out=lines.append, **({"runner": runner} if runner else {}))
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

    def fake(command, **kw):
        seen.append(command)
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
    assert json.loads(cases.read_text())[0]["id"] == "W01" and "REAL cases" in out and "RAHASIA" not in out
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
