"""Draws the expenses tab ("Pengeluaran"). Reading only: nothing here changes an expense.

The tab exists only when at least one business on the page switched the
"expenses" feature on. With none, every function here answers "nothing"
and the page is what it was before this file existed.

Top to bottom: a title; for each business with the feature a small block
(today, this week, this month, last month, then this month per category
and per payer, then who is still owed money back); then one list of the
expenses of this month and last month, newest first, followed by older
ones that are still owed. Each business is read through its own
BusinessStore and counted by its own clock, and every row is tagged with
the business it came from. Void expenses are neither listed nor counted.

Two cells per row can be the owner's: the "Batal" box on every row, and
the "Sudah diganti" box on a row that somebody is still owed for (see
edits.py). A row that was paid back shows the day instead of a box: a
tick box in a Sheet can always be clicked, so a set one that must not be
changed is written as text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from jarvis.context import Business, Registry
from jarvis.free_route import period_days
from jarvis.money import rupiah
from jarvis.page.config import PageConfig, words
from jarvis.page.model import (CHECKBOX, EXPENSE_COLUMNS, E_REIMBURSED, E_VOID, HEADER, MONEY, NOTE, SECTION, TEXT,
                               TITLE, Cell, RowTag, Tab)
from jarvis.store import Store
from jarvis.types import Expense

FEATURE = "expenses"
WIDTHS = (20, 80, 280, 110, 110, 110, 160, 90, 220, 50, 60, 110, 110, 150)
LIST_HEADER = ("h_date", "h_what", "h_amount", "h_category", "h_paid_by", "h_paid_to", "h_method", "h_note", "h_id",
               "h_void", "h_reimburse_to", "h_reimbursed")


def keeps_expenses(business: Business) -> bool:
    return FEATURE in business.features


def wide_tabs(registry: Registry, config: PageConfig) -> dict[str, int]:
    """Tab name -> number of columns, for the tabs wider than the usual
    nine. The Google Sheet must be told, so it reads them whole. Empty when
    no business has the feature."""
    if not any(keeps_expenses(b) for b in registry.all()):
        return {}
    return {words(config)["tab_expenses"]: EXPENSE_COLUMNS}


def base_of(expense: Expense) -> dict:
    """What the store held when the row was drawn. An expense that was
    changed since then has another `updated_at`."""
    return {"status": expense.status, "at": expense.updated_at}


def label_of(expense: Expense) -> str:
    """How a note to the owner names an expense: "E3 kabel NYM"."""
    return f"{expense.id} {expense.what}"


@dataclass
class Book:
    """The expenses of one business that count, as far back as the page looks."""

    business: Business
    today: date
    found: list[Expense]  # status "ok", from the first day of last month on, oldest first
    owed: list[Expense] = field(default_factory=list)  # status "ok" and still to be paid back, however old

    def total(self, period: str) -> tuple[int, int, date]:
        """(Rupiah, number of entries, first day) of "hari ini", "minggu ini", "bulan ini" or "bulan lalu"."""
        start, end = period_days(period, self.today)
        inside = [e for e in self.found if start.isoformat() <= e.spent_on <= end.isoformat()]
        return sum(e.amount for e in inside), len(inside), start

    def listed(self) -> list[Expense]:
        """This month and last month (the week's last days can lie in next
        month; those are counted, not listed), and whatever older is still
        owed: a debt does not drop off the page because the month turned."""
        end = period_days("bulan ini", self.today)[1].isoformat()
        recent = [e for e in self.found if e.spent_on <= end]
        shown = {e.id for e in recent}
        return [e for e in self.owed if e.id not in shown and e.spent_on <= end] + recent

    def this_month(self) -> list[Expense]:
        start, end = period_days("bulan ini", self.today)
        return [e for e in self.found if start.isoformat() <= e.spent_on <= end.isoformat()]


def read_books(businesses: list[Business], store: Store, now: datetime) -> dict[str, Book]:
    """Business key -> its book, for the businesses with the feature only."""
    books = {}
    for business in businesses:
        if not keeps_expenses(business):
            continue
        today = now.astimezone(business.tz).date()
        first = period_days("bulan lalu", today)[0]
        last = max(period_days("bulan ini", today)[1], period_days("minggu ini", today)[1])
        bs = store.for_business(business.key)
        found = bs.expenses(status="ok", start=first.isoformat(), end=last.isoformat())
        books[business.key] = Book(business, today, found, bs.expenses_owed())
    return books


def today_line(book: Book, w: dict) -> str:
    """The one line a business with the feature gets on the first tab."""
    return w["exp_on_today"].format(today=rupiah(book.total("hari ini")[0]), month=rupiah(book.total("bulan ini")[0]))


def _pad(cells: list[Cell]) -> list[Cell]:
    return cells + [Cell()] * (EXPENSE_COLUMNS - len(cells))


def _count(n: int, w: dict) -> str:
    return w["exp_count_one" if n == 1 else "exp_count"].format(n=n)


def _sum_row(label: str, amount: int, count: int, w: dict) -> list[Cell]:
    # The total is text, so it reads "Rp1.250.000" whatever the Sheet's region is set to.
    return _pad([Cell(), Cell(), Cell(label), Cell(rupiah(amount)), Cell(_count(count, w), NOTE)])


def _subtotals(title: str, found: list[Expense], name_of, w: dict) -> list[list[Cell]]:
    """One row per name, largest sum first (then by name, so the order never flickers)."""
    sums: dict[str, list[int]] = {}
    for e in found:
        pair = sums.setdefault(name_of(e), [0, 0])
        pair[0], pair[1] = pair[0] + e.amount, pair[1] + 1
    rows = [_pad([Cell(), Cell(), Cell(title, HEADER), Cell("", HEADER), Cell("", HEADER)])]
    return rows + [_sum_row(name, total, count, w)
                   for name, (total, count) in sorted(sums.items(), key=lambda kv: (-kv[1][0], kv[0]))]


def _block(book: Book, w: dict) -> list[list[Cell]]:
    months = w["months"]
    rows = [_pad([Cell(), Cell(book.business.name, SECTION)])]
    for period, key in (("hari ini", "exp_today"), ("minggu ini", "exp_week"), ("bulan ini", "exp_month"),
                        ("bulan lalu", "exp_last_month")):
        amount, count, start = book.total(period)
        rows.append(_sum_row(w[key].format(month=months[start.month - 1]), amount, count, w))
    month = book.this_month()
    if month:
        rows += _subtotals(w["exp_by_category"], month, lambda e: e.category or w["exp_no_category"], w)
        rows += _subtotals(w["exp_by_payer"], month, lambda e: e.paid_by or w["exp_no_payer"], w)
    if book.owed:  # over the whole book, not this month only: what is owed stays owed
        rows += _subtotals(w["exp_owed"], book.owed, lambda e: e.reimburse_to, w)
    return rows


def _number(expense_id: str) -> int:
    digits = "".join(ch for ch in expense_id if ch.isdigit())
    return int(digits) if digits else 0


def _expense_row(business: Business, e: Expense, w: dict, draw_id: str, name_business: bool) -> list[Cell]:
    try:
        day = date.fromisoformat(e.spent_on)
        shown = f"{day.day} {w['months'][day.month - 1]}"
    except (ValueError, TypeError):
        shown = str(e.spent_on or "")
    fields, drawn = {E_VOID: "void"}, {E_VOID: False}
    if e.reimburse_to and not e.reimbursed_at:
        # Still owed: the one case where the box is the owner's to tick.
        fields[E_REIMBURSED], drawn[E_REIMBURSED] = "reimbursed", False
        paid_back = Cell(False, CHECKBOX, editable=True)
    elif e.reimburse_to:
        paid_back = Cell(w["exp_reimbursed_on"].format(day=_day_of(e.reimbursed_at, business, w)).strip())
    else:
        paid_back = Cell()  # nobody is owed: nothing to tick
    # "cols" says which layout the row was drawn in (see E_BUSINESS_BEFORE in model.py).
    tag = RowTag(business=business.key, task_id=e.id, draw_id=draw_id, fields=fields, drawn=drawn,
                 base={**base_of(e), "cols": EXPENSE_COLUMNS}, kind="expense")
    return _pad([Cell(tag.dump()), Cell(shown), Cell(e.what), Cell(str(e.amount), MONEY), Cell(e.category or ""),
                 Cell(e.paid_by or ""), Cell(e.paid_to or ""), Cell(e.method or ""), Cell(e.note or ""),
                 Cell(e.id), Cell(False, CHECKBOX, editable=True), Cell(e.reimburse_to or ""), paid_back,
                 Cell(business.name if name_business else "")])


def _day_of(moment: str | None, business: Business, w: dict) -> str:
    """A stored time as "28 Des" on the business's own clock; "" when it cannot be read."""
    try:
        at = datetime.fromisoformat(moment)
        local = at.astimezone(business.tz) if at.tzinfo else at
        return f"{local.day} {w['months'][local.month - 1]}"
    except (ValueError, TypeError):
        return ""


