"""The knowledge box: a tab where the owner types what Jarvis should know.

The rules under test: the owner's text is the original and is never written
over; a row typed there reaches the store, an edit or a deleted row too;
every row gets a status that says what happened to it; businesses never mix.
"""

import copy
import sqlite3

import pytest

from jarvis.context import Registry
from jarvis.page import box
from jarvis.page.box import STATUS_COL, sync_box
from jarvis.page.config import PageConfig
from jarvis.page.sheet import SheetError
from jarvis.page.sync import box_round
from jarvis.settings import Settings

TAB = "Knowledge"
HEAD = ["Topic", "What Jarvis should know", "Status (filled in by Jarvis)", "Business"]


class Box:
    """A page with one business (alpha) unless `both`, and short helpers."""

    def __init__(self, world, both=False, **caps):
        self.w = world
        self.registry = world.registry if both else Registry([world.registry.get("alpha")])
        self.settings = Settings()
        self.settings.caps.update(caps)

    def sync(self):
        return sync_box(self.registry, self.w.store, self.w.sheet, self.w.now, self.w.config, self.settings)

    def rows(self, *rows):
        """The owner's tab: the header, then these rows."""
        self.w.sheet.grid[TAB] = [list(HEAD)] + [list(r) for r in rows]

    def status(self, row):
        cells = self.w.sheet.grid[TAB][row]
        return cells[STATUS_COL] if len(cells) > STATUS_COL else ""


@pytest.fixture
def one(world):
    return Box(world)


def owner_cells(sheet):
    """Everything in the tab except the status column, which is Jarvis's."""
    return [[v for col, v in enumerate(row) if col != STATUS_COL] for row in sheet.grid[TAB]]


# --- the tab ---------------------------------------------------------------

def test_the_tab_is_made_once_when_missing(one, world):
    report = one.sync()
    assert report.created and world.sheet.creates == 1 and world.sheet.writes == 0
    rows = world.sheet.grid[TAB]
    assert len(rows) == 200 and HEAD in rows
    report = one.sync()
    assert not report.created and world.sheet.creates == 1 and world.sheet.touches == 0
    assert world.alpha.box_notes() == []  # the example row is not knowledge


def test_the_indonesian_tab_says_what_the_owner_must_know(one, world):
    world.config = PageConfig(language="id")
    one.sync()
    text = "\n".join(str(row[0]) for row in world.sheet.grid["Pengetahuan"][:4])
    for part in ("Satu baris = satu hal", "±1 menit", "siapa saja di grup", "rahasia", "dokumen SOP yang lama"):
        assert part in text
    assert world.sheet.grid["Pengetahuan"][4][:4] == ["Topik", "Yang perlu Jarvis tahu", "Status (diisi Jarvis)", "Bisnis"]
    assert world.sheet.grid["Pengetahuan"][5][2] == "Contoh, tidak dipakai"


def test_an_existing_tab_is_never_written_whole_however_it_looks(one, world):
    for odd in ([["only one cell"]], [["", ""], ["x", "y"]], [[], ["", "", "", "", "", "far right"]]):
        world.sheet.grid[TAB] = copy.deepcopy(odd)
        report = one.sync()
        assert world.sheet.writes == 0 and world.sheet.creates == 0 and world.sheet.touches == 0
        assert world.sheet.grid[TAB] == odd and "no header row" in report.problem


def test_box_code_has_no_whole_page_write():
    import inspect
    assert ".write(" not in inspect.getsource(box)


def test_a_half_made_tab_without_one_filled_cell_is_filled(one, world):
    world.sheet.fail_writes = 1  # the tab is added, then the filling fails
    assert one.sync().problem == "pretend write failure" and world.sheet.grid[TAB] == []
    assert one.sync().created and HEAD in world.sheet.grid[TAB]
    world.sheet.grid[TAB] = [["", ""], [""]]  # empty cells only: still nobody's text
    assert one.sync().created and world.sheet.creates == 2


