"""The one entry point: Jarvis.handle(message) -> Result.

Order of work (see DESIGN.md, "How a message travels"):
  find the business in code -> store the message -> router -> specialist
  -> check and apply actions -> decide what may be said -> outbox.
The last three steps are saved together or not at all, so a message that
fails half-way leaves nothing behind and can simply be delivered again.
Nothing here sends anything to WhatsApp; replies only land in `outbox`.
"""

from __future__ import annotations

import copy
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from jarvis import actions, free_route, reply_policy, router
from jarvis.context import Registry
from jarvis.knowledge import Knowledge
from jarvis.routines import ensure_routines
from jarvis.settings import Settings, load_settings
from jarvis.specialists import assistant as _assistant  # noqa: F401  (each import registers a specialist)
from jarvis.specialists import researcher as _researcher  # noqa: F401
from jarvis.specialists import sop_expert as _sop_expert  # noqa: F401
from jarvis.specialists import base
from jarvis.store import BusinessStore, Store, clean
from jarvis.websearch import NoSearcher, WebSearcher
from jarvis.types import IncomingMessage, ModelClient, ModelError, ModelReply, Reply, Result

log = logging.getLogger("jarvis")


# Notes that describe the business's files, not one message: written once per distinct text.
# ("search_limit_reached" has the date in its text, so it is written once per day.)
ONCE_PER_DETAIL = ("knowledge_too_large", "knowledge_unreadable", "search_limit_reached", "free_route_error")


# A message whose own time is further than this from the real clock (a backlog
# delivered late, a phone with a wrong date) makes no routine tasks.
ROUTINES_CLOCK_SLACK = timedelta(hours=6)


def _wall_clock() -> datetime:
    """The real time now. Its own function so that tests can set it."""
    return datetime.now(timezone.utc)


def _moment() -> str:
    """The real time now as UTC text, for the call log's `called_at`."""
    return _wall_clock().astimezone(timezone.utc).isoformat(timespec="seconds")


def _stopwatch() -> float:
    """Seconds on a clock that only runs forward, to time a model call. Its own function so that tests can set it."""
    return time.monotonic()


class BudgetExceeded(ModelError):
    """One message tried to use more model calls than settings allow."""


class _Meter:
    """Stands between Jarvis and the model for ONE message: counts calls,
    stops at the cap, and writes every call to the store."""

    def __init__(self, model: ModelClient, store: BusinessStore, message_id: str, cap: int, at: str,
                 models: dict[str, str] | None = None):
        self._model, self._store, self._message_id, self._cap, self._at = model, store, message_id, cap, at
        self._models = models or {}  # role -> model id, to name the model of a call that failed
        self.calls = self.input_tokens = self.output_tokens = 0

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any],
                 images: list[tuple[str, bytes]] | None = None) -> ModelReply:
        if self.calls >= self._cap:
            raise BudgetExceeded(f"call budget of {self._cap} per message reached before '{role}'")
        self.calls += 1
        # `started` times the call; `called` is the moment on the real clock, for the call log.
        started, called = _stopwatch(), _moment()
        try:
            # Pictures are only named when there are some: no specialist sends any today.
            more = {"images": images} if images else {}
            answer = self._model.complete(role=role, system=system, user=user, schema=schema, **more)
        except Exception as err:
            # A failed call is logged too. When the model did answer (cut off,
            # not JSON) the client hangs what it cost on the error as `usage`,
            # and how often it tried and how long it took as `attempts` and `seconds`.
            self._log(role, getattr(err, "usage", None), ok=False, started=started, called=called,
                      attempts=getattr(err, "attempts", 1), seconds=getattr(err, "seconds", 0))
            raise
        if not isinstance(answer, ModelReply) or not isinstance(answer.data, dict):
            self._log(role, answer if isinstance(answer, ModelReply) else None, ok=False, started=started,
                      called=called)
            raise ModelError(f"'{role}' returned something that is not a JSON object")
        self._log(role, answer, ok=True, started=started, called=called)
        return answer

    def _log(self, role: str, used: ModelReply | None, ok: bool, started: float, called: str,
             attempts: int | None = None, seconds: float | None = None) -> None:
        used = used if isinstance(used, ModelReply) else ModelReply(data={})
        attempts = attempts or used.attempts or 1
        # The client's own count of the seconds when it gave one; else the time measured here.
        seconds = seconds or used.seconds or round(_stopwatch() - started, 3)
        self.input_tokens += used.input_tokens
        self.output_tokens += used.output_tokens
        self._store.log_model_call(message_id=self._message_id, role=role,
                                   model=used.model or self._models.get(role, ""),
                                   input_tokens=used.input_tokens, output_tokens=used.output_tokens,
                                   cached_tokens=used.cached_tokens, cache_write_tokens=used.cache_write_tokens,
                                   ok=ok, at=self._at, attempts=attempts, seconds=seconds, called_at=called)


