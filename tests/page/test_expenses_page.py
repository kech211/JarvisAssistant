"""The "Pengeluaran" tab of the owner's page.

Under test: the tab exists only when a business has the expenses feature;
its totals, order and month edges follow the business's own clock; the one
blue cell ("Batal") voids an expense through the same rules as a task edit;
businesses never mix. Every name and amount here is invented.
"""

import copy
import json
import shutil
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from jarvis.context import Registry
from jarvis.page.config import WORDS, PageConfig, checked, load_page_config
from jarvis.page.expenses import wide_tabs
from jarvis.page.google_sheet import GoogleSheet, cell_data
from jarvis.page.model import (CHECKBOX, COLUMNS, EXPENSE_COLUMNS, E_AMOUNT, E_BUSINESS, E_ID, E_VOID, MONEY, Cell,
                               RowTag)
from jarvis.page.sync import sync_once
from jarvis.page.view import draw
from jarvis.types import Expense
from tests.conftest import NOW, TEKNIK, WIB, make_teknik, new_expense, reply, teknik_msg, write_business
from tests.page.conftest import World, stamp
from tests.page.test_google_sheet import PretendGoogle

TAB = "Pengeluaran"
GAMMA = {"key": "gamma", "name": "Gamma", "timezone": "Asia/Jakarta", "features": ["expenses"],
         "groups": [{"id": "sim:gamma-group", "name": "Gamma staff"}],
         "jarvis": {"ids": ["sim:jarvis"], "names": ["Jarvis"]}, "specialists": ["assistant"],
         "members": [{"name": "Gita", "role": "owner", "address_as": "Bu", "ids": ["sim:gita"],
                      "display_names": ["Gita"], "called": ["git"]}]}


class Books(World):
    """A page world whose businesses come from a folder of the test's choosing."""

    def __init__(self, root, businesses_dir=None):
        super().__init__(root)
        self.registry = Registry.load(root, businesses_dir)
        self.config = PageConfig()  # Indonesian, as the owner sees it
        self.teknik = self.store.for_business("demo-teknik")
        self.gamma = self.store.for_business("gamma")

    def spend(self, bs, amount, what, day, by="Rini", **more):
        self.now += timedelta(seconds=1)
        return bs.create_expense(Expense(id="", spent_on=day, amount=amount, what=what, **more), by=by,
                                 at=stamp(self.now), source_message_id="m-chat")

    def chat_expense(self, bs, expense_id, action="update_expense", by="Rini", **changes):
        """A change to an expense made from the chat side, straight into the store."""
        before = bs.get_expense(expense_id)
        after = copy.deepcopy(before)
        for key, value in changes.items():
            setattr(after, key, value)
        self.now += timedelta(seconds=5)
        bs.change_expense(before, after, action=action, by=by, at=stamp(self.now), source_message_id="m-chat")

    def listed(self, tab=TAB):
        """The expense rows of the tab, top to bottom: (tag, cells)."""
        return [(RowTag.parse(row[0]), row) for row in self.sheet.grid[tab] if RowTag.parse(row[0])]

    def ids(self, tab=TAB):
        return [row[E_ID] for _, row in self.listed(tab)]

    def line(self, start, tab=TAB):
        """The first line of the tab whose text begins with `start`, as "a | b | c"."""
        for row in self.sheet.grid[tab]:
            text = " | ".join(str(v) for v in row[1:] if v != "")
            if text.startswith(start):
                return text
        raise AssertionError(f'no line starting with "{start}" on {tab}:\n{self.tab_text(tab)}')


@pytest.fixture
def solo(root):
    """A page with one business, demo-teknik: expenses on, clock of Makassar (WIB + 1 hour)."""
    return Books(root, TEKNIK)


@pytest.fixture
def many(root):
    """alpha and beta (no features), plus demo-teknik and gamma (expenses on)."""
    shutil.copytree(TEKNIK / "demo-teknik", root / "businesses" / "demo-teknik")
    write_business(root, GAMMA, "GAMMA-SECRET-RULE")
    return Books(root)


def kinds(bs):
    return [row["kind"] for row in bs.attention()]


# --- with and without the feature -------------------------------------------