def test_the_fake_sheet_refuses_to_create_over_a_filled_tab(world):
    world.sheet.grid[TAB] = [["mine"]]
    with pytest.raises(AssertionError):
        world.sheet.create_tab(box.template({"tab_box": TAB, **{k: v for k, v in box.WORDS["en"].items() if k != "tab_box"}}))
    assert world.sheet.grid[TAB] == [["mine"]]


def test_a_tab_from_another_language_is_the_box_and_no_second_one_is_made(one, world):
    world.sheet.grid["Pengetahuan"] = [["Topik", "Yang perlu Jarvis tahu", "Status (diisi Jarvis)", "Bisnis"],
                                       ["Retur", "Retur paling lama 10 hari"]]
    report = one.sync()  # the page is in English now
    assert not report.created and TAB not in world.sheet.grid and world.sheet.creates == 0
    assert world.alpha.box_notes() == [("Retur", "Retur paling lama 10 hari")]
    assert world.sheet.grid["Pengetahuan"][1][STATUS_COL] == "Read ✓"
    world.sheet.grid["Pengetahuan"] = []  # emptied: filled again under its own name, still no second tab
    assert one.sync().created and TAB not in world.sheet.grid and world.sheet.grid["Pengetahuan"][4] == HEAD


def test_statuses_are_not_sent_when_the_tab_moved_since_it_was_read(one, world):
    one.rows(["Retur", "Retur paling lama 10 hari"], ["Ongkir", "Gratis ongkir dalam kota"])
    # Right after Jarvis's first look the owner inserts a column before the status column.
    world.sheet.after_read.append(lambda: [row.insert(2, "") for row in world.sheet.grid[TAB]])
    before_statuses = None

    def remember():
        nonlocal before_statuses
        before_statuses = copy.deepcopy(world.sheet.grid[TAB])
    world.sheet.after_read.append(remember)
    report = one.sync()
    assert report.touched == 0 and world.sheet.touches == 0 and world.sheet.grid[TAB] == before_statuses


def test_the_owner_typing_during_a_round_is_not_lost(one, world):
    one.rows(["Retur", "Retur paling lama 10 hari"])
    world.sheet.after_read.append(lambda: world.sheet.grid[TAB].append(["Ongkir", "Gratis ongkir dalam kota", "", ""]))
    assert one.sync().touched == 0  # the tab moved: statuses wait for the next round
    assert world.sheet.writes == 0 and world.sheet.touches == 0
    assert owner_cells(world.sheet) == [[HEAD[0], HEAD[1], HEAD[3]], ["Retur", "Retur paling lama 10 hari"],
                                        ["Ongkir", "Gratis ongkir dalam kota", ""]]
    one.sync()
    assert world.alpha.box_notes() == [("Retur", "Retur paling lama 10 hari"), ("Ongkir", "Gratis ongkir dalam kota")]


# --- rows reach the store ----------------------------------------------------

def test_rows_edits_and_deletes_reach_the_store(one, world):
    one.rows(["Retur", "Retur paling lama 10 hari"], ["", ""], ["Ongkir", "Gratis ongkir dalam kota", "", ""])
    report = one.sync()
    assert report.saved == {"alpha": 2} and report.touched == 2
    assert world.alpha.box_notes() == [("Retur", "Retur paling lama 10 hari"), ("Ongkir", "Gratis ongkir dalam kota")]
    assert one.status(1) == "Read ✓" and one.status(3) == "Read ✓" and one.status(2) == ""

    report = one.sync()  # nothing changed: nothing saved, nothing touched
    assert report.saved == {} and report.touched == 0 and world.sheet.touches == 1  # both statuses in one request

    world.sheet.grid[TAB][1][1] = "Retur paling lama 14 hari"
    assert one.sync().saved == {"alpha": 2}
    assert world.alpha.box_notes()[0] == ("Retur", "Retur paling lama 14 hari")

    world.sheet.grid[TAB][3][0] = world.sheet.grid[TAB][3][1] = ""  # the owner empties the row
    assert one.sync().saved == {"alpha": 1}
    assert world.alpha.box_notes() == [("Retur", "Retur paling lama 14 hari")]
    assert one.status(3) == ""  # the stale "read" is taken away

    del world.sheet.grid[TAB][1:]
    assert one.sync().saved == {"alpha": 0} and world.alpha.box_notes() == []
    assert world.sheet.writes == 0


