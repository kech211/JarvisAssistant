"""A one-off model comparison on a server that has no terminal.

Switched on by settings, it runs the understanding test (`jarvis.evals`)
once per model and prints scores, cost and case ids to the log. Never chat
text: the full report stays in the data folder on the server.

  JARVIS_COMPARE_RUN         a label, for example "1". One label runs once:
                             a restart does not run or spend again. A new
                             label runs again.
  JARVIS_COMPARE_MODELS      what to compare, as `--model` values, comma
                             separated: anthropic,gemini:gemini-3.5-flash
                             Or, alone, window:8x3:W03+W08 = the test of
                             showing the Assistant only the newest 8 earlier
                             messages, 3 rounds, on those cases
                             (jarvis/evals/window_test.py; cap at most 1)
  JARVIS_COMPARE_MAX_USD     cap for EACH model's run, in dollars (default 1)
  JARVIS_COMPARE_PAUSE       seconds to wait between two cases (default 0);
                             5 helps a key that allows few requests a minute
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

import hashlib
import json
import math
import os
import shutil
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from jarvis.whatsapp import bundle
from jarvis.whatsapp.config import ConfigError

SEALED_CASES = "deploy/cases.sealed"
EXAMPLE_CASES = "evals/cases/example-cases.json"
HOURS = 3600


def _safe(name: Any, limit: int = 60) -> str:
    """A label, model name or case id as it may appear in a path or the log:
    letters, digits and - _ . only, short, and never a name made of dots."""
    safe = "".join(ch if ch.isalnum() or ch in "-._" else "_" for ch in str(name))[:limit]
    return safe if safe.strip(".") else "x"


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _rate(rate: Any) -> str:
    rate = rate if isinstance(rate, dict) else {}
    return f"{_num(rate.get('passed')):g} of {_num(rate.get('ran')):g} passed ({_num(rate.get('percent')):.0f}%)"


# The only set-up messages of the test that are passed on to the log. They
# are the program's own words about models and files, never chat.
SETUP_MESSAGES = ("Could not set up the model", "No test file", "The test file ", "Could not load the businesses",
                  "Refused: this would send private data to Google", "These ids are not in the test file")
# The live program's own files. The test must not see them: the ids Jarvis
# learned (local/ids.json) belong to the real business and make the test's
# own business folders fail to load.
NOT_FOR_THE_TEST = ("local", "data", "private", "deploy", "tests", ".git", "__pycache__", "runs")
CHECK_TRIES = 3
TEMP_PREFIX = "jarvis-compare-"
CHILD_ENV = ("PATH", "HOME", "LANG", "PYTHONUNBUFFERED", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
             "JARVIS_GEMINI_PAID_KEY", "SSL_CERT_FILE", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
             "REQUESTS_CA_BUNDLE")
MAX_CAP_USD = 20.0
# window:<keep>x<rounds>:<case id>+<case id>+...
WINDOW = re.compile(r"window:([0-9]{1,3})x([1-5]):([A-Za-z0-9_-]{1,30}(?:\+[A-Za-z0-9_-]{1,30})*)")
WINDOW_FOLDER = "window"
WINDOW_MAX_USD = 1.0


def run(root: Path | str, data_dir: Path | str, env: Mapping[str, str], out: Callable[[str], Any] = print,
        runner: Callable[..., Any] = subprocess.run, pause: Callable[[float], Any] = time.sleep) -> None:
    """Run the comparison named in `env`, once. Returns when it is done;
    call it from a thread of its own. Trouble is reported, never raised
    (only a stop of the whole program passes through)."""
    label = env.get("JARVIS_COMPARE_RUN", "").strip()
    models = [m.strip() for m in env.get("JARVIS_COMPARE_MODELS", "").split(",") if m.strip()]
    if not label or not models:
        return
    root, folder = Path(root), Path(data_dir) / "compare" / _safe(label)
    mark = folder / "started.json"
    label = _safe(label)
    cases, workdir = None, None
    # Left behind when the program was killed in the middle of an earlier run.
    (folder / "cases.json").unlink(missing_ok=True)
    for stale in Path(tempfile.gettempdir()).glob(TEMP_PREFIX + "*"):
        shutil.rmtree(stale, ignore_errors=True)
    try:
        if mark.exists():
            out(f"MODEL COMPARISON '{label}' already ran (started {_safe(_read(mark).get('at', 'earlier'))}): not run"
                " again, nothing spent. Set a new JARVIS_COMPARE_RUN to run another one. Its result:")
            shown = [_show_window(folder / WINDOW_FOLDER, out) if _is_window(model)
                     else _show(folder / _safe(model), model, out) for model in models]
            if not any(shown):
                out("  no result is on record (the run was cut off or did not get that far).")
            return
        window = WINDOW.fullmatch(models[0]) if len(models) == 1 else None
        if window is None and any(_is_window(m) for m in models):
            out("MODEL COMPARISON not started: a window test in JARVIS_COMPARE_MODELS stands alone and is written as"
                " window:<messages kept>x<rounds, 1 to 5>:<case id>+<case id>, for example window:8x3:W03+W08.")
            return
        if len({_safe(m) for m in models}) != len(models):
            out("MODEL COMPARISON not started: JARVIS_COMPARE_MODELS names the same model twice.")
            return
        try:
            cap = float(env.get("JARVIS_COMPARE_MAX_USD") or 1)
        except ValueError:
            cap = math.nan
        if not (math.isfinite(cap) and 0 < cap <= MAX_CAP_USD):
            out(f"MODEL COMPARISON not started: JARVIS_COMPARE_MAX_USD must be a number above 0 and at most"
                f" {MAX_CAP_USD:g}.")
            return
        if window and cap > WINDOW_MAX_USD:
            out(f"MODEL COMPARISON not started: for a window test JARVIS_COMPARE_MAX_USD must be at most"
                f" {WINDOW_MAX_USD:g}.")
            return
        try:
            wait = float(env.get("JARVIS_COMPARE_PAUSE") or 0)
        except ValueError:
            wait = math.nan
        if not (math.isfinite(wait) and 0 <= wait <= 30):
            out("MODEL COMPARISON not started: JARVIS_COMPARE_PAUSE must be a number of seconds from 0 to 30.")
            return
        real = env.get("JARVIS_COMPARE_REAL_CASES", "").strip().lower() == "yes"
        if real and any(m.startswith("gemini:") for m in models) \
                and any(known_free_tier(folder.parent, k)
                        for k in (env.get("GEMINI_API_KEY", ""), os.environ.get("GEMINI_API_KEY", ""))):
            out("MODEL COMPARISON not started: an earlier run showed that this Gemini key is on the FREE tier, and"
                " real chats must not be sent with a free-tier key. Use a new key from a billed project; or switch billing on for this key,"
                " set JARVIS_GEMINI_BILLING_ON=yes and run the invented cases once more with the same models and no"
                " pause; or run the real chats with Claude only.")
            return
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
            businesses = root / "local" / "businesses"
            if not businesses.is_dir():
                out("MODEL COMPARISON not started: the real business folders are not on this server yet.")
                return
            folder.mkdir(parents=True, exist_ok=True)
            cases = folder / "cases.json"
            with os.fdopen(os.open(cases, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
                handle.write(data)  # readable by this program only, and removed when the run ends
        # The test runs in a clean copy of the code, without the live program's local/ and data/.
        workdir = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
        code = workdir / "app"
        shutil.copytree(root, code, ignore=lambda folder, names: [n for n in names if n in NOT_FOR_THE_TEST])
        if real:
            cases_file = cases
        else:
            cases_file, businesses = code / EXAMPLE_CASES, code / "businesses"
        if window and not set(window[3].split("+")) <= _case_ids(cases_file):
            out("MODEL COMPARISON not started: the window test names a case id that is not in the cases file.")
            return
        # The mark comes BEFORE the first paid call: whatever happens next, a restart never pays twice.
        folder.mkdir(parents=True, exist_ok=True)
        mark.write_text(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "models": models}))
        out(f"MODEL COMPARISON '{label}' starts: {', '.join(models)}; "
            + ("REAL cases and the real business folders" if real else "the invented example cases")
            + f"; cap ${cap:.2f} for each model. Jarvis keeps running meanwhile.")
        if window:
            _one_window(code, folder / WINDOW_FOLDER, window, cases_file, businesses, cap, out, runner)
        for model in models if not window else ():
            _one(code, folder / _safe(model), model, cases_file, businesses, cap, out, runner, pause, wait)
        out(f"MODEL COMPARISON '{label}' is finished.")
    except Exception as err:  # the comparison must never stop Jarvis
        out(f"MODEL COMPARISON '{label}' did not finish ({type(err).__name__}).")
    finally:
        if cases is not None:
            cases.unlink(missing_ok=True)
        if workdir is not None:
            shutil.rmtree(workdir, ignore_errors=True)


def _is_window(model: str) -> bool:
    return model.lower().startswith("window")


def _case_ids(cases_file: Path) -> set[str]:
    return {str(case.get("id")) for case in _read(cases_file).get("cases") or [] if isinstance(case, dict)}


def _child(code: Path) -> dict[str, Any]:
    """How a child program is started: it gets the model keys and nothing else
    of Jarvis's settings, and gives way to Jarvis on the CPU."""
    return {"env": {k: v for k, v in os.environ.items() if k in CHILD_ENV}, "cwd": str(code),
            "capture_output": True, "text": True, "preexec_fn": _give_way}


