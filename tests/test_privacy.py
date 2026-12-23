"""The privacy gate: a web search query may hold nothing internal."""

from jarvis import privacy
from tests.conftest import make_example


def terms(root, *task_names):
    j, _ = make_example(root, [])
    bs = j.store.for_business("example-toko")
    for n, name in enumerate(task_names, start=1):
        bs.seed_task(id=f"T{n}", name=name)
    return privacy.private_terms(j.registry.get("example-toko"), bs)


def test_generic_queries_pass(root):
    t = terms(root, "Antar semen ke Pak Bowo")
    for query in ("kurs dolar ke rupiah hari ini", "harga pasaran semen 40 kg 2027", "jam buka kantor pajak sabtu",
                  "wulandari resep", "dimsum terdekat", "bu guru", "tokoh contoh"):  # names inside other words are fine
        assert privacy.found_in(query, t) is None, query


def test_business_member_private_term_and_task_names_are_caught_as_whole_words(root):
    t = terms(root, "Antar semen ke Pak Bowo", "Tagih bu  Yuli", "Kirim nota ke Ko Lim dan mbak Sri-ningsih")
    for query, hit in [
        ("harga semen TOKO CONTOH", "toko contoh"),  # the business name, any letter case
        ("example-toko review", "example-toko"),  # its key
        ("alamat rumah Santi", "santi"),  # a member's name
        ("siapa itu mbak wulan?", "wulan"),
        ("nomor wul,", "wul"),  # a short nickname, next to punctuation
        ("admin   toko contoh lowongan", "toko contoh"),
        ("sewa gudang melati murah", "gudang melati"),  # private_terms in business.json
        ("bowo kontraktor", "bowo"),  # a person named in an open task
        ("utang yuli", "yuli"),
        ("lim supplier", "lim"),
        ("sri hardware", "sri"),
    ]:
        assert privacy.found_in(query, t) == hit, query


def test_two_letter_nicknames_and_titles_are_not_names(root):
    t = terms(root, "Antar ke Bu Ani", "Telp pak RT", "Pak 3 dus")
    assert "bu" not in t and "pak" not in t and "ko" not in t  # everyday words would block every query
    assert "ani" in t and "rt" not in t and "3" not in t
    assert privacy.found_in("bu, harga pak semen", t) is None


def test_closed_tasks_no_longer_block(root):
    j, _ = make_example(root, [])
    bs = j.store.for_business("example-toko")
    bs.seed_task(id="T1", name="Antar ke Pak Darto", status="done")
    assert "darto" not in privacy.private_terms(j.registry.get("example-toko"), bs)
