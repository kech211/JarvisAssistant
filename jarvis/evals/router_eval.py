"""A test of the router alone: the cheap first look that says "quiet" or
hands the chat to a specialist.

The understanding test (runner.py) plays a whole case and grades what Jarvis
did. This one stops at the first model call. It is made for judging the
router's prompt by hand or with any model, without this program calling one:

    python -m jarvis.evals.router_eval render --cases evals/cases/example-router-cases.json --out <folder>
    python -m jarvis.evals.router_eval score  --cases evals/cases/example-router-cases.json --answers <folder>

`render` writes one file per case, `<id>.prompt.md`: the system prompt and
the user prompt exactly as the pipeline would send them to the router, and
a line that says how to answer. It never holds the expected answer.
Whoever answers writes `<id>.answer.json` ({"route": ..., "reason": ...})
into a folder, and `score` compares those with the cases. A route that is
not exactly "quiet" or "assistant" is no answer. `score` prints everything
and ends with exit code 1 when a case that had to be handed over was
answered "quiet" (missed), or when a case has no usable answer; calls that
were wasted leave it at 0.

How a prompt is built: a fresh Jarvis on an empty in-memory store reads the
business folder, the case's tasks and expenses are put in, the chat before
the last line is stored (with its handled notes; what came before the
burst is marked decided), and the last line is handled by the real
pipeline with a model that only writes down what the router is sent. So
the text comes from the same code a live message runs through, never from
a copy of it.

Case format: see the head of evals/cases/example-router-cases.json. Other
business folders: --businesses (default: the fixture folder of the cases).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

from jarvis.evals import adapter
from jarvis.evals.runner import load_cases
from jarvis.types import ModelReply

DEFAULT_BUSINESSES = adapter.REPO_ROOT / "tests" / "fixtures" / "expense_businesses"
SEPARATOR = "=" * 20 + " USER PROMPT (the system prompt is above this line) " + "=" * 20
MAX_BURST = 3
ROUTES = ("quiet", "assistant")  # what a case may expect and what an answer may say, exactly


class _Recorder:
    """Stands where the model stands. Keeps what the router is sent and
    answers "quiet", so nothing else is called and nothing is changed."""

    def __init__(self) -> None:
        self.router_calls: list[dict[str, Any]] = []

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any], images: Any = None) -> ModelReply:
        if role != "router":
            raise AssertionError(f"only the router should be called here, not '{role}'")
        self.router_calls.append({"system": system, "user": user, "schema": schema})
        return ModelReply(data={"route": "quiet", "reason": "render only"})


def check_case(case: dict[str, Any]) -> None:
    """A case must be what it says it is: 1 to 3 last bubbles from one
    sender, none of them to Jarvis, and an expectation with its reason."""
    name = case.get("id")
    chat, burst = case.get("chat") or [], int(case.get("burst", 1))
    if not 1 <= burst <= MAX_BURST or burst > len(chat):
        raise ValueError(f"case {name}: 'burst' must be 1 to {MAX_BURST} and no more than the chat has lines")
    if len({entry["from"] for entry in chat[-burst:]}) != 1:
        raise ValueError(f"case {name}: the bubbles of the burst must come from one sender")
    expect = case.get("expect")
    if not isinstance(expect, str) or expect not in ROUTES:
        raise ValueError(f"case {name}: 'expect' must be \"quiet\" or \"assistant\", not {expect!r}")
    if not str(case.get("why") or "").strip():
        raise ValueError(f"case {name}: needs a one-line 'why'")


def router_call(case: dict[str, Any], make_jarvis: Callable[[Any], Any]) -> dict[str, Any]:
    """What the pipeline sends the router for the last line of a case:
    {"system", "user", "schema"}."""
    check_case(case)
    recorder = _Recorder()
    jarvis = make_jarvis(recorder)
    business = adapter.business_for(jarvis, case)
    adapter.check_senders(case, business)
    adapter.seed_tasks(jarvis, case, business.key)
    adapter.seed_expenses(jarvis, case, business.key)
    store = jarvis.store.for_business(business.key)
    messages = adapter.case_to_messages(case, business)
    burst = int(case.get("burst", 1))
    for entry, message in zip(case["chat"][:-1], messages[:-1]):
        jarvis.store_only(message)
        if entry.get("handled_note"):
            store.set_handled_note(message.group_id, message.message_id, str(entry["handled_note"]))
    before = messages[:-burst]
    if before:  # what came before the burst was dealt with when it arrived
        store.mark_decided(before[-1].group_id, before[-1].message_id)
    result = jarvis.handle(messages[-1])
    if len(recorder.router_calls) != 1:
        raise ValueError(f"case {case.get('id')}: the router was called {len(recorder.router_calls)} times, not once "
                         f"(status '{result.status}'). Is a bubble addressed to Jarvis, or the sender not a member?")
    return recorder.router_calls[0]


def prompt_file_text(call: dict[str, Any]) -> str:
    """One case as a file: system prompt, a separator line, user prompt,
    and how to answer, with the routes the schema allows."""
    routes = " | ".join(json.dumps(route) for route in call["schema"]["properties"]["route"]["enum"])
    return (f"{call['system']}\n\n{SEPARATOR}\n\n{call['user']}\n\n"
            f'Answer with JSON only: {{"route": {routes}, "reason": "..."}}\n')


def render(cases: list[dict[str, Any]], out: Path, businesses: Path | str) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    make = adapter.make_jarvis_from(businesses)
    written = []
    for case in cases:
        path = out / f"{case['id']}.prompt.md"
        path.write_text(prompt_file_text(router_call(case, make)), encoding="utf-8")
        written.append(path)
    return written


def read_answer(path: Path) -> tuple[bool, Any]:
    """(True, the `route` exactly as written) for an answer file that holds
    a JSON object, (False, None) when the file is missing or is not one.
    Text around the JSON (a code fence) is put up with. A file without a
    `route` gives (True, None)."""
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except (OSError, ValueError):
        return False, None
    return (True, data.get("route")) if isinstance(data, dict) else (False, None)


def score(cases: list[dict[str, Any]], answers: Path) -> dict[str, Any]:
    """Compare the answers with the cases. Only a route that is exactly one
    of ROUTES counts as an answer: "Quiet", "silent", "none" or no route at
    all is `invalid`, never a hand-over (it would hide a miss)."""
    for case in cases:
        check_case(case)
    wasted, missed, unanswered, invalid = [], [], [], []
    right_quiet = right_handed = 0
    for case in cases:
        found, route = read_answer(answers / f"{case['id']}.answer.json")
        want_quiet = case["expect"] == "quiet"
        if not found:
            unanswered.append(case)
        elif not isinstance(route, str) or route not in ROUTES:
            invalid.append({**case, "answered": route})
        elif want_quiet and route != "quiet":
            wasted.append(case)
        elif not want_quiet and route == "quiet":
            missed.append(case)
        elif want_quiet:
            right_quiet += 1
        else:
            right_handed += 1
    return {"total": len(cases), "expect_quiet": sum(c["expect"] == "quiet" for c in cases),
            "right_quiet": right_quiet, "right_handed": right_handed,
            "wasted": wasted, "missed": missed, "unanswered": unanswered, "invalid": invalid}


def score_text(s: dict[str, Any]) -> str:
    answered = s["total"] - len(s["unanswered"]) - len(s["invalid"])
    right = s["right_quiet"] + s["right_handed"]
    expect_hand = s["total"] - s["expect_quiet"]
    allowed = " or ".join(json.dumps(route) for route in ROUTES)
    lines = [
        f"Cases: {s['total']} ({s['expect_quiet']} should be quiet, {expect_hand} should be handed over). "
        f"Answered: {answered}.",
        f"Right: {right} of {answered} (quiet {s['right_quiet']}, handed over {s['right_handed']}).",
        f"Handed over when it should be quiet (a wasted specialist call): {len(s['wasted'])} of {s['expect_quiet']}",
        f"Quiet when it should hand over (MISSED, the dangerous kind): {len(s['missed'])} of {expect_hand}",
    ]
    for title, rows in (("MISSED", s["missed"]), ("Wasted", s["wasted"]),
                        (f"Not an allowed route (it must be exactly {allowed}; counted as no answer)", s["invalid"]),
                        ("No usable answer file", s["unanswered"])):
        if rows:
            lines.append("")
            lines.append(f"{title}:")
            for c in rows:
                said = ""
                if "answered" in c:
                    said = " answered nothing," if c["answered"] is None else f" answered {json.dumps(c['answered'])},"
                lines.append(f"  {c['id']}" + (f" (pair {c['pair']})" if c.get("pair") else "") + f":{said} {c['why']}")
    return "\n".join(lines)


def exit_code(s: dict[str, Any]) -> int:
    """1 when a case was missed (the dangerous kind) or has no usable
    answer; wasted calls alone are a result, not a failure."""
    return 1 if s["missed"] or s["unanswered"] or s["invalid"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.evals.router_eval", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    r = commands.add_parser("render", help="write <id>.prompt.md for every case")
    r.add_argument("--cases", required=True, type=Path)
    r.add_argument("--out", required=True, type=Path)
    r.add_argument("--businesses", type=Path, default=DEFAULT_BUSINESSES,
                   help="the folder that holds the business folder the cases are written for")
    s = commands.add_parser("score", help="compare <id>.answer.json files with the cases")
    s.add_argument("--cases", required=True, type=Path)
    s.add_argument("--answers", required=True, type=Path)
    args = parser.parse_args(argv)
    cases = load_cases(args.cases)
    if args.command == "render":
        written = render(cases, args.out, args.businesses)
        print(f"{len(written)} prompts written to {args.out}")
        return 0
    result = score(cases, args.answers)
    print(score_text(result))
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