def _one_window(code: Path, folder: Path, window: re.Match[str], cases: Path, businesses: Path, cap: float,
                out: Callable[[str], Any], runner: Callable[..., Any]) -> None:
    shutil.rmtree(folder, ignore_errors=True)
    child = _child(code)
    child["env"] = {k: v for k, v in child["env"].items() if "GEMINI" not in k}  # this test only uses Claude
    keep, rounds, ids = window.groups()
    try:
        done = runner([sys.executable, "-m", "jarvis.evals.window_test", "--cases", str(cases), "--businesses",
                       str(businesses), "--keep", keep, "--rounds", rounds, "--only", ids.replace("+", ","),
                       "--max-cost", f"{cap:g}", "--out", str(folder)], timeout=6 * HOURS, **child)
        ended = f"exit {_safe(done.returncode)}"
    except subprocess.TimeoutExpired:
        ended = "too slow"
        out(f"  [{WINDOW_FOLDER}] was stopped after {6 * HOURS // 3600} hours without finishing.")
    if not _show_window(folder, out):
        out(f"  [{WINDOW_FOLDER}] did not run ({ended}); its error output is kept out of the log.")


def _one(code: Path, folder: Path, model: str, cases: Path, businesses: Path, cap: float,
         out: Callable[[str], Any], runner: Callable[..., Any], pause: Callable[[float], Any] = time.sleep,
         wait: float = 0) -> None:
    shutil.rmtree(folder, ignore_errors=True)
    python = [sys.executable, "-m"]
    child = _child(code)
    if model.startswith("gemini:"):
        # One tiny request first: a wrong key or model shows as one clear line instead of a row of
        # broken cases. A first request can be slow, so it is tried again before giving up.
        for attempt in range(1, CHECK_TRIES + 1):
            try:
                check = runner([*python, "jarvis.gemini_client", "--check", model[len("gemini:"):]], timeout=300,
                               **child)
            except subprocess.TimeoutExpired:
                out(f"  [{_safe(model)}] key check, try {attempt}: no answer within 5 minutes")
                check = None
            for line in ((check.stdout if check else "") or "").strip().splitlines()[:6]:
                out(f"  [{_safe(model)}] key check, try {attempt}: {_no_ids(line)[:300]}")
            if check is not None and check.returncode == 0:
                break
            if attempt < CHECK_TRIES:
                pause(10 * attempt)
        else:
            out(f"  [{_safe(model)}] did not run: the key check failed {CHECK_TRIES} times, so no case was sent"
                " and nothing was spent on it.")
            return
    try:
        done = runner([*python, "jarvis.evals", "--model", model, "--cases", str(cases), "--businesses", str(businesses),
                       "--out", str(folder), "--judge", "--max-cost", f"{cap:g}",
                       *(["--pause", f"{wait:g}"] if wait else [])],
                      timeout=6 * HOURS, **child)
    except subprocess.TimeoutExpired:
        # One model that hangs must not cost the others their run.
        out(f"  [{_safe(model)}] was stopped after {6 * HOURS // 3600} hours without finishing.")
        return
    # the child takes the key from this process's environment, so that is the key a free-tier finding is about
    key = os.environ.get("GEMINI_API_KEY", "")
    shown = _show(folder, model, out, fresh=True, key=key)
    if shown and model.startswith("gemini:"):
        _forget_free_tier(folder, model, key, wait, done.stderr or "", out)
    if not shown:
        # It stopped before any case ran (no key, a refusal to send real data to Google, a bad model id).
        # That message is the program's own words about its set-up, never chat.
        lines = (done.stderr or "").strip().splitlines()
        own = [_no_ids(line.strip())[:300] for line in lines if line.strip().startswith(SETUP_MESSAGES)]
        out(f"  [{_safe(model)}] did not run (exit {_safe(done.returncode)}): "
            + (" ".join(own[:2]) if own else f"{len(lines)} lines of error output, kept out of the log"))


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _no_ids(text: str) -> str:
    """A log line never shows a WhatsApp id or a phone number."""
    return re.sub(r"\+?\d[\d \-]{3,}\d[\w@.\-]*", "<id>", text)


