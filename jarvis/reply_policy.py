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
"""

from __future__ import annotations

from typing import Any

from jarvis.money import rupiah
from jarvis.types import AppliedAction, Reply

SAVED_REACTION = "📝"
EXPENSE_REACTION = "🧾"  # put on a message when all Jarvis did with it was keep the expense book
EXPENSE_ACTIONS = {"new_expense", "update_expense", "void_expense"}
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
}
NOTHING_UNDERSTOOD = "Maaf, aku belum nangkep maksudnya 🙏 Bisa diulang?"
SOMETHING_FAILED = "Maaf, ada yang belum berhasil aku simpan 🙏 Coba diulang ya."
# Added under an answer that is kept although the save next to it did not work.
SAVE_FAILED = "(Catatannya belum berhasil aku simpan 🙏 coba diulang ya.)"
# Sent when Jarvis was spoken to and could not answer at all (the model failed).
TROUBLE = "Maaf, aku lagi ada gangguan sebentar. Coba ulangi ya 🙏"


def apply(*, mentioned: bool, applied: list[AppliedAction], rejected: list[dict], proposed: dict[str, Any] | None,
          max_chars: int, keep_answer: bool = False) -> Reply:
    """`keep_answer`: the specialist's text is an answer someone asked for
    (the SOP expert's rule, the Researcher's findings). It is posted even
    when a save next to it was rejected, with one line saying so."""
    proposed = proposed or {}
    kind = proposed.get("kind") or "none"
    text = (proposed.get("text") or "").strip()
    if kind == "none":
        text = ""
    closed_something = any(a.type in CLOSING for a in applied)
    reaction = None
    if applied and not mentioned and not closed_something:
        reaction = EXPENSE_REACTION if all(a.type in EXPENSE_ACTIONS for a in applied) else SAVED_REACTION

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
        return f"{rupiah(action.expense.amount)} {action.expense.what}"
    return action.task.name if action.task is not None else ""


def _cut(reply: Reply, max_chars: int) -> Reply:
    reply.text = reply.text[:max_chars]
    return reply
