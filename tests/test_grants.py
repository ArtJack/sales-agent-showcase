"""Tests for the human-in-the-loop gate on irreversible actions.

The claim being tested is narrow and worth stating plainly: a gated adapter
method cannot be made to run by calling it from somewhere else. The only path
that works goes through an approval a human approved.
"""

import pytest

from sales_showcase.approvals import ApprovalError, ApprovalQueue, ApprovalStatus
from sales_showcase.grants import (
    ExecutionGrantError,
    assert_execution_grant,
    current_grant,
    execution_grant,
)
from sales_showcase.marketplace import FakeMarketplaceClient


def _client() -> FakeMarketplaceClient:
    return FakeMarketplaceClient("marketplace-alpha", prices={"SKU-1": 120.0})


def _terms(sku: str, new_price_cents: int) -> dict[str, object]:
    """What an approval to reprice ``sku`` on marketplace-alpha authorizes."""
    return {"sku": sku, "marketplace": "marketplace-alpha", "new_price_cents": new_price_cents}


# --------------------------------------------------------------- the gate itself


def test_direct_call_without_grant_is_refused():
    client = _client()
    with pytest.raises(ExecutionGrantError):
        client.change_price("SKU-1", 99.0)


def test_refused_call_changes_nothing():
    """The gate is asserted before any mutation, not after."""
    client = _client()
    with pytest.raises(ExecutionGrantError):
        client.change_price("SKU-1", 99.0)
    assert client.prices["SKU-1"] == 120.0
    assert client.price_changes == []


def test_grant_for_a_different_action_does_not_authorize_this_one():
    """One approval cannot be reused to smuggle through another operation."""
    client = _client()
    with execution_grant("send_offer", 7):
        with pytest.raises(ExecutionGrantError):
            client.change_price("SKU-1", 99.0)


def test_grant_is_released_after_the_block():
    client = _client()
    with execution_grant("change_price", 1, _terms("SKU-1", 9900)):
        client.change_price("SKU-1", 99.0)
    assert current_grant() is None
    with pytest.raises(ExecutionGrantError):
        client.change_price("SKU-1", 80.0)


def test_grant_is_released_even_when_the_action_raises():
    with pytest.raises(ZeroDivisionError):
        with execution_grant("change_price", 1):
            1 / 0
    assert current_grant() is None


def test_nested_grant_restores_the_outer_one():
    with execution_grant("change_price", 1):
        with execution_grant("send_offer", 2):
            assert current_grant() == ("send_offer", 2)
        assert current_grant() == ("change_price", 1)


def test_assert_returns_the_approving_approval_id():
    with execution_grant("change_price", 42):
        assert assert_execution_grant("change_price") == 42


# ------------------------------------------------------------- the approval flow


def test_approved_approval_lets_the_action_through():
    client = _client()
    queue = ApprovalQueue()
    approval = queue.submit(
        "change_price", "SKU-1", client.name, "120.00 -> 99.00",
        values={"new_price_cents": 9900},
    )
    queue.approve(approval.id)

    change = queue.execute(approval.id, lambda: client.change_price("SKU-1", 99.0))

    assert client.prices["SKU-1"] == 99.0
    assert change.old_price_usd == 120.0
    assert change.approval_id == approval.id  # the write is attributable
    assert queue.get(approval.id).status is ApprovalStatus.EXECUTED


def test_pending_approval_cannot_be_executed():
    client = _client()
    queue = ApprovalQueue()
    approval = queue.submit("change_price", "SKU-1", client.name, "120.00 -> 99.00")

    with pytest.raises(ApprovalError):
        queue.execute(approval.id, lambda: client.change_price("SKU-1", 99.0))
    assert client.prices["SKU-1"] == 120.0


def test_rejected_approval_cannot_be_executed():
    client = _client()
    queue = ApprovalQueue()
    approval = queue.submit("change_price", "SKU-1", client.name, "120.00 -> 99.00")
    queue.reject(approval.id)

    with pytest.raises(ApprovalError):
        queue.execute(approval.id, lambda: client.change_price("SKU-1", 99.0))
    assert client.prices["SKU-1"] == 120.0


def test_an_approval_authorizes_exactly_one_execution():
    client = _client()
    queue = ApprovalQueue()
    approval = queue.submit(
        "change_price", "SKU-1", client.name, "120.00 -> 99.00",
        values={"new_price_cents": 9900},
    )
    queue.approve(approval.id)
    queue.execute(approval.id, lambda: client.change_price("SKU-1", 99.0))

    with pytest.raises(ApprovalError):
        queue.execute(approval.id, lambda: client.change_price("SKU-1", 80.0))
    assert client.prices["SKU-1"] == 99.0
    assert len(client.price_changes) == 1


def test_failed_execution_leaves_the_approval_actionable():
    """A crash mid-action must not silently consume the human's decision."""
    queue = ApprovalQueue()
    approval = queue.submit("change_price", "SKU-1", "marketplace-alpha", "n/a")
    queue.approve(approval.id)

    def boom():
        raise RuntimeError("marketplace timed out")

    with pytest.raises(RuntimeError):
        queue.execute(approval.id, boom)
    assert queue.get(approval.id).status is ApprovalStatus.APPROVED


def test_submitting_grants_nothing_on_its_own():
    """Proposing an action must not be enough to perform it."""
    client = _client()
    queue = ApprovalQueue()
    queue.submit("change_price", "SKU-1", client.name, "120.00 -> 99.00")

    with pytest.raises(ExecutionGrantError):
        client.change_price("SKU-1", 99.0)


def test_pending_lists_only_undecided_approvals():
    queue = ApprovalQueue()
    a = queue.submit("change_price", "SKU-1", "marketplace-alpha", "")
    b = queue.submit("change_price", "SKU-2", "marketplace-beta", "")
    queue.submit("change_price", "SKU-3", "marketplace-gamma", "")
    queue.approve(a.id)
    queue.reject(b.id)

    assert [r.sku for r in queue.pending()] == ["SKU-3"]


def test_deciding_twice_is_refused():
    queue = ApprovalQueue()
    approval = queue.submit("change_price", "SKU-1", "marketplace-alpha", "")
    queue.approve(approval.id)
    with pytest.raises(ApprovalError):
        queue.reject(approval.id)


def test_unknown_approval_id_is_refused():
    queue = ApprovalQueue()
    with pytest.raises(ApprovalError):
        queue.get(999)
