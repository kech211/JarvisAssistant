"""The privacy gate for web searches. Fixed code, not a model's judgement.

A search query leaves the building, so it must be generic. `refusal()` says
why a query may not be sent, or None when it may. It is refused when:

  - it is empty, longer than 12 words or longer than 120 characters;
  - it holds a run of 6 or more digits (a phone or account number) or looks
    like a street address ("jl mawar 3", "no. 17");
  - it names something internal (`private_terms()`): the business, a member,
    a `private_terms` entry of business.json, or a person or company named
    in the tasks and the recent chat the model was shown.

Names are compared after both sides are made plain (`normalise`): letter
case, accents, full-width and look-alike letters, invisible characters and
punctuation all stop mattering. A name of 4 or more letters is also looked
for with every space and separator removed (`squash`), so "tokocontoh",
"s.a.n.t.i" and "santi2" are caught. The price: now and then an innocent
query that happens to contain a short name is refused too. That is accepted.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

from jarvis.context import Business
from jarvis.store import BusinessStore

MAX_QUERY_CHARS = 120
MAX_QUERY_WORDS = 12
MIN_NAME_LETTERS = 3  # "ko", "ka", "bu" are everyday words, not names
MIN_SQUASHED_LETTERS = 4  # shorter names are only matched as whole words
RECENTLY_CLOSED = 5  # as many closed tasks as the prompt shows (prompt_parts.RECENTLY_CLOSED_SHOWN)

TITLES = ("pak", "bu", "ibu", "bapak", "ko", "koh", "kak", "ka", "mas", "mbak", "cik", "ce", "ci", "om", "tante",
          "haji", "hj", "h")
# Words that sit between a title and the name ("Bu Hj. Ratna", "Pak dr. Iwan").
_TITLE_LIKE = set(TITLES) | {"hajjah", "dr", "drs", "ir", "prof"}
COMPANY_WORDS = ("cv", "pt", "ud")  # "Toko" is handled apart: only a capitalised name counts after it
# Everyday chat words that often follow a title and are not a name ("pak ini alamatnya", "bu tolong ya").
NOT_A_NAME = set("""
    ini itu tolong tlg yang yg mau minta udah udh sudah sdh belum blm ada bisa kalau kalo klo nanti ntar besok
    lusa hari tadi kemarin sama dan atau untuk buat dari dengan aku saya kita kami dia mereka kamu apa siapa kapan
    dimana gimana bagaimana kenapa jadi lagi juga aja saja dong deh nih sih kok kan nya maaf makasih terima kasih
    oke siap iya tidak nggak gak engga bukan boleh harus perlu sekarang skrg cek kirim antar anter ambil bayar
    transfer pesan order beli jual harga stok barang alamat nomor telp telepon foto nota resi toko gudang kantor
    kota guru haji baru lama semua satu dua tiga sore pagi siang malam minggu bulan tahun punya sini sana
    mahal murah cepat lambat gitu begitu gini begini bilang tanya telat libur masuk pulang datang
