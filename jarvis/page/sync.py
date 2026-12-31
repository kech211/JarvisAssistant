"""One round of keeping the page and the task store in step.

  read the page -> save the owner's edits into the store -> draw the page
  from the store -> write it back, unless nothing changed.

The store is the truth: the page is always redrawn from it. An edit that
could not be used is not lost silently: the owner finds a line about it on
the page.

One gap cannot be closed from outside a Google Sheet: the owner changing a
cell in the instant between Jarvis's look and Jarvis's write. So right
before writing, Jarvis looks once more. If anything moved, it starts the
round again with the new edits instead of writing over them.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from jarvis import routines
from jarvis.context import Registry
from jarvis.page.box import sync_box
from jarvis.page.config import PageConfig, words
from jarvis.page.edits import apply_edits, expire_pushes
from jarvis.page.expenses import wide_tabs
from jarvis.page.model import COLUMNS, RowTag, TAG_COL, Tab, Value
from jarvis.page.sheet import Grid, Sheet, SheetError
from jarvis.page.view import HEARTBEAT_COL, HEARTBEAT_ROW, Connection, draw
from jarvis.settings import Settings
from jarvis.store import Store

MAX_ATTEMPTS = 3


@dataclass
class SyncReport:
    applied: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    wrote: bool = False
    attempts: int = 0
    error: str | None = None  # set when the sheet could not be read or written
    routine_problems: list[str] = field(default_factory=list)  # businesses whose routine duties could not be made


def _new_id() -> str:
    return uuid.uuid4().hex[:10]


def _comparable(rows: list[list[Value]], heartbeat: bool, width: int = COLUMNS) -> list[list[Any]]:
    """Rows in a shape that ignores what does not matter: the drawing id in
    the tags, the "page checked" time, and empty space at the edges.
    `width`: how many columns the tab has."""
    out = []
    for index, row in enumerate(rows):
        cells: list[Any] = list(row[:width]) + [""] * (width - len(row))
        tag = RowTag.parse(cells[TAG_COL])
        if tag is not None:
            cells[TAG_COL] = (tag.kind, tag.business, tag.task_id, tuple(sorted(tag.fields.items())),
                              tuple(sorted((c, repr(v)) for c, v in tag.drawn.items())),
                              tuple(sorted((k, repr(v)) for k, v in tag.base.items())))
        if heartbeat and index == HEARTBEAT_ROW:
            cells[HEARTBEAT_COL] = ""
        out.append([c.strip() if isinstance(c, str) else c for c in cells])
    while out and all(c == "" for c in out[-1]):
        out.pop()
    return out


def page_matches(page: list[Tab], seen: Grid) -> bool:
    """True when the sheet already shows this page."""
    return all(tab.name in seen and _comparable(tab.values(), n == 0, tab.columns)
               == _comparable(seen[tab.name], n == 0, tab.columns) for n, tab in enumerate(page))


def make_routines(registry: Registry, store: Store, now: datetime) -> list[str]:
    """Today's routine duties become ordinary tasks, for every business.
    Fixed code: no model call, nothing sent. A problem with one business is
    returned as a line of text and never stops the others or the page."""
    problems = []
    for business in registry.all():
        try:
            routines.ensure_routines(store.for_business(business.key), business, now)
        except Exception as problem:
            problems.append(f"{business.key}: {problem!r}")
    return problems


def sync_once(registry: Registry, store: Store, sheet: Sheet, now: datetime, config: PageConfig | None = None, *,
              connection: Connection | None = None, new_id: Callable[[], str] = _new_id,
              health: Any = None) -> SyncReport:
    """`health`: one look from `jarvis.health.read_health` for the alarm rows, or None."""
    config = config or PageConfig()
    w = words(config)
    report = SyncReport()
    own_tabs = {w[key] for key in ("tab_today", "tab_all", "tab_done", "tab_notes")}
    own_tabs |= set(wide_tabs(registry, config))  # the expenses tab, only when a business has the feature
    try:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            report.attempts = attempt
            seen = sheet.read()
            # Only Jarvis's own tabs are looked at. A copy the owner made, or
            # tabs left from another language, are his and are left alone.
            ours = {name: rows for name, rows in seen.items() if name in own_tabs}
            outcome = apply_edits(registry, store, ours, now, w)
            report.applied += outcome.applied
            report.conflicts = outcome.conflicts
            report.rejected = outcome.rejected
            if outcome.busy:
                report.error = "the task store was busy; edits stay on the page for the next round"
                return report
            # After the edits, so a duty ticked "done" on the page is closed
            # before today's duties are made. Safe to repeat: made once a day.
            report.routine_problems = make_routines(registry, store, now)
            if config.push_lasts_until_midnight:
                expire_pushes(registry, store, now)
            page = draw(registry, store, now, config, draw_id=new_id(), connection=connection, health=health)
            if page_matches(page, seen):
                stamp = page[0].rows[HEARTBEAT_ROW][HEARTBEAT_COL].value
                shown = seen[page[0].name][HEARTBEAT_ROW]
                if len(shown) <= HEARTBEAT_COL or shown[HEARTBEAT_COL] != stamp:
                    sheet.touch(page[0].name, HEARTBEAT_ROW, HEARTBEAT_COL, str(stamp))
                return report
            if sheet.read() != seen:
                continue  # the owner edited while Jarvis worked: take those edits in first
            sheet.write(page)
            report.wrote = True
            return report
        # The page kept moving. Leave it; the next round picks everything up.
    except SheetError as problem:
        report.error = str(problem)
    return report


def box_round(registry: Registry, store: Store, sheet: Sheet, now: datetime, config: PageConfig | None = None,
              settings: Settings | None = None, log: Callable[[str], None] = print,
              last_problem: str | None = None) -> str | None:
    """The knowledge box, read once. Always AFTER sync_once has returned and
    never inside it: setting a status cell there would look like the owner
    editing while Jarvis worked. Never raises. Returns the problem of this
    round (None when fine); the same problem as last round is not logged again."""
    try:
        report = sync_box(registry, store, sheet, now, config, settings)
        problem = report.problem
        if report.created:
            log("knowledge box: the tab was made")
        for business, count in report.saved.items():
            log(f"knowledge box: {count} rows read for {business}")
    except Exception as broken:  # never let the page loop die over the box
        problem = repr(broken)
    if problem and problem != last_problem:
        log(f"knowledge box problem: {problem}")
    return problem


def run_forever(registry: Registry, store: Store, sheet: Sheet, config: PageConfig | None = None, *,
                every_seconds: float = 30, connection: Callable[[], Connection] | None = None,
                log: Callable[[str], None] = print, settings: Settings | None = None,
                health: Callable[[datetime], Any] | None = None) -> None:
    """Sync again and again. A failed round is logged and the next one tries afresh.
    `health(now)` gives the look for the alarm rows (None: the page is drawn without them)."""
    healthy: bool | None = None  # None: no round finished yet
    box_problem: str | None = None
    while True:
        try:
            now = datetime.now(timezone.utc)
            report = sync_once(registry, store, sheet, now, config,
                               connection=connection() if connection else None,
                               health=health(now) if health else None)
            for line in report.routine_problems:
                log(f"page sync: routine duties not made for {line}")
            if report.error or report.applied or report.conflicts or report.rejected:
                log(f"page sync: {len(report.applied)} saved, {len(report.conflicts)} clashes, "
                    f"{len(report.rejected)} refused" + (f", sheet problem: {report.error}" if report.error else ""))
            # Say once that all is well: at the first good round, and again
            # after trouble has passed. A quiet log then means "still fine".
            if not report.error and healthy is not True:
                log(f"page sync is working: the Sheet was read and {'redrawn' if report.wrote else 'is up to date'}; "
                    f"checking every {every_seconds:g} seconds")
            healthy = not report.error
            if not report.error:  # a sheet or store in trouble is left alone until the next round
                box_problem = box_round(registry, store, sheet, datetime.now(timezone.utc), config, settings, log,
                                        box_problem)
        except Exception as problem:  # never let the loop die
            healthy = False
            log(f"page sync failed: {problem!r}")
        time.sleep(every_seconds)