def test_numbers_and_ticks_typed_by_the_owner_are_text(one, world):
    one.rows(["Minimal order", 50000], [2027, True], ["Nomor gudang", "08123"])
    one.sync()
    assert world.alpha.box_notes() == [("Minimal order", "50000"), ("2027", "True"), ("Nomor gudang", "08123")]


# --- statuses ----------------------------------------------------------------

def test_each_kind_of_row_gets_its_status(world):
    one = Box(world, max_box_row_chars=40)
    one.rows(["Retur", ""], ["Panjang", "x" * 41], ["Example: hours", "Open 8 to 5"], ["contoh lain", "apa saja"],
             ["", "Tanpa topik juga boleh"], ["", "", "Read ✓"], ["Stok", "Cat tembok 5 kg ada 12 kaleng", "Read ✓"])
    report = one.sync()
    assert [one.status(n) for n in range(1, 8)] == [
        "Empty: fill in column B", "Too long: at most 40 characters", "Example, not used", "Example, not used",
        "Read ✓", "", "Read ✓"]
    assert report.touched == 6  # the last row already said so
    assert world.alpha.box_notes() == [("", "Tanpa topik juga boleh"), ("Stok", "Cat tembok 5 kg ada 12 kaleng")]


def test_a_full_box_stops_at_a_whole_row(world):
    one = Box(world, max_box_chars=30)
    one.rows(["A", "x" * 19], ["B", "y" * 19], ["C", "z"])
    one.sync()
    assert world.alpha.box_notes() == [("A", "x" * 19)]  # never half a row, and nothing after the first that did not fit
    assert [one.status(n) for n in (1, 2, 3)] == ["Read ✓", "Box full: not read yet", "Box full: not read yet"]


def test_the_caps_have_defaults():
    assert Settings().caps["max_box_row_chars"] == 600 and Settings().caps["max_box_chars"] == 4000


# --- the header --------------------------------------------------------------

def test_the_header_may_have_moved(one, world):
    one.sync()  # the template: title, three notes, header, example
    del world.sheet.grid[TAB][0:3]  # the owner removed lines above the header
    world.sheet.grid[TAB][3][:2] = ["Retur", "Retur paling lama 10 hari"]
    one.sync()
    assert world.alpha.box_notes() == [("Retur", "Retur paling lama 10 hari")] and one.status(3) == "Read ✓"


def test_a_missing_header_keeps_what_the_store_has(one, world):
    one.rows(["Retur", "Retur paling lama 10 hari"])
    one.sync()
    world.sheet.grid[TAB][0][0] = "Judul"
    before, touches = copy.deepcopy(world.sheet.grid[TAB]), world.sheet.touches
    report = one.sync()
    assert "no header row" in report.problem and report.saved == {}
    assert world.alpha.box_notes() == [("Retur", "Retur paling lama 10 hari")]
    assert world.sheet.grid[TAB] == before and world.sheet.touches == touches and world.sheet.writes == 0


# --- several businesses ------------------------------------------------------

def test_with_several_businesses_every_row_names_its_own(world):
    both = Box(world, both=True)
    both.rows(["Retur", "Retur alpha 10 hari", "", "alpha"], ["Retur", "Retur beta 3 hari", "", "Beta"],
              ["Ongkir", "Tanpa bisnis"], ["Ongkir", "Bisnis tak dikenal", "", "gamma"])
    assert both.sync().saved == {"alpha": 1, "beta": 1}
    assert world.alpha.box_notes() == [("Retur", "Retur alpha 10 hari")]
    assert world.beta.box_notes() == [("Retur", "Retur beta 3 hari")]
    assert both.status(3) == both.status(4) == "Fill in the Business column: alpha, beta"


