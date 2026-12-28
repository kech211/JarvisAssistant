"""The owner's page from the command line.

  python -m jarvis.page preview --demo --out page.html   draw pretend tasks into an HTML file
  python -m jarvis.page preview --demo --expenses        the same, with the expenses tab and pretend expenses
  python -m jarvis.page preview --db data/jarvis.db      draw the real task store into an HTML file
  python -m jarvis.page check                            can Jarvis open the Google Sheet?
  python -m jarvis.page sync --once                      one sync round with the Google Sheet
  python -m jarvis.page sync --every 30                  keep syncing, every 30 seconds

The Google Sheet is named by JARVIS_SHEET_ID and JARVIS_SHEET_KEY_FILE in
the environment (see PAGE.md). The preview needs neither.
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jarvis.context import Registry
from jarvis.health import read_health
from jarvis.locations import businesses_dir
from jarvis.page import demo
from jarvis.page.config import load_page_config
from jarvis.page.expenses import wide_tabs
from jarvis.page.preview import to_html
from jarvis.page.sheet import SheetError
from jarvis.page.sync import box_round, run_forever, sync_once
from jarvis.page.view import Connection, draw, when
from jarvis.settings import load_settings
from jarvis.store import Store

ROOT = Path(__file__).resolve().parent.parent.parent
STALE_AFTER = timedelta(minutes=5)
STARTING_FOR = timedelta(minutes=2)
KEEP_GOOD_LOOK = timedelta(minutes=5)  # how long the last good health look is shown when looks fail
idle = time.sleep  # a name of its own, so a test can stand in for the waiting


def read_connection(path: Path | None, now: datetime, started: datetime | None = None) -> Connection:
    """The WhatsApp side keeps a small file up to date:
    {"connected": true, "state": "connected", "at": "2027-01-05T10:00:00+07:00"}.
    No file: unknown. A file that stopped being refreshed: not connected.
    `started` is when this program started: for the first two minutes after
    a restart, "not connected" is shown as "just started" instead, because
    the WhatsApp side restarts at the same time and needs a moment."""
    starting = started is not None and now - started <= STARTING_FOR
    if path is None or not path.exists():
        return Connection(starting=starting)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        seen = when(data.get("at"))
        connected = bool(data.get("connected")) and seen is not None and now - seen <= STALE_AFTER
        return Connection(connected, starting=starting and not connected,
                          listening_only=connected and data.get("state") == "listening_only")
    except (ValueError, OSError, AttributeError, TypeError):
        return Connection(False, starting=starting)


def health_reader(db: Path | str, every: timedelta = timedelta(seconds=60)):
    """A function `(now) -> Health or None` for the alarm rows of the page.
    It looks at most once a minute, however often the page is drawn, and
    gives None instead of failing: the page is then drawn without those rows.

    A look that fails (the data file is locked for a moment, say) is not
    shown at once: the last good look stays for up to five minutes. Without
    that, the rows would vanish and come back, and each time the Sheet
    would be rewritten."""
    last: list = [None, None]  # when it last looked, and what it shows
    good: list = [None, None]  # when a look last worked, and what it saw

    def read(now: datetime):
        if str(db) == ":memory:":
            return None  # a pretend store: there is no data folder to look in
        if last[0] is None or now - last[0] >= every:
            try:
                seen = read_health(Path(db), Path(db).parent, now)
            except Exception:
                seen = None
            if seen is not None and not seen.unknown:
                good[:] = [now, seen]
            elif good[0] is not None and now - good[0] <= KEEP_GOOD_LOOK:
                seen = good[1]
            last[:] = [now, seen]
        return last[1]
    return read


LOOK_AGAIN_SECONDS = 5


def wait_for_businesses(folder: Path) -> None:
    """Come back once the business folders are there.

    On a new install this program starts at the same moment as the WhatsApp
    program, which first has to unpack the private business folders. Until
    then the folder is missing. Stopping would only make the server start
    this program again, with an error in its log each time, so it says so
    once and looks again every few seconds, for as long as it takes.

    "There" means: the folder holds at least one business. Jarvis puts the
    unpacked folder in place in one step, so a folder that is there is whole.
    Anything else that is wrong with it is not waited for: loading stops
    with its own message, as before."""
    said = False
    while not (folder.is_dir() and any(folder.glob("*/business.json"))):
        if not said:
            print("The business folders are not there yet; the page waits for Jarvis to unpack them.", flush=True)
            said = True
        idle(LOOK_AGAIN_SECONDS)


def missing_settings() -> list[str]:
    """Which of the settings for the real Sheet are not there."""
    import os
    missing = [] if os.environ.get("JARVIS_SHEET_ID", "").strip() else ["JARVIS_SHEET_ID"]
    if not any(os.environ.get(name, "").strip() for name in ("JARVIS_SHEET_KEY_JSON", "JARVIS_SHEET_KEY_FILE")):
        missing.append("JARVIS_SHEET_KEY_JSON")
    return missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.page", description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=["preview", "check", "sync"])
    parser.add_argument("--root", default=str(ROOT), help="folder with settings.json and businesses/")
    parser.add_argument("--businesses", default=None, help="folder with the business folders")
    parser.add_argument("--db", default="data/jarvis.db", help="the task store (SQLite file)")
    parser.add_argument("--demo", action="store_true", help="preview: use pretend tasks, not the task store")
    parser.add_argument("--expenses", action="store_true",
                        help="preview --demo: show the expenses tab too, with pretend expenses")
    parser.add_argument("--out", default="page.html", help="preview: where to write the HTML file")
    parser.add_argument("--once", action="store_true", help="sync: one round, then stop")
    parser.add_argument("--every", type=float, default=30, help="sync: seconds between rounds")
    parser.add_argument("--connection-file", default=None, help="file the WhatsApp side keeps up to date")
    args = parser.parse_args(argv)

    root = Path(args.root)
    folder = Path(args.businesses or businesses_dir(root))
    if args.command == "sync" and not args.once:
        wait_for_businesses(folder)  # only the program that keeps running; a person at a keyboard is told at once
    registry = Registry.load(root, folder)
    config = load_page_config(root)
    settings = load_settings(root)  # the knowledge box takes its size limits from the caps
    now = datetime.now(timezone.utc)
    status_file = Path(args.connection_file) if args.connection_file else None

    if args.command == "preview":
        store = Store(":memory:" if args.demo else args.db)
        if args.demo:
            demo.seed(registry, store, now)
            if args.expenses:
                # In this picture only, every business keeps an expense book,
                # whatever its business.json says. Nothing is saved anywhere.
                registry = Registry([replace(b, features=tuple(dict.fromkeys((*b.features, "expenses"))))
                                     for b in registry.all()])
                demo.seed_expenses(registry, store, now)
        page = draw(registry, store, now, config, draw_id="preview", connection=read_connection(status_file, now))
        Path(args.out).write_text(to_html(page), encoding="utf-8")
        print(f"wrote {args.out}")
        return 0

    from jarvis.page.google_sheet import GoogleSheet
    missing = missing_settings()
    if missing and args.command == "sync" and not args.once:
        # On a server this command is restarted whenever it stops. Stopping
        # here would restart it for ever, so it waits instead, doing nothing.
        print(f"page sync is idle: {' and '.join(missing)} not set. Set them and restart to switch the page on.",
              flush=True)
        while True:
            idle(3600)
    try:
        # With no business that keeps expenses this is GoogleSheet(): every request as before.
        sheet = GoogleSheet(wide=wide_tabs(registry, config))
        if args.command == "check":
            print("Jarvis can open the Sheet. Tabs: " + (", ".join(sheet.read()) or "(none yet)"))
            return 0
        store = Store(args.db)
        health = health_reader(args.db)
        if args.once:
            report = sync_once(registry, store, sheet, now, config, connection=read_connection(status_file, now),
                               health=health(now))
            print(f"saved {len(report.applied)} edits, {len(report.conflicts)} clashes, {len(report.rejected)} "
                  f"refused, page {'redrawn' if report.wrote else 'left as it was'}"
                  + (f", sheet problem: {report.error}" if report.error else ""))
            if not report.error:
                box_round(registry, store, sheet, now, config, settings)
            return 1 if report.error else 0
    except SheetError as problem:
        print(f"Sheet problem: {problem}")
        return 1
    run_forever(registry, store, sheet, config, every_seconds=args.every, settings=settings, health=health,
                connection=lambda: read_connection(status_file, datetime.now(timezone.utc), started=now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