# What went wrong in a broken case, by fixed phrases of the model clients'
# own error texts. Only these labels, an HTTP status, Google's status word,
# the name of a quota and a waiting time are ever taken from an error text:
# the rest of it could quote a prompt and stays on the server.
ERROR_KINDS = (
    ("rate limit", "rate limit or quota"), ("api key is missing or was refused", "key missing or refused"),
    ("is anthropic_api_key set", "key missing or refused"), ("rejected the request", "request rejected"),
    ("timed out", "timeout"), ("connection to", "connection failed"), ("blocked the prompt", "prompt blocked"),
    ("output limit", "output limit reached"), ("stop_reason", "stopped early"), ("not valid json", "unusable reply"),
    ("not a json object", "unusable reply"), ("no text", "unusable reply"), ("no candidates", "unusable reply"),
    ("unexpected shape", "unusable reply"), ("api error", "API error"), ("has no model for role", "no model set"),
    ("did not get to decide", "Jarvis did not decide"))
GEMINI_KINDS = {"rate_limit": "rate limit or quota", "busy": "server busy", "key": "key missing or refused",
                "rejected": "request rejected", "blocked": "prompt blocked", "no_text": "unusable reply",
                "bad_json": "unusable reply", "shape": "unusable reply", "output_limit": "output limit reached",
                "connection": "connection failed", "timeout": "timeout"}