def test_one_business_full_does_not_fill_the_other(world):
    both = Box(world, both=True, max_box_chars=20)
    both.rows(["A", "x" * 15, "", "alpha"], ["B", "x" * 15, "", "alpha"], ["C", "x" * 15, "", "beta"])
    both.sync()
    assert len(world.alpha.box_notes()) == 1 and len(world.beta.box_notes()) == 1


# --- trouble -----------------------------------------------------------------

def test_a_sheet_problem_is_reported_not_raised(one, world):
    one.rows(["Retur", "Retur paling lama 10 hari"])

    def fail(*a):
        raise SheetError("pretend failure")
    world.sheet.touch_many = fail
    report = one.sync()
    assert report.problem == "pretend failure"
    assert world.alpha.box_notes() == [("Retur", "Retur paling lama 10 hari")]  # saved before the status
    world.sheet.read_as_typed = fail
    assert one.sync().problem == "pretend failure"


def test_a_busy_store_is_reported_and_no_status_is_set(one, world, monkeypatch):
    one.rows(["Retur", "Retur paling lama 10 hari"])

    def busy(self, notes, now):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr("jarvis.store.BusinessStore.replace_box_notes", busy)
    report = one.sync()
    assert "busy" in report.problem and world.sheet.touches == 0 and one.status(1) == ""


def test_many_new_rows_are_marked_a_few_per_round(one, world):
    one.rows(*(["Hal", f"isi {n}"] for n in range(box.MAX_TOUCHES + 5)))
    assert one.sync().touched == box.MAX_TOUCHES
    assert len(world.alpha.box_notes()) == box.MAX_TOUCHES + 5  # all known at once; only the marks wait
    assert one.sync().touched == 5


# --- next to the task page ---------------------------------------------------

def test_the_task_page_and_the_box_leave_each_other_alone(one, world):
    world.task(world.alpha, "Kirim cat")
    assert world.sync().wrote
    one.sync()  # makes the tab
    world.sheet.grid[TAB][7][:2] = ["Retur", "Retur paling lama 10 hari"]
    one.sync()
    kept, writes = copy.deepcopy(world.sheet.grid[TAB]), world.sheet.writes
    for _ in range(3):
        report = world.sync()
        assert not report.wrote and report.attempts == 1 and not report.error
        one.sync()
    assert world.sheet.writes == writes and world.sheet.grid[TAB] == kept
    world.chat_change(world.alpha, "T1", action="done_task", status="done")
    assert world.sync().wrote  # the task tabs are redrawn; the box is not among them
    assert world.sheet.grid[TAB] == kept and list(world.sheet.grid)[-1] == TAB


def test_the_round_logs_changes_and_each_problem_once(one, world):
    lines = []

    def round_(last=None):
        return box_round(one.registry, world.store, world.sheet, world.now, world.config, one.settings, lines.append,
                         last)
    assert round_() is None and lines == ["knowledge box: the tab was made"]
    world.sheet.grid[TAB][7][:2] = ["Retur", "Retur paling lama 10 hari"]
    assert round_() is None and lines[-1] == "knowledge box: 1 rows read for alpha"
    assert round_() is None and len(lines) == 2  # quiet when nothing changed
    world.sheet.grid[TAB] = [["something else"]]
    problem = round_()
    assert problem and lines[-1].startswith("knowledge box problem: ") and len(lines) == 3
    assert round_(problem) == problem and len(lines) == 3
    world.sheet.read = lambda: 1 / 0  # anything at all going wrong must not reach the page loop
    assert "ZeroDivisionError" in round_(problem) and len(lines) == 4


def test_the_fake_sheet_can_touch_past_what_is_filled(world):
    world.sheet.grid["T"] = [["a"]]
    world.sheet.touch("T", 0, 2, "x")
    world.sheet.touch("T", 3, 1, "y")
    assert world.sheet.grid["T"] == [["a", "", "x"], [], [], ["", "y"]]
