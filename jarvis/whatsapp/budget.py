"""A hard spending cap on model calls, enforced by Jarvis itself.

Every model call's cost is worked out from its token counts and added to a
running total kept in the data file, so a restart does not reset it. At the
limit no further call is made: the message is still stored, the brain
records a `model_error` for the owner's page, and the log says why.

Two kinds of limit:
- the overall cap (JARVIS_SPEND_LIMIT_USD). It always applies, to everyone.
- a limit per business, when the owner sets one
  (JARVIS_SPEND_LIMITS_USD="alpha=3,beta=1.5", by business key). A business
  at its own limit gets no more model calls or web searches; the others
  keep working. A business without an entry has only the overall cap.

Prices. There is ONE price table: "prices" in settings.json, the same one
the cost report reads, through the same function (jarvis/costs.py,
`cost_at`). Tokens written to the cache cost the "cache_write" price, or the
hour-long rate when that role's cache is kept for an hour. A model that has
no price there is charged like the dearest, never as free, and a price that
was typed in without its input or output part is filled from the dearest.
The sum is an estimate; the Anthropic console has the real bill.

What nobody reported is guessed, generously, so the cap still holds: one
guess for every request that ran into the timeout (the model may have run
all the same, also when a later try was answered) and one for an answer
that could not be used.

What is kept in the data file (table wa_status):
- `spent_usd`, `spend_limit_usd`: the overall total and cap, as before.
- `business_spend`: {"<business key>": {"spent": dollars, "limit": dollars or null}}.
- `spend_recount_label`: the label of the last recount (see Budget).
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, Callable, Iterable

from jarvis import costs
from jarvis.costs import UNKNOWN_MODEL  # noqa: F401  (the price of a model without one lives with the prices)
from jarvis.settings import Settings, load_settings
from jarvis.types import ModelError, ModelReply
from jarvis.whatsapp.config import ConfigError
from jarvis.whatsapp.state import State

log = logging.getLogger("jarvis.whatsapp")

REPO = Path(__file__).resolve().parent.parent.parent
SEARCH_USD = 0.01  # one web search, when settings.json names no fee ("web_search_per_use")
GUESSED_OUTPUT_TOKENS = 8000
# A web search that timed out: the pages it read are input tokens nobody reported.
GUESSED_SEARCH_INPUT_TOKENS = 30_000
GUESSED_IMAGE_TOKENS = 5000  # one picture in a request whose token counts are lost (the API's most is a little under)
NOT_BILLED = "spending limit"
# Texts of errors where the request never reached a model, so nothing was billed.
# Only asked when the client itself did not say (`maybe_billed` on the error).
NEVER_RAN = ("API key was refused", "API key is missing", "rate limit", "rejected the request", "API error",
             "connection to the API", "could not call the API", "has no model for role", "no more replies")
LIMITS_VARIABLE = "JARVIS_SPEND_LIMITS_USD"
RECOUNT_VARIABLE = "JARVIS_SPEND_RECOUNT"


def dearest(settings: Settings) -> dict[str, float]:
    """The price used for a model without one: for each kind of token, the
    highest price found in settings.json or in UNKNOWN_MODEL."""
    return costs.dearest_price(settings.prices)


def charge(settings: Settings, *, model: str, role: str = "", input_tokens: int = 0, output_tokens: int = 0,
           cached_tokens: int = 0, cache_write_tokens: int = 0) -> float:
    """USD for one call. `input_tokens` is the whole prompt, of which
    `cached_tokens` were read from the cache and `cache_write_tokens` were
    written to it. Priced exactly as the cost report prices a logged call."""
    call = {"model": model or "", "role": role, "input_tokens": input_tokens, "output_tokens": output_tokens,
            "cached_tokens": cached_tokens, "cache_write_tokens": cache_write_tokens, "ok": 1}
    usd = costs.cost_of(call, settings)
    return costs.cost_at(call, dearest(settings), settings) if usd is None else usd


def search_fee(settings: Settings) -> float:
    return settings.web_search_per_use or SEARCH_USD


def logged_spend(calls: Iterable[dict[str, Any]], settings: Settings,
                 unpriced: dict[str, float] | None = None) -> tuple[float, dict[str, float]]:
    """What the call log adds up to at today's prices: (everything, per
    business). The log knows less than the counter: a call that failed
    without reporting its tokens is in the log with none, while the counter
    charged a guess for it. So this is usually the lower of the two.

    A call of a model that has no price today (an old model, taken out of
    settings.json since) is counted at the dearest price, never as free.
    `unpriced`, when given, is filled with those models and the dollars
    they were counted as, so the caller can say it."""
    total, per = 0.0, {}
    for call in calls:
        model = call.get("model") or ""
        usd = charge(settings, model=model, role=call.get("role") or "",
                     input_tokens=call.get("input_tokens") or 0, output_tokens=call.get("output_tokens") or 0,
                     cached_tokens=call.get("cached_tokens") or 0,
                     cache_write_tokens=call.get("cache_write_tokens") or 0)
        if unpriced is not None and usd and costs.price_entry(model, settings.prices) is None:
            name = model or "(no model name)"
            unpriced[name] = unpriced.get(name, 0.0) + usd
        usd += (call.get("web_searches") or 0) * search_fee(settings)
        total += usd
        per[call["business"]] = per.get(call["business"], 0.0) + usd
    return total, per


def parse_limits(text: str | None, known: Iterable[str] | None = None) -> dict[str, float]:
    """JARVIS_SPEND_LIMITS_USD="alpha=3,beta=1.5" -> {"alpha": 3.0, "beta": 1.5}.
    Anything else stops the start: a limit that was typed wrong and quietly
    ignored would be no limit at all. `known` are the business keys that
    exist; a limit for another name is refused for the same reason."""
    form = f'{LIMITS_VARIABLE} must look like "alpha=3,beta=1.5" (business key = dollars)'
    limits: dict[str, float] = {}
    for part in (text or "").split(","):
        if not part.strip():
            continue
        key, equals, amount = (piece.strip() for piece in part.partition("="))
        try:
            usd = float(amount)
        except ValueError:
            usd = math.nan
        if not key or not equals or not math.isfinite(usd) or usd < 0:
            raise ConfigError(f"{form}; this part is not understood: {part.strip()!r}")
        if key in limits:
            raise ConfigError(f"{form}; the business {key!r} is in it twice")
        limits[key] = usd
    if known is not None:
        known = list(known)
        unknown = sorted(set(limits) - set(known))
        if unknown:
            raise ConfigError(f"{LIMITS_VARIABLE} names a business that does not exist: {', '.join(unknown)}."
                              f" The business keys are: {', '.join(sorted(known)) or 'none'}")
    return limits


class Budget:
    """The running totals and the limits.

    `limits`: business key -> USD, for the businesses that have a limit of
    their own. `calls`: a function that returns every row of the call log
    (Store.all_model_calls). `businesses`: the keys of all businesses, so
    each has its line in `business_spend` from the first start.

    At the start:
    - a business that has no running total yet gets one worked out from the
      call log, so the first start with this version does not put every
      business back to zero;
    - one line in the log compares the counter with the call log, and one
      more names the models in the call log that have no price today, with
      the dollars they were counted as (at the dearest price);
    - an existing total is NEVER changed, with one exception that has to be
      asked for: `recount` (JARVIS_SPEND_RECOUNT=<any label>). When the
      label is not the one stored from the last recount, the overall total
      and each business's total are set to what the call log adds up to,
      once, and the label is stored. The same label later does nothing."""

    def __init__(self, state: State, limit_usd: float, settings: Settings | None = None,
                 limits: dict[str, float] | None = None, calls: Callable[[], Iterable[dict[str, Any]]] | None = None,
                 businesses: Iterable[str] = (), recount: str | None = None):
        self.state, self.limit = state, float(limit_usd)
        self.settings = settings if settings is not None else load_settings(REPO)
        self.limits = {key: float(usd) for key, usd in (limits or {}).items()}
        recount = (recount or "").strip()
        if recount and calls is None:
            raise ConfigError(f"{RECOUNT_VARIABLE} is set, but there is no call log to recount from")
        notes = state.status()
        spent = float(notes.get("spent_usd") or 0.0)
        kept = notes.get("business_spend")
        per = {key: float((entry or {}).get("spent") or 0.0) for key, entry in (kept or {}).items()}
        unpriced: dict[str, float] = {}
        log_total, log_per = logged_spend(calls(), self.settings, unpriced) if calls is not None else (0.0, {})
        for key in sorted({*businesses, *self.limits, *log_per}):
            if key not in per:  # no running total yet: start from what the call log shows
                per[key] = log_per.get(key, 0.0)
                if per[key]:
                    log.info("Business %s has no spending total yet: starting it at $%.2f, from the call log.",
                             key, per[key])
        if calls is not None:
            log.info("The spending counter says $%.2f. The call log adds up to $%.2f. (The log knows less about"
                     " failed calls, so it is usually a little lower. Nothing was changed.)", spent, log_total)
        if unpriced:
            # Said at every start, and so always before a recount: nobody should recount blindly.
            log.warning("The call log holds calls of models that have no price in settings.json today: %s. They are"
                        " counted at the dearest price of all, in the sum of the call log above and in a recount, so"
                        " that sum may be too high. Type their prices into settings.json before asking for a recount.",
                        ", ".join(f"{name} (${usd:.2f})" for name, usd in sorted(unpriced.items())))
        more: dict[str, Any] = {}
        if recount and recount != notes.get("spend_recount_label"):
            log.warning("RECOUNT '%s': the spending counter was $%.2f and is now $%.2f, the sum of the call log.",
                        recount, spent, log_total)
            for key in sorted(per):
                log.warning("RECOUNT '%s': business %s was $%.2f and is now $%.2f.", recount, key, per[key],
                            log_per.get(key, 0.0))
            spent, per = log_total, {key: log_per.get(key, 0.0) for key in per}
            more["spend_recount_label"] = recount
        state.set_status(spend_limit_usd=self.limit, spent_usd=spent, business_spend=self._entries(per), **more)

    def _entries(self, per: dict[str, float]) -> dict[str, dict[str, float | None]]:
        return {key: {"spent": usd, "limit": self.limits.get(key)} for key, usd in per.items()}

    def spent(self, business: str | None = None) -> float:
        """The overall total, or one business's total."""
        notes = self.state.status()
        if business is None:
            return float(notes.get("spent_usd") or 0.0)
        return float(((notes.get("business_spend") or {}).get(business) or {}).get("spent") or 0.0)

    def check(self, what: str, business: str | None = None) -> None:
        """Raise when the overall cap, or this business's own limit, is reached."""
        spent = self.spent()
        if spent >= self.limit:
            log.error("SPENDING LIMIT REACHED: $%.2f of $%.2f spent. No %s was made. Raise JARVIS_SPEND_LIMIT_USD"
                      " to continue.", spent, self.limit, what)
            raise ModelError(f"the spending limit of ${self.limit:.2f} is reached (${spent:.2f} spent)")
        own = self.limits.get(business) if business is not None else None
        if own is not None and self.spent(business) >= own:
            spent = self.spent(business)
            log.error("SPENDING LIMIT REACHED for business %s: $%.2f of $%.2f spent. No %s was made. The other"
                      " businesses keep working. Raise its entry in %s to continue.", business, spent, own, what,
                      LIMITS_VARIABLE)
            raise ModelError(f"the spending limit of ${own:.2f} for this business is reached (${spent:.2f} spent)")

    def add(self, usd: float, what: str, business: str | None = None) -> None:
        """Count `usd` on the overall total and, when the business is known,
        on its own total only. The two are written together or not at all
        (State.set_status), so they cannot disagree after a crash."""
        notes = self.state.status()
        total = float(notes.get("spent_usd") or 0.0) + usd
        changed: dict[str, Any] = {"spent_usd": total}
        if business is not None:
            per = {key: float((entry or {}).get("spent") or 0.0)
                   for key, entry in (notes.get("business_spend") or {}).items()}
            per[business] = per.get(business, 0.0) + usd
            changed["business_spend"] = self._entries(per)
        self.state.set_status(**changed)
        log.info("%s cost $%.4f. Total so far $%.2f of $%.2f.", what, usd, total, self.limit)


