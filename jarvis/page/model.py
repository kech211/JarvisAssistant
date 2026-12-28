"""The shapes the page is made of. No logic here.

A page is a list of tabs; a tab is a grid of cells. The same grid is drawn
into a Google Sheet, into the stand-in sheet used by the tests, and into the
HTML preview, so all three always show the same thing.

Column 0 of every tab is hidden. On a task row it holds a small JSON "tag"
that says which task the row is and what the row looked like when Jarvis
drew it. That is how an edit is recognised later: a cell that no longer
matches its tag was changed by the owner.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

Value = str | bool  # what a cell holds once read back: text ("" when empty) or a tick

# Cell kinds. The sheet backends decide how each one looks.
TEXT, TITLE, HEADER, SECTION, NOTE, WARN = "text", "title", "header", "section", "note", "warn"
CHECKBOX, CHOICE, DATE = "checkbox", "choice", "date"
TYPED = "typed"  # a cell the owner types free text into: kept as typed, never turned into a number or a date
MONEY = "money"  # whole Rupiah as digits ("250000"): a real number in the Sheet, shown as Rp250.000

TAG_COL = 0
BUSINESS_COL, TASK_COL = 1, 2  # where a task row shows its business and its task
COLUMNS = 9  # every tab is this wide, hidden column included
MEANINGS = ("done", "push", "owner", "deadline", "decision", "reopen")  # what an edit in a blue cell can mean
# The expenses tab ("Pengeluaran") is wider than the others. Its columns:
(E_DATE, E_WHAT, E_AMOUNT, E_CATEGORY, E_PAID_BY, E_PAID_TO, E_METHOD, E_NOTE, E_ID, E_VOID, E_REIMBURSE_TO,
 E_REIMBURSED, E_BUSINESS) = range(1, 14)
EXPENSE_COLUMNS = 14  # hidden column included
# Before the two reimbursement columns existed the tab was 12 wide and the business stood right
# after "Batal". A row drawn then (its tag's base has no "cols") is still read that way once.
E_BUSINESS_BEFORE = 11
EXPENSE_MEANINGS = ("void", "reimbursed")  # what a tick in a blue cell of an expense row can mean
# What a tag may point at, per kind of row: (the meanings, the first column after the cells that name the row,
# the width of the tab). A task row and an expense row are told apart by the tag's kind, never by guessing.
ROW_KINDS = {"task": (MEANINGS, TASK_COL, COLUMNS), "expense": (EXPENSE_MEANINGS, E_ID, EXPENSE_COLUMNS)}
MAX_TAG_CHARS = 2000  # a real tag is a few hundred; anything far longer is not ours


@dataclass(frozen=True)
class Cell:
    value: Value = ""
    kind: str = TEXT
    choices: tuple[str, ...] = ()  # for CHOICE cells
    editable: bool = False


@dataclass
class Tab:
    name: str
    rows: list[list[Cell]] = field(default_factory=list)
    widths: tuple[int, ...] = ()  # column widths in pixels, hidden column included
    tag_column: bool = True  # False: the first column is an ordinary one and stays visible (the knowledge box)

    def values(self) -> list[list[Value]]:
        return [[cell.value for cell in row] for row in self.rows]

    @property
    def columns(self) -> int:
        """How many columns the tab has in the Sheet: the usual width, or more for a wider tab."""
        return max([COLUMNS] + [len(row) for row in self.rows])


@dataclass(frozen=True)
class RowTag:
    """What Jarvis knew about a task row (or an expense row) when it drew it."""

    business: str
    task_id: str  # the id of the row's task; on an expense row, of its expense ("E1")
    draw_id: str  # changes every time the page is redrawn
    fields: dict[int, str]  # column -> what an edit there means: done | push | owner | deadline | decision | reopen
    drawn: dict[int, Value]  # column -> the value Jarvis put there
    base: dict[str, Any]  # the store's status, push_today, owner, deadline at that moment
    kind: str = "task"  # "task" | "expense": which kind of row this is (see ROW_KINDS)

    def dump(self) -> str:
        raw = {"b": self.business, "t": self.task_id, "d": self.draw_id,
               "f": {str(c): f for c, f in self.fields.items()},
               "c": {str(c): v for c, v in self.drawn.items()}, "s": self.base}
        if self.kind != "task":  # a task tag is written exactly as before expense rows existed
            raw["k"] = self.kind
        return json.dumps(raw, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def parse(text: Any) -> "RowTag | None":
        """None when the cell is not a tag (an ordinary row, or a damaged tag)."""
        if not isinstance(text, str) or not text.startswith("{") or len(text) > MAX_TAG_CHARS:
            return None
        try:
            raw = json.loads(text)
            tag = RowTag(business=str(raw["b"]), task_id=str(raw["t"]), draw_id=str(raw["d"]),
                         fields={int(c): str(f) for c, f in raw["f"].items()},
                         drawn={int(c): v for c, v in raw["c"].items()}, base=dict(raw["s"]),
                         kind=str(raw.get("k", "task")))
            meanings, after, width = ROW_KINDS[tag.kind]
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return None
        # A tag may only point at blue cells of its own row, with meanings Jarvis knows for that kind of row.
        usable = all(after < col < width and meaning in meanings for col, meaning in tag.fields.items())
        return tag if usable else None
