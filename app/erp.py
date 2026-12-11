"""The ERP client contract from the brief, and a fake ERP to run against."""

import asyncio
import random
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Protocol


@dataclass(frozen=True)
class ErpOrder:
    order_id: str  # our identifier for the order: the proposal id
    vendor_id: str
    item_id: str
    quantity: int
    delivery_date: date


@dataclass(frozen=True)
class ErpReceipt:
    erp_reference: str  # the ERP's identifier for the created order


class ErpRejected(Exception):
    """The ERP received the order and refused it. `reason` explains why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ErpUnavailable(Exception):
    """A connection to the ERP could not be established."""


class ErpTimeout(Exception):
    """No response arrived within the client deadline."""


class ErpClient(Protocol):
    async def send_order(self, order: ErpOrder) -> ErpReceipt:
        """Send one order to the ERP."""
        ...


class Outcome(StrEnum):
    ACCEPT = "accept"
    REJECT = "reject"
    UNAVAILABLE = "unavailable"
    TIMEOUT_BEFORE_PROCESSING = "timeout_before_processing"  # the ERP never saw the order
    TIMEOUT_AFTER_PROCESSING = "timeout_after_processing"  # order created, the reply got lost


# The mix the running service uses, so the demo shows retries and rejections.
RANDOM_OUTCOME_WEIGHTS = {
    Outcome.ACCEPT: 80,
    Outcome.REJECT: 5,
    Outcome.UNAVAILABLE: 5,
    Outcome.TIMEOUT_BEFORE_PROCESSING: 5,
    Outcome.TIMEOUT_AFTER_PROCESSING: 5,
}


class FakeErpClient:
    """An in-memory ERP that can produce every outcome the contract allows.

    It remembers the orders it created. Sending an order_id it already has
    returns the original receipt instead of creating a duplicate: we assume
    the real ERP deduplicates on order_id too (ASSUMPTIONS.md, question 1).

    Tests pass a `script` of outcomes, one per call; once it runs out, every
    call is accepted. The running service sets `random_failures=True` and the
    worker updates `mode` from the demo page ("normal", "down", "reject_all").
    """

    def __init__(
        self,
        script: list[Outcome | Exception] | None = None,
        random_failures: bool = False,
        latency_seconds: float = 0.0,
    ) -> None:
        self.script = list(script or [])
        self.random_failures = random_failures
        self.latency_seconds = latency_seconds
        self.mode = "normal"
        self.random = random.Random(42)
        self.created_orders: dict[str, ErpReceipt] = {}  # what the ERP has stored
        self.received_order_ids: list[str] = []  # every call, for tests to inspect

    async def send_order(self, order: ErpOrder) -> ErpReceipt:
        self.received_order_ids.append(order.order_id)
        if self.latency_seconds:
            await asyncio.sleep(self.latency_seconds)

        outcome = self.next_outcome()
        if isinstance(outcome, Exception):
            raise outcome

        # These two fail before the order reaches the ERP, so nothing is stored.
        if outcome is Outcome.UNAVAILABLE:
            raise ErpUnavailable("fake ERP: connection refused")
        if outcome is Outcome.TIMEOUT_BEFORE_PROCESSING:
            raise ErpTimeout("fake ERP: no response")

        # The order reached the ERP. One it already has is answered from memory.
        if order.order_id not in self.created_orders:
            if outcome is Outcome.REJECT:
                raise ErpRejected("item is blocked for this vendor")
            reference = f"ERP-{len(self.created_orders) + 1:06d}"
            self.created_orders[order.order_id] = ErpReceipt(reference)

        if outcome is Outcome.TIMEOUT_AFTER_PROCESSING:
            raise ErpTimeout("fake ERP: order created but the response was lost")
        return self.created_orders[order.order_id]

    def next_outcome(self) -> Outcome | Exception:
        if self.script:
            return self.script.pop(0)
        if self.mode == "down":
            return Outcome.UNAVAILABLE
        if self.mode == "reject_all":
            return Outcome.REJECT
        if self.random_failures:
            outcomes = list(RANDOM_OUTCOME_WEIGHTS)
            weights = list(RANDOM_OUTCOME_WEIGHTS.values())
            return self.random.choices(outcomes, weights=weights)[0]
        return Outcome.ACCEPT