QUOTA_ID = re.compile(r"Per(Minute|Day|Model|Project|User)|FreeTier|free_tier|PaidTier|Requests|Tokens")
CLEAN_RUN_CASES = 10
ANY_MODEL = "*"
FREE_TIER = re.compile(r"free_?tier", re.IGNORECASE)
GOOGLE_STATUS = ("RESOURCE_EXHAUSTED", "UNAVAILABLE", "DEADLINE_EXCEEDED", "INVALID_ARGUMENT", "PERMISSION_DENIED",
                 "NOT_FOUND", "FAILED_PRECONDITION", "INTERNAL", "UNAUTHENTICATED")


def error_kind(text: Any) -> str:
    """One safe label for an error text, for example
    "rate limit or quota, HTTP 429, RESOURCE_EXHAUSTED, quota ...free_tier..., retry in 23s"."""
    text = str(text or "")[:4000]  # an error text can be long; the patterns below must stay cheap
    low = text.lower()
    labelled = re.search(r"Gemini \[([a-z_]{1,20}|http_\d{3})\]", text)  # the Gemini client's own label
    kind = labelled.group(1) if labelled else ""
    labelled = kind in GEMINI_KINDS or kind.startswith("http_")  # any other word in the brackets is not a label
    parts = [GEMINI_KINDS.get(kind, kind) if labelled
             else next((label for phrase, label in ERROR_KINDS if phrase in low), "other error")]
    status = re.search(r"(?:HTTP|API error)\s+(\d{3})\b", text)
    if status:
        parts.append(f"HTTP {status.group(1)}")
    elif "gemini rate limit or quota reached" in low:
        parts.append("HTTP 429")  # the only status that text is raised for
    parts += [word for word in GOOGLE_STATUS if re.search(rf"\b{word}\b", text)][:1]
    # Only names shaped like Google's quota names: letters and underscores, with
    # or without the "<service>.googleapis.com/" in front. Anything else that
    # happens to contain such a word (a sentence, a link, a number) is left out.
    quotas = sorted({q.strip(".,") for q in re.findall(r"[\w./-]{1,160}", text)
                     if re.search(r"free_tier|PerMinute|PerDay|per_minute|per_day", q)
                     and re.fullmatch(r"(?:[a-z0-9.-]+\.googleapis\.com/)?[A-Za-z_]{13,80}", q.strip(".,"))})
    # "quota=<quotaId>,..." as the Gemini client writes it, and only names shaped like Google's quota ids
    named = re.search(r"\bquota=([\w.,\-]{1,400})", text) if labelled else None
    quotas += [q for q in (named.group(1).split(",") if named else [])
               if re.fullmatch(r"[A-Za-z][A-Za-z_.\-]{1,100}", q) and QUOTA_ID.search(q) and q not in quotas]
    if quotas:
        parts.append("quota " + " ".join(quotas[:3]))
    wait = re.search(r"retry in (\d{1,5}(?:\.\d{1,9})?)\s*s\b", low)
    if wait:
        parts.append(f"retry in {float(wait.group(1)):.0f}s")
    return ", ".join(parts)


