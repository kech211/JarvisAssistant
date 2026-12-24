"""The knowledge box: a tab of the owner's page where he types what Jarvis
should know, one thing per row. The SOP expert reads it from the store, so
a row typed here is known within about a minute and without a restart.

THE OWNER'S TEXT IN THIS TAB IS THE ORIGINAL. Unlike the task tabs, which
are redrawn from the store, this tab is never redrawn, never cleared and
never written over. Jarvis writes here in two cases only:
  - the tab does not exist at all: it is made once, with a short how-to;
  - the status cell (column C) of a row, one cell at a time, and only when
    it does not already say the right thing.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from jarvis.context import Registry
from jarvis.page.config import WORDS, PageConfig, words
from jarvis.page.model import HEADER, NOTE, TITLE, Cell, Tab
from jarvis.page.sheet import Sheet, SheetError
from jarvis.settings import Settings
from jarvis.store import Store

TOPIC_COL, TEXT_COL, STATUS_COL, BUSINESS_COL = 0, 1, 2, 3
BOX_COLUMNS = 4
WIDTHS = (180, 520, 220, 120)
TEMPLATE_ROWS = 200  # the tab is made this long, so there is room to type
HEADER_WITHIN_ROWS = 10  # the header row is looked for this far down
EXAMPLE_MARKS = ("contoh", "example")  # a topic starting like this is an example, never knowledge
MAX_TOUCHES = 40  # status cells set in one round (Google limits writes per minute); the rest follow next round


@dataclass
class BoxReport:
    created: bool = False  # the tab did not exist and was made
    saved: dict[str, int] = field(default_factory=dict)  # business key -> rows now known, where that changed
    touched: int = 0  # status cells set
    problem: str | None = None  # why the box could not be read or marked this round


def template(w: dict) -> Tab:
    """The tab as it is made the first time. After that it is the owner's."""
    rows = [[Cell(w["box_title"], TITLE)]]
    rows += [[Cell(note, NOTE)] for note in w["box_notes"]]
    rows.append([Cell(w[key], HEADER) for key in ("box_h_topic", "box_h_text", "box_h_status", "box_h_business")])
    rows.append([Cell(w["box_example_topic"]), Cell(w["box_example_text"]), Cell(w["box_example"], NOTE), Cell()])
    rows += [[Cell() for _ in range(BOX_COLUMNS)] for _ in range(TEMPLATE_ROWS - len(rows))]
    return Tab(w["tab_box"], rows, WIDTHS, tag_column=False)


def _text(row: list, col: int) -> str:
    return str(row[col]).strip() if col < len(row) and row[col] is not None else ""


def _header_row(rows: list[list]) -> int | None:
    """Where the header is: the owner may have removed the lines above it."""
    names = {lang["box_h_topic"].lower() for lang in WORDS.values()}
    for index, row in enumerate(rows[:HEADER_WITHIN_ROWS]):
        if _text(row, TOPIC_COL).lower() in names:
            return index
    return None


def sync_box(registry: Registry, store: Store, sheet: Sheet, now: datetime, config: PageConfig | None = None,
             settings: Settings | None = None) -> BoxReport:
    w = words(config or PageConfig())
    caps = (settings or Settings()).caps
    row_cap, total_cap = caps["max_box_row_chars"], caps["max_box_chars"]
    report = BoxReport()
    tab = w["tab_box"]
    try:
        seen = sheet.read()
        if tab not in seen:
            sheet.write([template(w)])  # the one and only time this tab is written as a whole
            report.created = True
            return report
        rows = seen[tab]
        header = _header_row(rows)
        if header is None:
            # Not understood, so nothing is touched and Jarvis keeps what it knew.
            report.problem = (f'the "{tab}" tab has no header row with "{w["box_h_topic"]}" in column A; '
                              "nothing was read from it")
            return report

        businesses = registry.all()
        by_name = {b.key.lower(): b.key for b in businesses} | {b.name.lower(): b.key for b in businesses}
        keys = ", ".join(b.key for b in businesses)
        notes: dict[str, list[tuple[str, str]]] = {b.key: [] for b in businesses}
        used = {b.key: 0 for b in businesses}
        full: set[str] = set()
        wanted: list[tuple[int, str]] = []  # (row, status) where the shown status is not the right one
        for index in range(header + 1, len(rows)):
            row = rows[index]
            topic, text, named = _text(row, TOPIC_COL), _text(row, TEXT_COL), _text(row, BUSINESS_COL).lower()
            business = by_name.get(named) if named else (businesses[0].key if len(businesses) == 1 else None)
            if not topic and not text:
                status = ""
            elif topic.lower().startswith(EXAMPLE_MARKS):
                status = w["box_example"]
            elif not text:
                status = w["box_no_text"]
            elif len(topic) + len(text) > row_cap:
                status = w["box_too_long"].format(n=row_cap)
            elif business is None:
                status = w["box_which_business"].format(keys=keys)
            elif business in full or used[business] + len(topic) + len(text) > total_cap:
                full.add(business)  # rows are used whole or not at all, and none after the first that did not fit
                status = w["box_full"]
            else:
                notes[business].append((topic, text))
                used[business] += len(topic) + len(text)
                status = w["box_read"]
            if _text(row, STATUS_COL) != status:
                wanted.append((index, status))

        for key, found in notes.items():  # a business with no rows gets an empty box: a deleted row is forgotten
            if store.for_business(key).replace_box_notes(found, now):
                report.saved[key] = len(found)
        # After saving, so "read" is never shown for a row that was not kept.
        # The owner may have moved a row since Jarvis looked: a status can
        # then land one row off. The next round sees that and corrects it.
        for index, status in wanted[:MAX_TOUCHES]:
            sheet.touch(tab, index, STATUS_COL, status)
            report.touched += 1
    except SheetError as problem:
        report.problem = str(problem)
    except sqlite3.OperationalError as busy:
        report.problem = f"the store was busy ({busy}); the knowledge box is read again next round"
    return report
