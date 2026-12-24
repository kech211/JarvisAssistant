"""What the model calls have cost, read from the call log in the database.

  python -m jarvis.costs                  everything in data/jarvis.db
  python -m jarvis.costs --days 7         the last 7 days only
  python -m jarvis.costs --db other.db    another database file

The prices come from "prices" in settings.json (USD per million tokens, per
model, and "web_search_per_use": USD for each web search the search step ran). They are typed in by hand and prices change: the result is an
estimate, not the invoice.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from jarvis.settings import Settings, load_settings
from jarvis.store import Store

ROOT = Path(__file__).resolve().parent.parent
COUNTED = ("calls", "failed", "input", "cache_read", "cache_write", "output", "web_searches")


def price_entry(model: str, prices: dict[str, dict[str, float]]) -> str | None:
    """The name of the "prices" entry used for a model. The API may report a
    longer id than the one in settings.json (a date at the end), so the
    longest matching start wins."""
    names = [name for name in prices if model and model.startswith(name) and isinstance(prices[name], dict)]
    return max(names, key=len) if names else None


def price_for(model: str, prices: dict[str, dict[str, float]]) -> dict[str, float] | None:
    """The price of a model, or None when it has none."""
    name = price_entry(model, prices)
    return prices[name] if name else None


def cost_of(call: dict[str, Any], settings: Settings) -> float | None:
    """Estimated USD for the tokens of one logged call, or None when its
    model has no price. The fee for web searches is apart: search_fee."""
    price = price_for(call["model"] or "", settings.prices)
    if price is None:
        return None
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.costs", description="What Jarvis's model calls have cost")
    parser.add_argument("--db", default=None, help="SQLite file (default data/jarvis.db)")
    parser.add_argument("--days", type=float, default=None, help="only the last N days (default: everything)")
    parser.add_argument("--root", default=str(ROOT), help="project folder with settings.json (default: this repo)")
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
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