def _key_mark(key: str) -> str:
    """A short fingerprint of a key, to recognise it again without keeping it."""
    return hashlib.sha256(key.strip().encode()).hexdigest()[:16]


def _free_tier_file(compare_dir: Path) -> Path:
    return compare_dir / "free-tier-keys.json"


def _free_tier_marks(compare_dir: Path) -> dict[str, list[str]]:
    """Key fingerprint -> the models whose run showed the free tier."""
    keys = _read(_free_tier_file(compare_dir)).get("keys")
    if isinstance(keys, list):  # the first form of this note had no models: any model
        return {k: [ANY_MODEL] for k in keys if isinstance(k, str)}
    return {k: [m for m in v if isinstance(m, str)] for k, v in keys.items()
            if isinstance(k, str) and isinstance(v, list)} if isinstance(keys, dict) else {}


def _save_marks(compare_dir: Path, marks: dict[str, list[str]]) -> bool:
    try:  # written beside and swapped in: a half-written note would read as "no note"
        beside = _free_tier_file(compare_dir).with_suffix(".new")
        beside.write_text(json.dumps({"keys": {k: v for k, v in marks.items() if v}}))
        os.replace(beside, _free_tier_file(compare_dir))
        return True
    except OSError:
        return False  # the run goes on


def _remember_free_tier(compare_dir: Path, key: str, model: str) -> None:
    if key.strip():
        marks = _free_tier_marks(compare_dir)
        marks[_key_mark(key)] = sorted({*marks.get(_key_mark(key), []), model})
        _save_marks(compare_dir, marks)


def known_free_tier(compare_dir: Path, key: str) -> bool:
    """Did an earlier run show that this very key is on Google's free tier,
    with no clean run of the same model since?"""
    return bool(key.strip()) and bool(_free_tier_marks(compare_dir).get(_key_mark(key)))


def _forget_free_tier(folder: Path, model: str, key: str, wait: float, stderr: str, out: Callable[[str], Any]) -> None:
    """Take the free-tier note off a key after billing was switched on for
    it. A run without a 429 does not prove billing (a slow run stays under
    the free limits), so two things are needed together: a person says so
    after the note was made (JARVIS_GEMINI_BILLING_ON=yes), and a run of the
    same model does not contradict it: no pause between the cases, at least
    CLEAN_RUN_CASES cases that each called the model, none broken, and not
    one 429 from Google, also none that a retry got past."""
    marks, mark, tag = _free_tier_marks(folder.parent.parent), _key_mark(key), f"  [{_safe(model)}]"
    noted = [m for m in marks.get(mark, []) if m in (model, ANY_MODEL)]
    if not key.strip() or not noted:
        return
    result = _read(folder / "results.json")
    cases = result.get("cases") if isinstance(result.get("cases"), list) else []
    info = result.get("info") if isinstance(result.get("info"), dict) else {}
    called = [c for c in cases if isinstance(c, dict) and _num(c.get("model_calls")) >= 1]
    clean = (wait == 0 and len(called) >= CLEAN_RUN_CASES and not info.get("stopped_at_cap")
             and all(isinstance(c, dict) and not c.get("error") and c.get("state") != "error" for c in cases)
             and "HTTP 429" not in stderr and "rate_limit" not in stderr)
    said = os.environ.get("JARVIS_GEMINI_BILLING_ON", "").strip().lower() == "yes"
    if not (clean and said):
        out(f"{tag} The free-tier note for this key stays. It goes only when JARVIS_GEMINI_BILLING_ON=yes is set"
            f" (billing was switched on after the note) and a run of this model has no pause, {CLEAN_RUN_CASES} or"
            " more cases, none broken and no HTTP 429 at all.")
        return
    marks[mark] = [m for m in marks[mark] if m not in noted]
    if not _save_marks(folder.parent.parent, marks):
        out(f"{tag} The free-tier note could not be changed on disk, so it stays.")
        return
    out(f"{tag} Billing is confirmed by setting and this run had no rate-limit answer at all, so the free-tier note"
        " for this key and model is taken off." + ("" if not marks[mark] else " Other models still carry it: "
                                                    + " ".join(_safe(m) for m in marks[mark])))