def test_without_the_feature_there_is_no_tab_and_no_line(world):
    # Even expenses sitting in the store of a business without the feature are not shown.
    world.alpha.create_expense(Expense(id="", spent_on="2027-01-05", amount=5000, what="parkir"), by="Adi",
                               at=stamp(world.now), source_message_id="m1")
    world.sync()
    assert list(world.sheet.grid) == ["Today", "All tasks", "Done", "Jarvis notes"]
    assert "xpense" not in world.tab_text("Today") and "engeluaran" not in world.tab_text("Today")
    assert all(len(row) == COLUMNS for rows in world.sheet.grid.values() for row in rows)
    assert wide_tabs(world.registry, world.config) == {}


def test_with_the_feature_the_tab_is_drawn_after_the_other_four(solo):
    solo.spend(solo.teknik, 250000, "kabel NYM 50 m", "2027-01-05", category="bahan", paid_by="Rini",
               paid_to="Toko Listrik Maju", method="transfer", note="untuk proyek ruko")
    report = solo.sync()
    assert report.wrote
    assert list(solo.sheet.grid) == ["Hari ini", "Semua tugas", "Selesai", "Catatan Jarvis", TAB]
    assert solo.sheet.grid[TAB][0][1] == "Pengeluaran"
    tag, row = solo.listed()[0]
    assert row[1:E_BUSINESS + 1] == ["5 Jan", "kabel NYM 50 m", "250000", "bahan", "Rini", "Toko Listrik Maju",
                                     "transfer", "untuk proyek ruko", "E1", False, "", "", ""]
    assert (tag.kind, tag.business, tag.task_id, tag.fields) == ("expense", "demo-teknik", "E1", {E_VOID: "void"})
    header = next(row for row in solo.sheet.grid[TAB] if row[1] == "Tanggal")
    assert header[1:] == ["Tanggal", "Keterangan", "Jumlah", "Kategori", "Dibayar oleh", "Dibayar ke", "Cara",
                          "Catatan", "ID", "Batal", "Diganti ke", "Sudah diganti", ""]


def test_the_cells_of_a_row_have_the_right_kinds(solo):
    solo.spend(solo.teknik, 250000, "kabel", "2027-01-05")
    page = draw(solo.registry, solo.store, solo.now, solo.config, draw_id="d")
    tab = page[-1]
    row = next(r for r in tab.rows if RowTag.parse(r[0].value))
    assert row[E_AMOUNT] == Cell("250000", MONEY)
    assert row[E_VOID] == Cell(False, CHECKBOX, editable=True)
    assert [c.editable for c in row].count(True) == 1  # one blue cell per row
    assert all(len(r) == EXPENSE_COLUMNS for r in tab.rows) and len(tab.widths) == EXPENSE_COLUMNS
    assert all(len(r) == COLUMNS for t in page[:4] for r in t.rows)  # the other tabs are as wide as they were


def test_the_tab_in_english(solo):
    solo.config = PageConfig(language="en")
    solo.spend(solo.teknik, 250000, "kabel", "2027-01-05")
    solo.sync()
    assert list(solo.sheet.grid)[-1] == "Expenses"
    assert solo.line("Today", "Expenses") == "Today | Rp250.000 | 1 entry"
    assert "Expenses today: Rp250.000, this month: Rp250.000" in solo.tab_text("Today")


def test_an_empty_book_says_so(solo):
    solo.sync()
    assert solo.line("Hari ini") == "Hari ini | Rp0 | 0 catatan"
    assert "(kosong)" in solo.tab_text(TAB) and solo.listed() == []


# --- totals and order -------------------------------------------------------

def test_totals_of_today_week_month_and_last_month(solo):
    # NOW is Tuesday 5 Jan 2027; the week began on Monday the 4th.
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.spend(solo.teknik, 20000, "parkir", "2027-01-05")
    solo.spend(solo.teknik, 300000, "pipa", "2027-01-04")
    solo.spend(solo.teknik, 4000, "fotokopi", "2027-01-03")  # Sunday: last week, this month
    solo.spend(solo.teknik, 50000, "makan siang", "2026-12-31")
    solo.spend(solo.teknik, 1000000, "freon", "2026-12-01")
    solo.spend(solo.teknik, 777, "terlalu lama", "2026-11-30")  # two months back: not on the page
    solo.sync()
    assert solo.line("Hari ini") == "Hari ini | Rp120.000 | 2 catatan"
    assert solo.line("Minggu ini") == "Minggu ini | Rp420.000 | 3 catatan"
    assert solo.line("Bulan ini") == "Bulan ini (Jan) | Rp424.000 | 4 catatan"
    assert solo.line("Bulan lalu") == "Bulan lalu (Des) | Rp1.050.000 | 2 catatan"
    assert "Pengeluaran hari ini: Rp120.000, bulan ini: Rp424.000" in solo.tab_text("Hari ini")


