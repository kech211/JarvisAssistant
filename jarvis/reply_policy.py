"""What Jarvis may say in the group. Decided here in code, not by the model.

The model proposes a reply; this file applies the table in DESIGN.md:

  mentioned / replied to              -> always a text reply
  not mentioned, only saved/updated   -> no text, a 📝 reaction
  not mentioned, closed/cancelled/reopened -> one-line ack
  not mentioned, a question           -> allowed
  not mentioned, anything else        -> silence
  an action was rejected              -> the model's text is not trusted, except
                                         an answer of the SOP expert / Researcher

Expenses (only a business with that feature ever has such actions) follow
the same table. Recording, correcting or voiding one is like saving a task:
  not mentioned, only expense actions -> no text, a 🧾 reaction
  not mentioned, tasks saved as well  -> no text, the 📝 reaction (one message, one reaction)
  mentioned                           -> a short text, as for tasks
  mentioned, and a new expense was already in the book (it was not
  recorded again)                     -> one line built here that names the
                                         existing entry; the model's "recorded" is not used
  not mentioned, every proposed action an expense action, a question
                                      -> no text: Jarvis asks about money only when spoken to
Marking an expense as paid back ("sudah diganti") is one more expense action
and follows the same lines. When it could not be marked, the model's "marked"
is not used either:
  mentioned, it was marked before     -> "Sudah ditandai diganti sebelumnya: ..."
  mentioned, nobody is owed for it    -> "Tidak ada yang perlu diganti untuk: ..."
"""

from __future__ import annotations

from typing import Any

from jarvis.money import rupiah
from jarvis.types import AppliedAction, Expense, Reply

SAVED_REACTION = "📝"
EXPENSE_REACTION = "🧾"  # put on a message when all Jarvis did with it was keep the expense book
EXPENSE_ACTIONS = {"new_expense", "update_expense", "void_expense", "reimburse_expense"}
CLOSING = {"done_task", "cancel_task", "reopen_task"}

# Short lines used when the model gave no usable text. Kept plain on purpose.
PHRASE = {
    "new_task": "aku catat: {names}",
    "update_task": "aku update: {names}",
    "done_task": "aku tandai selesai: {names}",
    "cancel_task": "aku batalkan: {names}",
    "reopen_task": "aku buka lagi: {names}",
    "new_expense": "aku catat pengeluaran: {names}",
    "update_expense": "aku ubah pengeluaran: {names}",
    "void_expense": "aku batalkan pengeluaran: {names}",
    "reimburse_expense": "aku tandai sudah diganti: {names}",
}
# Said instead of the model's line when a new expense was already in the book.
ALREADY_RECORDED = "Sudah tercatat sebelumnya: {names}."
# Said instead of the model's line when an expense could not be marked as paid back.
ALREADY_REIMBURSED = "Sudah ditandai diganti sebelumnya: {names}."
NOT_OWED = "Tidak ada yang perlu diganti untuk: {names} (tidak tercatat pakai uang pribadi)."
NOTHING_UNDERSTOOD = "Maaf, aku belum nangkep maksudnya 🙏 Bisa diulang?"
SOMETHING_FAILED = "Maaf, ada yang belum berhasil aku simpan 🙏 Coba diulang ya."
# Added under an answer that is kept although the save next to it did not work.
SAVE_FAILED = "(Catatannya belum berhasil aku simpan 🙏 coba diulang ya.)"
# Sent when Jarvis was spoken to and could not answer at all (the model failed).
TROUBLE = "Maaf, aku lagi ada gangguan sebentar. Coba ulangi ya 🙏"


