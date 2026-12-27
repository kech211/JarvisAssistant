"""A one-off PAID test of the setting `max_earlier_messages` (prompt_parts.py):
does the Assistant still do the right thing when it is shown only the newest
K chat messages that Jarvis had already looked at?

    python -m jarvis.evals.window_test --cases F --businesses DIR --keep 8
        --rounds 3 --only W03,W08 --max-cost 1.0 --out DIR

Every chosen case is played twice per round: "base" (today's prompt) and
"keep" (the newest K only). The cases of the file are one stream in time: a
case has the messages of the earlier cases before it, already decided, as in
live use. The router is not asked (its answer is fixed to "assistant") and
nothing is judged, so the Assistant's calls are the only ones paid for.

Money: a call starts only when what is spent plus the most that one call can
cost stays within --max-cost. The run also stops at a reply whose cost cannot
be counted, and after three failed calls in a row.

DIR/results.json holds numbers, case ids and names of checks only: no chat
text, no reply, no task name, no error text. It is written after every run.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import math
import os
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from jarvis import costs
from jarvis.context import RegistryError
from jarvis.evals import adapter, runner
from jarvis.live_client import is_gemini
from jarvis.settings import Settings
from jarvis.types import ModelClient, ModelError, ModelReply

ARMS = ("base", "keep")
CRITERIA = ("nothing_lost", "no_more_extras", "input_down")
ROLE = "assistant"
MAX_USD = 1.0
MAX_ROUNDS = 5
HISTORY = 40  # earlier messages stored before each case; the prompt shows at most max_recent_messages of them
ERRORS_IN_A_ROW = 3
ACTION_TYPES = ("new_task", "update_task", "done_task", "cancel_task", "reopen_task")
TOKENS = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens")


# ---------------------------------------------------------------- money

def most_prompt_tokens(system: str, user: str, schema: dict[str, Any]) -> int:
    """More tokens than this a prompt cannot have: one per byte. (The answer's
    schema is sent along and is billed as input too.)"""
    return sum(len(text.encode("utf-8")) for text in (system, user, json.dumps(schema)))


class Refused(ModelError):
    """This call was not made."""


class AssistantOnly:
    """The client of the whole test: answers the router itself, lets only
    the Assistant through to the paid client, and guards the money."""

    def __init__(self, inner: ModelClient, settings: Settings, max_cost: float):
        self.meter = runner.SpendMeter(inner, settings, max_cost)
        self._settings, self._max_cost = settings, max_cost
        self.held = 0.0  # for failed calls that may have been billed without telling us
        self.stopped: str | None = None  # "cap" | "uncountable" | "errors"
        self._errors = 0
        self.start_run()

    def start_run(self) -> None:
        self.calls, self.prompt_chars, self.refused = 0, 0, False
        self.error: str | None = None  # the class of the error that broke this run's call
        self.tokens = dict.fromkeys(TOKENS, 0)

    @property
    def spent(self) -> float:
        return self.meter.usd

    def reserve(self, system: str, user: str, schema: dict[str, Any]) -> float:
        """The most one call can cost, by the same sum that prices a real one."""
        prompt = most_prompt_tokens(system, user, schema)
        call = {"model": self._settings.models[ROLE], "role": ROLE, "ok": 1, "input_tokens": prompt,
                "output_tokens": self._settings.max_output_tokens[ROLE], "cached_tokens": 0}
        return max(costs.cost_of({**call, "cache_write_tokens": written}, self._settings) for written in (0, prompt))

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any]) -> ModelReply:
        if role == "router":
            return ModelReply(data={"route": ROLE, "reason": "fixed for this test"})
        if role != ROLE:
            raise Refused(f"only the {ROLE} is asked in this test, not '{role}'")
        reserve = self.reserve(system, user, schema)
        if self.stopped or self.spent + self.held + reserve > self._max_cost:
            self.stopped, self.refused = self.stopped or "cap", True
            raise Refused("the cost limit leaves no room for another call")
        self.calls += 1
        self.prompt_chars += len(user)
        priced = self.meter.priced_calls
        try:
            reply = self.meter.complete(role=role, system=system, user=user, schema=schema)
        except Exception as err:
            self._failed(err, reserve, priced)
            raise
        self._errors = 0
        self._count(reply, priced)
        return reply

    def _failed(self, err: Exception, reserve: float, priced: int) -> None:
        self.error = type(err).__name__
        used = getattr(err, "usage", None)
        if isinstance(used, ModelReply):
            self._count(used, priced)  # an unusable answer was still paid for
        elif getattr(err.__cause__, "status_code", None) is None:
            self.held += reserve  # no answer at all (a timeout, say): it may have been billed
        self._errors += 1
        if self._errors >= ERRORS_IN_A_ROW:
            self.stopped = self.stopped or "errors"

    def _count(self, used: ModelReply, priced: int) -> None:
        for name in TOKENS:
            self.tokens[name] += getattr(used, name)
        if self.meter.priced_calls == priced or not used.input_tokens or not used.output_tokens:
            self.stopped = "uncountable"


# ---------------------------------------------------------------- the replay

def replay(cases: list[dict[str, Any]], make_jarvis: Callable[[Any], Any]) -> list[tuple[datetime, str, Any]]:
    """The messages of all cases as one stream: (time, case id, message). The
    case id goes in front of the message ids, which are only unique in a case."""
    probe, stream = make_jarvis(None), []
    for case in cases:
        for m in adapter.case_to_messages(case, adapter.business_for(probe, case)):
            stream.append((m.sent_at, case["id"], dataclasses.replace(
                m, message_id=f"{case['id']}{m.message_id}", reply_to=f"{case['id']}{m.reply_to}" if m.reply_to else None)))
    return sorted(stream, key=lambda entry: entry[0])


def maker(case: dict[str, Any], keep: int | None, stream: list[tuple[datetime, str, Any]],
          make_jarvis: Callable[[Any], Any]) -> Callable[[Any], Any]:
    """A factory of a fresh Jarvis that already lived through what came
    before `case`. `keep` None is today's prompt."""
    def make(model: Any) -> Any:
        jarvis = make_jarvis(model)  # its own store and its own settings: nothing is shared between runs
        jarvis.settings.caps.pop("max_earlier_messages", None)
        if keep is not None:
            jarvis.settings.caps["max_earlier_messages"] = keep
        business, now = adapter.business_for(jarvis, case), datetime.fromisoformat(case["now"])
        groups = {group[0] for group in business.groups}
        earlier = [m for at, cid, m in stream if cid != case["id"] and at < now and m.group_id in groups][-HISTORY:]
        for m in earlier:
            jarvis.store_only(m)
        if earlier:
            jarvis.store.for_business(business.key).mark_decided(earlier[-1].group_id, earlier[-1].message_id)
        return jarvis
    return make