class _SearchMeter:
    """The same for web searches, which have their own small budget. The
    Researcher gets this instead of the searcher itself."""

    def __init__(self, searcher: WebSearcher, store: BusinessStore, message_id: str, cap: int, at: str):
        self._searcher, self._store, self._message_id, self._cap, self._at = searcher, store, message_id, cap, at
        self.available = getattr(searcher, "available", True)
        self.searches = self.model_calls = self.input_tokens = self.output_tokens = 0

    def search(self, query: str) -> list[dict[str, str]]:
        if self.searches >= self._cap:
            raise BudgetExceeded(f"search budget of {self._cap} per message reached")
        self.searches += 1
        called = _moment()
        try:
            return self._searcher.search(query)
        finally:  # a search that fails has still cost money: count and log it either way
            self._count(getattr(self._searcher, "last_usage", None), called)

    def _count(self, used: dict[str, Any] | None, called: str | None = None) -> None:
        """A search done by a model is one or two API requests. Each is
        counted and logged like a model call, with the moment the lookup
        started (`called`): the requests of one lookup follow each other at once."""
        for request in (used or {}).get("requests") or ([used] if used else []):
            self.model_calls += 1
            self.input_tokens += request["input_tokens"]
            self.output_tokens += request["output_tokens"]
            self._store.log_model_call(message_id=self._message_id, role="searcher", model=used["model"],
                                       input_tokens=request["input_tokens"], output_tokens=request["output_tokens"],
                                       cached_tokens=request.get("cached_tokens", 0),
                                       cache_write_tokens=request.get("cache_write_tokens", 0),
                                       ok=request.get("ok", True), web_searches=request.get("web_searches", 0),
                                       at=self._at, attempts=request.get("attempts", 1),
                                       seconds=request.get("seconds") or None, called_at=called)


BACKFILL_REIMBURSE = "backfill_reimburse"


def backfill_reimburse(store: Store, registry: Registry, now: datetime | None = None) -> int | None:
    """Once per business that keeps expenses: the entries written before
    reimbursement existed learn who is owed for them.

    Such an entry has `reimburse_to` empty although a person paid with their
    own money. Every expense that counts, has no `reimburse_to` and was not
    paid back gets it by the normal rule (`actions.owed_to`, nothing said
    about whose money it was), through `change_expense` (action
    "backfill_reimburse", by "Jarvis"), so its history shows it.

    Remembered in the data file (`done_once`), together with the changes, so
    it happens exactly once per business however many programs start: what
    is in the book at that moment is "from before", and an entry written
    later is never touched (a deliberate "nobody is owed" stays). A business
    without the feature: nothing is read and nothing is written.

    Returns how many entries were changed, or None when it did not run now."""
    total = None
    for business in registry.all():
        if "expenses" not in business.features:
            continue
        bs = store.for_business(business.key)
        if bs.was_done(BACKFILL_REIMBURSE):
            continue
        at = (now or datetime.now(timezone.utc)).astimezone(business.tz).isoformat(timespec="seconds")
        with bs.transaction():
            if not bs.mark_done(BACKFILL_REIMBURSE, at):
                continue  # another program did it between the look and the lock
            total = total or 0
            for before in bs.expenses(status="ok"):
                owed = (None if before.reimburse_to or before.reimbursed_at
                        else actions.owed_to(business, before.paid_by))
                if owed:
                    after = copy.deepcopy(before)
                    after.reimburse_to = owed
                    bs.change_expense(before, after, action=BACKFILL_REIMBURSE, by="Jarvis", at=at,
                                      source_message_id=None)
                    total += 1
    return total