def test_the_list_is_this_month_and_last_month_newest_first(solo):
    solo.spend(solo.teknik, 1, "a", "2026-12-01")   # E1
    solo.spend(solo.teknik, 2, "b", "2027-01-05")   # E2
    solo.spend(solo.teknik, 3, "c", "2026-11-30")   # E3: too old
    solo.spend(solo.teknik, 4, "d", "2027-01-03")   # E4
    solo.spend(solo.teknik, 5, "e", "2027-01-05")   # E5: same day as E2, written later
    for n in range(6):                              # E6..E11: ids are ordered as numbers, not as text
        solo.spend(solo.teknik, 6, "f", "2027-01-02")
    solo.sync()
    assert solo.ids() == ["E5", "E2", "E4", "E11", "E10", "E9", "E8", "E7", "E6", "E1"]
    assert [row[1] for _, row in solo.listed()][:3] == ["5 Jan", "5 Jan", "3 Jan"]
    assert solo.listed()[-1][1][1] == "1 Des"


def test_void_expenses_are_not_listed_and_not_counted(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", category="transport")
    solo.spend(solo.teknik, 999000, "salah catat", "2027-01-05", category="alat")
    solo.chat_expense(solo.teknik, "E2", action="void_expense", status="void")
    solo.sync()
    assert solo.ids() == ["E1"]
    assert solo.line("Hari ini") == "Hari ini | Rp100.000 | 1 catatan"
    assert "alat" not in solo.tab_text(TAB) and "999" not in solo.tab_text(TAB)
    assert "Pengeluaran hari ini: Rp100.000, bulan ini: Rp100.000" in solo.tab_text("Hari ini")


def test_this_months_subtotals_per_category_and_per_payer_largest_first(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05", category="transport", paid_by="Bayu")
    solo.spend(solo.teknik, 300000, "pipa", "2027-01-04", category="bahan", paid_by="Rini")
    solo.spend(solo.teknik, 250000, "kabel", "2027-01-02", category="bahan", paid_by="Rini")
    solo.spend(solo.teknik, 40000, "lain-lain", "2027-01-02")  # no category, no payer
    solo.spend(solo.teknik, 900000, "freon", "2026-12-20", category="alat", paid_by="Joko")  # last month: not here
    solo.sync()
    text = solo.tab_text(TAB).splitlines()
    start = next(i for i, line in enumerate(text) if "Bulan ini per kategori" in line)
    assert [line.strip(" |") for line in text[start + 1:start + 4]] == [
        "bahan | Rp550.000 | 2 catatan", "transport | Rp100.000 | 1 catatan", "lainnya | Rp40.000 | 1 catatan"]
    start = next(i for i, line in enumerate(text) if "Bulan ini per pembayar" in line)
    assert [line.strip(" |") for line in text[start + 1:start + 4]] == [
        "Rini | Rp550.000 | 2 catatan", "Bayu | Rp100.000 | 1 catatan", "(tidak dicatat) | Rp40.000 | 1 catatan"]
    assert "alat" not in "\n".join(text[:start + 4])


def test_no_more_rows_than_the_cap_and_the_rest_is_counted(solo):
    assert PageConfig().max_expense_rows == 300
    for n in range(5):
        solo.spend(solo.teknik, 1000 * (n + 1), f"barang {n}", "2027-01-05")
    solo.config = replace(solo.config, max_expense_rows=2)
    solo.sync()
    assert solo.ids() == ["E5", "E4"]
    assert "+3 lagi tidak ditampilkan" in solo.tab_text(TAB)
    assert solo.line("Hari ini") == "Hari ini | Rp15.000 | 5 catatan"  # the totals count every expense


def test_the_cap_can_be_set_in_settings(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"page": {"max_expense_rows": 50}}))
    assert load_page_config(tmp_path).max_expense_rows == 50
    assert checked(PageConfig(), max_expense_rows="many").max_expense_rows == 300


# --- the business's own clock ------------------------------------------------

