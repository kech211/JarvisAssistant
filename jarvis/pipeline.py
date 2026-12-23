"""The one entry point: Jarvis.handle(message) -> Result.

Order of work (see DESIGN.md, "How a message travels"):
  find the business in code -> store the message -> router -> specialist
  -> check and apply actions -> decide what may be said -> outbox.
The last three steps are saved together or not at all, so a message that
fails half-way leaves nothing behind and can simply be delivered again.
Nothing here sends anything to WhatsApp; replies only land in `outbox`.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from jarvis import actions, reply_policy, router
from jarvis.context import Registry
from jarvis.knowledge import Knowledge
from jarvis.settings import Settings, load_settings
from jarvis.specialists import assistant as _assistant  # noqa: F401  (each import registers a specialist)
from jarvis.specialists import researcher as _researcher  # noqa: F401
from jarvis.specialists import sop_expert as _sop_expert  # noqa: F401
from jarvis.specialists import base
from jarvis.store import BusinessStore, Store, clean
from jarvis.websearch import NoSearcher, WebSearcher
from jarvis.types import IncomingMessage, ModelClient, ModelError, ModelReply, Reply, Result

log = logging.getLogger("jarvis")


class BudgetExceeded(ModelError):
    """One message tried to use more model calls than settings allow."""


class _Meter:
    """Stands between Jarvis and the model for ONE message: counts calls,
    stops at the cap, and writes every call to the store."""

    def __init__(self, model: ModelClient, store: BusinessStore, message_id: str, cap: int, at: str):
        self._model, self._store, self._message_id, self._cap, self._at = model, store, message_id, cap, at
        self.calls = self.input_tokens = self.output_tokens = 0

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any]) -> ModelReply:
        if self.calls >= self._cap:
            raise BudgetExceeded(f"call budget of {self._cap} per message reached before '{role}'")
        self.calls += 1
        answer = self._model.complete(role=role, system=system, user=user, schema=schema)
        if not isinstance(answer, ModelReply) or not isinstance(answer.data, dict):
            raise ModelError(f"'{role}' returned something that is not a JSON object")
        self.input_tokens += answer.input_tokens
        self.output_tokens += answer.output_tokens
        self._store.log_model_call(message_id=self._message_id, role=role, model=answer.model,
                                   input_tokens=answer.input_tokens, output_tokens=answer.output_tokens,
                                   cached_tokens=answer.cached_tokens, at=self._at)
        return answer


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
        results = self._searcher.search(query)
        used = getattr(self._searcher, "last_usage", None)
        if used:  # the search was itself a model call: it is counted and logged like one
            self.model_calls += 1
            self.input_tokens += used["input_tokens"]
            self.output_tokens += used["output_tokens"]
            self._store.log_model_call(message_id=self._message_id, role="searcher", model=used["model"],
                                       input_tokens=used["input_tokens"], output_tokens=used["output_tokens"],
                                       cached_tokens=0, at=self._at)
        return results


class Jarvis:
    def __init__(self, root: Path | str, db_path: Path | str, model: ModelClient, settings: Settings | None = None,
                 businesses_dir: Path | str | None = None, searcher: WebSearcher | None = None):
        """`root` holds prompts/, settings.json and local/. The business
        folders are read from `businesses_dir` (default: <root>/businesses),
        so private business data can live outside the code. `searcher` is
        the web search the Researcher may use (default: none set up)."""
        self.searcher: WebSearcher = searcher or NoSearcher()
        self.root = Path(root)
        self.settings = settings or load_settings(self.root)
        self.registry = Registry.load(self.root, businesses_dir)
        self.store = Store(db_path)
        self.model = model
        self.ignored_unknown_groups = 0
        for business in self.registry.all():
            missing = [s for s in business.specialists if base.get(s) is None]
            if missing or not business.specialists:
                raise ValueError(f"business {business.key}: unknown or missing specialists {missing}")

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
        meter = _Meter(self.model, bs, msg.message_id, int(caps["max_model_calls_per_message"]), at)
        searches = _SearchMeter(self.searcher, bs, msg.message_id, int(caps["max_search_calls_per_message"]), at)
        mentioned = False
        try:
            if bs.message(msg.group_id, msg.message_id)["decided"]:
                return result  # the same message delivered twice is decided once
            quoted = bs.message(msg.group_id, msg.reply_to) if msg.reply_to else None
            mentioned = msg.mentions_jarvis or bool(quoted and quoted["sender"] == "Jarvis")
            proposed = self._think(msg, found, bs, meter, searches, mentioned, result)
            # Everything this message changes is saved together or not at all.
            # After a failure no task is left behind, the message is not
            # marked decided, and a second delivery starts clean.
            with bs.transaction():
                if proposed is not None:
                    self._act(msg, found, bs, proposed, mentioned, result)
                bs.mark_decided(msg.group_id, msg.message_id)
        except BudgetExceeded as err:
            self._fail(result, bs, msg, "budget_exceeded", err, at, mentioned)
        except ModelError as err:
            self._fail(result, bs, msg, "model_error", err, at, mentioned)
        except Exception as err:  # a bug must never lose a message or crash the caller
            log.exception("unexpected error while handling %s", msg.message_id)
            self._fail(result, bs, msg, "internal_error", err, at, mentioned)
        # A web search done by a model is one more call, allowed by its own cap.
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

    def _think(self, msg: IncomingMessage, found, bs: BusinessStore, meter: _Meter, searches: _SearchMeter,
               mentioned: bool, result: Result) -> dict[str, Any] | None:
        """The model calls. Returns what the specialist proposes, or None
        for "stay quiet". Nothing is changed here except the call log."""
        business = found.business
        turn = base.Turn(root=self.root, business=business, store=bs, knowledge=Knowledge(business), model=meter,
                         settings=self.settings, trigger=msg, sender=found.member, mentioned=mentioned,
                         searcher=searches)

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
            max_chars=int(self.settings.caps["max_reply_chars"]))
        at = msg.sent_at.isoformat(timespec="seconds")
        for note in proposed.get("attention") or []:  # for the owner's page: "Jarvis did not know", and the like
            bs.add_attention(kind=note["kind"], detail=clean(note["detail"]), message_id=msg.message_id, at=at)
        if result.reply.text:
            bs.add_outbox(group_id=msg.group_id, kind="text", text=result.reply.text,
                          in_reply_to=msg.message_id, at=at)
        if result.reply.reaction:
            bs.add_outbox(group_id=msg.group_id, kind="reaction", text=result.reply.reaction,
                          in_reply_to=msg.message_id, at=at)
        result.status = "handled"

    def _fail(self, result: Result, bs: BusinessStore, msg: IncomingMessage, kind: str, err: Exception, at: str,
              mentioned: bool) -> None:
        """Nothing was saved (the transaction was undone), so the Result says so."""
        result.status, result.error = "error", f"{type(err).__name__}: {err}"
        result.actions, result.rejected, result.reply = [], [], Reply(kind="none")
        try:
            bs.add_attention(kind=kind, detail=clean(result.error), message_id=msg.message_id, at=at)
            if mentioned:  # someone spoke to Jarvis: one honest line beats silence
                result.reply = Reply(kind="answer", text=reply_policy.TROUBLE)
                bs.add_outbox(group_id=msg.group_id, kind="text", text=result.reply.text,
                              in_reply_to=msg.message_id, at=at)
        except Exception:
            log.exception("could not record the failure of message %s", msg.message_id)