class BudgetedClient:
    """Wraps the real model client. Same `complete`, plus the cap.
    `for_business(key)` gives the same client tied to one business: its
    calls are checked against that business's limit and counted on its total."""

    def __init__(self, inner: Any, budget: Budget, models: dict[str, str] | None = None,
                 business: str | None = None):
        self._inner, self._budget, self._models, self._business = inner, budget, models or {}, business

    def for_business(self, key: str) -> "BudgetedClient":
        return BudgetedClient(self._inner, self._budget, self._models, key)

    def check_budget(self, what: str = "model call") -> None:
        """Raise ModelError when a call made now would be refused (the
        overall cap or this business's limit is reached). For work that
        costs something before the call itself, like fetching a picture."""
        self._budget.check(what, self._business)

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any],
                 images: list[tuple[str, bytes]] | None = None) -> ModelReply:
        budget, settings = self._budget, self._budget.settings
        self.check_budget()
        more = {"images": images} if images else {}  # only named when there are some
        pictures = len(images or ())
        try:
            answer = self._inner.complete(role=role, system=system, user=user, schema=schema, **more)
        except ModelError as err:
            # A refused or expired key ends up here: make it loud in the log.
            log.error("MODEL CALL FAILED (%s): %s", role, err)
            guesses = _guesses(err)
            if guesses:
                budget.add(guesses * self._guess(role, system, user, pictures),
                           f"failed model call ({role}), estimated for {guesses} request(s) that may have been billed",
                           self._business)
            raise
        usd = charge(settings, model=answer.model, role=role, input_tokens=answer.input_tokens,
                     output_tokens=answer.output_tokens, cached_tokens=answer.cached_tokens,
                     cache_write_tokens=getattr(answer, "cache_write_tokens", 0) or 0)
        # Tries that ran into the timeout before this answer came may have been billed too.
        late = int(getattr(answer, "timed_out_attempts", 0) or 0)
        what = f"model call ({role})"
        if late > 0:
            usd += late * self._guess(role, system, user, pictures)
            what += f", with an estimate for {late} earlier request(s) that timed out"
        budget.add(usd, what, self._business)
        return answer

    def _guess(self, role: str, system: str, user: str, pictures: int = 0) -> float:
        """USD for one request whose token counts are lost: the model
        answered but the answer was unusable (cut off, not JSON), or no
        answer came in time and the model may have run all the same. That
        request was probably billed, so a generous guess is charged: the cap
        must still hold."""
        size = (len(system) + len(user)) // 2 + pictures * GUESSED_IMAGE_TOKENS
        return charge(self._budget.settings, model=self._models.get(role, ""), role=role, input_tokens=size,
                      cache_write_tokens=size, output_tokens=GUESSED_OUTPUT_TOKENS)


