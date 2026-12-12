"""Human-in-the-loop approval queue, and the executor that honours it.

This is the other half of :mod:`sales_showcase.grants`. The gate refuses anything
without a grant; this is the only thing that hands one out, and it does so only
for an approval a human has actually approved.

The flow is deliberately boring:

1. The agent decides a price should change and calls :meth:`ApprovalQueue.submit`
   with the exact values it wants to write. Nothing has happened yet — a row
   exists saying it *wants* to.
2. A human reviews the queue and calls :meth:`approve` or :meth:`reject`.
3. :meth:`execute` re-checks the status, opens a grant scoped to that one
   approval and its terms (the listing, the marketplace and the approved values),
   and runs the action. The adapter's own
   :func:`~sales_showcase.grants.assert_execution_grant` then finds a grant whose
   terms match the write it is about to make, and lets it through.

Every state change is refused rather than assumed: executing something still
pending raises, executing something rejected raises, and executing the same
approval twice raises — an approval is authority to act *once*, and only on the
values a human saw. A different value is a different proposal and needs its own
approval.

In production this queue is a database table with an audit trail, reviewed from a
terminal dashboard. The mechanism is the one shown here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any

from .grants import execution_grant

#: Terms every approval carries itself; its ``values`` cannot restate them.
LISTING_TERMS = frozenset({"sku", "marketplace"})


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTED = "executed"


class ApprovalError(RuntimeError):
    """Raised when an approval is missing, or not in a state that permits acting."""


@dataclass
class Approval:
    """A proposed irreversible action, awaiting a human decision.

    ``values`` are the exact values the action will write — for a price change,
    ``{"new_price_cents": 5780}``. They are what the human approves, and they are a
    read-only snapshot taken at submission: editing the agent's proposal afterwards
    changes nothing here.
    """

    id: int
    action: str
    sku: str
    marketplace: str
    detail: str
    values: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))
    status: ApprovalStatus = ApprovalStatus.PENDING

    def terms(self) -> Mapping[str, object]:
        """What this approval authorizes: its listing, its marketplace and its values."""
        return MappingProxyType({"sku": self.sku, "marketplace": self.marketplace, **self.values})

    def describe(self) -> str:
        return f"#{self.id} {self.action} {self.sku} @ {self.marketplace} — {self.detail}"


@dataclass
class ApprovalQueue:
    """An in-memory approval queue. Production persists the same shape in SQL."""

    _rows: dict[int, Approval] = field(default_factory=dict)
    _next_id: int = 1

    # ------------------------------------------------------------------ propose

    def submit(
        self,
        action: str,
        sku: str,
        marketplace: str,
        detail: str,
        *,
        values: Mapping[str, object] | None = None,
    ) -> Approval:
        """Record that the agent wants to perform ``action`` with ``values``. Grants nothing."""
        snapshot = dict(values or {})
        restated = sorted(LISTING_TERMS & snapshot.keys())
        if restated:
            raise ApprovalError(
                f"values cannot restate the listing ({', '.join(restated)}); "
                "it is the approval's own sku and marketplace"
            )
        approval = Approval(
            id=self._next_id,
            action=action,
            sku=sku,
            marketplace=marketplace,
            detail=detail,
            values=MappingProxyType(snapshot),
        )
        self._rows[approval.id] = approval
        self._next_id += 1
        return approval

    # ------------------------------------------------------------------- review

    def get(self, approval_id: int) -> Approval:
        try:
            return self._rows[approval_id]
        except KeyError:
            raise ApprovalError(f"no approval #{approval_id}") from None

    def pending(self) -> list[Approval]:
        return [r for r in self._rows.values() if r.status is ApprovalStatus.PENDING]

    def approve(self, approval_id: int) -> Approval:
        approval = self.get(approval_id)
        if approval.status is not ApprovalStatus.PENDING:
            raise ApprovalError(
                f"approval #{approval_id} is {approval.status.value}, not pending"
            )
        approval.status = ApprovalStatus.APPROVED
        return approval

    def reject(self, approval_id: int) -> Approval:
        approval = self.get(approval_id)
        if approval.status is not ApprovalStatus.PENDING:
            raise ApprovalError(
                f"approval #{approval_id} is {approval.status.value}, not pending"
            )
        approval.status = ApprovalStatus.REJECTED
        return approval

    # ------------------------------------------------------------------ execute

    def execute(self, approval_id: int, action_fn: Callable[[], Any]) -> Any:
        """Run ``action_fn`` under a grant scoped to this approval.

        Refuses anything not sitting in APPROVED — pending, rejected, and
        already-executed all raise. The grant covers exactly this approval's
        action name and terms, and is released when the block exits, including on
        failure.
        """
        approval = self.get(approval_id)
        if approval.status is not ApprovalStatus.APPROVED:
            raise ApprovalError(
                f"approval #{approval_id} is {approval.status.value}; "
                "only an approved approval may be executed"
            )
        with execution_grant(approval.action, approval.id, approval.terms()):
            result = action_fn()
        # Marked only after the action returned. A failed execution leaves the
        # approval APPROVED so a human can decide whether to retry it — on the
        # same terms: a retry that would write a different value is refused by
        # the adapter and needs an approval of its own.
        approval.status = ApprovalStatus.EXECUTED
        return result
