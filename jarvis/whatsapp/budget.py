"""A hard spending cap on model calls, enforced by Jarvis itself.

Every model call's cost is worked out from its token counts and added to a
running total kept in the data file, so a restart does not reset it. At the
limit no further call is made: the message is still stored, the brain
records a `model_error` for the owner's page, and the log says why.

The prices are per million tokens, in US dollars, read from Anthropic's
price page on 2026-12-23. Update them here when they change. The sum is an
estimate on the safe side (uncached input is charged at the cache-write
price); the Anthropic console has the real bill.
"""

from __future__ import annotations

import logging
from typing import Any

from jarvis.types import ModelError, ModelReply
from jarvis.whatsapp.state import State

log = logging.getLogger("jarvis.whatsapp")

# model id starts with -> (plain input, cache read, output), USD per million tokens.
# Tokens written to the cache are charged at twice the input price: that is
# the dearest cache there is (kept for an hour), so the cap never undercounts.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.01, 0.50),
    "claude-sonnet-5": (2.00, 0.10, 10.0),
    "claude-opus-5": (4.0, 0.20, 20.0),
}
UNKNOWN_MODEL = (12.50, 0.25, 50.0)  # a model not listed is charged like the dearest, never like a free one
SEARCH_USD = 0.01  # one web search
GUESSED_OUTPUT_TOKENS = 8000
NOT_BILLED = "spending limit"
# Texts of errors where the request never reached a model, so nothing was billed.
NEVER_RAN = ("API key was refused", "rate limit", "rejected the request", "API error", "connection to the API",
             "could not call the API", "has no model for role", "no more replies")


def cost_usd(model: str, input_tokens: int, output_tokens: int, cached_tokens: int = 0, cache_write_tokens: int = 0) -> float:
    """`input_tokens` is the whole prompt, of which `cached_tokens` were
    read from the cache and `cache_write_tokens` were written to it."""
    plain_price, cached_price, out_price = next(
        (p for name, p in PRICES.items() if (model or "").startswith(name)), UNKNOWN_MODEL)
    plain = max(0, input_tokens - cached_tokens - cache_write_tokens)
    return (plain * plain_price + cache_write_tokens * 2 * plain_price + cached_tokens * cached_price
            + output_tokens * out_price) / 1_000_000


class Budget:
    def __init__(self, state: State, limit_usd: float):
        self.state, self.limit = state, float(limit_usd)
        state.set_status(spend_limit_usd=self.limit, spent_usd=self.spent())

    def spent(self) -> float:
        return float(self.state.status().get("spent_usd") or 0.0)

    def check(self, what: str) -> None:
        spent = self.spent()
        if spent >= self.limit:
            log.error("SPENDING LIMIT REACHED: $%.2f of $%.2f spent. No %s was made. Raise JARVIS_SPEND_LIMIT_USD"
                      " to continue.", spent, self.limit, what)
            raise ModelError(f"the spending limit of ${self.limit:.2f} is reached (${spent:.2f} spent)")

    def add(self, usd: float, what: str) -> None:
        total = self.spent() + usd
        self.state.set_status(spent_usd=total)
        log.info("%s cost $%.4f. Total so far $%.2f of $%.2f.", what, usd, total, self.limit)


class BudgetedClient:
    """Wraps the real model client. Same `complete`, plus the cap."""

    def __init__(self, inner: Any, budget: Budget, models: dict[str, str] | None = None):
        self._inner, self._budget, self._models = inner, budget, models or {}

    def complete(self, *, role: str, system: str, user: str, schema: dict[str, Any]) -> ModelReply:
        self._budget.check("model call")
        try:
            answer = self._inner.complete(role=role, system=system, user=user, schema=schema)
        except ModelError as err:
            # A refused or expired key ends up here: make it loud in the log.
            log.error("MODEL CALL FAILED (%s): %s", role, err)
            if NOT_BILLED not in str(err) and not any(mark in str(err) for mark in NEVER_RAN):
                # The model answered but the answer was unusable (cut off,
                # not JSON). That call was billed, and its token counts are
                # lost, so charge a generous guess: the cap must still hold.
                size = (len(system) + len(user)) // 2
                guess = cost_usd(self._models.get(role, ""), size, GUESSED_OUTPUT_TOKENS, cache_write_tokens=size)
                self._budget.add(guess, f"failed model call ({role}), estimated")
            raise
        self._budget.add(cost_usd(answer.model, answer.input_tokens, answer.output_tokens, answer.cached_tokens,
                                  getattr(answer, "cache_write_tokens", 0) or 0),
                         f"model call ({role})")
        return answer


class BudgetedSearcher:
    """Wraps the web search the Researcher may use."""

    def __init__(self, inner: Any, budget: Budget):
        self._inner, self._budget = inner, budget

    def __getattr__(self, name: str) -> Any:
        # The brain reads `last_usage` (for its call log) and `available` from the searcher.
        return getattr(self._inner, name)

    def search(self, query: str) -> list[dict[str, str]]:
        self._budget.check("web search")
        try:
            return self._inner.search(query)
        finally:
            usage = getattr(self._inner, "last_usage", None) or {}
            fee = SEARCH_USD * max(1, int(usage.get("web_searches") or 0))  # at least one: never undercount
            self._budget.add(fee + cost_usd(str(usage.get("model") or ""), int(usage.get("input_tokens") or 0),
                                            int(usage.get("output_tokens") or 0),
                                            int(usage.get("cached_tokens") or 0)) if usage else fee,
                             "web search")