""".split())

_LETTERS = r"[^\W\d_]+"
_TITLE = re.compile(r"(?<![^\W_])(?:" + "|".join(TITLES) + r")(?![^\W_])\.?", re.IGNORECASE)
_SKIPPED = re.compile(r"\s*(?:" + "|".join(sorted(_TITLE_LIKE, key=len, reverse=True)) + r")\b\.?(?=\s)", re.IGNORECASE)
_FIRST_WORD = re.compile(r"\s+(" + _LETTERS + ")")
_CAPITAL_WORD = re.compile(r"\s+([A-Z]" + r"[^\W\d_]*)")
_COMPANY = re.compile(r"(?<![^\W_])(?:" + "|".join(COMPANY_WORDS) + r")(?![^\W_])\.?", re.IGNORECASE)
_SHOP = re.compile(r"(?<![^\W_])toko(?![^\W_])", re.IGNORECASE)

# Letters of other alphabets that look like Latin ones, as they are after casefold().
_LOOK_ALIKE = str.maketrans({
    "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p", "с": "c", "т": "t", "у": "y",
    "х": "x", "і": "i", "ј": "j", "ѕ": "s", "һ": "h", "ԁ": "d", "ԛ": "q", "ԝ": "w", "ӏ": "l",  # Cyrillic
    "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u",
    "χ": "x",  # Greek
    "ı": "i", "ł": "l", "ø": "o", "đ": "d", "ß": "ss",
})


# --- making text plain ---------------------------------------------------------
def normalise(text: Any) -> str:
    """Lower-case words of plain letters and digits with one space between."""
    text = unicodedata.normalize("NFKC", str(text)).casefold()  # full-width and fancy forms -> ordinary letters
    text = unicodedata.normalize("NFKD", text)  # "á" -> "a" + accent
    # Accents (Mn) and invisible characters (Cf, such as a zero-width space) are dropped, not turned into a space.
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Mn", "Cf")).translate(_LOOK_ALIKE)
    return " ".join("".join(ch if ch.isalnum() else " " for ch in text).split())


def squash(text: Any) -> str:
    """Letters and digits only, nothing between them."""
    return normalise(text).replace(" ", "")


def _loosened(plain: str) -> str:
    """The same words with digits split off and a "-nya" ending removed, so
    a short name is still a whole word in "gun2" and "gunnya"."""
    words = re.sub(r"(?<=[^\W\d])(?=\d)|(?<=\d)(?=[^\W\d])", " ", plain).split()
    return " ".join(w[:-3] if w.endswith("nya") and len(w) > 5 else w for w in words)


def found_in(query: str, terms: Iterable[str]) -> str | None:
    """The first private term that is in the query, or None when it is clean."""
    plain = normalise(query)
    spaced = [f" {plain} ", f" {_loosened(plain)} "]
    glued = plain.replace(" ", "")
    for term in terms:
        term = normalise(term)
        if not term:
            continue
        if any(f" {term} " in text for text in spaced):
            return term
        tight = term.replace(" ", "")
        if len(tight) >= MIN_SQUASHED_LETTERS and tight in glued:
            return term
    return None


# --- the gate -------------------------------------------------------------------
def refusal(query: Any, terms: Iterable[str]) -> str | None:
    """Why this query may not be sent to a search engine, or None when it may."""
    if not isinstance(query, str) or not query.strip():
        return "the query is empty"
    if len(query) > MAX_QUERY_CHARS:  # checked first, so a huge query costs nothing
        return f"the query is longer than {MAX_QUERY_CHARS} characters"
    plain = normalise(query)
    if not plain:
        return "the query is empty"
    if len(plain.split()) > MAX_QUERY_WORDS:
        return f"the query is longer than {MAX_QUERY_WORDS} words"
    digits = unicodedata.normalize("NFKC", query)
    if re.search(r"\d{6,}", digits) or re.search(r"\d(?:[ .\-]?\d){8,}", digits):
        return "the query holds a long number (a phone or account number?)"
    if re.search(r"\b(?:jl|jln|jalan|gg)\b(?: [a-z]+){0,3} \d{1,3}\b", plain) or re.search(r"\bno \d", plain):
        return "the query looks like a street address"
    leaked = found_in(query, terms)
    return f"the query contained the internal term '{leaked}'" if leaked else None


# --- what counts as internal ------------------------------------------------------
def names_in(text: Any) -> list[str]:
    """People and companies named in a piece of chat or task text.

    After a title ("Pak", "Bu Hj.", "Koh") the next word is a name, and so
    are the capitalised words right behind it ("Bu Ratna Dewi"). After
    CV/PT/UD the next 1 to 3 words are a company name; after "Toko" only
    capitalised words are (lower-case "toko bangunan" is just a shop).
    """
    text = unicodedata.normalize("NFKC", str(text or ""))
    found: list[str] = []
    for title in _TITLE.finditer(text):
        at = title.end()
        while (skipped := _SKIPPED.match(text, at)):
            at = skipped.end()
        first = _FIRST_WORD.match(text, at)
        if not first or len(first.group(1)) < MIN_NAME_LETTERS or first.group(1).casefold() in _TITLE_LIKE | NOT_A_NAME:
            continue  # "pak ini alamatnya", "bu tolong ya", "pak RT": no name there
        # The name, and the name with its title, so a short one is also caught glued ("pakgun").
        found += [first.group(1), f"{title.group().rstrip('.')} {first.group(1)}"]
        at = first.end()
        for _ in range(2):  # "Ratna Dewi Lestari": at most two more capitalised words
            more = _CAPITAL_WORD.match(text, at)
            if not more:
                break
            found.append(more.group(1))
            at = more.end()
    for pattern, capital_only in ((_COMPANY, False), (_SHOP, True)):
        for mark in pattern.finditer(text):
            words, at = [], mark.end()
            for _ in range(3):
                word = (_CAPITAL_WORD if capital_only or words and words[0][:1].isupper() else _FIRST_WORD).match(text, at)
                if not word:
                    break
                words.append(word.group(1))
                at = word.end()
            # The whole name and its first two words, never one common word alone ("maju").
            found += [" ".join(words[:n]) for n in range(min(2, len(words)), len(words) + 1) if words]
    return found


def private_terms(business: Business, store: BusinessStore, chat: Iterable[dict[str, Any]] = ()) -> list[str]:
    """Every word or phrase that may not appear in a search query, made plain.

    `chat` is the recent chat rows the model was shown (store.recent_messages).
    """
    terms = [business.name, business.key, *business.private_terms]
    for member in business.members:
        terms += [member.name, *member.called, *member.display_names]
    closed = sorted(store.tasks(status=["done", "cancelled"]), key=lambda t: t.updated_at or "", reverse=True)
    for task in [*store.tasks(status=["open", "maybe"]), *closed[:RECENTLY_CLOSED]]:
        for text in (task.name, *task.notes, *(item.get("name") for item in task.items)):
            terms += names_in(text)
    for row in chat:
        terms += names_in(row.get("text")) + names_in(row.get("image_shows"))
        if not row.get("sender") and row.get("sender_name"):  # an outsider: the prompt shows the name WhatsApp shows
            shown = normalise(row["sender_name"])
            terms += [shown, *shown.split()[:1]]
    kept: dict[str, None] = {}
    for term in terms:
        plain = normalise(term)
        if len(plain) >= MIN_NAME_LETTERS and plain not in TITLES and plain not in NOT_A_NAME and not plain.isdigit():
            kept.setdefault(plain)
    return list(kept)
