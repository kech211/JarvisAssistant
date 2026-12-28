"""Reimbursement on the "Pengeluaran" tab of the owner's page: who is still
owed, the two columns "Diganti ke" and "Sudah diganti", and the tick that
marks an expense as paid back. Every name and amount here is invented.

demo-teknik: Bayu is the owner, Rini buys, Joko is the finance person.
"""

from dataclasses import replace
from datetime import timedelta
from urllib.parse import quote

import pytest

from jarvis.page.config import WORDS, PageConfig
from jarvis.page.expenses import wide_tabs
from jarvis.page.google_sheet import GoogleSheet, cell_data
from jarvis.page.model import (CHECKBOX, EXPENSE_COLUMNS, E_AMOUNT, E_BUSINESS, E_BUSINESS_BEFORE, E_ID, E_REIMBURSED,
                               E_REIMBURSE_TO, E_VOID, TEXT, RowTag)
from jarvis.page.sheet import SheetError
from jarvis.page.sync import sync_once
from jarvis.page.view import draw
from tests.page.conftest import stamp
from tests.page.test_expenses_page import TAB, Books, kinds, many, solo  # noqa: F401 (fixtures)
from tests.page.test_google_sheet import PretendGoogle

PAID_BACK_AT = "2027-01-04T17:00:00+08:00"


def row_of(world, expense_id):
    return next((tag, row) for tag, row in world.listed() if row[E_ID] == expense_id)


# --- what the tab shows ---------------------------------------------------------