class Jarvis:
    def __init__(self, root: Path | str, db_path: Path | str, model: ModelClient, settings: Settings | None = None,
                 businesses_dir: Path | str | None = None, searcher: WebSearcher | None = None,
                 local_ids: bool = True):
        """`root` holds prompts/, settings.json and local/. The business
        folders are read from `businesses_dir` (default: <root>/businesses),
        so private business data can live outside the code. `searcher` is
        the web search the Researcher may use (default: none set up).
        `local_ids=False` leaves the real WhatsApp ids in local/ids.json
        unread (the evals)."""
        self.searcher: WebSearcher = searcher or NoSearcher()
        self.root = Path(root)
        self.settings = settings or load_settings(self.root)
        self.registry = Registry.load(self.root, businesses_dir, local_ids=local_ids)
        self.store = Store(db_path, busy_timeout_ms=int(self.settings.caps["sqlite_busy_timeout_ms"]))
        self.model = model
        self.ignored_unknown_groups = 0
        for business in self.registry.all():
            missing = [s for s in business.specialists if base.get(s) is None]
            if missing or not business.specialists:
                raise ValueError(f"business {business.key}: unknown or missing specialists {missing}")
        filled = backfill_reimburse(self.store, self.registry)
        # It ran now, for the first time: say so, with the count only, never a name or an amount.
        # (Not for a store in memory: that book starts empty, there is nothing from before.)
        if filled is not None and str(db_path) != ":memory:":
            print(f"Reimbursement backfill: {filled} earlier expense(s) now say who is owed.", flush=True)

    def store_only(self, msg: IncomingMessage) -> Result:
        """Store a message without deciding anything (history, backfill)."""
        result, _, _ = self._store_safely(msg)
        return result

    def handle(self, msg: IncomingMessage) -> Result:
        result, found, bs = self._store_safely(msg)
        if result.status != "stored":
            return result
        result.status = "quiet"
        at = msg.sent_at.isoformat(timespec="seconds")
        caps = self.settings.caps
        # A model or searcher that keeps a spending limit per business (the WhatsApp
        # connection's budget) is told which business this message belongs to.
        model, searcher = (thing.for_business(found.business.key) if hasattr(thing, "for_business") else thing
                           for thing in (self.model, self.searcher))
        meter = _Meter(model, bs, msg.message_id, int(caps["max_model_calls_per_message"]), at,
                       self.settings.models)
        searches = _SearchMeter(searcher, bs, msg.message_id, int(caps["max_search_calls_per_message"]), at)
        try:
            # Today's routine duties become ordinary open tasks first (fixed
            # code, no model call), so the Assistant sees them when someone
            # says one is done. A fault here must never cost the message.
            # Only for a message that is from about now: one delivered days
            # late would make duties for past days and call them missed. (The
            # owner's page makes them on the real clock anyway.)
            if abs(_wall_clock() - msg.sent_at) <= ROUTINES_CLOCK_SLACK:
                ensure_routines(bs, found.business, msg.sent_at)
        except Exception:
            log.exception("could not make the routine tasks for %s", found.business.key)
        mentioned = False
        notes: list[dict[str, str]] = []  # what a specialist leaves for the owner's page; kept even when the turn fails
        try:
            if bs.message(msg.group_id, msg.message_id)["decided"]:
                return result  # the same message delivered twice is decided once
            mentioned = self._spoken_to(msg, bs)
            if self._free_route(msg, found, bs, result, notes):
                return result  # answered by fixed code: no model call was made
            proposed = self._think(msg, found, bs, meter, searches, mentioned, result, notes)
            # Everything this message changes is saved together or not at all.
            # After a failure no task is left behind, the message is not
            # marked decided, and a second delivery starts clean.
            with bs.transaction():
                if proposed is not None:
                    self._act(msg, found, bs, proposed, mentioned, result)
                self._write_notes(bs, notes, msg, at)
                bs.mark_decided(msg.group_id, msg.message_id)  # with the earlier bubbles of its burst
        except BudgetExceeded as err:
            self._fail(result, bs, msg, "budget_exceeded", err, at, mentioned, notes)
        except ModelError as err:
            self._fail(result, bs, msg, "model_error", err, at, mentioned, notes)
        except Exception as err:  # a bug must never lose a message or crash the caller
            log.exception("unexpected error while handling %s", msg.message_id)
            self._fail(result, bs, msg, "internal_error", err, at, mentioned, notes)
        # A web search done by a model adds its own requests, allowed by its own cap.
        result.model_calls = meter.calls + searches.model_calls
        result.input_tokens = meter.input_tokens + searches.input_tokens
        result.output_tokens = meter.output_tokens + searches.output_tokens
        return result

    # --- steps ------------------------------------------------------------
    def _store_safely(self, msg: IncomingMessage):
        """Storing must never raise: a message that cannot be stored is
        logged and comes back as an error Result."""
        try:
            return self._store_message(msg)
        except Exception as err:
            log.exception("could not store message %r", getattr(msg, "message_id", None))
            return Result(status="error", error=f"could not store the message: {type(err).__name__}: {err}"), None, None

    def _store_message(self, msg: IncomingMessage):
        """Find the business in code and store the message. A status of
        "stored" means: known group, known member, go on and decide."""
        found = self.registry.resolve(msg.group_id, msg.sender_id)
        if found is None:
            self.ignored_unknown_groups += 1
            log.info("message from an unknown group ignored (%d so far)", self.ignored_unknown_groups)
            return Result(status="ignored_unknown_group"), None, None
        bs = self.store.for_business(found.business.key)
        sender = "Jarvis" if found.is_jarvis else (found.member.name if found.member else None)
        is_new = bs.save_message(msg, sender)
        result = Result(status="stored", business=found.business.key)
        if found.is_jarvis:
            result.status = "from_jarvis"
        elif found.member is None:
            result.status = "unknown_sender"
            if is_new:
                bs.add_attention(kind="unknown_sender", message_id=msg.message_id,
                                 at=msg.sent_at.isoformat(timespec="seconds"),
                                 detail=clean(f"message from someone not on the roster, shown as '{msg.sender_name}'"))
        return result, found, bs

    def _spoken_to(self, msg: IncomingMessage, bs: BusinessStore) -> bool:
        """Was Jarvis mentioned or replied to? People type in bursts, so the
        earlier bubbles of this burst count too: the messages of this group
        that were stored but not decided yet (the WhatsApp connection calls
        `handle` only on the last bubble). Only bubbles the model is shown
        count, so an old undecided mention cannot wake Jarvis days later."""
        since = msg.sent_at - timedelta(hours=float(self.settings.caps["recent_window_hours"]))
        this = {"reply_to": msg.reply_to, "mentions_jarvis": msg.mentions_jarvis}
        for row in [this, *bs.waiting_before(msg.group_id, msg.message_id, since)]:
            quoted = bs.message(msg.group_id, row["reply_to"]) if row["reply_to"] else None
            if row["mentions_jarvis"] or (quoted and quoted["sender"] == "Jarvis"):
                return True
        return False

    def _free_route(self, msg: IncomingMessage, found, bs: BusinessStore, result: Result,
                    notes: list[dict[str, str]]) -> bool:
        """A clear question about the task list is answered from the store
        by fixed code (free_route.py), with no model call. Only when this
        message itself speaks to Jarvis and is the whole burst. It never
        writes a task. False: go on to the router as always."""
        caps = self.settings.caps
        if not caps.get("free_route", True) or msg.kind != "text":
            return False
        quoted = bs.message(msg.group_id, msg.reply_to) if msg.reply_to else None
        if not (msg.mentions_jarvis or (quoted and quoted["sender"] == "Jarvis")):
            return False
        since = msg.sent_at - timedelta(hours=float(caps["recent_window_hours"]))
        if bs.waiting_before(msg.group_id, msg.message_id, since):
            return False  # more bubbles in the burst: the model reads them together
        try:
            answer = free_route.try_answer(found.business, bs, msg, found.member, int(caps["max_reply_chars"]))
        except Exception as err:  # a fault in fixed code must not cost the person their answer: the model takes it
            log.exception("free route failed on %s", msg.message_id)
            notes.append({"kind": "free_route_error", "detail": f"{type(err).__name__}: {err}"})
            return False
        if answer is None:
            return False
        rule, text = answer
        with bs.transaction():
            bs.add_outbox(group_id=msg.group_id, kind="text", text=text, in_reply_to=msg.message_id,
                          at=msg.sent_at.isoformat(timespec="seconds"))
            bs.set_handled_note(msg.group_id, msg.message_id, f"free_route:{rule}")
            bs.mark_decided(msg.group_id, msg.message_id)
        result.status, result.route, result.reply = "handled", "free_route", Reply(kind="answer", text=text)
        return True

    def _think(self, msg: IncomingMessage, found, bs: BusinessStore, meter: _Meter, searches: _SearchMeter,
               mentioned: bool, result: Result, notes: list[dict[str, str]]) -> dict[str, Any] | None:
        """The model calls. Returns what the specialist proposes, or None
        for "stay quiet". Nothing is changed here except the call log."""
        business = found.business
        turn = base.Turn(root=self.root, business=business, store=bs, knowledge=Knowledge(business), model=meter,
                         settings=self.settings, trigger=msg, sender=found.member, mentioned=mentioned,
                         searcher=searches, notes=notes)

        enabled = list(dict.fromkeys(business.specialists))
        # Some specialists (SOP expert, Researcher) only speak when Jarvis is
        # asked; chatter nobody addressed to Jarvis is never offered to them.
        offered = enabled if mentioned else [s for s in enabled if not base.get(s).only_when_asked]
        if mentioned and len(enabled) == 1:
            route = enabled[0]  # only one place it can go: skip the router call
        elif not offered:
            route = "quiet"
        else:
            route = router.choose(turn, offered, allow_quiet=not mentioned)  # spoken to: never silent
        result.route = route
        return None if route == "quiet" else base.get(route).run(turn)

    def _act(self, msg: IncomingMessage, found, bs: BusinessStore, proposed: dict[str, Any], mentioned: bool,
             result: Result) -> None:
        """Check and apply the proposal, then put what may be said in the outbox."""
        result.actions, result.rejected = actions.validate_and_apply(
            bs, found.business, proposed["actions"], trigger_id=msg.message_id, by=found.member.name,
            group_id=msg.group_id, now=msg.sent_at)
        result.reply = reply_policy.apply(
            mentioned=mentioned, applied=result.actions, rejected=result.rejected, proposed=proposed["reply"],
            max_chars=int(self.settings.caps["max_reply_chars"]),
            keep_answer=getattr(base.get(result.route), "answer_is_kept", False))
        at = msg.sent_at.isoformat(timespec="seconds")
        if result.reply.text:
            bs.add_outbox(group_id=msg.group_id, kind="text", text=result.reply.text,
                          in_reply_to=msg.message_id, at=at)
        if result.reply.reaction:
            bs.add_outbox(group_id=msg.group_id, kind="reaction", text=result.reply.reaction,
                          in_reply_to=msg.message_id, at=at)
        result.status = "handled"

    def _write_notes(self, bs: BusinessStore, notes: list[dict[str, str]], msg: IncomingMessage, at: str) -> None:
        """The specialist's notes for the owner's page ("Jarvis did not
        know", "search blocked", ...). A note about the business's files is
        the same on every message, so it is written once, not every time."""
        for note in notes:
            detail = clean(note["detail"])
            if note["kind"] in ONCE_PER_DETAIL and bs.has_attention(note["kind"], detail):
                continue
            bs.add_attention(kind=note["kind"], detail=detail, message_id=msg.message_id, at=at)

    def _fail(self, result: Result, bs: BusinessStore, msg: IncomingMessage, kind: str, err: Exception, at: str,
              mentioned: bool, notes: list[dict[str, str]]) -> None:
        """Nothing was saved (the transaction was undone), so the Result says so."""
        result.status, result.error = "error", f"{type(err).__name__}: {err}"
        result.actions, result.rejected, result.reply = [], [], Reply(kind="none")
        try:
            if any(row["in_reply_to"] == msg.message_id and row["group_id"] == msg.group_id
                   and row["text"] == reply_policy.TROUBLE for row in bs.outbox()):
                return  # this message failed before and was delivered again: one apology and one note are enough
            # The same for a message nobody addressed to Jarvis, which gets no apology to go by:
            # one note per kind of failure and message, however often it is delivered again.
            if not bs.has_attention_for(kind, msg.message_id):
                bs.add_attention(kind=kind, detail=clean(result.error), message_id=msg.message_id, at=at)
                self._write_notes(bs, notes, msg, at)  # gathered before the failure; written after the rollback
            if mentioned:  # someone spoke to Jarvis: one honest line beats silence
                result.reply = Reply(kind="answer", text=reply_policy.TROUBLE)
                bs.add_outbox(group_id=msg.group_id, kind="text", text=result.reply.text,
                              in_reply_to=msg.message_id, at=at)
        except Exception:
            log.exception("could not record the failure of message %s", msg.message_id)
