"""Clear questions about the expense book are answered by fixed code, with
no model call, and only for a business that has the feature. Invented data;
"today" is Tuesday 5 January 2027 in demo-teknik's time zone."""

import pytest

from jarvis.types import Expense
from tests.conftest import TEKNIK_GROUP, make, make_teknik, msg, reply, teknik_msg

BOOK = [  # (day, amount, what, category, paid_by)
    ("2026-12-03", 400000, "sewa tangga", "alat", "Bayu"),
    ("2026-12-28", 100000, "makan tim", "makan", "Rini"),
    ("2027-01-02", 1000000, "pipa tembaga", "bahan", "Rini"),
    ("2027-01-03", 75000, "parkir dan tol", "transport", "Bayu"),
    ("2027-01-04", 250000, "kabel", "bahan", "Rini"),
    ("2027-01-04", 60000, "makan siang", None, "Joko"),
    ("2027-01-05", 50000, "bensin", "transport", "Bayu"),
    ("2027-01-05", 701000, "tiket kapal", "transport", None),
]


def free(root, text, book=BOOK, void=(), **more):
    """Ask with a model that has no replies: any model call would fail the test."""
    j, client = make_teknik(root, [])
    bs = j.store.for_business("demo-teknik")
    for day, amount, what, category, paid_by in book:
        bs.create_expense(Expense(id="", spent_on=day, amount=amount, what=what, category=category, paid_by=paid_by),
                          by="Rini", at="2027-01-05T09:00:00+08:00", source_message_id=None)
    for expense_id in void:
        before, after = bs.get_expense(expense_id), bs.get_expense(expense_id)
        after.status = "void"
        bs.change_expense(before, after, action="void_expense", by=None, at="x", source_message_id=None)
    more.setdefault("mentions_jarvis", True)
    res = j.handle(teknik_msg(text, **more))
    assert client.calls == [] and res.model_calls == 0 and res.error is None, res
    return bs, res


@pytest.mark.parametrize("text", ["total pengeluaran hari ini?", "@Jarvis pengeluaran hari ini berapa",
                                  "berapa pengeluaran hari ini ya", "Jarvis, total pengeluaran hari ini berapa?",
                                  "pengeluaran hari ini brp", "rekap pengeluaran hari ini dong"])
def test_todays_total_with_its_lines(root, text):
    bs, res = free(root, text)
    assert (res.status, res.route, res.reply.kind) == ("handled", "free_route", "answer")
    assert res.reply.text == ("pengeluaran hari ini: Rp751.000 (2 catatan)\n"
                              "- Rp50.000 bensin (Pak Bayu)\n- Rp701.000 tiket kapal")
    row = bs.message(TEKNIK_GROUP, "m1")
    assert row["decided"] and row["handled_note"] == "free_route:expenses_total"
    assert [o["text"] for o in bs.outbox()] == [res.reply.text]


def test_yesterday_and_this_week_starting_on_monday(root):
    _, res = free(root, "total pengeluaran kemarin")
    assert res.reply.text == ("pengeluaran kemarin: Rp310.000 (2 catatan)\n"
                              "- Rp250.000 kabel (Kak Rini)\n- Rp60.000 makan siang (Ko Joko)")
    _, res = free(root, "pengeluaran minggu ini berapa?")  # Monday the 4th up to Sunday the 10th
    assert res.reply.text.splitlines() == [
        "pengeluaran minggu ini: Rp1.061.000 (4 catatan)", "- 4/1 Rp250.000 kabel (Kak Rini)",
        "- 4/1 Rp60.000 makan siang (Ko Joko)", "- 5/1 Rp50.000 bensin (Pak Bayu)", "- 5/1 Rp701.000 tiket kapal"]


@pytest.mark.parametrize("text", ["total pengeluaran bulan ini?", "rekap pengeluaran", "rekap pengeluaran bulan ini",
                                  "pengeluaran bulan ini berapa", "bulan ini pengeluaran berapa"])
def test_this_months_total_has_a_subtotal_per_category_largest_first(root, text):
    _, res = free(root, text)
    assert res.reply.text.splitlines() == [
        "pengeluaran bulan ini: Rp2.136.000 (6 catatan)", "- bahan: Rp1.250.000", "- transport: Rp826.000",
        "- lainnya: Rp60.000"]


@pytest.mark.parametrize("text", ["total pengeluaran bulan lalu", "pengeluaran bulan kemarin berapa"])
def test_last_month_is_the_calendar_month_before_also_across_new_year(root, text):
    _, res = free(root, text)
    assert res.reply.text.splitlines() == ["pengeluaran bulan lalu (Desember): Rp500.000 (2 catatan)",
                                           "- alat: Rp400.000", "- makan: Rp100.000"]