def expenses_tab(books: dict[str, Book], config: PageConfig, draw_id: str, name_business: bool) -> Tab:
    """The tab. `books` in the order the businesses are shown; `name_business`:
    the page shows more than one business, so every row says whose it is."""
    w = words(config)
    rows = [_pad([Cell(), Cell(w["exp_title"], TITLE)]), _pad([Cell(), Cell(w["exp_how_to"], NOTE)])]
    for book in books.values():
        rows += [_pad([])] + _block(book, w)

    listed = [(book.business, e) for book in books.values() for e in book.listed()]
    # Newest day first; within a day the entry written last comes first.
    listed.sort(key=lambda pair: (pair[1].spent_on, _number(pair[1].id)), reverse=True)
    rows += [_pad([]), _pad([Cell(), Cell(w["exp_list"], SECTION)]),
             _pad([Cell()] + [Cell(w[name], HEADER) for name in LIST_HEADER]
                  + [Cell(w["h_business"] if name_business else "", HEADER if name_business else TEXT)])]
    limit = max(config.max_expense_rows, 0)
    rows += [_expense_row(business, e, w, draw_id, name_business) for business, e in listed[:limit]]
    if not listed:
        rows.append(_pad([Cell(), Cell(), Cell(w["none"], NOTE)]))
    if len(listed) > limit:
        rows.append(_pad([Cell(), Cell(), Cell(w["exp_more"].format(n=len(listed) - limit), NOTE)]))
    return Tab(w["tab_expenses"], rows, WIDTHS)