def _give_way() -> None:
    os.nice(10)


def _ids(values: Any) -> str:
    return " ".join(_safe(v) for v in values) if isinstance(values, list) and values else "none"


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _show_window(folder: Path, out: Callable[[str], Any]) -> bool:
    result = _read(folder / "results.json")
    if not _dict(result.get("summary")):
        return False
    for line in window_lines(result):
        out(f"  [{WINDOW_FOLDER}] {line}")
    return True


def window_lines(result: dict) -> list[str]:
    """The result of a window test in a few lines: numbers, case ids and
    fixed words only, whatever is in the file."""
    s, plan = _dict(result.get("summary")), _dict(result.get("plan"))
    keep = f"newest {_num(plan.get('keep')):g}"
    lines = [f"RESULT: {_num(s.get('finished_runs')):g} of {_num(s.get('planned_runs')):g} runs done"
             f" ({_num(plan.get('rounds')):g} rounds; today's prompt against the {keep} earlier messages)"]
    stopped = {"cap": "STOPPED AT THE COST CAP", "uncountable": "STOPPED: the cost of a reply could not be counted",
               "errors": "STOPPED: three calls in a row failed"}.get(str(s.get("stopped")))
    lines += [stopped] if stopped else []

    def counts(arm: Any) -> str:
        arm = _dict(arm)
        return (f"{_num(arm.get('correct')):g} of {_num(arm.get('runs')):g} correct, missed {_num(arm.get('missed')):g},"
                f" extra {_num(arm.get('extra')):g}")

    for group, title in (("arms", ""), ("undecided", "undecided cases, ")):
        for name, words in (("base", "today"), ("keep", keep)):
            arm = _dict(_dict(s.get(group)).get(name))
            if group == "undecided" and not _num(arm.get("runs")):
                continue
            lines.append(f"{title}{words}: {counts(arm)}, broken {_num(arm.get('errors')):g}, without a model call"
                         f" {_num(arm.get('no_call')):g}; per call {_num(arm.get('avg_uncached_input')):.1f} uncached tokens"
                         f" in, {_num(arm.get('avg_output')):.1f} out; ${_num(arm.get('usd')):.4f}")
    for case in s.get("cases") if isinstance(s.get("cases"), list) else []:
        case = _dict(case)
        lines.append(f"{_safe(case.get('case'))}{'' if case.get('decided') else ' (undecided)'}:"
                     f" today {counts(case.get('base'))} | {keep}: {counts(case.get('keep'))}")
    errors: dict[str, int] = {}
    for run_ in result.get("runs") if isinstance(result.get("runs"), list) else []:
        if _dict(run_).get("error"):
            errors[_safe(run_["error"])] = errors.get(_safe(run_["error"]), 0) + 1
    if errors:
        lines.append("Broken runs by kind: " + ", ".join(f"{kind} {n}" for kind, n in sorted(errors.items())))
    verdict = lambda name: next((v for v in ("PASS", "FAIL") if _dict(s.get("criteria")).get(name) == v), "NOT KNOWN")
    lines += [f"1. No action that today's prompt catches is missed: {verdict('nothing_lost')}"
              f" (cases: {_ids(s.get('lost_cases'))})",
              f"2. No more extra actions than today: {verdict('no_more_extras')}",
              f"3. At least 15% fewer uncached input tokens: {verdict('input_down')}",
              f"4. Every planned run finished: {'PASS' if s.get('complete') is True else 'FAIL'}",
              f"Cost of this run: ${_num(s.get('total_usd')):.4f} (estimate from the prices in settings.json)"]
    return lines