def test_the_summary_says_who_is_still_owed_largest_first(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.spend(solo.teknik, 250000, "kabel", "2026-10-03", paid_by="Rini", reimburse_to="Rini")  # months ago: still owed
    solo.spend(solo.teknik, 900000, "freon", "2027-01-04", paid_by="Bayu", reimburse_to="Bayu")
    solo.spend(solo.teknik, 500000, "pipa", "2027-01-04", paid_by="Bayu", reimburse_to="Bayu",
               reimbursed_at=PAID_BACK_AT)  # paid back: not owed any more
    solo.spend(solo.teknik, 60000, "makan", "2027-01-05", paid_by="Joko")  # the business's own money
    solo.spend(solo.teknik, 70000, "salah", "2027-01-05", paid_by="Rini", reimburse_to="Rini", status="void")
    solo.sync()
    text = solo.tab_text(TAB).splitlines()
    start = next(n for n, line in enumerate(text) if "Belum diganti" in line)
    assert [" | ".join(part for part in line.split(" | ") if part) for line in text[start:start + 3]] == [
        "Belum diganti", "Bayu | Rp900.000 | 1 catatan", "Rini | Rp350.000 | 2 catatan"]
    assert text[start + 3].replace(" | ", "") == ""  # nothing more: Joko is owed nothing


def test_with_nobody_owed_the_summary_has_no_such_lines(solo):
    solo.spend(solo.teknik, 60000, "makan", "2027-01-05", paid_by="Joko")
    solo.spend(solo.teknik, 500000, "pipa", "2027-01-04", paid_by="Bayu", reimburse_to="Bayu",
               reimbursed_at=PAID_BACK_AT)
    solo.sync()
    assert "Belum diganti" not in solo.tab_text(TAB)


def test_the_two_columns_of_a_row(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.spend(solo.teknik, 500000, "pipa", "2027-01-04", paid_by="Bayu", reimburse_to="Bayu",
               reimbursed_at=PAID_BACK_AT)
    solo.spend(solo.teknik, 60000, "makan", "2027-01-03", paid_by="Joko")
    solo.sync()
    header = next(row for row in solo.sheet.grid[TAB] if row[1] == "Tanggal")
    assert header[E_VOID:] == ["Batal", "Diganti ke", "Sudah diganti", ""]
    owed_tag, owed = row_of(solo, "E1")
    assert owed[E_REIMBURSE_TO:] == ["Rini", False, ""]
    assert owed_tag.fields == {E_VOID: "void", E_REIMBURSED: "reimbursed"}
    # Paid back: the day it was, as text. Nothing there to tick.
    paid_tag, paid = row_of(solo, "E2")
    assert paid[E_REIMBURSE_TO:] == ["Bayu", "✓ 4 Jan", ""] and paid_tag.fields == {E_VOID: "void"}
    # Nobody is owed: both cells empty.
    none_tag, none = row_of(solo, "E3")
    assert none[E_REIMBURSE_TO:] == ["", "", ""] and none_tag.fields == {E_VOID: "void"}

    page = draw(solo.registry, solo.store, solo.now, solo.config, draw_id="d9")
    cells = {row[E_ID].value: row for row in page[4].rows if RowTag.parse(row[0].value)}
    assert (cells["E1"][E_REIMBURSED].kind, cells["E1"][E_REIMBURSED].editable) == (CHECKBOX, True)
    assert (cells["E2"][E_REIMBURSED].kind, cells["E2"][E_REIMBURSED].editable) == (TEXT, False)
    assert (cells["E3"][E_REIMBURSED].kind, cells["E3"][E_REIMBURSED].editable) == (TEXT, False)
    assert all(len(r) == EXPENSE_COLUMNS for r in page[4].rows) and len(page[4].widths) == EXPENSE_COLUMNS == 14


def test_the_day_it_was_paid_back_is_the_businesss_own_day(solo):
    # 23.30 in Jakarta on the 4th is 00.30 on the 5th in Makassar, where this business is.
    solo.spend(solo.teknik, 500000, "pipa", "2027-01-04", paid_by="Bayu", reimburse_to="Bayu",
               reimbursed_at="2027-01-04T23:30:00+07:00")
    solo.spend(solo.teknik, 400000, "lem", "2027-01-04", paid_by="Bayu", reimburse_to="Bayu", reimbursed_at="soon")
    solo.sync()
    assert row_of(solo, "E1")[1][E_REIMBURSED] == "✓ 5 Jan"
    assert row_of(solo, "E2")[1][E_REIMBURSED] == "✓"  # a time that cannot be read is still "paid back"


def test_an_older_expense_stays_on_the_list_while_it_is_owed(solo):
    solo.spend(solo.teknik, 250000, "kabel", "2026-10-03", paid_by="Rini", reimburse_to="Rini")
    solo.spend(solo.teknik, 300000, "lama lunas", "2026-10-04", paid_by="Rini", reimburse_to="Rini",
               reimbursed_at=PAID_BACK_AT)
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Joko")
    solo.sync()
    assert solo.ids() == ["E3", "E1"]  # newest first; the old one that was paid back is not listed
    assert "(yang lebih lama hanya kalau belum diganti)" in solo.tab_text(TAB)
    # The period totals still count only their own days.
    assert solo.line("Bulan ini (Jan)") == "Bulan ini (Jan) | Rp100.000 | 1 catatan"


def test_in_english(solo):
    solo.config = PageConfig(language="en")
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.sync()
    text = solo.tab_text("Expenses")
    assert "Owed to | Paid back" in text and "Still owed" in text
    assert set(WORDS["id"]) == set(WORDS["en"])
    for language in ("id", "en"):
        assert WORDS[language]["kinds"].get("expense_reimbursed_changed"), language


# --- the tick --------------------------------------------------------------------

def test_ticking_sudah_diganti_marks_the_expense_as_paid_back(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.spend(solo.teknik, 250000, "kabel", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.sync()
    assert solo.sheet.edit("demo-teknik", "E2", "reimbursed", True) == 1
    report = solo.sync()
    at = stamp(solo.now)
    assert report.applied == [{"business": "demo-teknik", "expense_id": "E2", "field": "reimbursed_at", "value": at}]
    e = solo.teknik.get_expense("E2")
    assert (e.reimbursed_at, e.reimburse_to, e.status, e.amount) == (at, "Rini", "ok", 250000)
    assert solo.teknik.get_expense("E1").reimbursed_at is None
    last = solo.teknik.expense_history("E2")[-1]
    assert (last["action"], last["by"], last["source_message_id"]) == ("reimburse_expense", "Bayu (page)", "page:d1")
    assert last["before"]["reimbursed_at"] is None and last["after"]["reimbursed_at"] == at
    # Redrawn: the day instead of the box, the summary one entry lighter, the expense still counted.
    tag, row = row_of(solo, "E2")
    assert row[E_REIMBURSED] == "✓ 5 Jan" and tag.fields == {E_VOID: "void"}
    assert solo.line("Rini") == "Rini | Rp350.000 | 2 catatan"  # per payer: both still spent
    owed = [line for line in solo.tab_text(TAB).splitlines() if line.strip(" |").startswith("Rini | Rp100.000")]
    assert len(owed) == 1 and solo.teknik.attention() == []
    # A third round finds nothing left to do.
    writes = solo.sheet.writes
    assert solo.sync().applied == [] and solo.sheet.writes == writes
    assert len(solo.teknik.expense_history("E2")) == 2


def test_an_expense_changed_in_the_chat_meanwhile_is_not_marked(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.sync()
    solo.chat_expense(solo.teknik, "E1", amount=150000)  # the owner is still looking at Rp100.000
    solo.sheet.edit("demo-teknik", "E1", "reimbursed", True)
    report = solo.sync()
    assert report.applied == [] and len(report.conflicts) == 1
    assert solo.teknik.get_expense("E1").reimbursed_at is None and kinds(solo.teknik) == ["page_conflict"]
    note = solo.teknik.attention()[0]
    assert "E1 bensin" in note["detail"] and "sudah diganti" in note["detail"] and note["message_id"] == "page:d1"
    tag, row = row_of(solo, "E1")
    assert row[E_REIMBURSED] is False and row[E_AMOUNT] == "150000"
    # He can tick again, now that he has seen the new amount.
    solo.sheet.edit("demo-teknik", "E1", "reimbursed", True)
    solo.sync()
    assert solo.teknik.get_expense("E1").reimbursed_at and kinds(solo.teknik) == ["page_conflict"]


def test_an_expense_already_marked_in_the_chat_needs_nothing(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.sync()
    solo.chat_expense(solo.teknik, "E1", action="reimburse_expense", reimbursed_at=PAID_BACK_AT)
    solo.sheet.edit("demo-teknik", "E1", "reimbursed", True)
    report = solo.sync()
    assert report.applied == [] and report.conflicts == [] and solo.teknik.attention() == []
    assert solo.teknik.get_expense("E1").reimbursed_at == PAID_BACK_AT


def test_the_debt_was_cleared_in_the_chat_meanwhile(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.sync()
    solo.chat_expense(solo.teknik, "E1", reimburse_to=None)  # "pakai uang toko kok"
    solo.sheet.edit("demo-teknik", "E1", "reimbursed", True)
    report = solo.sync()
    assert report.applied == [] and len(report.conflicts) == 1
    assert solo.teknik.get_expense("E1").reimbursed_at is None
    assert row_of(solo, "E1")[1][E_REIMBURSE_TO:] == ["", "", ""]


def test_both_boxes_ticked_voids_the_expense_and_marks_nothing(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.sync()
    solo.sheet.edit("demo-teknik", "E1", "reimbursed", True)
    solo.sheet.edit("demo-teknik", "E1", "void", True)
    report = solo.sync()
    assert [a["field"] for a in report.applied] == ["status"]
    e = solo.teknik.get_expense("E1")
    assert (e.status, e.reimbursed_at) == ("void", None) and solo.teknik.expenses_owed() == []
    assert "Belum diganti" not in solo.tab_text(TAB) and solo.teknik.attention() == []


def test_a_mark_is_saved_once_when_the_redraw_fails_and_a_later_void_is_no_clash(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.sync()
    solo.sheet.edit("demo-teknik", "E1", "reimbursed", True)
    solo.sheet.fail_writes = 1
    assert len(solo.sync().applied) == 1
    first = solo.teknik.get_expense("E1").reimbursed_at
    # The old row is still on the screen, tick and all.
    solo.sheet.fail_writes = 1
    assert solo.sync().applied == [] and solo.teknik.get_expense("E1").reimbursed_at == first
    assert len(solo.teknik.expense_history("E1")) == 2
    # Unticking does not take the mark off (the chat can: "belum diganti").
    solo.sheet.edit("demo-teknik", "E1", "reimbursed", False)
    solo.sheet.fail_writes = 1
    assert solo.sync().applied == [] and solo.teknik.get_expense("E1").reimbursed_at == first
    # Ticking "Batal" on that same old row: only this page changed the expense since it was
    # drawn, so there is nothing to warn about.
    solo.sheet.edit("demo-teknik", "E1", "void", True)
    report = solo.sync()
    assert [a["field"] for a in report.applied] == ["status"] and report.conflicts == []
    assert solo.teknik.get_expense("E1").status == "void" and solo.teknik.attention() == []


def test_something_typed_into_the_box_is_refused_out_loud(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.sync()
    solo.sheet.edit("demo-teknik", "E1", "reimbursed", "sudah")
    report = solo.sync()
    assert report.applied == [] and kinds(solo.teknik) == ["page_rejected_edit"]
    assert "Sudah diganti" in solo.teknik.attention()[0]["detail"]
    assert solo.teknik.get_expense("E1").reimbursed_at is None


def test_a_tag_cannot_point_the_tick_at_a_row_that_was_drawn_without_the_box(solo):
    """Text typed where a paid-back row shows its day, or a tick put in the
    empty cell of a row nobody is owed for, is not an edit: the tag names no
    blue cell there."""
    solo.spend(solo.teknik, 60000, "makan", "2027-01-05", paid_by="Joko")
    solo.sync()
    tab, index, tag = solo.sheet.rows_of("demo-teknik", "E1")[0]
    solo.sheet.grid[tab][index][E_REIMBURSED] = True
    report = solo.sync()
    assert report.applied == [] and solo.teknik.get_expense("E1").reimbursed_at is None
    assert solo.teknik.attention() == [] and row_of(solo, "E1")[1][E_REIMBURSED] == ""  # redrawn empty


def test_businesses_stay_apart(many):
    many.spend(many.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    many.spend(many.gamma, 200000, "kertas", "2027-01-05", paid_by="Gita", reimburse_to="Gita")
    many.sync()
    assert row_of(many, "E1")[1][E_BUSINESS] in ("Demo Teknik Pendingin", "Gamma")
    assert many.sheet.edit("gamma", "E1", "reimbursed", True) == 1
    report = many.sync()
    assert [(a["business"], a["expense_id"]) for a in report.applied] == [("gamma", "E1")]
    assert many.gamma.get_expense("E1").reimbursed_at and many.teknik.get_expense("E1").reimbursed_at is None
    assert many.gamma.expense_history("E1")[-1]["by"] == "Gita (page)"


# --- a Sheet drawn by the code before this feature --------------------------------

def old_row(expense, draw_id="d0", business="demo-teknik", name=""):
    """An expense row exactly as the 12-column code drew it: its tag has no
    "cols", "Batal" is the only blue cell, and the business stands right after it."""
    tag = RowTag(business=business, task_id=expense.id, draw_id=draw_id, fields={10: "void"}, drawn={10: False},
                 base={"status": expense.status, "at": expense.updated_at}, kind="expense")
    return [tag.dump(), "5 Jan", expense.what, str(expense.amount), "", expense.paid_by or "", "", "", "",
            expense.id, False, name]


def test_a_tag_written_before_the_feature_still_parses():
    text = ('{"b":"demo-teknik","t":"E7","d":"d41","f":{"10":"void"},"c":{"10":false},'
            '"s":{"status":"ok","at":"2026-12-28T09:05:00+09:00"},"k":"expense"}')
    tag = RowTag.parse(text)
    assert (tag.kind, tag.task_id, tag.fields, tag.drawn) == ("expense", "E7", {10: "void"}, {10: False})
    assert tag.dump() == text and E_VOID == 10 and E_BUSINESS_BEFORE == 11
    # A new tag may also point at the paid-back box, and at nothing else.
    new = replace(tag, fields={E_VOID: "void", E_REIMBURSED: "reimbursed"})
    assert RowTag.parse(new.dump()) == new
    assert RowTag.parse(replace(tag, fields={E_REIMBURSED: "done"}).dump()) is None
    assert RowTag.parse(replace(tag, fields={EXPENSE_COLUMNS: "reimbursed"}).dump()) is None
    assert RowTag.parse(replace(tag, kind="task", fields={7: "reimbursed"}).dump()) is None


def test_a_twelve_column_tab_is_read_and_redrawn_cleanly(solo):
    e = solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini")  # from before: nobody is owed
    solo.sync()
    # Put the tab back to what the old code had drawn: 12 columns, old tags.
    solo.sheet.grid[TAB] = [row[:12] for row in solo.sheet.grid[TAB] if not RowTag.parse(row[0])] + [old_row(e)]
    report = solo.sync()
    assert report.error is None and report.wrote and report.applied == [] and solo.teknik.attention() == []
    assert all(len(row) == EXPENSE_COLUMNS for row in solo.sheet.grid[TAB])
    tag, row = row_of(solo, "E1")
    assert tag.base["cols"] == EXPENSE_COLUMNS and row[E_REIMBURSE_TO:] == ["", "", ""]


def test_a_tick_on_a_row_drawn_before_the_feature_is_still_read(many):
    e = many.spend(many.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini")
    g = many.spend(many.gamma, 200000, "kertas", "2027-01-05", paid_by="Gita")
    many.sync()
    ticked = old_row(e, name="Demo Teknik Pendingin")
    ticked[10] = True  # the owner ticked "Batal" just before the new code started
    wrong = old_row(g, business="gamma", name="Demo Teknik Pendingin")  # tag and business cell disagree
    wrong[10] = True
    many.sheet.grid[TAB] = [ticked, wrong]
    report = many.sync()
    assert [(a["business"], a["expense_id"], a["value"]) for a in report.applied] == [("demo-teknik", "E1", "void")]
    assert many.teknik.get_expense("E1").status == "void" and many.gamma.get_expense("E1").status == "ok"
    assert many.teknik.expense_history("E1")[-1]["source_message_id"] == "page:d0"
    assert all(len(row) == EXPENSE_COLUMNS for row in many.sheet.grid[TAB])


# --- Google -------------------------------------------------------------------------

def test_a_tab_is_never_read_wider_than_its_grid(solo):
    google = PretendGoogle({"Hari ini": 1, TAB: 5, "Sempit": 7}, {}, columns={TAB: 12, "Sempit": 4})
    sheet = GoogleSheet("sheet-id", google, wide={TAB: 14})
    sheet.read()  # Google would refuse A:N here
    assert "gridProperties.columnCount" in google.calls[0][1]
    url = google.calls[1][1]
    assert f"ranges='{TAB}'!A:L" in url and "ranges='Sempit'!A:D" in url and "ranges='Hari ini'!A:I" in url
    google.columns[TAB] = 26  # wider than wanted: only the columns Jarvis uses
    sheet.read()
    assert f"ranges='{TAB}'!A:N" in google.calls[-1][1]
    # The pretend Google does refuse what is wider than the grid.
    google.columns[TAB] = 12
    with pytest.raises(SheetError, match="exceeds grid limits"):
        google("GET", f"x/values:batchGet?ranges={quote(chr(39) + TAB + chr(39) + '!A:N', safe='')}", None)


def test_with_no_wide_tab_the_tab_list_is_asked_for_as_before():
    google = PretendGoogle({"Hari ini": 1}, {}, columns={"Hari ini": 26})
    GoogleSheet("sheet-id", google).read()
    assert google.calls[0][1].endswith("?fields=sheets.properties(sheetId,title)")
    assert "ranges='Hari ini'!A:I" in google.calls[1][1]


def test_a_twelve_column_tab_in_google_is_read_widened_and_redrawn_in_one_round(solo):
    """The first round after the two columns were added: the tab in the Sheet
    is 12 columns wide, as the code before drew it."""
    e = solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    page = draw(solo.registry, solo.store, solo.now, solo.config, draw_id="d0")
    values = {tab.name: tab.values() for tab in page}
    values[TAB] = [row[:12] for row in values[TAB] if not RowTag.parse(row[0])] + [old_row(e)]
    google = PretendGoogle({tab.name: n + 1 for n, tab in enumerate(page)}, values, columns={TAB: 12})
    sheet = GoogleSheet("sheet-id", google, wide=wide_tabs(solo.registry, solo.config))
    report = sync_once(solo.registry, solo.store, sheet, solo.now + timedelta(minutes=1), solo.config,
                       new_id=lambda: "d1")
    assert report.error is None and report.wrote
    assert f"ranges='{TAB}'!A:L" in next(url for _, url, _ in google.calls if "batchGet" in url)
    assert google.columns[TAB] == EXPENSE_COLUMNS
    drawn = next(row for row in google.values[TAB] if RowTag.parse(row[0]))
    assert len(drawn) == EXPENSE_COLUMNS and drawn[E_REIMBURSE_TO] == "Rini" and drawn[E_REIMBURSED] is False
    # The round after: the tab is read whole, and a tick in the new column is taken.
    drawn[E_REIMBURSED] = True
    again = sync_once(solo.registry, solo.store, sheet, solo.now + timedelta(minutes=2), solo.config,
                      new_id=lambda: "d2")
    assert again.error is None and [a["expense_id"] for a in again.applied] == ["E1"]
    assert f"ranges='{TAB}'!A:N" in [url for _, url, _ in google.calls if "batchGet" in url][-1]
    assert solo.teknik.get_expense("E1").reimbursed_at


def test_the_tab_is_read_and_made_fourteen_columns_wide(solo):
    solo.spend(solo.teknik, 250000, "kabel", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    solo.spend(solo.teknik, 500000, "pipa", "2027-01-04", paid_by="Bayu", reimburse_to="Bayu",
               reimbursed_at=PAID_BACK_AT)
    assert wide_tabs(solo.registry, solo.config) == {TAB: 14}
    google = PretendGoogle({"Hari ini": 1, TAB: 5}, {})
    sheet = GoogleSheet("sheet-id", google, wide=wide_tabs(solo.registry, solo.config))
    sheet.read()
    assert f"ranges='{TAB}'!A:N" in google.calls[1][1] and "ranges='Hari ini'!A:I" in google.calls[1][1]

    sheet.write(draw(solo.registry, solo.store, solo.now, solo.config, draw_id="d1"))
    requests = google.calls[-1][2]["requests"]
    sizes = {r["updateSheetProperties"]["properties"]["sheetId"]:
             r["updateSheetProperties"]["properties"]["gridProperties"]["columnCount"]
             for r in requests if "updateSheetProperties" in r}
    assert sizes[5] == 14
    cells = next(r["updateCells"] for r in requests if "updateCells" in r and r["updateCells"]["range"]["sheetId"] == 5)
    rows = {r["values"][E_ID]["userEnteredValue"]["stringValue"]: r["values"] for r in cells["rows"]
            if r["values"][E_ID].get("userEnteredValue", {}).get("stringValue", "").startswith("E")}
    # Still owed: a real tick box on blue. Paid back: plain text, no box to click.
    assert rows["E1"][E_REIMBURSED]["dataValidation"] == {"condition": {"type": "BOOLEAN"}}
    assert rows["E1"][E_REIMBURSED]["userEnteredValue"] == {"boolValue": False}
    assert rows["E1"][E_REIMBURSED]["userEnteredFormat"]["backgroundColor"] == rows["E1"][E_VOID][
        "userEnteredFormat"]["backgroundColor"]
    assert rows["E2"][E_REIMBURSED] == {"userEnteredValue": {"stringValue": "✓ 4 Jan"}}
    assert rows["E2"][E_REIMBURSE_TO] == {"userEnteredValue": {"stringValue": "Bayu"}}
    assert cell_data(draw(solo.registry, solo.store, solo.now, solo.config, draw_id="d1")[4].rows[0][13], 13) == {}
    widths = [r for r in requests if r.get("updateDimensionProperties", {}).get("fields") == "pixelSize"
              and r["updateDimensionProperties"]["range"]["sheetId"] == 5]
    assert len(widths) == 13  # every column but the hidden one


def test_a_whole_round_against_a_pretend_google_reads_the_paid_back_tick(solo):
    solo.spend(solo.teknik, 250000, "kabel", "2027-01-05", paid_by="Rini", reimburse_to="Rini")
    page = draw(solo.registry, solo.store, solo.now, solo.config, draw_id="d1")
    values = {tab.name: tab.values() for tab in page}
    row = next(r for r in values[TAB] if RowTag.parse(r[0]))
    row[E_AMOUNT], row[E_REIMBURSED] = 250000, True  # as Google returns them
    del row[E_BUSINESS:]  # Google leaves empty cells at the end of a row out
    google = PretendGoogle({tab.name: n + 1 for n, tab in enumerate(page)}, values)
    sheet = GoogleSheet("sheet-id", google, wide=wide_tabs(solo.registry, solo.config))
    report = sync_once(solo.registry, solo.store, sheet, solo.now + timedelta(minutes=1), solo.config,
                       new_id=lambda: "d2")
    assert report.error is None and [a["field"] for a in report.applied] == ["reimbursed_at"]
    e = solo.teknik.get_expense("E1")
    assert e.reimbursed_at and e.status == "ok"
    assert solo.teknik.expense_history("E1")[-1]["source_message_id"] == "page:d1"


def test_an_expense_marked_in_the_chat_lands_on_the_page(root):
    from tests.conftest import TEKNIK, make_teknik, new_expense, reply, teknik_msg
    j, _ = make_teknik(root, [reply([new_expense(250000, "kabel", paid_by="Bayu")], "ack", "ok"),
                              reply([{"type": "reimburse_expense", "expense_id": "E1"}], "ack", "ok")])
    world = Books(root, TEKNIK)
    world.store, world.teknik = j.store, j.store.for_business("demo-teknik")
    j.handle(teknik_msg("@Jarvis kabel 250rb dibayar Pak Bayu", mentions_jarvis=True))
    world.sync()
    assert row_of(world, "E1")[1][E_REIMBURSE_TO:] == ["Bayu", False, ""] and "Belum diganti" in world.tab_text(TAB)
    j.handle(teknik_msg("@Jarvis yang kabel sudah diganti", mid="m2", minute=1, sender="sim:joko",
                        mentions_jarvis=True))
    world.sync()
    assert row_of(world, "E1")[1][E_REIMBURSE_TO:] == ["Bayu", "✓ 5 Jan", ""]
    assert "Belum diganti" not in world.tab_text(TAB)