@pytest.mark.parametrize("text", ["list pengeluaran minggu ini", "daftar pengeluaran minggu ini",
                                  "pengeluaran minggu ini apa aja", "rincian pengeluaran minggu ini"])
def test_a_list_question_gives_the_lines(root, text):
    bs, res = free(root, text)
    assert res.reply.text.splitlines()[0] == "pengeluaran minggu ini: Rp1.061.000 (4 catatan)"
    assert len(res.reply.text.splitlines()) == 5
    assert bs.message(TEKNIK_GROUP, "m1")["handled_note"] == "free_route:expenses_list"


def test_a_long_list_is_capped_and_says_how_many_are_left_out(root):
    book = [("2027-01-05", 1000 + n, f"barang {n}", None, None) for n in range(40)]
    _, res = free(root, "list pengeluaran hari ini", book=book)
    lines = res.reply.text.splitlines()
    assert lines[0] == "pengeluaran hari ini: Rp40.780 (40 catatan)" and lines[-1].startswith("+")
    assert len(lines) <= 17 and len(res.reply.text) <= 600
    shown = len([line for line in lines if line.startswith("- ")])
    assert lines[-1] == f"+{40 - shown} lagi"


def test_long_lines_are_cut_to_whole_lines_and_the_count_stays_right(root):
    book = [("2027-01-05", 1000, f"barang nomor {n} " + "panjang sekali " * 4, None, "Rini") for n in range(40)]
    _, res = free(root, "list pengeluaran hari ini", book=book)
    lines = res.reply.text.splitlines()
    shown = len([line for line in lines if line.startswith("- ")])
    assert len(res.reply.text) <= 600 and 0 < shown < 15 and lines[-1] == f"+{40 - shown} lagi"


def test_voided_expenses_do_not_count_and_an_empty_period_says_so(root):
    _, res = free(root, "total pengeluaran hari ini", void=("E7",))
    assert res.reply.text == "pengeluaran hari ini: Rp701.000 (1 catatan)\n- Rp701.000 tiket kapal"
    _, res = free(root, "total pengeluaran hari ini", book=BOOK[:5])
    assert res.reply.text == "belum ada pengeluaran yang tercatat hari ini"
    _, res = free(root, "rekap pengeluaran", book=[])
    assert res.reply.text == "belum ada pengeluaran yang tercatat bulan ini"


def test_the_day_is_the_business_day(root):
    # 23.30 WIB on the 5th is the 6th in demo-teknik's time zone: "today" is empty, "kemarin" is the 5th.
    _, res = free(root, "total pengeluaran hari ini", minute=13 * 60 + 30)
    assert res.reply.text == "belum ada pengeluaran yang tercatat hari ini"
    _, res = free(root, "total pengeluaran kemarin", minute=13 * 60 + 30)
    assert res.reply.text.startswith("pengeluaran kemarin: Rp751.000")


@pytest.mark.parametrize("text", [
    "total pengeluaran",  # which period?
    "total pengeluaran bulan ini dan bulan lalu", "pengeluaran bensin bulan ini berapa", "pengeluaran rini hari ini",
    "total pengeluaran tahun ini", "pengeluaran minggu lalu berapa", "pengeluaran hari ini 50rb bensin",
    "catat pengeluaran hari ini bensin 50rb", "total pemasukan bulan ini", "pengeluaran hari ini berapa kalau ditambah 2jt",
    "hapus pengeluaran hari ini", "pengeluaran hari ini",
])
def test_anything_not_clearly_a_known_question_goes_to_the_model(root, text):
    j, client = make_teknik(root, [reply(kind="answer", text="dari model")])
    res = j.handle(teknik_msg(text, mentions_jarvis=True))
    assert res.route == "assistant" and [c["role"] for c in client.calls] == ["assistant"]


def test_not_addressed_is_never_answered_by_fixed_code(root):
    j, client = make_teknik(root, [{"route": "quiet", "reason": ""}])
    res = j.handle(teknik_msg("total pengeluaran bulan ini berapa ya"))
    assert res.route == "quiet" and [c["role"] for c in client.calls] == ["router"]


@pytest.mark.parametrize("text", ["total pengeluaran bulan ini?", "rekap pengeluaran", "list pengeluaran minggu ini",
                                  "pengeluaran hari ini berapa"])
def test_the_rules_do_not_fire_for_a_business_without_the_feature(root, text):
    j, client = make(root, [reply(kind="answer", text="dari model")])
    res = j.handle(msg(text, mentions_jarvis=True))
    assert res.route == "assistant" and [c["role"] for c in client.calls] == ["assistant"]
    assert res.reply.text == "dari model"
