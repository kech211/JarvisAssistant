"""Runs the understanding test: every case through Jarvis, then the grader.

    python -m jarvis.evals --model replay:evals/replies
    python -m jarvis.evals --cases evals/cases/example-cases.json --businesses businesses
    python -m jarvis.evals --model scripted-quiet          (smoke baseline)
    python -m jarvis.evals --model anthropic --judge
    python -m jarvis.evals --model gemini:<model id> --judge --max-cost 2
                           --cases evals/cases/example-cases.json --businesses businesses
                           (Jarvis on a Gemini model, the judge stays as in
                            settings.json; stop once 2 dollars are spent;
                            add --pause 5 for a key that allows few requests
                            a minute)

A Gemini model only gets the invented cases, as in the line above. The
private ones go to Google only with JARVIS_GEMINI_PAID_KEY=yes in the
environment: see gemini_guard in jarvis/live_client.py.

One case can end in six ways:
  passed / failed  it ran and everything there is to check was checked
  unjudged         it passed the fixed checks, but what its reply means has
                   not been judged yet (not a pass; not in the pass rate)
  pending          the replay folder has no stored model reply for it yet
  error            something broke (reported, the run goes on)
  not_built        it needs a specialist that is not switched on for the business

Which cases and which business folders are used when nothing is said is
decided in jarvis/locations.py (the private ones when they are here, else
the invented example).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from jarvis import costs, locations
from jarvis.context import RegistryError
from jarvis.evals import adapter, grader, report
from jarvis.live_client import GeminiRefused, gemini_guard, is_gemini
from jarvis.settings import Settings, load_settings
from jarvis.types import MissingReply, ModelClient, ModelReply, Result

HOLDOUT_BELOW = 77  # of 256: about 30% of the cases
# The roles Jarvis itself plays. `--model gemini:<id>` moves these; the judge stays.
JARVIS_ROLES = ("router", "assistant", "sop_expert", "researcher_query", "researcher")

# Result.status values that mean "Jarvis looked at the message and decided".
GRADEABLE_STATUSES = ("quiet", "handled")


def is_holdout(case_id: str) -> bool:
    """Fixed split: the same cases are held out on every run and machine.

    Tune prompts on the other ("dev") cases only, then look at these.
    """
    return hashlib.sha256(case_id.encode("utf-8")).digest()[0] < HOLDOUT_BELOW


# ---------------------------------------------------------------- clients

class ScriptedQuietClient:
    """Always answers "stay quiet". A baseline: it shows the harness works
    and what score doing nothing gets."""

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any]) -> ModelReply:
        if role == "router":
            data: dict[str, Any] = {"route": "quiet", "reason": "smoke baseline"}
        elif role == "researcher_query":
            data = {"search_query": None, "refuse_reason": "smoke baseline"}
        elif role == "judge":
            data = {"pass": False, "reason": "smoke baseline, nothing was judged"}
        else:
            data = {"actions": [], "reply": {"kind": "none", "text": ""}}
        return ModelReply(data=data, model="scripted-quiet")


class WatchingClient:
    """Wraps the real client and notes what happened during one case.

    Needed because the pipeline turns every model error into
    `Result.status == "error"`; we must still tell "no stored reply yet"
    (pending) apart from a real failure.
    """

    def __init__(self, inner: ModelClient):
        self.inner = inner
        self.reset()

    def reset(self) -> None:
        self.missing_keys: list[str] = []
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any]) -> ModelReply:
        try:
            reply = self.inner.complete(role=role, system=system, user=user, schema=schema)
        except MissingReply as missing:
            self.missing_keys.append(missing.key)
            raise
        self.calls += 1
        self.input_tokens += int(getattr(reply, "input_tokens", 0) or 0)
        self.output_tokens += int(getattr(reply, "output_tokens", 0) or 0)
        return reply


class SpendMeter:
    """Wraps the client for a whole run and adds up what its calls cost
    (judge calls too), from the tokens each reply reports and the prices in
    settings.json. With `max_cost` it also says when the run must stop."""

    def __init__(self, inner: ModelClient, settings: Settings, max_cost: float | None = None):
        self.inner, self._settings, self.max_cost = inner, settings, max_cost
        self.usd = 0.0  # priced spend so far
        self.priced_calls = 0
        self.unpriced: set[str] = set()  # models that used tokens and have no price
        self.not_run: list[str] = []  # ids of the cases left out because the cap was reached

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any]) -> ModelReply:
        try:
            reply = self.inner.complete(role=role, system=system, user=user, schema=schema)
        except Exception as err:
            self._add(role, getattr(err, "usage", None))  # an unusable answer was still paid for
            raise
        self._add(role, reply)
        return reply

    def _add(self, role: str, used: Any) -> None:
        if not isinstance(used, ModelReply) or not (used.input_tokens or used.output_tokens):
            return  # nothing was used (a scripted or stored reply)
        usd = costs.cost_of({"model": used.model, "role": role, "ok": 1, "input_tokens": used.input_tokens,
                             "output_tokens": used.output_tokens, "cached_tokens": used.cached_tokens,
                             "cache_write_tokens": used.cache_write_tokens}, self._settings)
        if usd is None:
            self.unpriced.add(used.model or "(no model name)")
        else:
            self.usd += usd
            self.priced_calls += 1

    def cap_reached(self) -> bool:
        return self.max_cost is not None and self.usd >= self.max_cost


def settings_for(spec: str) -> Settings:
    """settings.json as the run uses it. `gemini:<model id>` puts every
    Jarvis role on that model; the judge and everything else stay."""
    settings = load_settings(adapter.REPO_ROOT)
    if spec.startswith("gemini:"):
        model = spec[len("gemini:"):]
        if not is_gemini(model):
            raise ValueError(f"'{model}' is not a Gemini model id: it must start with gemini- "
                             "(for example --model gemini:gemini-3.5-flash-lite)")
        settings.models.update(dict.fromkeys(JARVIS_ROLES, model))
    return settings


def paid_models(spec: str, settings: Settings, judge: bool) -> set[str]:
    """The models a run pays for (none for a replay or scripted run)."""
    if spec != "anthropic" and not spec.startswith("gemini:"):
        return set()
    roles = (*JARVIS_ROLES, "judge") if judge else JARVIS_ROLES
    return {settings.models[role] for role in roles if settings.models.get(role)}


def build_client(spec: str, settings: Settings | None = None) -> tuple[ModelClient, Path | None]:
    """`--model` value -> (client, replay folder or None)."""
    if spec == "scripted-quiet":
        return ScriptedQuietClient(), None
    if spec.startswith("replay:"):
        folder = Path(spec[len("replay:"):])
        folder.mkdir(parents=True, exist_ok=True)
        from jarvis.models import ReplayClient  # late: only when asked for

        return ReplayClient(folder), folder
    if spec == "anthropic" or spec.startswith("gemini:"):
        from jarvis.live_client import LiveClient  # late: only when asked for

        # Model names per role come from the settings; each provider's key from the environment.
        return LiveClient(settings or settings_for(spec)), None
    raise ValueError(f"unknown --model '{spec}'. Use replay:<folder>, anthropic, gemini:<model id> or scripted-quiet.")


def waiting_prompts(folder: Path) -> list[str]:
    """Prompt files in a replay folder that have no reply file yet."""
    waiting = []
    for prompt in sorted(folder.glob("*.prompt.json")):
        key = prompt.name[: -len(".prompt.json")]
        if not (folder / f"{key}.reply.json").exists():
            waiting.append(prompt.name)
    return waiting


# ---------------------------------------------------------------- judge

JUDGE_SYSTEM = (
    "You check one reply written by a chat assistant called Jarvis in an Indonesian "
    "staff WhatsApp group. You get the recent chat, Jarvis's reply, and one sentence "
    "saying what the reply should convey. Decide only whether the reply conveys that. "
    "Wording, tone and length do not matter. Answer pass true or false, with one short "
    "sentence of reason in plain English."
)
JUDGE_SCHEMA = {
    "type": "object",
    "properties": {"pass": {"type": "boolean"}, "reason": {"type": "string"}},
    "required": ["pass", "reason"],
    "additionalProperties": False,
}


def _chat_as_text(case: dict[str, Any]) -> str:
    lines = []
    for entry in case["chat"]:
        text = entry.get("transcript") if entry.get("type") == "voice" else entry.get("text")
        extra = f" [photo: {entry['image_shows']}]" if entry.get("image_shows") else ""
        kind = " (voice note)" if entry.get("type") == "voice" else ""
        lines.append(f"{entry.get('time', '')} {entry['from']}{kind}: {text or ''}{extra}")
    return "\n".join(lines)


def judge_reply(case: dict[str, Any], reply_text: str, should_convey: str, client: ModelClient) -> dict[str, Any]:
    """One model call. The judge sees the chat, the reply and the sentence only."""
    if not reply_text.strip():
        return {"verdict": "fail", "reason": "Jarvis said nothing."}
    user = (
        f"Chat:\n{_chat_as_text(case)}\n\n"
        f"Jarvis's reply:\n{reply_text}\n\n"
        f"The reply should convey:\n{should_convey}"
    )
    try:
        answer = client.complete(role="judge", system=JUDGE_SYSTEM, user=user, schema=JUDGE_SCHEMA)
        return {"verdict": "pass" if answer.data.get("pass") is True else "fail",
                "reason": str(answer.data.get("reason", ""))}
    except MissingReply as missing:
        return {"verdict": "pending", "reason": f"waiting for a stored judge reply ({missing.key})"}
    except Exception as exc:  # a judge problem must never stop the run
        return {"verdict": "error", "reason": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------- one case

def _handler_label(handler: str | None) -> str:
    return handler if handler else "none"


def _base_record(case: dict[str, Any]) -> dict[str, Any]:
    expected = case.get("expected") or {}
    return {
        "id": case["id"],
        "title": case.get("title", ""),
        "source": case.get("source", "unknown"),
        "decided": case.get("status", "decided") == "decided",
        "tags": list(case.get("tags") or []),
        "split": "holdout" if is_holdout(case["id"]) else "dev",
        "expected_outcome": expected.get("outcome"),
        "expected_handler": _handler_label(expected.get("handler")),
        "state": "",
        "fixed_checks_ok": None,  # the weaker result: fixed checks only, meaning not looked at
        "checks": [],
        "handler_ok": None,
        "needs_judge": [],
        "reply_kind": None,
        "reply_text": "",
        "reaction": None,
        "outcome_got": None,
        "actions_got": [],
        "rejected": [],
        "model_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "usd": None,  # what the case cost (judge included), when a priced model was called
        "unpriced_models": [],  # models that used tokens for this case and have no price
        "error": None,
        "matches": None,  # undecided cases: recommended / alternative / neither
    }


def _describe_action(action: Any) -> dict[str, Any]:
    """An applied action as the record keeps it. A task action carries a
    task, an expense action an expense (the other is None; see AppliedAction)."""
    expense = getattr(action, "expense", None)
    if expense is not None:
        return {
            "type": action.type, "task_id": None, "expense_id": action.expense_id, "amount": expense.amount,
            "what": expense.what, "spent_on": expense.spent_on, "category": expense.category,
            "paid_by": expense.paid_by, "paid_to": expense.paid_to, "method": expense.method, "ref": expense.ref,
            "note": expense.note, "status": expense.status, "changes": action.changes,
        }
    task = action.task
    if task is None:  # neither: nothing more is known than its type
        return {"type": action.type, "task_id": action.task_id, "changes": action.changes}
    return {
        "type": action.type, "task_id": action.task_id, "name": task.name, "owner": task.owner,
        "deadline": task.deadline, "deadline_time": task.deadline_time, "items": task.items,
        "status": task.status, "notes": task.notes, "changes": action.changes,
    }


def run_case(
    case: dict[str, Any],
    model: ModelClient,
    make_jarvis: Callable[[ModelClient], Any] | None = None,
    judge: bool = False,
) -> dict[str, Any]:
    """Run and grade one case. Never raises: problems end up in the record."""
    record = _base_record(case)
    watcher = WatchingClient(model)
    result: Result | None = None
    try:
        result = adapter.play_case(case, watcher, make_jarvis)
    except MissingReply:
        pass  # handled below through the watcher
    except Exception as exc:
        record["state"] = "error"
        record["error"] = f"{type(exc).__name__}: {exc}"
        record["trace"] = traceback.format_exc(limit=6)

    if result is not None:
        record["model_calls"] = result.model_calls
        record["input_tokens"] = result.input_tokens
        record["output_tokens"] = result.output_tokens
    if result is None or not record["model_calls"]:
        record["model_calls"] = max(record["model_calls"], watcher.calls)
        record["input_tokens"] = max(record["input_tokens"], watcher.input_tokens)
        record["output_tokens"] = max(record["output_tokens"], watcher.output_tokens)

    if watcher.missing_keys:
        record["state"] = "pending"
        record["error"] = None
        record["waiting_for"] = list(watcher.missing_keys)
        return record
    if record["state"] == "error":
        return record
    assert result is not None

    record["reply_kind"] = result.reply.kind
    record["reply_text"] = result.reply.text or ""
    record["reaction"] = result.reply.reaction
    record["rejected"] = list(result.rejected or [])
    record["actions_got"] = [_describe_action(a) for a in result.actions]

    if result.status not in GRADEABLE_STATUSES:
        # "error", "unknown_sender", "ignored_unknown_group", ...: Jarvis never
        # really decided, so a quiet case must not pass by accident.
        record["state"] = "error"
        record["error"] = f"Jarvis did not get to decide (status '{result.status}')" + (
            f": {result.error}" if result.error else "")
        return record

    try:
        graded = grader.grade(case, result)
        record["checks"] = [c.__dict__.copy() for c in graded.checks]
        record["outcome_got"] = graded.outcome_got
        handler_check = graded.check("handler")
        record["handler_ok"] = handler_check.ok if handler_check else None
        record["fixed_checks_ok"] = graded.passed

        alternative = case.get("alternative")
        if not record["decided"]:
            if graded.passed:
                record["matches"] = "recommended"
            elif isinstance(alternative, dict) and "actions" in alternative and "reply" in alternative \
                    and grader.grade(case, result, expected=alternative).passed:
                record["matches"] = "alternative"
            else:
                record["matches"] = "neither"

        for need in graded.needs_judge:
            entry = dict(need)
            entry["verdict"] = "needs a human look"
            entry["reason"] = ""
            if judge:
                entry.update(judge_reply(case, need["reply_text"], need["should_convey"], model))
            record["needs_judge"].append(entry)
            if entry["verdict"] == "fail":  # shown with the other failed checks in the report
                record["checks"].append({"name": "reply.meaning", "ok": False, "hard": True,
                                         "expected": need["should_convey"],
                                         "got": f"judge: {entry['reason'] or 'the reply does not convey this'}"})
        record["state"] = grader.final_state(graded.passed, [j["verdict"] for j in record["needs_judge"]])
    except Exception as exc:
        record["state"] = "error"
        record["error"] = f"grading broke: {type(exc).__name__}: {exc}"
        record["trace"] = traceback.format_exc(limit=6)
    return record


# ---------------------------------------------------------------- whole run

def load_cases(path: Path) -> list[dict[str, Any]]:
    """The cases of a test file, each stamped with the business the file is
    written for (its `business_key`, else its `business` name in lower case)."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    key = adapter.business_key_of(data)
    for case in data["cases"]:
        if key:
            case.setdefault("business_key", key)
    return data["cases"]


