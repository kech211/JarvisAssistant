"""What the model calls have cost, read from the call log in the database.

  python -m jarvis.costs                  everything in data/jarvis.db
  python -m jarvis.costs --days 7         the last 7 days only
  python -m jarvis.costs --db other.db    another database file
  python -m jarvis.costs --detail         the table, then the detail: cost per business, group, role and
                                          model, what the calls led to, time between calls, retries

The prices come from "prices" in settings.json (USD per million tokens, per
model, and "web_search_per_use": USD for each web search the search step ran). They are typed in by hand and prices change: the result is an
estimate, not the invoice.
"""

from __future__ import annotations

import argparse
import logging
import math
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from jarvis.settings import Settings, load_settings
from jarvis.store import Store

log = logging.getLogger("jarvis")

ROOT = Path(__file__).resolve().parent.parent
# USD per million tokens for a model that settings.json has no price for. Far
# above any model in use, so an unlisted model can only be counted too high.
# Where settings.json names a dearer model still, that one's price counts.
# (The spending counter uses it for a model without a price; here it also
# fills the gaps of a price entry that is not complete.)
UNKNOWN_MODEL = {"input": 12.50, "output": 50.0, "cache_read": 0.25, "cache_write": 25.0}
NEEDED = ("input", "output")  # a price entry cannot be used without these two
_SAID_INCOMPLETE: set[str] = set()  # the entries already named in the log, so each is named once
COUNTED = ("calls", "failed", "input", "cache_read", "cache_write", "output", "web_searches")
# The detail: the calls whose outcome is asked for, and what an outcome can be.
SPECIALISTS = ("assistant", "sop_expert", "researcher")
# A router call "went on" when its message also has one of these calls (the Researcher's first step counts).
AFTER_ROUTER = (*SPECIALISTS, "researcher_query")
OUTCOMES = ("task change", "reply only", "neither", "failed")
NO_GROUP = "group not known"  # the call's message is not on record, or its id is in two groups at the same second


def price_entry(model: str, prices: dict[str, dict[str, float]]) -> str | None:
    """The name of the "prices" entry used for a model. The API may report a
    longer id than the one in settings.json (a date at the end), so the
    longest matching start wins."""
    names = [name for name in prices if model and model.startswith(name) and isinstance(prices[name], dict)]
    return max(names, key=len) if names else None


def _is_price(usd: Any) -> bool:
    return type(usd) in (int, float) and math.isfinite(usd) and usd >= 0


def dearest_price(prices: dict[str, Any]) -> dict[str, float]:
    """For each kind of token, the highest price found in "prices" or in UNKNOWN_MODEL."""
    price = dict(UNKNOWN_MODEL)
    for entry in prices.values():
        if not isinstance(entry, dict):
            continue
        for kind, usd in entry.items():
            if _is_price(usd) and usd > price.get(kind, 0):
                price[kind] = float(usd)
    return price


def price_for(model: str, prices: dict[str, dict[str, float]]) -> dict[str, float] | None:
    """The price of a model, or None when it has none.

    An entry that was typed in without an "input" or an "output" price (or
    with something that is not a number there) must not stop Jarvis: what
    is missing is taken from the dearest price of all, so the cost can only
    come out too high, and the log says so once per entry."""
    name = price_entry(model, prices)
    if name is None:
        return None
    price = {kind: usd for kind, usd in prices[name].items() if _is_price(usd)}
    missing = [kind for kind in NEEDED if kind not in price]
    if not missing:
        return price
    if name not in _SAID_INCOMPLETE:
        _SAID_INCOMPLETE.add(name)
        log.warning('The price of "%s" in settings.json has no %s price. Until it is typed in, everything that is'
                    " missing there is counted at the dearest price of all, so the cost can only come out too high.",
                    name, " and no ".join(missing))
    return {**dearest_price(prices), **price}


def cost_of(call: dict[str, Any], settings: Settings) -> float | None:
    """Estimated USD for the tokens of one logged call, or None when its
    model has no price. The fee for web searches is apart: search_fee."""
    price = price_for(call["model"] or "", settings.prices)
    return None if price is None else cost_at(call, price, settings)


