"""An approval covers the exact values a person approved, not the action in general.

The case these tests pin down: a person approves a price change to $48, the first
attempt fails, and by the time the retry runs the proposed price has moved to $54.
The retry must not ride on the $48 approval. It is refused before anything is
written, the refusal shows both prices beside the listing, and the $54 needs an
approval of its own. The $48 approval stays actionable, at $48.
"""

import pytest

from sales_showcase.approvals import ApprovalError, ApprovalQueue, ApprovalStatus
from sales_showcase.grants import GrantTermsError
from sales_showcase.marketplace import FakeMarketplaceClient, to_cents

ALPHA = "marketplace-alpha"


def _approved_at(queue: ApprovalQueue, client: FakeMarketplaceClient, sku: str, price_usd: float):
    approval = queue.submit(
        "change_price",
        sku,
        client.name,
        f"-> ${price_usd:.2f}",
        values={"new_price_cents": to_cents(price_usd)},
    )
    queue.approve(approval.id)
    return approval


def _first_attempt_times_out(queue: ApprovalQueue, approval_id: int) -> None:
    def timed_out():
        raise TimeoutError("marketplace timed out")

    with pytest.raises(TimeoutError):
        queue.execute(approval_id, timed_out)
    assert queue.get(approval_id).status is ApprovalStatus.APPROVED


# ------------------------------------------------------------ a retry whose price moved


def test_a_retry_at_a_changed_price_is_refused_and_writes_nothing():
    client = FakeMarketplaceClient(ALPHA, prices={"SKU-1": 60.0})
    queue = ApprovalQueue()
    approval = _approved_at(queue, client, "SKU-1", 48.0)
    _first_attempt_times_out(queue, approval.id)

    with pytest.raises(GrantTermsError):
        queue.execute(approval.id, lambda: client.change_price("SKU-1", 54.0))

    assert client.prices["SKU-1"] == 60.0
    assert client.price_changes == []
    assert queue.get(approval.id).status is ApprovalStatus.APPROVED


def test_the_refusal_shows_both_prices_beside_the_listing():
    """Whoever reviews it sees what changed without opening the approval's history."""
    client = FakeMarketplaceClient(ALPHA, prices={"SKU-1": 60.0})
    queue = ApprovalQueue()
    approval = _approved_at(queue, client, "SKU-1", 48.0)

    with pytest.raises(GrantTermsError) as refused:
        queue.execute(approval.id, lambda: client.change_price("SKU-1", 54.0))

    assert refused.value.approval_id == approval.id
    assert refused.value.differences == {"new_price_cents": (4800, 5400)}
    message = str(refused.value)
    assert "SKU-1" in message
    assert ALPHA in message
    assert "new_price_cents approved 4800, attempted 5400" in message


def test_a_retry_at_the_approved_price_goes_through():
    client = FakeMarketplaceClient(ALPHA, prices={"SKU-1": 60.0})
    queue = ApprovalQueue()
    approval = _approved_at(queue, client, "SKU-1", 48.0)
    _first_attempt_times_out(queue, approval.id)

    change = queue.execute(approval.id, lambda: client.change_price("SKU-1", 48.0))

    assert client.prices["SKU-1"] == 48.0
    assert change.approval_id == approval.id
    assert queue.get(approval.id).status is ApprovalStatus.EXECUTED


# ------------------------------------------------- the listing is part of what was approved


def test_an_approval_for_one_listing_cannot_reprice_another():
    client = FakeMarketplaceClient(ALPHA, prices={"SKU-1": 60.0, "SKU-2": 60.0})
    queue = ApprovalQueue()
    approval = _approved_at(queue, client, "SKU-1", 48.0)

    with pytest.raises(GrantTermsError):
        queue.execute(approval.id, lambda: client.change_price("SKU-2", 48.0))

    assert client.prices == {"SKU-1": 60.0, "SKU-2": 60.0}


def test_an_approval_for_one_marketplace_cannot_reprice_another():
    alpha = FakeMarketplaceClient(ALPHA, prices={"SKU-1": 60.0})
    beta = FakeMarketplaceClient("marketplace-beta", prices={"SKU-1": 60.0})
    queue = ApprovalQueue()
    approval = _approved_at(queue, alpha, "SKU-1", 48.0)

    with pytest.raises(GrantTermsError):
        queue.execute(approval.id, lambda: beta.change_price("SKU-1", 48.0))

    assert beta.prices["SKU-1"] == 60.0


def test_an_approval_that_names_no_price_authorizes_no_price():
    """Fail closed: a value the person never saw was never approved."""
    client = FakeMarketplaceClient(ALPHA, prices={"SKU-1": 60.0})
    queue = ApprovalQueue()
    approval = queue.submit("change_price", "SKU-1", ALPHA, "markdown, price to follow")
    queue.approve(approval.id)

    with pytest.raises(GrantTermsError):
        queue.execute(approval.id, lambda: client.change_price("SKU-1", 48.0))

    assert client.prices["SKU-1"] == 60.0


# ------------------------------------------------ approved values do not move afterwards


def test_editing_the_proposal_after_submitting_does_not_change_the_approval():
    queue = ApprovalQueue()
    proposal = {"new_price_cents": 4800}
    approval = queue.submit("change_price", "SKU-1", ALPHA, "", values=proposal)

    proposal["new_price_cents"] = 5400

    assert approval.values["new_price_cents"] == 4800


def test_approved_values_are_read_only():
    queue = ApprovalQueue()
    approval = queue.submit("change_price", "SKU-1", ALPHA, "", values={"new_price_cents": 4800})

    with pytest.raises(TypeError):
        approval.values["new_price_cents"] = 5400  # type: ignore[index]

    assert approval.values["new_price_cents"] == 4800


def test_values_cannot_restate_the_listing():
    """The listing is the approval's own sku and marketplace, never a value beside them."""
    queue = ApprovalQueue()
    with pytest.raises(ApprovalError):
        queue.submit("change_price", "SKU-1", ALPHA, "", values={"sku": "SKU-2"})
