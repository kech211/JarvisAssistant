"""Shared shapes. Every other file in Jarvis is written against these.

Keep this file small and free of logic, so that a change here is a
deliberate decision and easy to review.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True)
class IncomingMessage:
    """One message as it arrives from a chat platform (or the simulator)."""

    group_id: str  # the platform's id of the group chat
    sender_id: str  # the platform's id of the sender
    sender_name: str  # the name the platform shows for the sender
    sent_at: datetime  # timezone-aware
    message_id: str
    kind: str = "text"  # "text" | "photo" | "voice"
    text: str = ""  # the text, the photo caption, or the voice transcript
    image_shows: str | None = None  # short description of a photo, when known
    reply_to: str | None = None  # message_id of the quoted message
    mentions_jarvis: bool = False
    forwarded: bool = False


@dataclass
class Task:
    id: str  # "T1", "T2", ... unique inside one business
    name: str
    owner: str | None  # a member name of this business, or None
    asked_by: str | None
    deadline: str | None  # "YYYY-MM-DD"
    deadline_time: str | None  # "HH:MM"
    items: list[dict[str, Any]]  # [{"name": str, "qty": number|None, "unit": str|None}]
    notes: list[str]
    status: str  # "open" | "maybe" | "done" | "cancelled"
    group_id: str | None = None
    push_today: bool = False
    created_at: str | None = None
    updated_at: str | None = None
    source_message_ids: list[str] = field(default_factory=list)


@dataclass
class Expense:
    """Money that left the business: one purchase or payment. Only for a
    business that switched the "expenses" feature on (see DESIGN.md, "Expenses")."""

    id: str  # "E1", "E2", ... unique inside one business
    spent_on: str  # "YYYY-MM-DD", the day in the business's own time zone
    amount: int  # whole Rupiah, always above 0
    what: str  # short text: what was bought or paid for
    category: str | None = None  # free words; the prompt suggests a short list
    paid_by: str | None = None  # a member name of this business, or None
    paid_to: str | None = None  # the shop or person who got the money
    method: str | None = None  # "tunai", "transfer", ...
    ref: str | None = None  # a bank reference number from a receipt
    note: str | None = None
    status: str = "ok"  # "ok" | "void" (a cancelled entry is kept, never deleted)
    group_id: str | None = None
    source_message_ids: list[str] = field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None
    recorded_by: str | None = None  # the member whose message made Jarvis write it down
    # Reimbursement: someone paid with their own money and the business owes it back.
    reimburse_to: str | None = None  # the member who is owed this amount back, or None when nobody is
    reimbursed_at: str | None = None  # ISO time when it was paid back; None: still owed (or nobody is owed)


@dataclass
class AppliedAction:
    """An action that passed validation and was written to the store.

    A task action fills `task_id` and `task`; an expense action fills
    `expense_id` and `expense`. The other pair stays None, so a reader must
    look at `type` (or test for None) before using either."""

    # "new_task" | "update_task" | "done_task" | "cancel_task" | "reopen_task"
    # | "new_expense" | "update_expense" | "void_expense" | "reimburse_expense"
    type: str
    task_id: str | None = None
    task: Task | None = None  # the task as it is after the action
    changes: dict[str, Any] = field(default_factory=dict)  # for update_task and update_expense
    expense_id: str | None = None
    expense: Expense | None = None  # the expense as it is after the action


@dataclass
class Reply:
    """What Jarvis finally says in the group, after the reply policy."""

    kind: str  # "none" | "ack" | "question" | "answer"
    text: str = ""
    reaction: str | None = None  # an emoji put on the trigger message


@dataclass
class Result:
    """Everything that happened because of one incoming message."""

    status: str  # "ignored_unknown_group" | "from_jarvis" | "unknown_sender" | "quiet" | "handled" | "error"
    business: str | None = None
    route: str | None = None  # "quiet" or the name of the specialist that ran
    actions: list[AppliedAction] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)  # proposed actions that failed validation, each with "reason"
    reply: Reply = field(default_factory=lambda: Reply(kind="none"))
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None


@dataclass
class ModelReply:
    data: dict[str, Any]  # the parsed JSON object
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0  # read from the prompt cache (part of input_tokens)
    cache_write_tokens: int = 0  # written to the prompt cache (part of input_tokens)
    attempts: int = 1  # how many requests it took (2 when the first one failed and was tried again)
    seconds: float = 0.0  # how long the whole call took, with every try and pause; 0 when not measured
    # How many requests of this call ran into the timeout before the answer came. Each may have
    # been billed although nothing came back, so the spending counter charges a guess for each.
    timed_out_attempts: int = 0


class ModelError(Exception):
    """The model call failed or returned something unusable.

    A client may say more about the failure by setting these on the error:
    how many requests were made, how long it all took, how many of the
    requests ran into the timeout, and whether the model may have run (and
    been charged) although no usable answer came back. `maybe_billed` stays
    None when the client does not know."""

    attempts: int = 1
    seconds: float = 0.0
    timed_out_attempts: int = 0
    maybe_billed: bool | None = None


class MissingReply(ModelError):
    """ReplayClient has no stored reply for this prompt yet."""

    def __init__(self, key: str):
        super().__init__(f"no stored reply for prompt {key}")
        self.key = key


class ModelClient(Protocol):
    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any],
                 images: list[tuple[str, bytes]] | None = None) -> ModelReply:
        """One model call. `role` is "router", a specialist name, "judge" or
        "photo_reader". `images` are pictures the model is to look at, each
        (kind of file such as "image/jpeg", its bytes); only the photo reader
        passes any. A client that cannot send pictures refuses with a
        ModelError; it never drops them silently."""
        ...
