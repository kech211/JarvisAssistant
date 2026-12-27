"""What Jarvis needs from a sheet, and a stand-in that lives in memory.

The real Google Sheet (google_sheet.py) and the stand-in offer the same
three things, so the sync is tested without Google and behaves the same
with it.
"""

from __future__ import annotations

from typing import Callable, Protocol

from jarvis.page.model import RowTag, TAG_COL, Tab, Value

Grid = dict[str, list[list[Value]]]  # tab name -> rows of cell values


class SheetError(Exception):
    """The sheet could not be read or written. The sync tries again next round."""


class Sheet(Protocol):
    def read(self) -> Grid:
        """Every tab's values, as they are right now. Empty cells are ""."""
        ...

    def write(self, page: list[Tab]) -> None:
        """Replace everything shown with this page, in one go."""
        ...

    def touch(self, tab: str, row: int, col: int, value: str) -> None:
        """Change one cell and nothing else."""
        ...

    def read_as_typed(self, names: list[str]) -> Grid:
        """Those of the named tabs that exist, every cell as the text shown in it."""
        ...

    def create_tab(self, tab: Tab) -> bool:
        """Make and fill a tab that is not there (or is there without one
        filled cell). Never writes over a filled tab: False when it would."""
        ...

    def touch_many(self, tab: str, cells: list[tuple[int, int, str]]) -> None:
        """Change these (row, column, value) cells of one tab in one request."""
        ...


class FakeSheet:
    """A sheet in memory, with handles for tests to play the owner."""

    def __init__(self) -> None:
        self.grid: Grid = {}
        self.reads = 0
        self.writes = 0
        self.touches = 0  # requests that set cells (a touch_many counts once)
        self.creates = 0
        self.fail_writes = 0  # the next N writes raise SheetError
        self.after_read: list[Callable[[], None]] = []  # run once each, after the next reads

    # --- the Sheet protocol ---
    def read(self) -> Grid:
        self.reads += 1
        snapshot = {tab: [list(row) for row in rows] for tab, rows in self.grid.items()}
        if self.after_read:
            self.after_read.pop(0)()  # the owner edits right after Jarvis looked
        return snapshot

    def write(self, page: list[Tab]) -> None:
        if self.fail_writes:
            self.fail_writes -= 1
            raise SheetError("pretend write failure")
        self.writes += 1
        self.grid.update({tab.name: tab.values() for tab in page})  # like Google: other tabs stay

    def touch(self, tab: str, row: int, col: int, value: str) -> None:
        self.touches += 1
        self._set(tab, row, col, value)

    def _set(self, tab: str, row: int, col: int, value: str) -> None:
        rows = self.grid[tab]
        while len(rows) <= row:  # like Google: a cell below or right of what is filled can still be set
            rows.append([])
        rows[row] += [""] * (col + 1 - len(rows[row]))
        rows[row][col] = value

    def read_as_typed(self, names: list[str]) -> Grid:
        return {tab: [[str(v) for v in row] for row in rows] for tab, rows in self.read().items() if tab in names}

    def create_tab(self, tab: Tab) -> bool:
        if any(v != "" for row in self.grid.get(tab.name, []) for v in row):
            raise AssertionError(f'create_tab was asked to write over the filled tab "{tab.name}"')
        if self.fail_writes:
            self.fail_writes -= 1
            self.grid.setdefault(tab.name, [])  # like Google: the tab was added, the filling failed
            raise SheetError("pretend write failure")
        self.creates += 1
        self.grid[tab.name] = tab.values()
        return True

    def touch_many(self, tab: str, cells: list[tuple[int, int, str]]) -> None:
        self.touches += 1
        for row, col, value in cells:
            self._set(tab, row, col, value)

    # --- playing the owner ---
    def rows_of(self, business: str, task_id: str) -> list[tuple[str, int, RowTag]]:
        found = []
        for tab, rows in self.grid.items():
            for index, row in enumerate(rows):
                tag = RowTag.parse(row[TAG_COL]) if row else None
                if tag and tag.business == business and tag.task_id == task_id:
                    found.append((tab, index, tag))
        return found

    def edit(self, business: str, task_id: str, meaning: str, value: Value, tab: str | None = None) -> int:
        """Change the cell that means `meaning` (done, push, owner, ...) on
        every row of that task, or only on the given tab. Returns how many
        cells were changed."""
        changed = 0
        for tab_name, index, tag in self.rows_of(business, task_id):
            if tab is not None and tab != tab_name:
                continue
            for col, what in tag.fields.items():
                if what == meaning:
                    self.grid[tab_name][index][col] = value
                    changed += 1
        return changed