def test_the_month_turns_at_midnight_in_the_businesss_own_time_zone(many):
    # 31 Jan 23:30 in Jakarta is already 1 Feb 00:30 in Makassar.
    many.now = datetime(2027, 1, 31, 23, 30, tzinfo=WIB)
    for bs in (many.teknik, many.gamma):
        many.spend(bs, 100000, "hari terakhir Januari", "2027-01-31")
        many.spend(bs, 20000, "awal Januari", "2027-01-01")
        many.spend(bs, 3000, "satu Februari", "2027-02-01")
        many.spend(bs, 400, "Desember", "2026-12-31")
    many.sync(minutes=0)
    text = [line.strip(" |") for line in many.tab_text(TAB).splitlines()]
    first, second = text.index("Demo Teknik Pendingin"), text.index("Gamma")  # the heads of the two blocks
    teknik, gamma = text[first:second], text[second:]

    def of(block, label):
        return next(line for line in block if line.startswith(label))
    # Makassar: today is Monday 1 Feb. January is "last month" and December is off the page.
    assert of(teknik, "Hari ini") == "Hari ini | Rp3.000 | 1 catatan"
    assert of(teknik, "Minggu ini") == "Minggu ini | Rp3.000 | 1 catatan"
    assert of(teknik, "Bulan ini") == "Bulan ini (Feb) | Rp3.000 | 1 catatan"
    assert of(teknik, "Bulan lalu") == "Bulan lalu (Jan) | Rp120.000 | 2 catatan"
    # Jakarta: still Sunday 31 Jan. The 1 Feb entry is tomorrow's: in no total of today, the week or the month.
    assert of(gamma, "Hari ini") == "Hari ini | Rp100.000 | 1 catatan"
    assert of(gamma, "Minggu ini") == "Minggu ini | Rp100.000 | 1 catatan"
    assert of(gamma, "Bulan ini") == "Bulan ini (Jan) | Rp120.000 | 2 catatan"
    assert of(gamma, "Bulan lalu") == "Bulan lalu (Des) | Rp400 | 1 catatan"
    listed = {(tag.business, row[E_ID]) for tag, row in many.listed()}
    assert ("demo-teknik", "E4") not in listed  # December, two months back in Makassar
    assert ("gamma", "E4") in listed            # December, last month in Jakarta
    assert ("demo-teknik", "E3") in listed      # 1 Feb is today in Makassar
    assert ("gamma", "E3") not in listed        # and tomorrow, in next month, in Jakarta
    today = many.tab_text("Hari ini")
    assert "Pengeluaran hari ini: Rp3.000, bulan ini: Rp3.000" in today
    assert "Pengeluaran hari ini: Rp100.000, bulan ini: Rp120.000" in today


def test_an_expense_written_from_the_chat_lands_on_the_page(root):
    j, _ = make_teknik(root, [reply([new_expense(45000, "lakban", category="bahan")], "ack", "sip")])
    # 5 Jan 23:30 in Jakarta: the chat line is written on 6 Jan in Makassar.
    j.handle(teknik_msg("beli lakban 45rb", mentions_jarvis=True, minute=13 * 60 + 30))
    books = Books(root, TEKNIK)
    books.store, books.teknik = j.store, j.store.for_business("demo-teknik")
    books.now = NOW + timedelta(hours=13, minutes=31)
    books.sync(minutes=0)
    assert [row[1:6] for _, row in books.listed()] == [["6 Jan", "lakban", "45000", "bahan", "Rini"]]
    assert books.line("Hari ini") == "Hari ini | Rp45.000 | 1 catatan"


# --- more than one business --------------------------------------------------

def test_with_more_businesses_each_has_its_block_and_rows_name_their_business(many):
    many.spend(many.teknik, 100000, "bensin", "2027-01-05")
    many.spend(many.gamma, 70000, "kertas", "2027-01-05")
    many.spend(many.alpha, 5, "no feature", "2027-01-05")
    many.sync()
    header = next(row for row in many.sheet.grid[TAB] if row[1] == "Tanggal")
    assert header[E_BUSINESS] == "Bisnis"
    assert [(row[E_ID], row[E_BUSINESS]) for _, row in many.listed()] == [
        ("E1", "Demo Teknik Pendingin"), ("E1", "Gamma")]
    text = many.tab_text(TAB)
    assert "Alpha" not in text and "Beta" not in text and "no feature" not in text
    today = many.tab_text("Hari ini").splitlines()
    assert [line.strip(" |") for line in today if "Pengeluaran hari ini" in line] == [
        "Pengeluaran hari ini: Rp100.000, bulan ini: Rp100.000",
        "Pengeluaran hari ini: Rp70.000, bulan ini: Rp70.000"]
    # Each line sits right under the summary of its own business.
    at = next(i for i, line in enumerate(today) if line.startswith("Gamma |"))
    assert "Rp70.000" in today[at + 1]