def cost_at(call: dict[str, Any], price: dict[str, float], settings: Settings) -> float:
    """USD for the tokens of one call at a given price. This is the one
    place where tokens become dollars: the report uses it, and so does the
    spending counter (jarvis/whatsapp/budget.py), so the two cannot drift apart."""
    parts = _parts(call)
    write_price = price.get("cache_write", price["input"])
    if settings.cache_ttl.get(call["role"]) == "1h":
        # Keeping the cache for an hour costs more to write: twice the input price.
        write_price = price.get("cache_write_1h", 2 * price["input"])
    return (parts["input"] * price["input"] + parts["output"] * price["output"]
            + parts["cache_read"] * price.get("cache_read", price["input"])
            + parts["cache_write"] * write_price) / 1_000_000


def search_fee(call: dict[str, Any], settings: Settings) -> float:
    """USD for the web searches of one logged call. The fee is the same for
    every model, so it is known also when the model has no token price."""
    return (call.get("web_searches") or 0) * settings.web_search_per_use


def _parts(call: dict[str, Any]) -> dict[str, int]:
    """The log stores the whole prompt as input_tokens. Take the cached
    parts out, because each of the three has its own price."""
    read, write = call["cached_tokens"] or 0, call["cache_write_tokens"] or 0
    return {"calls": 1, "failed": 0 if call["ok"] else 1, "input": max((call["input_tokens"] or 0) - read - write, 0),
            "cache_read": read, "cache_write": write, "output": call["output_tokens"] or 0,
            "web_searches": call.get("web_searches") or 0}


def _within(stamp: str | None, since: datetime | None) -> bool:
    if since is None:
        return True
    try:
        moment = datetime.fromisoformat(stamp or "")
    except ValueError:
        return False
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)) >= since


