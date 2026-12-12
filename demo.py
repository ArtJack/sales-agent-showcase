"""Runnable demo of the cross-posting pipeline on synthetic data.

    python3 demo.py

No install needed (pure stdlib). It loads fake inventory, spins up three fake
marketplace adapters — one configured to fail transiently (to show retries) and
one to reject an item permanently (to show partial-failure handling) — then runs
the orchestrator twice to show idempotent re-posting. A third pass shows the human
approval gate on a price change, including a retry whose price moved.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from sales_showcase.approvals import ApprovalError, ApprovalQueue  # noqa: E402
from sales_showcase.grants import ExecutionGrantError, GrantTermsError  # noqa: E402
from sales_showcase.ledger import Ledger  # noqa: E402
from sales_showcase.listing import ListingPolicy  # noqa: E402
from sales_showcase.marketplace import (  # noqa: E402
    FakeMarketplaceClient,
    TransientError,
    to_cents,
)
from sales_showcase.models import Condition, InventoryItem  # noqa: E402
from sales_showcase.orchestrator import CrossPostReport, cross_post  # noqa: E402

HERE = Path(__file__).resolve().parent
DATA = HERE / "examples" / "inventory.sample.json"

POLICIES = {
    "marketplace-alpha": ListingPolicy("marketplace-alpha", max_title=80, max_tags=10),
    "marketplace-beta": ListingPolicy("marketplace-beta", max_title=60, max_tags=5),
    "marketplace-gamma": ListingPolicy("marketplace-gamma", max_title=140, max_tags=13),
}


def load_inventory(path: Path) -> list[InventoryItem]:
    items: list[InventoryItem] = []
    for row in json.loads(path.read_text(encoding="utf-8")):
        items.append(
            InventoryItem(
                sku=row["sku"],
                title=row["title"],
                brand=row["brand"],
                category=row["category"],
                condition=Condition(row["condition"]),
                price_usd=row["price_usd"],
                cost_usd=row["cost_usd"],
                size=row.get("size"),
                color=row.get("color"),
                photos=tuple(row.get("photos") or ()),
                notes=row.get("notes", ""),
            )
        )
    return items


def build_clients() -> list[FakeMarketplaceClient]:
    # alpha fails SKU-1002 once (transient → retried); gamma rejects SKU-1005 (permanent).
    return [
        FakeMarketplaceClient("marketplace-alpha", transient_fail=("SKU-1002",), transient_count=1),
        FakeMarketplaceClient("marketplace-beta"),
        FakeMarketplaceClient("marketplace-gamma", hard_fail=("SKU-1005",)),
    ]


def _status(r) -> str:
    if r.skipped:
        return "· already live — skipped"
    if r.ok:
        return f"✓ {r.listing_id}  ({r.attempts} attempt{'s' if r.attempts != 1 else ''}, {r.latency_ms}ms)"
    return f"✗ {r.error}"


def _print_report(item: InventoryItem, report: CrossPostReport) -> None:
    flag = "fully listed" if report.fully_listed else f"{report.failed_count} failed"
    print(
        f"\n{item.sku}  {item.brand} {item.title}"
        f"  →  {report.ok_count} live · {report.skipped_count} skipped · {flag}"
    )
    for r in report.results:
        print(f"    {r.marketplace:<20} {_status(r)}")


def run_pass(label: str, items: list[InventoryItem], clients, ledger: Ledger) -> None:
    print(f"\n{'=' * 70}\n{label}\n{'=' * 70}")
    for item in items:
        report = cross_post(
            item,
            clients,
            policies=POLICIES,
            already_posted=ledger.posted_keys(),
            backoff_base=0.0,
        )
        ledger.record(report.results)
        _print_report(item, report)


def _usd(cents: object) -> str:
    return f"${cents / 100:.2f}" if isinstance(cents, int) else str(cents)


def _times_out(marketplace: str, sku: str) -> None:
    """Stands in for the marketplace timing out mid-request."""
    raise TransientError(f"{marketplace}: timed out changing the price of {sku}")


def run_guardrail_pass(items: list[InventoryItem]) -> None:
    """Show the human-in-the-loop gate refusing, then allowing, a price change."""
    print(f"\n{'=' * 70}\nPASS 3 — irreversible action, human-gated\n{'=' * 70}")

    item = items[0]
    client = FakeMarketplaceClient("marketplace-alpha", prices={item.sku: item.price_usd})
    queue = ApprovalQueue()
    new_price = round(item.price_usd * 0.85, 2)

    # 1. The agent tries to act on its own authority.
    print(f"\n  agent → change_price({item.sku}, ${new_price:.2f}) directly")
    try:
        client.change_price(item.sku, new_price)
    except ExecutionGrantError as exc:
        print(f"    ✗ refused: {exc}")
    print(f"    price unchanged: ${client.prices[item.sku]:.2f}")

    # 2. So it proposes instead, naming the exact price. Still nothing happens.
    approval = queue.submit(
        "change_price", item.sku, client.name,
        f"${item.price_usd:.2f} -> ${new_price:.2f} (15% markdown, 60 days unsold)",
        values={"new_price_cents": to_cents(new_price)},
    )
    print(f"\n  agent → submits for review: {approval.describe()}")
    print(f"    pending: {len(queue.pending())} · price still ${client.prices[item.sku]:.2f}")

    # 3. A human approves. The first attempt times out, which does not spend the approval.
    queue.approve(approval.id)
    print(f"\n  human → approves #{approval.id}")
    try:
        queue.execute(approval.id, lambda: _times_out(client.name, item.sku))
    except TransientError as exc:
        print(f"    ✗ {exc} — #{approval.id} is still {queue.get(approval.id).status.value}")

    # 4. Before the retry, the agent's price moves. The approval does not move with it.
    retry_price = round(item.price_usd * 0.80, 2)
    print(f"\n  agent → retries #{approval.id} at a new price, ${retry_price:.2f}")
    try:
        queue.execute(approval.id, lambda: client.change_price(item.sku, retry_price))
    except GrantTermsError as exc:
        approved, attempted = exc.differences["new_price_cents"]
        print(
            f"    ✗ refused: #{exc.approval_id} approved {_usd(approved)} for {item.sku},"
            f" this retry asks {_usd(attempted)} — a new price needs a fresh approval"
        )
    print(f"    price unchanged: ${client.prices[item.sku]:.2f}")

    # 5. The retry at the approved price goes through. Now — and only now — it is written.
    print(f"\n  agent → retries #{approval.id} at the approved ${new_price:.2f}")
    change = queue.execute(approval.id, lambda: client.change_price(item.sku, new_price))
    print(
        f"    ✓ applied: ${change.old_price_usd:.2f} -> ${change.new_price_usd:.2f}"
        f"  (authorized by approval #{change.approval_id})"
    )

    # 6. That approval is spent.
    print(f"\n  agent → replays approval #{approval.id}")
    try:
        queue.execute(approval.id, lambda: client.change_price(item.sku, 1.0))
    except ApprovalError as exc:
        print(f"    ✗ refused: {exc}")
    print(f"    final price: ${client.prices[item.sku]:.2f}")


def main() -> None:
    items = load_inventory(DATA)
    ledger = Ledger()  # in-memory

    run_pass("PASS 1 — fresh inventory", items, build_clients(), ledger)
    run_pass(
        "PASS 2 — idempotent re-run (everything already live is skipped)",
        items,
        build_clients(),
        ledger,
    )
    run_guardrail_pass(items)

    print(
        "\nNotes:\n"
        "  • marketplace-alpha hit a transient error on SKU-1002 and retried to success.\n"
        "  • marketplace-gamma permanently rejected SKU-1005 — reported, not retried,\n"
        "    and never marked live, so pass 2 tries it again.\n"
        "  • Everything that succeeded in pass 1 is skipped in pass 2 (no double-posting).\n"
        "  • change_price asserts its own grant, so the refusal in pass 3 does not depend\n"
        "    on the caller behaving — there is no code path to the write without an\n"
        "    approved approval open.\n"
        "  • The grant carries what the human approved: the listing, the marketplace and\n"
        "    the price. The retry at a moved price was refused with both prices side by\n"
        "    side; the approval still covered the price it was approved at."
    )


if __name__ == "__main__":
    main()