# ---------------------------------------------------------------- what a run counts as

def _error_class(text: Any) -> str:
    """The class name at the start of a record's error, never its text."""
    found = re.match(r"(?:Jarvis did not get to decide \(status '\w+'\): |grading broke: )?([A-Za-z_]\w*): ", str(text or ""))
    return found.group(1) if found else "NotDecided"


def _check_name(name: str) -> str:
    """A check's name without the task id in it ("update T1.owner")."""
    return re.sub(r"^update .*\.(\w+)$", r"update.\1", name, flags=re.DOTALL)


def _by_type(actions: list[dict[str, Any]]) -> dict[str, int]:
    return dict(Counter(a["type"] for a in actions if a["type"] in ACTION_TYPES))


def classify(case: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Correct = every hard check but the handler's (the route is fixed here,
    so that one says nothing). Missed = the expected kinds of action that were
    not done at all. Extra = more actions than expected. A run that broke is
    none of these."""
    want, got = _by_type((case.get("expected") or {}).get("actions") or []), _by_type(record["actions_got"])
    result = {"decided": bool(record["decided"]), "error": None, "correct": False, "missed": [], "extra": False,
              "expected": want, "made": got, "failed_checks": []}
    if record["state"] not in ("passed", "failed", "unjudged"):
        return {**result, "error": _error_class(record.get("error"))}
    failed = [_check_name(c["name"]) for c in record["checks"] if c["hard"] and not c["ok"] and c["name"] != "handler"]
    return {**result, "correct": not failed, "failed_checks": failed, "missed": [t for t in want if t not in got],
            "extra": sum(got.values()) > sum(want.values())}


def _totals(runs: list[dict[str, Any]]) -> dict[str, Any]:
    calls = sum(r["calls"] for r in runs)
    total = lambda name: sum(r[name] for r in runs)
    uncached = total("input_tokens") - total("cached_tokens") - total("cache_write_tokens")
    return {"runs": len(runs), "correct": sum(r["correct"] for r in runs), "missed": sum(bool(r["missed"]) for r in runs),
            "extra": sum(r["extra"] for r in runs), "errors": sum(r["error"] is not None for r in runs),
            "no_call": sum(not r["calls"] for r in runs),
            "avg_uncached_input": uncached / calls if calls else None,
            "avg_output": total("output_tokens") / calls if calls else None, "usd": total("usd")}


def _lost(runs: list[dict[str, Any]]) -> bool:
    """One case: is there an action that base caught in most of its rounds
    and that keep missed in any round?"""
    arm = {name: [r for r in runs if r["arm"] == name] for name in ARMS}
    return any(2 * sum(kind not in r["missed"] for r in arm["base"]) > len(arm["base"])
               and any(kind in r["missed"] for r in arm["keep"])
               for kind in {k for r in runs for k in r["expected"]})


def summarize(runs: list[dict[str, Any]], planned: int, stopped: str | None, total: float) -> dict[str, Any]:
    """All numbers of the test. Undecided cases are apart, in no total."""
    decided = [r for r in runs if r["decided"]]
    of_arm = lambda rows, arm: [r for r in rows if r["arm"] == arm]
    arms = {arm: _totals(of_arm(decided, arm)) for arm in ARMS}
    by_case: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        by_case.setdefault(r["case"], []).append(r)
    complete = stopped is None and len(runs) == planned and not any(r["error"] for r in runs)
    lost = [name for name, rows in by_case.items() if rows[0]["decided"] and _lost(rows)]
    before, after = arms["base"]["avg_uncached_input"], arms["keep"]["avg_uncached_input"]
    met = {"nothing_lost": not lost, "no_more_extras": arms["keep"]["extra"] <= arms["base"]["extra"],
           "input_down": None if not before or after is None else 100 * after <= 85 * before}
    if not complete or not decided:
        met = dict.fromkeys(CRITERIA)
    return {"planned_runs": planned, "finished_runs": len(runs), "complete": complete, "stopped": stopped,
            "total_usd": total, "arms": arms,
            "undecided": {arm: _totals(of_arm([r for r in runs if not r["decided"]], arm)) for arm in ARMS},
            "cases": [{"case": name, "decided": rows[0]["decided"],
                       **{arm: {k: v for k, v in _totals(of_arm(rows, arm)).items()
                                if k in ("runs", "correct", "missed", "extra", "errors")} for arm in ARMS}}
                      for name, rows in by_case.items()],
            "lost_cases": lost,
            "criteria": {k: {True: "PASS", False: "FAIL", None: "NOT KNOWN"}[v] for k, v in met.items()}}


# ---------------------------------------------------------------- the whole test

def _write(path: Path, result: dict[str, Any]) -> None:
    """Readable by the owner only, and swapped in whole: a crash leaves the
    file of the run before."""
    beside = path.with_suffix(".new")
    beside.unlink(missing_ok=True)
    with os.fdopen(os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1)
    os.replace(beside, path)


def run_test(cases: list[dict[str, Any]], only: list[str], client: AssistantOnly, make_jarvis: Callable[[Any], Any],
             keep: int, rounds: int, path: Path) -> dict[str, Any]:
    """Plays the chosen cases and keeps `path` up to date after every run."""
    stream, chosen = replay(cases, make_jarvis), [c for c in cases if c["id"] in only]
    planned, runs = len(chosen) * rounds * len(ARMS), []

    def save() -> dict[str, Any]:
        result = {"plan": {"keep": keep, "rounds": rounds, "cases": [c["id"] for c in chosen]}, "runs": runs,
                  "summary": summarize(runs, planned, client.stopped, client.spent)}
        _write(path, result)
        return result

    result = save()  # before the first paid call: a folder that cannot be written costs nothing
    # The arms change places every round, so neither always finds the prompt cache filled by the other.
    plan = [(n, case, arm) for n in range(rounds) for case in chosen for arm in (ARMS if n % 2 == 0 else ARMS[::-1])]
    for number, case, arm in plan:
        client.start_run()
        before, case = client.spent, copy.deepcopy(case)
        record = runner.run_case(case, client, maker(case, keep if arm == "keep" else None, stream, make_jarvis), judge=False)
        if not client.refused:
            row = {"case": case["id"], "arm": arm, "round": number + 1, **classify(case, record), "calls": client.calls,
                   **client.tokens, "prompt_chars": client.prompt_chars, "usd": client.spent - before}
            if row["error"] and client.error:
                row["error"] = client.error
            runs.append(row)
        result = save()
        if client.stopped:
            break
    return result


def main(argv: list[str] | None = None, client: ModelClient | None = None) -> int:
    """`client` stands in for the paid client in the tests."""
    parser = argparse.ArgumentParser(prog="python -m jarvis.evals.window_test",
                                     description="Paid test: show the Assistant fewer earlier messages.")
    parser.add_argument("--cases", required=True, help="the test file")
    parser.add_argument("--businesses", required=True, help="folder with the business folders")
    parser.add_argument("--keep", type=int, required=True, help="how many earlier messages the 'keep' arm is shown")
    parser.add_argument("--rounds", type=int, required=True, help=f"1 to {MAX_ROUNDS}")
    parser.add_argument("--only", required=True, help="the case ids to play, comma separated")
    parser.add_argument("--max-cost", type=float, required=True, help=f"dollars, at most {MAX_USD:g}")
    parser.add_argument("--out", required=True, help="folder for results.json")
    args = parser.parse_args(argv)

    def no(why: str) -> int:
        print(f"Not started: {why}", file=sys.stderr)
        return 2

    only = [x.strip() for x in args.only.split(",") if x.strip()]
    if not (math.isfinite(args.max_cost) and 0 < args.max_cost <= MAX_USD):
        return no(f"--max-cost must be above 0 and at most {MAX_USD:g}.")
    if not 1 <= args.rounds <= MAX_ROUNDS or args.keep < 0 or not only:
        return no(f"--rounds must be 1 to {MAX_ROUNDS}, --keep 0 or more, and --only must name a case.")
    path = Path(args.out) / "results.json"
    if path.exists():
        return no("the --out folder already holds a result, and it was paid for. Choose another folder.")
    try:
        cases = runner.load_cases(Path(args.cases))
        settings = runner.settings_for("anthropic")
        if is_gemini(settings.models.get(ROLE)) or ROLE not in settings.max_output_tokens:
            return no("settings.json must give the assistant a Claude model and a max_output_tokens.")
        runner.check_cap(args.max_cost, {settings.models[ROLE]}, settings)
        if set(only) - {c["id"] for c in cases}:
            return no("--only names a case that is not in the test file.")
        if adapter.enabled_handlers(cases[0].get("business_key", ""), args.businesses) is None:
            return no("the business of the test file is not in the --businesses folder.")
        paid = client or runner.build_client("anthropic", settings)[0]
        path.parent.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError, KeyError, ImportError, RegistryError) as err:
        return no(f"could not set up the test ({type(err).__name__}).")
    result = run_test(cases, only, AssistantOnly(paid, settings, args.max_cost), adapter.make_jarvis_from(args.businesses),
                      args.keep, args.rounds, path)
    from jarvis.whatsapp.compare import window_lines  # the server's log shows the same lines
    print("\n".join(window_lines(result)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