def _show(folder: Path, model: str, out: Callable[[str], Any], fresh: bool = False, key: str = "") -> bool:
    """Print one model's result from its results.json. Only numbers and
    case ids are taken from it: titles, replies and every other free text
    of the (possibly private) cases stay on the server."""
    result, tag = _read(folder / "results.json"), f"  [{_safe(model)}]"
    cases, s = result.get("cases"), result.get("summary")
    if not isinstance(cases, list) or not cases or not isinstance(s, dict):
        return False
    get = lambda name: s.get(name) if isinstance(s.get(name), dict) else {}
    info = result.get("info") if isinstance(result.get("info"), dict) else {}
    out(f"{tag} RESULT for {len(cases)} cases")
    if info.get("stopped_at_cap"):
        out(f"{tag} STOPPED AT THE COST CAP: not run: {_ids(info['stopped_at_cap'])}")
    out(f"{tag} Decided cases checked in full: {_rate(get('decided'))}")
    out(f"{tag} Fixed checks only (the weaker number): {_rate(get('decided_fixed_checks_only'))}")
    for group in ("by_outcome", "by_source", "by_split"):
        for name, rate in get(group).items():
            out(f"{tag}   {group[3:]} {_safe(name)}: {_rate(rate)}")
    handler, counts, meaning, use = get("handler"), get("counts"), get("meaning_checks"), get("model_use")
    out(f"{tag} Right specialist picked: {_num(handler.get('right')):g} of {_num(handler.get('checked')):g}"
        f" (wrong: {_ids(handler.get('wrong_ids'))})")
    out(f"{tag} Counts: " + ", ".join(f"{_safe(k)} {_num(v):g}" for k, v in counts.items()))
    out(f"{tag} Replies judged by meaning: " + ", ".join(f"{_safe(k)} {_num(v):g}" for k, v in meaning.items())
        + f"; judged as missing the point: {_ids(s.get('failed_on_meaning_ids'))}")
    out(f"{tag} Broke while running: {_ids(s.get('error_ids'))}. Undecided cases in the file:"
        f" {len(s.get('undecided') or [])}")
    out(f"{tag} Model use: {_num(use.get('calls')):g} calls for {_num(use.get('messages')):g} messages,"
        f" {_num(use.get('input_tokens')):,.0f} tokens in, {_num(use.get('output_tokens')):,.0f} out")
    by_state: dict[str, list[str]] = {}
    for case in cases:
        case = case if isinstance(case, dict) else {}
        by_state.setdefault(_safe(case.get("state")), []).append(_safe(case.get("id")))
    for state, ids in sorted(by_state.items()):
        out(f"{tag} {state}: {' '.join(ids)} ")
    kinds: dict[str, list[str]] = {}
    for case in cases:
        if isinstance(case, dict) and case.get("error"):
            kinds.setdefault(error_kind(case["error"]), []).append(_safe(case.get("id")))
    for kind, ids in sorted(kinds.items()):
        out(f"{tag} why broken: {kind}: {' '.join(ids)}")
    if model.startswith("gemini:") and any("HTTP 429" in kind and FREE_TIER.search(kind) for kind in kinds):
        out(f"{tag} THIS GEMINI KEY IS ON THE FREE TIER (the quota's name says so). Real chats must not be sent"
            " with it: Google may use free-tier data. Switch billing on for the key's project first.")
        if fresh:  # a result shown again later may be from another key
            _remember_free_tier(folder.parent.parent, key, model)
    usd = sum(_num(case.get("usd")) for case in cases if isinstance(case, dict))
    unpriced = sorted({_safe(m) for case in cases if isinstance(case, dict) for m in (case.get("unpriced_models") or [])})
    out(f"{tag} Cost of this run: ${usd:.2f} (estimate from the prices in settings.json)"
        + (f"; NOT priced: {', '.join(unpriced)}" if unpriced else ""))
    return True
