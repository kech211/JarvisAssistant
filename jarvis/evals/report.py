"""Writes the result of a test run in plain words: report.md and results.json.

The reader is the owner, not a programmer. So: short sentences, counts
before percentages, and every failure shown as "expected / got".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jarvis.gemini_client import error_kind

OUTCOME_ORDER = ["new_task", "update", "done", "expense", "ask", "answer", "quiet"]
# States of a case that was run and graded. "unjudged": the fixed checks
# passed but nobody judged what the reply means, so it is not a pass yet.
GRADED = ("passed", "failed", "unjudged")


def _rate(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Pass rate over the cases that were checked in full (passed or failed).

    Cases whose reply still has to be judged by meaning are counted apart
    ("unjudged") and are in neither number of the rate.
    """
    ran = [r for r in records if r["state"] in ("passed", "failed")]
    passed = sum(1 for r in ran if r["state"] == "passed")
    return {"passed": passed, "ran": len(ran), "percent": round(100 * passed / len(ran), 1) if ran else None,
            "unjudged": sum(1 for r in records if r["state"] == "unjudged")}


def _fixed_only_rate(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The weaker number: fixed checks only, over every case that ran."""
    ran = [r for r in records if r["state"] in GRADED]
    passed = sum(1 for r in ran if r.get("fixed_checks_ok"))
    return {"passed": passed, "ran": len(ran), "percent": round(100 * passed / len(ran), 1) if ran else None}


def _show_rate(rate: dict[str, Any]) -> str:
    open_ = f"; {rate['unjudged']} more not yet judged" if rate.get("unjudged") else ""
    if not rate["ran"]:
        return "none checked in full" + open_
    return f"{rate['passed']} of {rate['ran']} passed ({rate['percent']:.0f}%)" + open_


def _group(records: list[dict[str, Any]], key: str, order: list[str] | None = None) -> dict[str, dict[str, Any]]:
    names = sorted({str(r[key]) for r in records})
    if order:
        names = [n for n in order if n in names] + [n for n in names if n not in order]
    return {name: _rate([r for r in records if str(r[key]) == name]) for name in names}


def _error_kinds(records: list[dict[str, Any]]) -> dict[str, int]:
    """How many cases broke, per kind of failure, most frequent first. The
    kind is the label of a Gemini error ("rate_limit", "busy", ...); anything
    else is "other". Nothing else of the error text is used."""
    counts: dict[str, int] = {}
    for r in records:
        if r["state"] == "error":
            kind = error_kind(str(r.get("error") or "")) or "other"
            counts[kind] = counts.get(kind, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0] == "other", item[0])))


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """All the numbers of a run. Undecided cases never count in a pass rate."""
    decided = [r for r in records if r["decided"]]
    undecided = [r for r in records if not r["decided"]]
    ran = [r for r in records if r["state"] in GRADED]
    with_handler = [r for r in ran if r["handler_ok"] is not None]
    # Model use is counted over every case that was sent to Jarvis.
    sent = [r for r in records if r["state"] in (*GRADED, "error", "pending")]
    calls = sum(r["model_calls"] for r in sent)
    tokens_in = sum(r["input_tokens"] for r in sent)
    tokens_out = sum(r["output_tokens"] for r in sent)
    priced = [r["usd"] for r in sent if r.get("usd") is not None]
    usd = sum(priced) if priced else None  # None: no call of this run had a price (or none was paid for)
    judged = [j for r in ran for j in r["needs_judge"]]

    def count(state: str) -> int:
        return sum(1 for r in records if r["state"] == state)

    return {
        "total_cases": len(records),
        "decided": _rate(decided),
        "decided_fixed_checks_only": _fixed_only_rate(decided),
        "by_outcome": _group(decided, "expected_outcome", OUTCOME_ORDER),
        "by_source": _group(decided, "source"),
        "by_split": _group(decided, "split", ["dev", "holdout"]),
        "undecided": [
            {"id": r["id"], "title": r["title"], "state": r["state"], "matches": r["matches"]} for r in undecided
        ],
        "handler": {
            "right": sum(1 for r in with_handler if r["handler_ok"]),
            "checked": len(with_handler),
            "wrong_ids": [r["id"] for r in with_handler if not r["handler_ok"]],
        },
        "counts": {
            "passed": count("passed"), "failed": count("failed"), "unjudged": count("unjudged"),
            "pending": count("pending"),
            "error": count("error"), "not_built": count("not_built"),
        },
        "pending_ids": [r["id"] for r in records if r["state"] == "pending"],
        "error_ids": [r["id"] for r in records if r["state"] == "error"],
        "error_kinds": _error_kinds(records),
        "not_built_ids": [r["id"] for r in records if r["state"] == "not_built"],
        "model_use": {
            "messages": len(sent),
            "calls": calls,
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "calls_per_message": round(calls / len(sent), 2) if sent else 0,
            "input_tokens_per_message": round(tokens_in / len(sent)) if sent else 0,
            "output_tokens_per_message": round(tokens_out / len(sent)) if sent else 0,
            # Estimated from the prices in settings.json; judge calls are in the dollars, not in the tokens above.
            "usd": usd,
            "usd_per_message": usd / len(sent) if usd is not None else None,
            "unpriced_models": sorted({m for r in sent for m in r.get("unpriced_models") or []}),
        },
        # Passed the fixed checks, but the real test of the reply is its
        # meaning and nobody judged that yet. Not passes.
        "unjudged_ids": [r["id"] for r in decided if r["state"] == "unjudged"],
        # Failed only because the judge says the reply misses the point.
        "failed_on_meaning_ids": [
            r["id"] for r in decided if r["state"] == "failed" and r.get("fixed_checks_ok")
        ],
        "meaning_checks": {
            "total": len(judged),
            "pass": sum(1 for j in judged if j["verdict"] == "pass"),
            "fail": sum(1 for j in judged if j["verdict"] == "fail"),
            "human": sum(1 for j in judged if j["verdict"] not in ("pass", "fail")),
        },
    }


def _ids(ids: list[str]) -> str:
    return ", ".join(ids) if ids else "-"


def summary_text(summary: dict[str, Any], info: dict[str, Any] | None = None) -> str:
    """The short summary printed at the end of a run (also the top of report.md)."""
    info = info or {}
    s = summary
    c = s["counts"]
    lines = []
    if info.get("stopped_at_cap"):
        lines += [f"Stopped at the cost cap of ${info['max_cost']:.2f}: {len(info['stopped_at_cap'])} cases were "
                  f"NOT run ({_ids(info['stopped_at_cap'])}). The numbers below are for the cases that ran.", ""]
    full, fixed = s["decided"], s["decided_fixed_checks_only"]
    lines.append("Decided cases checked in full: "
                 + (f"{full['passed']} of {full['ran']} passed ({full['percent']:.0f}%)" if full["ran"] else "none"))
    if full["unjudged"]:
        lines.append(f"Passed the fixed checks, meaning not yet judged (not in the rate above): {full['unjudged']} "
                     f"({_ids(s['unjudged_ids'])})")
    if fixed["ran"]:
        lines.append(f"Fixed checks only, the weaker number (what replies mean is not checked): "
                     f"{fixed['passed']} of {fixed['ran']} decided cases that ran ({fixed['percent']:.0f}%)")
    lines.append("")
    lines.append("By what should have happened:")
    for name, rate in s["by_outcome"].items():
        lines.append(f"  {name:<9} {_show_rate(rate)}")
    lines.append("By where the case comes from:")
    for name, rate in s["by_source"].items():
        lines.append(f"  {name:<10} {_show_rate(rate)}")
    lines.append("By split (tune prompts on dev only; holdout is the honest check):")
    for name, rate in s["by_split"].items():
        lines.append(f"  {name:<8} {_show_rate(rate)}")
    lines.append("")
    if s["undecided"]:
        lines.append("Undecided cases (waiting for a decision, not in the pass rate):")
        for u in s["undecided"]:
            if u["state"] in GRADED:
                what = {"recommended": "did what is recommended", "alternative": "did the alternative",
                        "neither": "did neither"}.get(u["matches"], u["state"])
            else:
                what = u["state"].replace("_", " ")
            lines.append(f"  {u['id']}: {what} ({u['title']})")
    else:
        lines.append("Undecided cases: none in this run.")
    lines.append("")
    h = s["handler"]
    if h["checked"]:
        lines.append(f"Right handler picked: {h['right']} of {h['checked']}"
                     + (f" (wrong: {_ids(h['wrong_ids'])})" if h["wrong_ids"] else ""))
    else:
        lines.append("Right handler picked: nothing to check.")
    lines.append(f"Waiting for a model reply (pending): {c['pending']}" + (f" ({_ids(s['pending_ids'])})" if c["pending"] else ""))
    lines.append(f"Broke while running (error): {c['error']}" + (f" ({_ids(s['error_ids'])})" if c["error"] else ""))
    lines.append(f"Not built yet (needs another handler): {c['not_built']}" + (f" ({_ids(s['not_built_ids'])})" if c["not_built"] else ""))
    if info.get("waiting_prompts") is not None:
        lines.append(f"Prompt files waiting for an answer in {info.get('replay_folder')}: {info['waiting_prompts']}")
    m = s["model_use"]
    lines.append("")
    lines.append(f"Model use: {m['calls']} calls for {m['messages']} messages "
                 f"({m['calls_per_message']} per message); "
                 f"{m['input_tokens']} tokens in, {m['output_tokens']} out "
                 f"(about {m['input_tokens_per_message']} in and {m['output_tokens_per_message']} out per message).")
    if m.get("unpriced_models"):
        lines.append("Tokens NOT in the cost (no price in settings.json for): " + ", ".join(m["unpriced_models"]))
    if m.get("usd") is not None:
        lines.append(f"Estimated cost: ${m['usd']:.4f} for {m['messages']} messages "
                     f"(${m['usd_per_message']:.4f} per message){', judge calls included' if info.get('judge') else ''}. "
                     "An estimate from the prices typed into settings.json.")
    j = s["meaning_checks"]
    if j["total"]:
        lines.append(f"Replies judged by meaning: {j['total']} "
                     f"({j['pass']} ok, {j['fail']} not ok, {j['human']} need a human look).")
    if s["failed_on_meaning_ids"]:
        lines.append("Failed because the judge says the reply misses the point: " + _ids(s["failed_on_meaning_ids"]))
    return "\n".join(lines)


def _one_line(value: Any) -> str:
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False)
    return " ".join(text.split()) or "(empty)"


def _reply_line(r: dict[str, Any]) -> str:
    said = f"\"{_one_line(r['reply_text'])}\"" if r["reply_text"] else "(said nothing)"
    if r.get("reaction"):
        said += f"  + reaction {r['reaction']}"
    return said


def report_markdown(records: list[dict[str, Any]], summary: dict[str, Any], info: dict[str, Any] | None = None) -> str:
    info = info or {}
    out = ["# Jarvis understanding test", ""]
    if info:
        out.append(f"Run at {info.get('ran_at', '?')} with model `{info.get('model', '?')}`, "
                   f"handlers: {', '.join(info.get('handlers') or []) or '?'}.")
        out.append("")
    out += ["## Summary", "", "```", summary_text(summary, info), "```", ""]
    out += ["A case passes only when everything is right: the fixed checks (what happened, which tasks were "
            "touched, owner, date, items, the names in the reply) and, where the case says what the reply "
            "should get across, a judge's verdict that it does. A case that passed the fixed checks but was "
            "not judged yet is listed apart and is not counted as passed.", ""]

    failed = [r for r in records if r["state"] == "failed" and r["decided"]]
    out += [f"## Failed cases ({len(failed)})", ""]
    if not failed:
        out += ["None.", ""]
    for r in failed:
        out.append(f"### {r['id']}: {r['title']}  ({r['split']})")
        out.append("")
        for c in r["checks"]:
            if c["hard"] and not c["ok"]:
                out.append(f"- **{c['name']}**: expected {_one_line(c['expected'])}, got {_one_line(c['got'])}")
        out.append(f"- Jarvis said: {_reply_line(r)}")
        for rej in r["rejected"]:
            out.append(f"- An action was refused by the safety checks: {_one_line(rej)}")
        out.append("")

    undecided = [r for r in records if not r["decided"]]
    if undecided:
        out += ["## Undecided cases (not in the pass rate)", ""]
        for r in undecided:
            what = {"recommended": "did what is recommended", "alternative": "did the alternative",
                    "neither": "did neither the recommended answer nor the alternative"}.get(
                        r["matches"], r["state"].replace("_", " "))
            out.append(f"- **{r['id']}** {r['title']}: {what}. Jarvis said: {_reply_line(r)}")
            for c in r["checks"]:
                if c["hard"] and not c["ok"] and r["matches"] == "neither":
                    out.append(f"  - {c['name']}: recommended {_one_line(c['expected'])}, got {_one_line(c['got'])}")
        out.append("")

    meaning = [(r, j) for r in records if r["state"] in GRADED for j in r["needs_judge"]]
    if meaning:
        out += ["## Replies to judge by meaning", "",
                "Each one: what the reply should get across, and what Jarvis said. A case with a reply that is "
                "not judged yet does not count as passed; one the judge calls NOT ok fails.", ""]
        for r, j in meaning:
            verdict = {"pass": "judge: ok", "fail": "judge: NOT ok"}.get(j["verdict"], j["verdict"])
            out.append(f"- **{r['id']}** ({verdict}{': ' + j['reason'] if j.get('reason') else ''})")
            out.append(f"  - should convey: {_one_line(j['should_convey'])}")
            out.append(f"  - Jarvis said: {_one_line(j['reply_text']) if j['reply_text'] else '(said nothing)'}")
        out.append("")

    wrong_handler = [r for r in records if r["handler_ok"] is False]
    if wrong_handler:
        out += ["## Wrong handler picked (reported only)", ""]
        for r in wrong_handler:
            c = next(c for c in r["checks"] if c["name"] == "handler")
            out.append(f"- {r['id']}: expected {c['expected']}, got {c['got']}")
        out.append("")

    errors = [r for r in records if r["state"] == "error"]
    if errors:
        out += ["## Why cases broke", "", "| Kind | Cases |", "|---|---|"]
        out += [f"| {kind} | {count} |" for kind, count in _error_kinds(records).items()]
        out += ["", "rate_limit: more requests than the key's quota allows (try `--pause 5`). busy: Google's "
                "servers were overloaded. timeout: no answer in time. other: not a labelled Gemini error.", ""]
        out += [f"## Errors ({len(errors)})", ""]
        for r in errors:
            out.append(f"- **{r['id']}** {r['title']}: {_one_line(r['error'] or '')}")
        out.append("")

    pending = [r for r in records if r["state"] == "pending"]
    if pending:
        out += [f"## Waiting for a model reply ({len(pending)})", "",
                "The replay folder has a prompt file for each of these, without an answer yet.", ""]
        for r in pending:
            out.append(f"- {r['id']}: {', '.join(r.get('waiting_for') or [])}")
        out.append("")

    not_built = [r for r in records if r["state"] == "not_built"]
    if not_built:
        out += [f"## Not built yet ({len(not_built)})", "",
                "These cases need a handler that was not part of this run.", ""]
        for r in not_built:
            out.append(f"- {r['id']} (needs {r['expected_handler']}): {r['title']}")
        out.append("")

    out += ["## Every case", "", "| Case | Split | Should be | Result | Calls |", "|---|---|---|---|---|"]
    for r in records:
        state = {"unjudged": "fixed checks ok, meaning not judged"}.get(r["state"], r["state"].replace("_", " "))
        state += "" if r["decided"] else " (undecided)"
        out.append(f"| {r['id']} | {r['split']} | {r['expected_outcome']} | {state} | {r['model_calls']} |")
    out.append("")
    return "\n".join(out)


def write_report(records: list[dict[str, Any]], out_folder: Path, info: dict[str, Any] | None = None) -> dict[str, Any]:
    """Write report.md and results.json into `out_folder`; return the summary."""
    out_folder = Path(out_folder)
    out_folder.mkdir(parents=True, exist_ok=True)
    summary = summarize(records)
    (out_folder / "report.md").write_text(report_markdown(records, summary, info), encoding="utf-8")
    payload = {"info": info or {}, "summary": summary, "cases": records}
    (out_folder / "results.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return summary
