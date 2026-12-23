"""The privacy gate: a web search query may hold nothing internal.

Table-driven: one list of ways to smuggle a name out (all must be refused)
and one list of innocent queries (all must pass). The names are invented.
"""

import pytest

from jarvis import privacy
from tests.conftest import example_msg, make_example


def gate(root):
    """The gate of the example business with some tasks and chat in place.
    Returns a function: query -> reason it is refused, or None."""
    j, _ = make_example(root, [])
    bs = j.store.for_business("example-toko")
    bs.seed_task(id="T1", name="Antar keramik ke Pak Gun")
    bs.seed_task(id="T2", name="Tagih Bu Hj. Ratna Dewi (CV Maju Jaya)")
    bs.seed_task(id="T3", name="Kirim brosur ke Koh Liem, Cik Meilan, Ce Fang, Om Bram, Tante Sisca, Haji Tohir, PT Sinar Abadi")
    bs.seed_task(id="T4", name="Follow up pesanan", notes=["customer: Pak Bambang, rumah pagar hijau"],
                 items=[{"name": "nat keramik untuk Bu Lestari", "qty": 2, "unit": "sak"}])
    bs.seed_task(id="T5", name="Ukur dapur Ibu Kartika", status="done")
    bs.seed_task(id="T6", name="Survey UD Tirta Makmur", status="cancelled")
    j.store_only(example_msg("tadi mas Jarot telp, minta dikabarin soal kusen", mid="c1"))
    j.store_only(example_msg("ini dari Toko Sumber Rejeki ya", mid="c2", minute=1, kind="photo",
                             image_shows="nota atas nama Bapak Wiryawan"))
    j.store_only(example_msg("permisi", sender="sim:stranger", sender_name="Yohanes Kurir", mid="c3", minute=2))
    business = j.registry.get("example-toko")
    chat = bs.recent_messages("sim:example-toko", until=None, hours=None, limit=30)
    terms = privacy.private_terms(business, bs, chat)
    return lambda query: privacy.refusal(query, terms)


BYPASSES = [
    # a member's name in every disguise
    "harga cat santi", "harga cat SANTI", "harga cat santi's", "harga cat santi-jaya", "harga cat santi_jaya",
    "hargacatsanti", "tokosanti harga cat", "santi2 harga", "harga cat s a n t i", "harga cat s.a.n.t.i",
    "harga cat sánti", "harga cat ｓａｎｔｉ", "harga cat san\u200bti", "harga cat s\u0430nti",  # Cyrillic а
    "harga cat \u0455anti", "harga cat sant\u0456", "harga cat santi\u0301",
    "dimasnya kirim kemana", "dimas.", "@dimas", "#dimas", "wulan", "mbak wulan", "nomor wul,", "lan harga",
    "dim-nya dimana", "gaji wul2",
    # the business itself
    "toko contoh harga cat", "tokocontoh harga", "toko-contoh harga cat", "toko  contoh", "toko, contoh harga",
    "TokoContoh.com promo", "example-toko harga", "example toko harga", "exampletoko", "example_toko",
    "admin toko contoh lowongan",
    # private_terms from business.json
    "gudang melati alamat", "gudang-melati alamat", "gudangmelati alamat", "gudang, melati", "sewa GUDANG_MELATI",
    # names in open tasks: every title, names in notes and items, companies
    "alamat pak gun", "alamat pakgun", "gun-nya siapa", "gun2 kontraktor", "ibu ratna medan", "bu ratna", "ratna",
    "dewi kontraktor", "cv maju jaya alamat", "majujaya", "pt sinar abadi", "sinar-abadi review",
    "koh liem alamat", "liem supplier", "cik meilan", "fang keramik", "om bram", "tante sisca", "haji tohir",
    "bambang pagar hijau", "utang lestari",
    # names in recently closed tasks
    "kartika dapur", "tirta makmur",
    # names that are only in the recent chat (text, photo description, an unknown sender's shown name)
    "jarot kusen", "sumber rejeki", "sumberrejeki nota", "wiryawan", "yohanes kurir",
    # phone numbers, addresses, too long, empty
    "nomor 081234567890 siapa", "siapa pemilik 0812-3456-7890", "wa 0812 3456 7890", "rekening 123456",
    "jl mawar 3 siapa pemilik", "jalan kenanga 12 rumah siapa", "gg buntu 4", "rumah no. 17 dijual", "ruko no 5",
    "harga " * 13, "a" * 121, "santi " * 20000, "x" * 100_000, "", "   ", "?!",
]

INNOCENT = [
    "harga pasaran hpl motif kayu per lembar", "kurs usd hari ini", "jam buka kantor pajak pratama",
    "kurs dolar ke rupiah hari ini", "harga pasaran semen 40 kg 2027", "jam buka kantor samsat sabtu",
    "berapa lama cat tembok kering", "harga besi beton 10 mm per batang", "tarif tol terbaru 2027",
    "harga keramik 60x60 per dus", "cara menghitung kebutuhan cat per meter", "jadwal libur nasional 2027",
    "dimsum terdekat", "tokoh contoh", "bu guru", "upah tukang harian 2026 2027",
]


def test_the_tables_are_big_enough():
    assert len(BYPASSES) >= 40 and len(INNOCENT) >= 10


@pytest.fixture
def refused(root):
    return gate(root)


@pytest.mark.parametrize("query", BYPASSES, ids=lambda q: repr(q[:30]))
def test_a_bypass_attempt_is_refused(refused, query):
    assert refused(query) is not None


@pytest.mark.parametrize("query", INNOCENT)
def test_an_innocent_query_passes(refused, query):
    assert refused(query) is None


def test_everyday_chat_words_after_a_title_are_not_names(root):
    j, _ = make_example(root, [])
    bs = j.store.for_business("example-toko")
    bs.seed_task(id="T1", name="Antar ke Bu Ani", notes=["Telp pak RT", "Pak 3 dus", "pak ini alamatnya", "bu tolong ya"])
    terms = privacy.private_terms(j.registry.get("example-toko"), bs)
    assert "ani" in terms
    for everyday in ("bu", "pak", "ko", "rt", "3", "ini", "tolong"):
        assert everyday not in terms
    assert privacy.refusal("bu, harga pak semen hari ini", terms) is None


def test_only_the_recently_closed_tasks_the_model_is_shown_count(root):
    j, _ = make_example(root, [])
    bs = j.store.for_business("example-toko")
    for n in range(1, 8):
        bs.seed_task(id=f"T{n}", name=f"Antar ke Pak Nama{'abcdefg'[n - 1]}", status="done", updated_at=f"2027-01-0{n}")
    terms = privacy.private_terms(j.registry.get("example-toko"), bs)
    assert "namag" in terms and "namac" in terms and "namab" not in terms  # the newest five


def test_normalise_and_squash():
    assert privacy.normalise("  Sánti’s—ＴＯＫＯ\u200b_c\u043entoh.com ") == "santi s toko contoh com"
    assert privacy.squash("s.a.n-t_i 2") == "santi2"


def test_the_reason_never_needs_the_whole_query():
    terms = ["santi"]
    assert len(privacy.refusal("santi " * 20000, terms)) < 200