def apply(*, mentioned: bool, applied: list[AppliedAction], rejected: list[dict], proposed: dict[str, Any] | None,
          max_chars: int, keep_answer: bool = False, duplicates: list[Expense] | None = None,
          expense_only: bool | None = None, already_reimbursed: list[Expense] | None = None,
          not_owed: list[Expense] | None = None) -> Reply:
    """`keep_answer`: the specialist's text is an answer someone asked for
    (the SOP expert's rule, the Researcher's findings). It is posted even
    when a save next to it was rejected, with one line saying so.
    `duplicates`, `expense_only`, `already_reimbursed` and `not_owed` are
    read from `applied` when it is what actions.validate_and_apply returned
    (see actions.Applied); a plain list has none of them, and nothing changes."""
    proposed = proposed or {}
    duplicates = list(getattr(applied, "duplicates", [])) if duplicates is None else duplicates
    if already_reimbursed is None:
        already_reimbursed = list(getattr(applied, "already_reimbursed", []))
    not_owed = list(getattr(applied, "not_owed", [])) if not_owed is None else not_owed
    expense_only = bool(getattr(applied, "expense_only", False)) if expense_only is None else expense_only
    kind = proposed.get("kind") or "none"
    text = (proposed.get("text") or "").strip()
    if kind == "none":
        text = ""
    closed_something = any(a.type in CLOSING for a in applied)
    reaction = None
    if applied and not mentioned and not closed_something:
        reaction = EXPENSE_REACTION if all(a.type in EXPENSE_ACTIONS for a in applied) else SAVED_REACTION

    if expense_only and not mentioned and kind == "question":
        # Only the expense book was touched and nobody spoke to Jarvis: it never asks
        # about money uninvited, whatever the model wrote.
        kind, text = "none", ""

    # What the model claimed and did not happen, each said as it is: an expense that was
    # already in the book, one that was already marked as paid back, one nobody is owed for.
    facts = [phrase.format(names=", ".join(_expense_name(e) for e in found))
             for phrase, found in ((ALREADY_RECORDED, duplicates), (ALREADY_REIMBURSED, already_reimbursed),
                                   (NOT_OWED, not_owed)) if found]
    if facts and not (kind == "question" and text):
        # The model wrote "recorded" for an expense that was already there and was not
        # written again (or "marked" for one that could not be marked). Say what is true:
        # name the entry that exists. (A question claims nothing and is kept, as below.)
        again = {e.id for e in duplicates}
        rest = [a for a in applied if a.expense_id not in again]
        if mentioned:
            said = _ack_line(rest)
            line = " ".join(facts)
            line = f"{said}. {line}" if said else line
            # `not_owed` actions are among the rejected ones, and were just explained
            # (once, also when the answer named the same entry twice).
            explained = {e.id for e in not_owed}
            failed = any(r.get("type") != "reimburse_expense" or r.get("expense_id") not in explained
                         for r in rejected)
            return _cut(Reply("answer", f"{line} {SOMETHING_FAILED}" if failed else line), max_chars)
        if closed_something:
            return _cut(Reply("ack", _ack_line(rest)), max_chars)
        return Reply("none", reaction=reaction)

    if rejected:
        # The model wrote its line believing everything worked. Part of it did
        # not, so its words cannot be trusted; say only what really happened.
        # A question claims nothing, so it is kept. (Harmless no-ops are not in
        # `rejected`: actions.py ignores them, and the model's own text stays.)
        if kind == "question" and text:
            return _cut(Reply("question", text, reaction=reaction), max_chars)
        if keep_answer and mentioned and text:
            # The rule or the search result is worth more than the failed save: never throw it away.
            room = max(0, max_chars - len(SAVE_FAILED) - 1)
            return _cut(Reply("answer", f"{text[:room]}\n{SAVE_FAILED}"), max_chars)
        if mentioned:
            said = _ack_line(applied)
            return _cut(Reply("answer", f"{said}. {SOMETHING_FAILED}" if said else SOMETHING_FAILED), max_chars)
        if closed_something:
            return _cut(Reply("ack", _ack_line(applied)), max_chars)
        return Reply("none", reaction=reaction)

    if mentioned:
        if not text:
            return _cut(Reply("ack", _ack_line(applied)) if applied else Reply("answer", NOTHING_UNDERSTOOD), max_chars)
        return _cut(Reply(kind if kind in ("ack", "question", "answer") else "answer", text), max_chars)

    if closed_something:
        # Closing a task is worth one line, so a wrong close is seen and fixed at once.
        return _cut(Reply("question" if kind == "question" and text else "ack", text or _ack_line(applied)), max_chars)
    if kind == "question" and text:
        return _cut(Reply("question", text, reaction=reaction), max_chars)
    return Reply("none", reaction=reaction)


def _ack_line(applied: list[AppliedAction]) -> str:
    parts = []
    for kind, phrase in PHRASE.items():
        names = [_name(a) for a in applied if a.type == kind]
        if names:
            parts.append(phrase.format(names=", ".join(names)))
    line = "; ".join(parts)
    return ("Oke, " + line) if line else ""


def _name(action: AppliedAction) -> str:
    """How an applied action is named in a fallback line: the task's name, or the expense as "Rp45.000 lakban"."""
    if action.expense is not None:
        return _expense_name(action.expense)
    return action.task.name if action.task is not None else ""


def _expense_name(expense: Expense) -> str:
    return f"{rupiah(expense.amount)} {expense.what}"


def _cut(reply: Reply, max_chars: int) -> Reply:
    reply.text = reply.text[:max_chars]
    return reply