# --- the blue cell: "Batal" ---------------------------------------------------

def test_ticking_batal_voids_the_expense(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.spend(solo.teknik, 999000, "salah catat", "2027-01-05")
    solo.sync()
    assert solo.sheet.edit("demo-teknik", "E2", "void", True) == 1
    report = solo.sync()
    assert report.applied == [{"business": "demo-teknik", "expense_id": "E2", "field": "status", "value": "void"}]
    assert solo.teknik.get_expense("E2").status == "void" and solo.teknik.get_expense("E1").status == "ok"
    last = solo.teknik.expense_history("E2")[-1]
    assert (last["action"], last["by"], last["source_message_id"]) == ("void_expense", "Bayu (page)", "page:d1")
    assert last["before"]["status"] == "ok" and last["after"]["status"] == "void"
    assert solo.ids() == ["E1"] and solo.line("Hari ini") == "Hari ini | Rp100.000 | 1 catatan"
    assert solo.teknik.attention() == []
    # A third round finds nothing left to do.
    writes = solo.sheet.writes
    assert solo.sync().applied == [] and solo.sheet.writes == writes
    assert len(solo.teknik.expense_history("E2")) == 2


def test_an_expense_changed_in_the_chat_meanwhile_is_not_voided(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.sync()
    solo.chat_expense(solo.teknik, "E1", amount=150000)  # the owner is still looking at Rp100.000
    solo.sheet.edit("demo-teknik", "E1", "void", True)
    report = solo.sync()
    assert report.applied == [] and len(report.conflicts) == 1
    assert solo.teknik.get_expense("E1").status == "ok" and solo.teknik.get_expense("E1").amount == 150000
    assert kinds(solo.teknik) == ["page_conflict"]
    note = solo.teknik.attention()[0]
    assert "E1 bensin" in note["detail"] and note["message_id"] == "page:d1"
    # The box is empty again, the row shows the chat's amount, and the first tab says what happened.
    tag, row = solo.listed()[0]
    assert row[E_VOID] is False and row[E_AMOUNT] == "150000"
    assert "E1 bensin" in solo.tab_text("Hari ini")
    # He can tick again, now that he has seen the new amount.
    solo.sheet.edit("demo-teknik", "E1", "void", True)
    solo.sync()
    assert solo.teknik.get_expense("E1").status == "void"
    assert kinds(solo.teknik) == ["page_conflict"]


def test_an_expense_already_voided_in_the_chat_needs_nothing(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.sync()
    solo.chat_expense(solo.teknik, "E1", action="void_expense", status="void")
    solo.sheet.edit("demo-teknik", "E1", "void", True)
    report = solo.sync()
    assert report.applied == [] and report.conflicts == [] and solo.teknik.attention() == []
    assert len(solo.teknik.expense_history("E1")) == 2 and solo.ids() == []


def test_a_void_is_saved_once_when_the_redraw_fails(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.sync()
    solo.sheet.edit("demo-teknik", "E1", "void", True)
    solo.sheet.fail_writes = 1
    assert solo.sync().error
    assert solo.teknik.get_expense("E1").status == "void"
    report = solo.sync()  # the old tick is still sitting there
    assert report.applied == [] and report.conflicts == [] and report.rejected == []
    assert len(solo.teknik.expense_history("E1")) == 2 and solo.ids() == []


def test_unticking_after_a_failed_redraw_does_not_bring_the_expense_back(solo):
    """A void cannot be undone on the page (nor in the chat): the entry has to be written again."""
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.sync()
    solo.sheet.edit("demo-teknik", "E1", "void", True)
    solo.sheet.fail_writes = 1
    solo.sync()
    solo.sheet.edit("demo-teknik", "E1", "void", False)
    report = solo.sync()
    assert report.applied == [] and solo.teknik.get_expense("E1").status == "void"


def test_something_typed_into_the_box_is_refused_out_loud(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.sync()
    solo.sheet.edit("demo-teknik", "E1", "void", "hapus")
    report = solo.sync()
    assert report.applied == [] and len(report.rejected) == 1
    assert solo.teknik.get_expense("E1").status == "ok" and kinds(solo.teknik) == ["page_rejected_edit"]
    assert "hapus" in solo.teknik.attention()[0]["detail"] and "E1 bensin" in solo.teknik.attention()[0]["detail"]


def test_a_row_whose_tag_and_id_cell_disagree_is_ignored(solo):
    """Sorted without the hidden column, or a pasted row: one expense's tick can never void another."""
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.spend(solo.teknik, 20000, "parkir", "2027-01-05")
    solo.sync()
    rows = solo.sheet.grid[TAB]
    first, second = [i for i, row in enumerate(rows) if RowTag.parse(row[0])]
    rows[first][0], rows[second][0] = rows[second][0], rows[first][0]  # the tags changed places
    rows[first][E_VOID] = True
    report = solo.sync()
    assert report.applied == [] and report.wrote
    assert [e.status for e in solo.teknik.expenses()] == ["ok", "ok"] and solo.teknik.attention() == []


def test_an_expense_row_is_never_taken_for_a_task_row(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.task(solo.teknik, "Servis AC ruko")
    solo.sync()
    solo.sync()
    assert solo.teknik.attention() == []  # no "row E1 matches no task"
    solo.sheet.edit("demo-teknik", "T1", "done", True)
    solo.sheet.edit("demo-teknik", "E1", "void", True)
    report = solo.sync()
    assert len(report.applied) == 2
    assert solo.teknik.get_task("T1").status == "done" and solo.teknik.get_expense("E1").status == "void"


def test_businesses_stay_apart(many):
    many.spend(many.teknik, 100000, "bensin", "2027-01-05")
    many.spend(many.gamma, 70000, "kertas", "2027-01-05")
    many.sync()
    many.sheet.edit("gamma", "E1", "void", True)
    many.sync()
    assert many.gamma.get_expense("E1").status == "void" and many.teknik.get_expense("E1").status == "ok"
    assert many.gamma.expense_history("E1")[-1]["by"] == "Gita (page)"
    # The same tick with the business cell of another business: tag and row disagree, nothing is saved.
    index = next(i for i, row in enumerate(many.sheet.grid[TAB]) if RowTag.parse(row[0]))
    many.sheet.grid[TAB][index][E_BUSINESS] = "Gamma"
    many.sheet.grid[TAB][index][E_VOID] = True
    many.sync()
    assert many.teknik.get_expense("E1").status == "ok"


def test_a_tag_for_a_business_without_the_feature_voids_nothing(many):
    many.spend(many.alpha, 5000, "parkir", "2027-01-05")  # in the store, but alpha has no expense book
    many.spend(many.teknik, 100000, "bensin", "2027-01-05")
    many.sync()
    index = next(i for i, row in enumerate(many.sheet.grid[TAB]) if RowTag.parse(row[0]))
    row = many.sheet.grid[TAB][index]
    forged = RowTag(business="alpha", task_id="E1", draw_id="d1", fields={E_VOID: "void"}, drawn={E_VOID: False},
                    base={"status": "ok", "changes": 1}, kind="expense")
    row[0], row[E_BUSINESS], row[E_VOID] = forged.dump(), "Alpha", True
    report = many.sync()
    assert report.applied == [] and many.alpha.get_expense("E1").status == "ok"
    assert many.teknik.get_expense("E1").status == "ok"


def test_a_tick_on_an_old_expenses_tab_is_not_read_once_the_feature_is_off(many):
    many.spend(many.teknik, 100000, "bensin", "2027-01-05")
    many.sync()
    many.sheet.edit("demo-teknik", "E1", "void", True)
    many.registry = Registry([b for b in many.registry.all() if not b.features])
    many.sync()
    assert many.teknik.get_expense("E1").status == "ok"


def test_nothing_changed_means_nothing_rewritten_with_the_tab(solo):
    solo.spend(solo.teknik, 1250000, "kompresor", "2027-01-05", category="alat", paid_by="Bayu")
    solo.sync()
    writes = solo.sheet.writes
    report = solo.sync()
    assert not report.wrote and solo.sheet.writes == writes and solo.sheet.touches == 1


def test_an_edit_made_while_jarvis_worked_is_not_written_over(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.spend(solo.teknik, 20000, "parkir", "2027-01-05")
    solo.sync()
    solo.chat_expense(solo.teknik, "E2", amount=25000)  # so the page has to be redrawn
    solo.sheet.after_read = [lambda: solo.sheet.edit("demo-teknik", "E1", "void", True)]  # right after the look
    report = solo.sync()
    assert report.attempts == 2 and solo.teknik.get_expense("E1").status == "void"


def test_an_expense_book_that_cannot_be_read_does_not_cost_the_owner_the_task_page(solo, monkeypatch):
    from jarvis.page import expenses

    def broken(*args):
        raise RuntimeError("pretend fault")
    solo.task(solo.teknik, "Servis AC ruko")
    monkeypatch.setattr(expenses, "read_books", broken)
    report = solo.sync()
    assert report.wrote and report.error is None
    assert list(solo.sheet.grid) == ["Hari ini", "Semua tugas", "Selesai", "Catatan Jarvis"]
    assert "T1 Servis AC ruko" in solo.tab_text("Semua tugas")


# --- the tag ----------------------------------------------------------------

def test_task_tags_are_written_as_before_and_expense_tags_say_what_they_are():
    task = RowTag(business="alpha", task_id="T1", draw_id="d1", fields={7: "done"}, drawn={7: False},
                  base={"status": "open"})
    assert task.dump() == '{"b":"alpha","t":"T1","d":"d1","f":{"7":"done"},"c":{"7":false},"s":{"status":"open"}}'
    assert RowTag.parse(task.dump()) == task and task.kind == "task"
    expense = replace(task, task_id="E1", fields={E_VOID: "void"}, drawn={E_VOID: False}, kind="expense")
    assert '"k":"expense"' in expense.dump() and RowTag.parse(expense.dump()) == expense
    # A tag may only name the cells and meanings of its own kind.
    assert RowTag.parse(replace(expense, fields={E_VOID: "done"}).dump()) is None
    assert RowTag.parse(replace(expense, fields={3: "void"}).dump()) is None
    assert RowTag.parse(replace(task, fields={7: "void"}).dump()) is None
    assert RowTag.parse(replace(task, fields={E_VOID: "done"}).dump()) is None
    assert RowTag.parse(replace(task, kind="invoice").dump()) is None


# --- Google ------------------------------------------------------------------

def test_an_amount_is_sent_as_a_number_shown_as_rupiah():
    data = cell_data(Cell("1250000", MONEY), E_AMOUNT)
    assert data["userEnteredValue"] == {"numberValue": 1250000}
    assert data["userEnteredFormat"]["numberFormat"] == {"type": "NUMBER", "pattern": '"Rp"#,##0'}
    assert "userEnteredValue" not in cell_data(Cell("", MONEY), E_AMOUNT)


def test_the_wide_tab_is_read_and_made_at_its_full_width(solo):
    solo.spend(solo.teknik, 250000, "kabel", "2027-01-05")
    assert wide_tabs(solo.registry, solo.config) == {TAB: EXPENSE_COLUMNS}
    assert wide_tabs(solo.registry, PageConfig(language="en")) == {"Expenses": EXPENSE_COLUMNS}
    google = PretendGoogle({"Hari ini": 1, TAB: 5, "Milik owner": 9},
                           {TAB: [["{tag", "5 Jan", "kabel", 250000, "", "", "", "", "", "E1", True]]})
    sheet = GoogleSheet("sheet-id", google, wide=wide_tabs(solo.registry, solo.config))
    grid = sheet.read()
    url = google.calls[1][1]
    assert "ranges='Hari ini'!A:I" in url and f"ranges='{TAB}'!A:N" in url and "ranges='Milik owner'!A:I" in url
    assert grid[TAB][0][E_AMOUNT] == "250000" and grid[TAB][0][E_VOID] is True

    page = draw(solo.registry, solo.store, solo.now, solo.config, draw_id="d1")
    sheet.write(page)
    requests = google.calls[-1][2]["requests"]
    sizes = {r["updateSheetProperties"]["properties"]["sheetId"]:
             r["updateSheetProperties"]["properties"]["gridProperties"]["columnCount"]
             for r in requests if "updateSheetProperties" in r}
    assert sizes[5] == EXPENSE_COLUMNS and sizes[1] == COLUMNS
    cells = next(r["updateCells"] for r in requests if "updateCells" in r and r["updateCells"]["range"]["sheetId"] == 5)
    row = next(r["values"] for r in cells["rows"] if r["values"][E_ID].get("userEnteredValue") == {"stringValue": "E1"})
    assert row[E_AMOUNT]["userEnteredValue"] == {"numberValue": 250000}
    assert row[E_VOID]["dataValidation"] == {"condition": {"type": "BOOLEAN"}}
    assert row[E_VOID]["userEnteredValue"] == {"boolValue": False}
    hidden = [r for r in requests if r.get("updateDimensionProperties", {}).get("properties") == {"hiddenByUser": True}
              and r["updateDimensionProperties"]["range"]["sheetId"] == 5]
    assert len(hidden) == 1


def test_a_whole_round_against_a_pretend_google_reads_the_tick(solo):
    """What Google gives back for the tab (numbers as numbers, ticks as true/false) is read as an edit."""
    solo.spend(solo.teknik, 250000, "kabel", "2027-01-05")
    page = draw(solo.registry, solo.store, solo.now, solo.config, draw_id="d1")
    values = {tab.name: tab.values() for tab in page}
    row = next(r for r in values[TAB] if RowTag.parse(r[0]))
    row[E_AMOUNT], row[E_VOID] = 250000, True  # as Google returns them
    del row[E_BUSINESS:]  # Google leaves empty cells at the end of a row out
    google = PretendGoogle({tab.name: n + 1 for n, tab in enumerate(page)}, values)
    sheet = GoogleSheet("sheet-id", google, wide=wide_tabs(solo.registry, solo.config))
    report = sync_once(solo.registry, solo.store, sheet, solo.now + timedelta(minutes=1), solo.config,
                       new_id=lambda: "d2")
    assert report.error is None and len(report.applied) == 1
    assert solo.teknik.get_expense("E1").status == "void"
    assert solo.teknik.expense_history("E1")[-1]["source_message_id"] == "page:d1"


# --- words and the preview ---------------------------------------------------

def test_both_languages_have_every_word():
    assert set(WORDS["id"]) == set(WORDS["en"])
    for language in WORDS.values():
        assert language["tab_expenses"] and language["h_void"] and language["exp_conflict"]


def test_the_demo_can_show_the_tab_when_asked(tmp_path, root):
    from jarvis.page.__main__ import main
    from tests.conftest import FIXTURES
    plain, asked = tmp_path / "plain.html", tmp_path / "asked.html"
    common = ["preview", "--demo", "--root", str(root), "--businesses", str(FIXTURES)]
    assert main(common + ["--out", str(plain)]) == 0
    assert main(common + ["--expenses", "--out", str(asked)]) == 0
    assert "Pengeluaran" not in plain.read_text(encoding="utf-8")
    html = asked.read_text(encoding="utf-8")
    assert "<h2>Pengeluaran</h2>" in html and "Dibayar oleh" in html and "Rp" in html and "Demo Toko Cat" in html
    assert "Pengeluaran hari ini: Rp" in html


# --- review findings ----------------------------------------------------------

def test_a_row_of_an_expense_that_is_gone_is_only_reported_when_its_box_was_ticked(solo):
    solo.spend(solo.teknik, 100000, "bensin", "2027-01-05")
    solo.sync()
    solo.teknik._run("DELETE FROM expenses WHERE business=? AND id=?", ("demo-teknik", "E1"))  # cannot happen; pretend
    from jarvis.page import edits
    quiet = edits.apply_edits(solo.registry, solo.store, solo.sheet.read(), solo.now, WORDS["id"])
    assert quiet.rejected == [] and solo.teknik.attention() == []
    assert solo.sheet.edit("demo-teknik", "E1", "void", True) == 1
    loud = edits.apply_edits(solo.registry, solo.store, solo.sheet.read(), solo.now, WORDS["id"])
    assert len(loud.rejected) == 1 and "E1" in loud.rejected[0] and kinds(solo.teknik) == ["page_rejected_edit"]


def test_an_expense_book_that_cannot_be_read_is_logged_and_noted_once(solo, monkeypatch, caplog):
    from jarvis.page import expenses

    def broken(*args):
        raise RuntimeError("pretend fault 081234567890")
    monkeypatch.setattr(expenses, "read_books", broken)
    with caplog.at_level("ERROR"):
        solo.sync()
        solo.sync()
    assert any(r.exc_info and "expense book" in r.getMessage() for r in caplog.records)
    assert kinds(solo.teknik) == ["page_expenses_unreadable"]
    detail = solo.teknik.attention()[0]["detail"]
    assert "RuntimeError" in detail and "pretend fault" in detail and "0812" not in detail
    assert "buku pengeluaran tidak terbaca" in solo.tab_text("Catatan Jarvis")


def test_the_page_has_words_for_every_note_the_expense_book_writes():
    for language in ("id", "en"):
        for kind in ("expense_same_ref", "expense_payer_unknown", "page_expenses_unreadable"):
            assert WORDS[language]["kinds"].get(kind), (language, kind)