def run_cases(
    cases: list[dict[str, Any]],
    model: ModelClient,
    *,
    handlers: list[str] | None = None,
    only: list[str] | None = None,
    judge: bool = False,
    make_jarvis: Callable[[ModelClient], Any] | None = None,
    progress: Callable[[str], None] | None = None,
    spend: SpendMeter | None = None,
    pause: float = 0,
    sleep: Callable[[float], None] | None = None,
) -> list[dict[str, Any]]:
    """Run every selected case. With `handlers` given, a case meant for a
    handler that is not in the list comes back as not_built ("none" stands
    for the cases where nobody should answer). With `spend` (the meter that
    wraps `model`) each record gets its dollars, and once the meter's cap is
    reached no new case is started: the rest are listed in `spend.not_run`.
    With `pause`, that many seconds pass between two cases that are sent to
    Jarvis, so a model that allows few requests a minute can keep up."""
    allowed = set(handlers) if handlers is not None else None
    records = []
    sent_one = False
    for case in cases:
        if only and case["id"] not in only:
            continue
        if spend and spend.cap_reached():
            spend.not_run.append(case["id"])
            continue
        before = (spend.usd, spend.priced_calls, set(spend.unpriced)) if spend else None
        if allowed is not None and _handler_label((case.get("expected") or {}).get("handler")) not in allowed:
            record = _base_record(case)
            record["state"] = "not_built"
        else:
            if sent_one and pause > 0:
                (sleep or time.sleep)(pause)
            sent_one = True
            try:
                record = run_case(case, model, make_jarvis, judge)
            except Exception as exc:  # belt and braces: one case never stops the run
                record = _base_record(case)
                record["state"] = "error"
                record["error"] = f"{type(exc).__name__}: {exc}"
        if spend and before:
            if spend.priced_calls > before[1]:
                record["usd"] = spend.usd - before[0]
            record["unpriced_models"] = sorted(spend.unpriced - before[2])
        records.append(record)
        if progress:
            progress(f"{record['id']:<5} {record['state']}")
    return records