def summarize(store: Store, settings: Settings, days: float | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Totals per role and overall. `days` keeps only the last N days."""
    since = None if days is None else (now or datetime.now(timezone.utc)) - timedelta(days=days)
    roles: dict[str, dict[str, Any]] = {}
    unpriced: set[str] = set()
    for call in store.all_model_calls():
        if not _within(call["at"], since):
            continue
        row = roles.setdefault(call["role"] or "?", {**dict.fromkeys(COUNTED, 0), "usd": 0.0})
        for name, amount in _parts(call).items():
            row[name] += amount
        row["usd"] += search_fee(call, settings)
        usd = cost_of(call, settings)
        if usd is None:
            unpriced.add(call["model"] or "(no model name)")
        else:
            row["usd"] += usd
    total = {name: sum(row[name] for row in roles.values()) for name in (*COUNTED, "usd")}
    messages = sum(1 for at in store.incoming_message_times() if _within(at, since))
    return {"roles": roles, "total": total, "messages": messages, "unpriced": sorted(unpriced),
            "per_message": total["usd"] / messages if messages else None}


def report(summary: dict[str, Any], title: str) -> str:
    """The summary as plain text."""
    lines = [title, ""]
    if not summary["roles"]:
        return "\n".join(lines + ["No model calls are on record for this period."])
    head = ("Role", "Calls", "Failed", "Input", "Cache read", "Cache write", "Output", "Web searches", "Est. cost")
    rows = [(role, *_cells(row)) for role, row in sorted(summary["roles"].items())]
    rows.append(("TOTAL", *_cells(summary["total"])))
    widths = [max(len(str(line[i])) for line in [head, *rows]) for i in range(len(head))]
    for line in [head, *rows]:
        if line[0] == "TOTAL":
            lines.append("  ".join("-" * width for width in widths))
        lines.append("  ".join(str(cell).ljust(width) if i == 0 else str(cell).rjust(width)
                               for i, (cell, width) in enumerate(zip(line, widths))))
    lines += ["", "Token columns: Input is the part of the prompts paid at the full price, Cache read the part",
              "reused cheaply, Cache write the part stored for reuse, Output what the model wrote.",
              "Web searches are not tokens: each one the search step ran has a fixed fee, included in the cost.", "",
              f"Incoming messages: {summary['messages']:,}"]
    if summary["per_message"] is not None:
        lines.append(f"Average cost per incoming message: ${summary['per_message']:.4f}")
    if summary["unpriced"]:
        lines.append("Tokens NOT in the cost (no price in settings.json for): " + ", ".join(summary["unpriced"]))
    lines.append('This is an estimate. The prices are typed into settings.json ("prices"): check current prices.')
    return "\n".join(lines)


def _cells(row: dict[str, Any]) -> tuple[str, ...]:
    return (*(f"{row[name]:,}" for name in COUNTED), f"${row['usd']:.4f}")


# --- the detail -------------------------------------------------------------
def _instant(stamp: str | None) -> datetime | None:
    """A stored time as a moment that can be compared across time zones."""
    try:
        moment = datetime.fromisoformat(stamp or "")
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _share(part: float, whole: float) -> float | None:
    return part / whole if whole else None


def detail(store: Store, settings: Settings, days: float | None = None, now: datetime | None = None) -> dict[str, Any]:
    """The numbers of the detailed report. `days` keeps only the last N days.

    Only sums and counts come out: business keys, role and model names, and
    groups as "group 1", "group 2", ... per business (in the order the
    groups first appeared). No message text, name, group id or message id.

    Which message a call belongs to. The call log names the business and the
    message id, not the group, and the same message id can turn up in two
    groups of one business. So: an id found in one group is that message. An
    id found in several is told apart by its time (a call is logged with its
    message's own time); when that still leaves a doubt, the call is counted
    once under "group not known" and never in two groups. A task change or a
    reply for such a shared id is matched the same way, by time or by group."""
    since = None if days is None else (now or datetime.now(timezone.utc)) - timedelta(days=days)
    more = store.cost_detail_rows(_apology())
    places: dict[tuple[str, str], list[tuple[str, datetime | None]]] = {}  # (business, message id) -> where and when
    labels: dict[str, dict[str, str]] = {}  # business -> group id -> "group N"
    free_route: dict[str, int] = {}
    for row in more["messages"]:
        numbered = labels.setdefault(row["business"], {})
        numbered.setdefault(row["group_id"], f"group {len(numbered) + 1}")
        places.setdefault((row["business"], row["message_id"]), []).append((row["group_id"], _instant(row["sent_at"])))
        if row["free_route"] and _within(row["sent_at"], since):
            free_route[row["business"]] = free_route.get(row["business"], 0) + 1
    changed: dict[tuple[str, str], list[datetime | None]] = {}
    for row in more["task_changes"]:
        changed.setdefault((row["business"], row["message_id"]), []).append(_instant(row["at"]))
    replied: dict[tuple[str, str], list[tuple[str, datetime | None]]] = {}
    for row in more["replies"]:
        replied.setdefault((row["business"], row["message_id"]), []).append((row["group_id"], _instant(row["at"])))

    def empty() -> dict[str, Any]:
        return {**dict.fromkeys(COUNTED, 0), "usd": 0.0}

    def cells() -> dict[str, dict[str, Any]]:
        return {name: {"calls": 0, "usd": 0.0} for name in OUTCOMES}

    total = empty()
    by_business: dict[str, Any] = {}
    by_group: dict[str, dict[str, Any]] = {}
    by_role: dict[str, Any] = {}
    by_model: dict[str, Any] = {}
    outcomes_by_role: dict[str, Any] = {}
    outcomes_by_business: dict[str, dict[str, Any]] = {}
    router = {"calls": 0, "went_on": 0, "quiet": 0, "failed": 0}
    # (business, role) -> its calls as (when, on the real clock?, which message). "When" is the moment the
    # call was made (`called_at`); for a call logged before that was recorded, the time of its message.
    times: dict[tuple[str, str], list[tuple[datetime, bool, tuple[Any, Any]]]] = {}
    speed: dict[str, dict[str, Any]] = {}
    unpriced: set[str] = set()
    calls = [call for call in store.all_model_calls() if _within(call["at"], since)]
    went_on = {(call["business"], call["message_id"], call["at"]) for call in calls if call["role"] in AFTER_ROUTER}
    for call in calls:
        business, role, key = call["business"], call["role"] or "?", (call["business"], call["message_id"])
        when = _instant(call["at"])
        found = places.get(key, [])
        shared = len(found) > 1  # the id is in more than one group: tell them apart by time
        groups = {group for group, sent in found if not shared or sent == when}
        group = groups.pop() if len(groups) == 1 else None
        usd = cost_of(call, settings)
        if usd is None:
            unpriced.add(call["model"] or "(no model name)")
        usd = (usd or 0.0) + search_fee(call, settings)
        label = labels.get(business, {}).get(group, NO_GROUP) if group is not None else NO_GROUP
        for row in (total, by_business.setdefault(business, empty()), by_role.setdefault(role, empty()),
                    by_model.setdefault(call["model"] or "(no model name)", empty()),
                    by_group.setdefault(business, {}).setdefault(label, empty())):
            for name, amount in _parts(call).items():
                row[name] += amount
            row["usd"] += usd
        if role in SPECIALISTS:
            if not call["ok"]:
                result = "failed"
            elif any(not shared or at == when for at in changed.get(key, [])):
                result = "task change"
            elif any((to == group) if group is not None else (not shared or at == when)
                     for to, at in replied.get(key, [])):
                result = "reply only"
            else:
                result = "neither"
            for table in (outcomes_by_role.setdefault(role, cells()),
                          outcomes_by_business.setdefault(business, {}).setdefault(role, cells())):
                table[result]["calls"] += 1
                table[result]["usd"] += usd
        if role == "router":
            router["calls"] += 1
            passed = "failed" if not call["ok"] else (
                "went_on" if (business, call["message_id"], call["at"]) in went_on else "quiet")
            router[passed] += 1
        called = _instant(call.get("called_at"))
        if called is not None or when is not None:
            times.setdefault((business, role), []).append(
                (called or when, called is not None, (call["message_id"], call["at"])))
        timing = speed.setdefault(role, {"calls": 0, "retried": 0, "failed": 0, "timed": 0, "untimed": 0, "seconds": []})
        timing["calls"] += 1
        timing["retried"] += 1 if (call.get("attempts") or 1) > 1 else 0
        timing["failed"] += 0 if call["ok"] else 1
        if call.get("seconds") is None:
            timing["untimed"] += 1  # logged before the column existed: how long it took is not known
        else:
            timing["timed"] += 1
            timing["seconds"].append(float(call["seconds"]))
    for timing in speed.values():
        seconds = timing.pop("seconds")
        timing["avg_seconds"] = sum(seconds) / len(seconds) if seconds else None
        timing["max_seconds"] = max(seconds) if seconds else None

    gaps: dict[str, dict[str, Any]] = {}
    gap_basis = {"call_times": 0, "message_times": 0}  # how many gaps were measured on which kind of time
    for (business, role), moments in sorted(times.items()):
        moments.sort(key=lambda entry: entry[0])
        apart = []
        for (earlier, clocked, message), (later, also_clocked, next_message) in zip(moments, moments[1:]):
            exact = clocked and also_clocked
            if not exact and message == next_message:
                # Two calls for one message, and only the message's time to go by: they would look
                # like two messages that came 0 seconds apart. How far apart the calls were is not known.
                continue
            apart.append((later - earlier).total_seconds())
            gap_basis["call_times" if exact else "message_times"] += 1
        gaps.setdefault(business, {})[role] = {
            "gaps": len(apart),
            "within_5m": _share(sum(1 for gap in apart if gap <= 300), len(apart)),
            "within_60m": _share(sum(1 for gap in apart if gap <= 3600), len(apart)),
            "median_seconds": statistics.median(apart) if apart else None}

    # The messages that changed a task: each one once, however many tasks it touched.
    # (An edit on the owner's page or a routine duty is not a message: its mark is not a message id.)
    useful: dict[str, set[Any]] = {}
    for (business, message_id), moments in changed.items():
        if (business, message_id) not in places:
            continue
        for moment in moments:
            if since is None or (moment is not None and moment >= since):
                useful.setdefault(business, set()).add((message_id, moment))
    messages = sum(len(found) for found in useful.values())
    per_business = {business: {"messages": len(useful.get(business, ())), "usd": row["usd"],
                               "usd_per": _share(row["usd"], len(useful.get(business, ())))}
                    for business, row in by_business.items()}
    idle = outcomes_by_role.get("assistant", cells())
    asked, asked_usd = sum(cell["calls"] for cell in idle.values()), sum(cell["usd"] for cell in idle.values())
    return {
        "since": since.isoformat(timespec="seconds") if since else None,
        "total": total, "by_business": by_business, "by_group": by_group, "by_role": by_role, "by_model": by_model,
        "outcomes": {"by_role": outcomes_by_role, "by_business": outcomes_by_business},
        "assistant_neither": {"calls": idle["neither"]["calls"], "of": asked,
                              "share": _share(idle["neither"]["calls"], asked), "usd": idle["neither"]["usd"],
                              "of_usd": asked_usd, "usd_share": _share(idle["neither"]["usd"], asked_usd)},
        "router": router,
        "useful": {"messages": messages, "usd": total["usd"], "usd_per": _share(total["usd"], messages),
                   "by_business": per_business},
        "gaps": gaps, "gap_basis": gap_basis, "speed": speed, "free_route": free_route, "unpriced": sorted(unpriced),
    }


def _apology() -> str:
    """The fixed line Jarvis sends when a turn failed. It is not counted as a reply."""
    from jarvis import reply_policy
    return reply_policy.TROUBLE


def _table(head: tuple[str, ...], rows: list[tuple[Any, ...]], left: int = 1) -> list[str]:
    """Rows as lines of text: the first `left` columns to the left, the numbers to the right."""
    widths = [max(len(str(line[i])) for line in [head, *rows]) for i in range(len(head))]
    return ["  ".join(str(cell).ljust(width) if i < left else str(cell).rjust(width)
                      for i, (cell, width) in enumerate(zip(line, widths))) for line in [head, *rows]]


def _percent(share: float | None) -> str:
    return "n/a" if share is None else f"{share * 100:.0f}%"


def _usd(amount: float | None) -> str:
    return "n/a" if amount is None else f"${amount:.4f}"


def _span(seconds: float | None) -> str:
    """A length of time in the unit that reads best."""
    if seconds is None:
        return "n/a"
    if seconds < 120:
        return f"{seconds:.0f} s"
    return f"{seconds / 60:.0f} min" if seconds < 7200 else f"{seconds / 3600:.1f} h"


def detail_report(d: dict[str, Any]) -> str:
    """The detail as plain text, in sections, for a terminal or a log."""
    lines = ["Detail of the model costs" + (f" (since {d['since']})" if d["since"] else ""), ""]
    if not d["total"]["calls"]:
        lines.append("No model calls are on record for this period.")
        if d["free_route"]:
            lines += ["", *_free_route_lines(d)]
        return "\n".join(lines)
    usage = ("Calls", "Failed", "Input", "Cache read", "Cache write", "Output", "Web searches", "Est. cost")

    def section(title: str, name: str, rows: list[tuple[Any, ...]], left: int = 1) -> None:
        lines.extend([title, *_table((*name.split("|"), *usage), rows, left), ""])

    section("By business", "Business", [(key, *_cells(row)) for key, row in sorted(d["by_business"].items())])
    section("By group (numbered per business in the order the groups first appeared; no ids, no names)",
            "Business|Group", [(business, label, *_cells(row)) for business, groups in sorted(d["by_group"].items())
                               for label, row in sorted(groups.items())], left=2)
    section("By role", "Role", [(role, *_cells(row)) for role, row in sorted(d["by_role"].items())])
    section("By model", "Model", [(model, *_cells(row)) for model, row in sorted(d["by_model"].items())])

    idle = d["assistant_neither"]
    lines += ["What the specialist calls led to",
              f"Assistant calls that led to neither a task change nor a reply: {idle['calls']:,} of {idle['of']:,}"
              f" ({_percent(idle['share'])}), {_usd(idle['usd'])} of {_usd(idle['of_usd'])}"
              f" ({_percent(idle['usd_share'])})."]
    rows = []
    for business, roles in [("all", d["outcomes"]["by_role"]), *sorted(d["outcomes"]["by_business"].items())]:
        for role, found in sorted(roles.items()):
            calls = sum(cell["calls"] for cell in found.values())
            for name in OUTCOMES:
                rows.append((business, role, name, f"{found[name]['calls']:,}",
                             _percent(_share(found[name]["calls"], calls)), _usd(found[name]["usd"])))
    lines += _table(("Business", "Role", "Outcome", "Calls", "Share", "Est. cost"), rows, left=3)
    lines += ['"task change": the message made or changed a task. "reply only": Jarvis answered or reacted, no task',
              'changed (the fixed apology after a failure is not counted as a reply). "failed": the call gave no usable answer.',
              ""]

    router = d["router"]
    lines += [f"Router: {router['calls']:,} calls. Went on to a specialist: {router['went_on']:,}."
              f" Stayed quiet: {router['quiet']:,}. Failed: {router['failed']:,}.", ""]

    useful = d["useful"]
    lines += ["Cost per message that changed a task (all model costs divided by those messages)",
              *_table(("Business", "Messages", "Est. cost", "Cost per message"),
                      [*((business, f"{row['messages']:,}", _usd(row["usd"]), _usd(row["usd_per"]))
                         for business, row in sorted(useful["by_business"].items())),
                       ("all", f"{useful['messages']:,}", _usd(useful["usd"]), _usd(useful["usd_per"]))]), ""]

    lines += ["Time between calls of the same role (this decides how long a cached prompt is worth keeping)",
              *_table(("Business", "Role", "Gaps", "Within 5 min", "Within 60 min", "Median gap"),
                      [(business, role, f"{row['gaps']:,}", _percent(row["within_5m"]), _percent(row["within_60m"]),
                        _span(row["median_seconds"]))
                       for business, roles in sorted(d["gaps"].items()) for role, row in sorted(roles.items())], left=2),
              *_gap_lines(d), ""]

    lines += ["Retries and speed",
              *_table(("Role", "Calls", "Tried again", "Failed", "Timed", "Not timed", "Average", "Longest"),
                      [(role, f"{row['calls']:,}", f"{row['retried']:,}", f"{row['failed']:,}", f"{row['timed']:,}",
                        f"{row['untimed']:,}",
                        "unknown" if row["avg_seconds"] is None else f"{row['avg_seconds']:.1f} s",
                        "unknown" if row["max_seconds"] is None else f"{row['max_seconds']:.1f} s")
                       for role, row in sorted(d["speed"].items())]),
              '"Not timed": calls logged before the time was recorded. They are left out of the average, and whether',
              "they were tried again is not known either.", ""]

    lines += [*_free_route_lines(d), ""]
    if d["unpriced"]:
        lines.append("Tokens NOT in the cost (no price in settings.json for): " + ", ".join(d["unpriced"]))
    lines += ["Calls logged before cache writes were recorded count those tokens as plain input, so their cost is a",
              'little low. This is an estimate. The prices are typed into settings.json ("prices"): check current prices.']
    return "\n".join(lines)


def _gap_lines(d: dict[str, Any]) -> list[str]:
    """Exactly what the gap figures measure."""
    basis = d.get("gap_basis") or {}
    exact, rough = basis.get("call_times", 0), basis.get("message_times", 0)
    lines = ["Measured between the moments two calls in a row were made (same business, same role), on the server's",
             "clock. Every call counts, also a failed one and a second call for the same message."]
    if rough:
        lines += [f"{rough:,} of the {exact + rough:,} gaps had to be measured differently: a call logged before the"
                  " moment of the call was",
                  "recorded is placed at the time of its message. Two such calls for one message are not counted as a gap."]
    return lines


def _free_route_lines(d: dict[str, Any]) -> list[str]:
    answered = ", ".join(f"{business} {count:,}" for business, count in sorted(d["free_route"].items()))
    return ["Answered without a model call (fixed code, the free route), per business: " + (answered or "none")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.costs", description="What Jarvis's model calls have cost")
    parser.add_argument("--db", default=None, help="SQLite file (default data/jarvis.db)")
    parser.add_argument("--days", type=float, default=None, help="only the last N days (default: everything)")
    parser.add_argument("--root", default=str(ROOT), help="project folder with settings.json (default: this repo)")
    parser.add_argument("--detail", action="store_true",
                        help="after the table: cost per business, group, role and model, what the calls led to,"
                             " time between calls, retries (sums only: no text, names or ids)")
    args = parser.parse_args(argv)
    root = Path(args.root)
    db = Path(args.db) if args.db else root / "data" / "jarvis.db"
    if not db.exists():  # opening would create an empty file: say it plainly instead
        print(f"There is no database at {db}. Use --db to say where it is.")
        return 1
    settings = load_settings(root)
    store = Store(db, busy_timeout_ms=int(settings.caps["sqlite_busy_timeout_ms"]))
    period = "all time" if args.days is None else f"last {args.days:g} days"
    print(report(summarize(store, settings, args.days), f"Jarvis model costs, {period} ({db})"))
    if args.detail:
        print()
        print(detail_report(detail(store, settings, args.days)))
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
