"""The one rule for "an account, card or phone number" (actions.mask_long_numbers),
used for the expense fields, for the photo reader's description and for the
notes written about a rejected action."""

import pytest

from jarvis import actions, photo_reader
from jarvis.actions import mask_long_numbers
from jarvis.photo_reader import tidy


@pytest.mark.parametrize("text, private", [
    ("Mandiri 123-00-1234567-8", "1234567"), ("BRI 0123-01-012345-53-1", "012345"),
    ("rek 731.025.4899", "731"), ("rek 1234.5678.90", "5678"), ("DANA 0812.3456.7890", "3456"),
    ("BSI 71-2345-6789", "2345"), ("0812-3456-7890", "3456"), ("wa +62 812 3456 7890", "812"),
    ("rek 1234567890", "1234567890"), ("kartu 4111111111111111", "4111"), ("kartu 4111 1111 1111 1111", "1111"),
    ("ke 142-00-1234567-8 PT Sinar", "142"), ("total 4111111111111111", "4111"), ("Rp 081234567890", "0812"),
    ("5 12345678", "12345678"), ("BCA-1234567890", "1234567890"), ("hp 081234567890 rupiah", "0812"),
])
def test_account_card_and_phone_numbers_are_masked(text, private):
    masked = mask_long_numbers(text)
    assert "…" in masked and private not in masked, masked


@pytest.mark.parametrize("text", [
    "Rp 2.350.000", "Rp2.350.000", "Rp15000000", "total 18500000", "DP 15000000 dari total 30000000", "1500000",
    "701.000", "1,5jt", "28-12-2026", "28/12/2026", "2026-12-28", "12:26", "kabel 100 200 300 m", "3 rol",
    "INV-2026-001-123", "bukti transfer BCA, Rp1.850.000, 12 Des 2026 14.05, ke CV Kertas Makmur",
    "lembur 08.00-17.00", "15000000 rupiah", "Rp 12.500.000.", "total: 18500000", "kabel NYM 2x1.5 50 m",
])
def test_amounts_dates_times_and_small_numbers_stay(text):
    assert mask_long_numbers(text) == text


def test_a_masked_number_leaves_the_words_around_it_and_no_dangling_code():
    assert mask_long_numbers("ke 142-00-1234567-8 PT Sinar") == "ke … PT Sinar"
    assert mask_long_numbers("wa +62 812 3456 7890") == "wa …"
    assert mask_long_numbers("total 18500000 081234567890") == "total 18500000 …"
    assert mask_long_numbers("pulsa 081234567890 50rb") == "pulsa … 50rb"
    assert mask_long_numbers("5 12345678 3 rol") == "5 … 3 rol"
    # A code that is too long to be an invoice number goes as a whole: no "INV-…" is left behind.
    assert mask_long_numbers("INV-2026-0011-1234-5678") == "…"
    assert mask_long_numbers("") == "" and mask_long_numbers(None) == ""


def test_the_old_name_can_still_be_imported_and_the_reader_uses_the_one_helper():
    assert actions._LONG_NUMBER.search("rek 1234567890")
    assert photo_reader.mask_long_numbers is actions.mask_long_numbers


# --- the photo reader's description ---------------------------------------------
def test_only_one_short_token_after_ref_keeps_its_digits():
    assert tidy("bukti transfer, ref 884120077, transfer BCA", 400) == "bukti transfer, ref 884120077, transfer BCA"
    assert tidy("ref: FT26/0012-88.1234567890 ok", 400) == "ref: FT26/0012-88.1234567890 ok"
    # The words after the reference are not part of it: a second number is masked.
    assert tidy("ref 884120077 1234567890", 400) == "ref 884120077 …"
    assert tidy("ref transfer ke 1234567890", 400) == "ref transfer ke …"
    # At most 24 characters are kept; what follows is judged like any other text.
    assert tidy("ref 123456789012345678901234567890123456", 400) == "ref 123456789012345678901234…"


@pytest.mark.parametrize("text", [
    "bukti transfer BCA, Rp701.000, saldo 12.345.678, ref 88412", "struk, Rp701.000, sisa saldo: Rp 12.345.678",
    "Rp701.000, saldo akhir Rp12.345.678", "Rp701.000, Saldo 12345678", "Rp701.000, balance IDR 12,345,678",
])
def test_a_balance_is_removed(text):
    kept = tidy(text, 400)
    assert "12" not in kept.replace("88412", "") and "Rp701.000" in kept, kept
    assert ", ," not in kept and not kept.endswith(",")


def test_the_prompt_asks_for_the_direction_of_the_money_and_for_dots_in_the_amount():
    from pathlib import Path
    prompt = (Path(__file__).resolve().parents[1] / "prompts" / "photo_reader.md").read_text(encoding="utf-8")
    assert '"uang keluar"' in prompt and '"uang masuk"' in prompt and "Rp701.000" in prompt