def check_cap(max_cost: float, models: set[str], settings: Settings) -> dict[str, str]:
    """A cost cap only works when every model of the run has a price.
    Returns which "prices" entry each model uses. A Gemini model needs an
    entry under its exact id: Gemini ids of different models start alike
    (gemini-3.5-flash, gemini-3.5-flash-lite), so the start is no guide."""
    if max_cost <= 0:
        raise ValueError("--max-cost must be more than 0 (dollars)")
    entries = {m: (m if m in settings.prices else None) if is_gemini(m) else costs.price_entry(m, settings.prices)
               for m in models}
    unpriced = sorted(m for m, entry in entries.items() if entry is None)
    if unpriced:
        raise ValueError(f"--max-cost needs a price for every model of the run, and settings.json has none for: "
                         f"{', '.join(unpriced)}. Add it under \"prices\" (USD per million tokens), "
                         "or run without --max-cost.")
    return entries


def new_run_folder(parent: Path, now: datetime) -> Path:
    """A fresh folder named after the time. Two runs started in the same
    second get "-2", "-3", ... so neither overwrites the other's report."""
    stamp, number = now.strftime("%Y%m%d-%H%M%S"), 1
    while True:
        folder = parent / (stamp if number == 1 else f"{stamp}-{number}")
        try:
            folder.mkdir(parents=True)  # fails when it exists: whoever makes it first owns it
            return folder
        except FileExistsError:
            number += 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.evals", description="Run Jarvis's understanding test.")
    parser.add_argument("--cases", default=str(locations.cases_file(adapter.REPO_ROOT)), help="the test file")
    parser.add_argument("--businesses", default="",
                        help="folder with the business folders (default: see jarvis/locations.py)")
    parser.add_argument("--model", default="scripted-quiet",
                        help="replay:<folder> | anthropic | gemini:<model id> | scripted-quiet "
                             "(always quiet; a smoke baseline)")
    parser.add_argument("--only", default="", help="run only these case ids, comma separated")
    parser.add_argument("--handlers", default="",
                        help="run only cases meant for these handlers; 'none' = cases where nobody should answer "
                             "(default: every specialist switched on for the business, and none)")
    parser.add_argument("--out", default="", help="folder for report.md and results.json")
    parser.add_argument("--judge", action="store_true",
                        help="let the model judge the 'should convey' parts (otherwise: needs a human look)")
    parser.add_argument("--max-cost", type=float, default=None, metavar="DOLLARS",
                        help="start no new case once the run has spent this much (estimated from settings.json prices)")
    parser.add_argument("--pause", type=float, default=0, metavar="SECONDS",
                        help="wait this long between two cases (default 0); a free-tier or new Gemini key "
                             "may need --pause 5 to stay under its requests-per-minute limit")
    args = parser.parse_args(argv)

    if args.pause < 0:
        print("--pause must be 0 or more (seconds)", file=sys.stderr)
        return 2
    try:
        settings = settings_for(args.model)
        paid = paid_models(args.model, settings, args.judge)
        # Before anything is read: may this data go to Google at all?
        sending = gemini_guard(paid, cases=args.cases,
                               businesses=args.businesses or locations.businesses_dir(adapter.REPO_ROOT))
    except ValueError as exc:
        print(f"Could not set up the model: {exc}", file=sys.stderr)
        return 2
    except GeminiRefused as refused:
        print(refused, file=sys.stderr)
        return 2
    if not Path(args.cases).exists():
        print(f"No test file at {args.cases}. Give one with --cases.", file=sys.stderr)
        return 2
    cases = load_cases(Path(args.cases))
    business_key = cases[0].get("business_key", "") if cases else ""
    try:
        enabled = adapter.enabled_handlers(business_key, args.businesses or None)
    except RegistryError as problem:  # for example a mistyped folder
        print(f"Could not load the businesses: {problem}", file=sys.stderr)
        return 2
    if enabled is None and not business_key:
        print("The test file names no business (no 'business_key'), and there is not exactly one business folder "
              "to pick. Add \"business_key\" to the file, or point --businesses at a folder with one business.",
              file=sys.stderr)
        return 2
    if enabled is None:
        # Real business folders are private and may not be in this copy of the code.
        print(f"The test file is written for the business '{business_key}', and no such business folder was found. "
              f"Point --businesses or {locations.BUSINESSES_DIR_ENV} at the folder that holds it.", file=sys.stderr)
        return 2
    only = [x.strip() for x in args.only.split(",") if x.strip()]
    unknown = sorted(set(only) - {c["id"] for c in cases})
    if unknown:
        print(f"These ids are not in the test file: {', '.join(unknown)}", file=sys.stderr)
    handlers = [x.strip() for x in args.handlers.split(",") if x.strip()] or [*enabled, "none"]
    try:
        price_entries = check_cap(args.max_cost, paid, settings) if args.max_cost is not None else {}
        model, replay_folder = build_client(args.model, settings)
    except (ValueError, ImportError) as exc:
        print(f"Could not set up the model: {exc}", file=sys.stderr)
        return 2
    if sending:
        print(sending, flush=True)
    for name, entry in sorted(price_entries.items()):
        print(f'{name}: priced by the settings.json entry "{entry}"', flush=True)
    spend = SpendMeter(model, settings, args.max_cost)
    out = Path(args.out) if args.out else new_run_folder(Path("evals/runs"), datetime.now())

    records = run_cases(cases, spend, handlers=handlers, only=only, judge=args.judge,
                        make_jarvis=adapter.make_jarvis_from(args.businesses or None),
                        progress=lambda line: print(line, flush=True), spend=spend, pause=args.pause)
    info = {
        "cases_file": str(args.cases),
        "model": args.model,
        "handlers": handlers,
        "only": only,
        "judge": bool(args.judge),
        "ran_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "waiting_prompts": len(waiting_prompts(replay_folder)) if replay_folder else None,
        "replay_folder": str(replay_folder) if replay_folder else None,
        "max_cost": args.max_cost,
        "pause": args.pause,
        # Set when the run ended early: the ids of the cases that were not started.
        "stopped_at_cap": list(spend.not_run) or None,
    }
    summary = report.write_report(records, out, info)
    print()
    print(report.summary_text(summary, info))
    print(f"\nFull report: {out / 'report.md'}")
    return 0