def _guesses(err: ModelError) -> int:
    """How many requests of a failed call are charged a guess: every one
    that ran into the timeout (the client counts them on the error), and
    the one that was answered with something unusable (the client hangs
    what it reported on the error as `usage`). A client that only says "may
    have been billed", or says nothing so that the words decide, counts as one."""
    if NOT_BILLED in str(err):
        return 0
    timed_out = max(int(getattr(err, "timed_out_attempts", 0) or 0), 0)
    if getattr(err, "usage", None) is not None:
        return timed_out + 1
    return max(timed_out, 1) if _maybe_billed(err) else timed_out


def _maybe_billed(err: ModelError) -> bool:
    """May this failed call have cost money? The client says so on the error
    when it knows. When it says nothing, the words of the error decide, as
    before: only the listed ones mean "the request never reached a model"."""
    if NOT_BILLED in str(err):
        return False
    known = getattr(err, "maybe_billed", None)
    if known is not None:
        return bool(known)
    return not any(mark in str(err) for mark in NEVER_RAN)


class BudgetedSearcher:
    """Wraps the web search the Researcher may use. `for_business(key)`
    gives the same searcher tied to one business, like BudgetedClient."""

    def __init__(self, inner: Any, budget: Budget, business: str | None = None):
        self._inner, self._budget, self._business = inner, budget, business

    def for_business(self, key: str) -> "BudgetedSearcher":
        return BudgetedSearcher(self._inner, self._budget, key)

    def __getattr__(self, name: str) -> Any:
        # The brain reads `last_usage` (for its call log) and `available` from the searcher.
        return getattr(self._inner, name)

    def search(self, query: str) -> list[dict[str, str]]:
        budget, settings = self._budget, self._budget.settings
        budget.check("web search", self._business)
        try:
            return self._inner.search(query)
        finally:
            usage = getattr(self._inner, "last_usage", None) or {}
            model = str(usage.get("model") or "")
            usd = search_fee(settings) * max(1, int(usage.get("web_searches") or 0))  # at least one: never undercount
            for request in usage.get("requests") or ([usage] if usage else []):
                # Every try that timed out: the search may have run. Its tokens are not known, so guess
                # generously, also when a later try of the same request was answered.
                timed_out = int(request.get("timed_out_attempts") or 0) or (1 if request.get("maybe_billed") else 0)
                usd += timed_out * charge(settings, model=model, role="searcher",
                                          input_tokens=GUESSED_SEARCH_INPUT_TOKENS, output_tokens=GUESSED_OUTPUT_TOKENS)
                usd += charge(settings, model=model, role="searcher",  # what it reported; nothing when it failed
                              input_tokens=int(request.get("input_tokens") or 0),
                              output_tokens=int(request.get("output_tokens") or 0),
                              cached_tokens=int(request.get("cached_tokens") or 0),
                              cache_write_tokens=int(request.get("cache_write_tokens") or 0))
            budget.add(usd, "web search", self._business)
