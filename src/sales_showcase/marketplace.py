"""Marketplace adapter interface + a fake adapter for the demo and tests.

In the production system, each marketplace gets a real adapter. Those adapters
are proprietary client work and stay private. Every adapter implements the same
tiny `MarketplaceClient` protocol, so the orchestrator never knows or cares which
marketplace it is talking to.

`FakeMarketplaceClient` is the *only* adapter in this public repo. It performs no
network I/O and holds no credentials — it just simulates success, transient
failure (to exercise retries), and permanent rejection (to exercise
partial-failure reporting).

Note the asymmetry between the two adapter methods, which is the whole point of
:mod:`sales_showcase.grants`: `publish` creates something new and is safe to retry,
so the orchestrator calls it freely. `change_price` mutates a listing a buyer may
already be looking at, so it opens by asserting an execution grant for the listing
and the price it is about to write, and refuses to run without one — regardless of
who called it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .grants import assert_execution_grant
from .models import Listing


class TransientError(Exception):
    """A retriable failure (rate limit, timeout, 5xx)."""


class PermanentError(Exception):
    """A non-retriable failure (validation/policy rejection)."""


def to_cents(usd: float) -> int:
    """A dollar amount in whole cents, so an approved price is compared exactly."""
    return round(usd * 100)


@dataclass(frozen=True)
class PriceChange:
    """An applied price change, tagged with the approval that authorized it."""

    sku: str
    marketplace: str
    old_price_usd: float | None
    new_price_usd: float
    approval_id: int


@runtime_checkable
class MarketplaceClient(Protocol):
    name: str

    def publish(self, listing: Listing) -> str:
        """Publish a listing and return the marketplace's listing id.

        Raises TransientError for retriable problems and PermanentError for
        non-retriable ones. The orchestrator owns the retry policy.
        """
        ...

    def change_price(self, sku: str, new_price_usd: float) -> PriceChange:
        """Change the price of a live listing. Gated — see `grants`.

        Implementations must call `assert_execution_grant("change_price", ...)`
        with the sku, the marketplace and the price in cents they are about to
        write, before mutating anything, so the refusal lives in the adapter rather
        than in whoever happened to call it.
        """
        ...


class FakeMarketplaceClient:
    """A stub adapter. No network, no auth — a stand-in for a real integration."""

    def __init__(
        self,
        name: str,
        *,
        transient_fail: tuple[str, ...] = (),
        transient_count: int = 1,
        hard_fail: tuple[str, ...] = (),
        prices: dict[str, float] | None = None,
    ) -> None:
        self.name = name
        # sku -> remaining number of transient failures before it succeeds
        self._transient: dict[str, int] = dict.fromkeys(transient_fail, transient_count)
        self._hard: set[str] = set(hard_fail)
        # Live prices, and an audit trail of every change this adapter applied.
        self.prices: dict[str, float] = dict(prices or {})
        self.price_changes: list[PriceChange] = []

    def publish(self, listing: Listing) -> str:
        sku = listing.sku
        if sku in self._hard:
            raise PermanentError(
                f"{self.name}: rejected {sku} (failed listing validation)"
            )
        remaining = self._transient.get(sku, 0)
        if remaining > 0:
            self._transient[sku] = remaining - 1
            raise TransientError(f"{self.name}: temporary error publishing {sku}")
        digest = hashlib.sha1(f"{self.name}:{sku}".encode()).hexdigest()[:10]
        return f"{self.name}-{digest}"

    def change_price(self, sku: str, new_price_usd: float) -> PriceChange:
        """Irreversible: repriced a listing buyers can already see.

        The first line is the gate. Called from anywhere without an approved
        approval open — a stray script, a retry loop, an agent that reasoned its
        way here — this raises before `self.prices` is touched. So does a call
        under an approval for another listing, another marketplace or another
        price.
        """
        approval_id = assert_execution_grant(
            "change_price",
            sku=sku,
            marketplace=self.name,
            new_price_cents=to_cents(new_price_usd),
        )
        change = PriceChange(
            sku=sku,
            marketplace=self.name,
            old_price_usd=self.prices.get(sku),
            new_price_usd=new_price_usd,
            approval_id=approval_id,
        )
        self.prices[sku] = new_price_usd
        self.price_changes.append(change)
        return change
