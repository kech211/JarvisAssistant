"""How an amount of money is written for people to read. One place, so the
group, the prompt and the page all show the same thing."""

from __future__ import annotations


def rupiah(amount: int) -> str:
    """1250000 -> "Rp1.250.000": no space, dots between the thousands, as Indonesians write it."""
    return "Rp" + f"{int(amount):,}".replace(",", ".")
