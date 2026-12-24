"""A one-off model comparison on a server that has no terminal.

Switched on by settings, it runs the understanding test (`jarvis.evals`)
once per model and prints scores, cost and case ids to the log. Never chat
text: the full report stays in the data folder on the server.

  JARVIS_COMPARE_RUN         a label, for example "1". One label runs once:
                             a restart does not run or spend again. A new
                             label runs again.
  JARVIS_COMPARE_MODELS      what to compare, as `--model` values, comma
                             separated: anthropic,gemini:gemini-3.5-flash
  JARVIS_COMPARE_MAX_USD     cap for EACH model's run, in dollars (default 1)
  JARVIS_COMPARE_REAL_CASES  "yes" = the real cases from the sealed file
                             deploy/cases.sealed (opened with
                             JARVIS_BUNDLE_KEY) and the real business
                             folders. Anything else = this repository's
                             invented cases and invented business.

Real data only goes to Google when JARVIS_GEMINI_PAID_KEY is "yes" as well;
the test itself refuses otherwise. What a run spends is NOT part of
Jarvis's own spending cap: the cap here is its only limit.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from jarvis.whatsapp import bundle
from jarvis.whatsapp.config import ConfigError

SEALED_CASES = "deploy/cases.sealed"
EXAMPLE_CASES = "evals/cases/example-cases.json"
HOURS = 3600


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-._" else "_" for ch in name)[:60] or "x"


def run(root: Path | str, data_dir: Path | str, env: Mapping[str, str], out: Callable[[str], Any] = print,
        runner: Callable[..., Any] = subprocess.run) -> None:
    """Run the comparison named in `env`, once. Returns when it is done;
    call it from a thread of its own. Trouble is reported, never raised
    (only a stop of the whole program passes through)."""
    label = env.get("JARVIS_COMPARE_RUN", "").strip()
    models = [m.strip() for m in env.get("JARVIS_COMPARE_MODELS", "").split(",") if m.strip()]
    if not label or not models:
        return
    root, folder = Path(root), Path(data_dir) / "compare" / _safe(label)
    mark = folder / "started.json"
    if mark.exists():
        out(f"MODEL COMPARISON '{label}' already ran (started {_read(mark).get('at', 'earlier')}): not run again,"
            " nothing spent. Set a new JARVIS_COMPARE_RUN to run another one. Its result:")
        shown = [_show(folder / _safe(model), model, out) for model in models]
        if not any(shown):
            out("  no result is on record (the run was cut off or did not get that far).")
        return
    try:
        try:
            cap = float(env.get("JARVIS_COMPARE_MAX_USD") or 1)
        except ValueError:
            out("MODEL COMPARISON not started: JARVIS_COMPARE_MAX_USD must be a number.")
            return
        real = env.get("JARVIS_COMPARE_REAL_CASES", "").strip().lower() == "yes"
        if real:
            sealed = root / SEALED_CASES
            if not sealed.is_file():
                out(f"MODEL COMPARISON not started: real cases were asked for, but this version has no sealed cases"
                    f" file ({SEALED_CASES}).")
                return
            try:
                data = bundle.open_file(sealed, env.get("JARVIS_BUNDLE_KEY", ""))
            except ConfigError:
                out("MODEL COMPARISON not started: the sealed cases file could not be opened with JARVIS_BUNDLE_KEY.")
                return
            folder.mkdir(parents=True, exist_ok=True)
            cases = folder / "cases.json"
            cases.write_bytes(data)
            businesses = root / "local" / "businesses"
        else:
            cases, businesses = root / EXAMPLE_CASES, root / "businesses"
        # The mark comes BEFORE the first paid call: whatever happens next, a restart never pays twice.
        folder.mkdir(parents=True, exist_ok=True)
        mark.write_text(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "models": models}))
        out(f"MODEL COMPARISON '{label}' starts: {', '.join(models)}; "
            + ("REAL cases and the real business folders" if real else "the invented example cases")
            + f"; cap ${cap:.2f} for each model. Jarvis keeps running meanwhile.")
        for model in models:
            _one(root, folder / _safe(model), model, cases, businesses, cap, out, runner)
        out(f"MODEL COMPARISON '{label}' is finished.")
    except Exception as err:  # the comparison must never stop Jarvis
        out(f"MODEL COMPARISON '{label}' did not finish ({type(err).__name__}).")


def _one(root: Path, folder: Path, model: str, cases: Path, businesses: Path, cap: float,
         out: Callable[[str], Any], runner: Callable[..., Any]) -> None:
    shutil.rmtree(folder, ignore_errors=True)
    python = [sys.executable, "-m"]
    if model.startswith("gemini:"):
        # One tiny request first: a wrong key shows as one clear line instead of a row of broken cases.
        check = runner([*python, "jarvis.gemini_client", "--check", model[len("gemini:"):]], cwd=str(root),
                       capture_output=True, text=True, timeout=300)
        for line in (check.stdout or "").strip().splitlines()[:6]:
            out(f"  [{model}] key check: {line}")
    done = runner([*python, "jarvis.evals", "--model", model, "--cases", str(cases), "--businesses", str(businesses),
                   "--out", str(folder), "--judge", "--max-cost", f"{cap:g}"],
                  cwd=str(root), capture_output=True, text=True, timeout=6 * HOURS)
    if not _show(folder, model, out):
        # It stopped before any case ran (no key, a refusal to send real data to Google, a bad model id).
        # That message is the program's own words about its set-up, never chat.
        why = " ".join((done.stderr or "").strip().splitlines()[-3:])[:600]
        out(f"  [{model}] did not run (exit {done.returncode}): {why}")


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _show(folder: Path, model: str, out: Callable[[str], Any]) -> bool:
    """Print one model's result from its results.json: numbers and case ids only."""
    result = _read(folder / "results.json")
    if not result.get("cases"):
        return False
    from jarvis.evals import report

    out(f"  [{model}] RESULT")
    for line in report.summary_text(result["summary"], result.get("info")).splitlines():
        out(f"  [{model}] {line}")
    by_state: dict[str, list[str]] = {}
    for case in result["cases"]:
        by_state.setdefault(str(case.get("state")), []).append(str(case.get("id")))
    for state, ids in sorted(by_state.items()):
        out(f"  [{model}] {state}: {' '.join(ids)} ")
    usd = sum(float(case.get("usd") or 0) for case in result["cases"])
    unpriced = sorted({m for case in result["cases"] for m in (case.get("unpriced_models") or [])})
    out(f"  [{model}] Cost of this run: ${usd:.2f} (estimate from the prices in settings.json)"
        + (f"; NOT priced: {', '.join(unpriced)}" if unpriced else ""))
    return True
