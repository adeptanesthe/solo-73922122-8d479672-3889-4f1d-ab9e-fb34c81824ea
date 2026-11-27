from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.allocation import (
    AllocationCustomer,
    AllocationError,
    AllocationLimitError,
    CustomerNotFoundError,
    NotShortAssignmentError,
    StaleAllocationVersionError,
    TicketLimitError,
    create_allocation,
    draw_order_digest,
    draw_units,
    issue_ticket,
    set_assigned_lots,
    summarize,
)
from app.domain import Leg

NOW = datetime(2026, 11, 27, 9, 30, tzinfo=UTC)


def short_leg(
    contracts: int = 5,
    option_type: str = "call",
    strike_cents: int = 4800,
) -> Leg:
    return Leg(
        leg_id="S1",
        kind="short_assignment",
        option_type=option_type,
        strike_cents=strike_cents,
        contracts=contracts,
        batch=1,
    )


def customers(*pairs: tuple[str, int]) -> tuple[AllocationCustomer, ...]:
    return tuple(
        AllocationCustomer(customer_id=customer_id, short_lots=lots)
        for customer_id, lots in pairs
    )


def base(contracts: int = 5):
    return create_allocation(
        short_leg(contracts=contracts),
        20261127,
        customers(("A", 3), ("B", 2)),
    )


def per_customer(allocation) -> dict[str, tuple[int, int]]:
    summary = summarize(allocation)
    return {
        item.customer_id: (item.ticketed_lots, item.pending_lots)
        for item in summary.customers
    }


def test_draw_order_is_reproducible_and_has_one_unit_per_lot():
    first = base()
    second = create_allocation(
        short_leg(),
        20261127,
        customers(("B", 2), ("A", 3)),  # different input order
    )
    units = draw_units(first)
    assert len(units) == 5
    assert [unit.position for unit in units] == [1, 2, 3, 4, 5]
    assert {(unit.customer_id, unit.lot_no) for unit in units} == {
        ("A", 1),
        ("A", 2),
        ("A", 3),
        ("B", 1),
        ("B", 2),
    }
    assert draw_units(second) == units
    assert draw_order_digest(draw_units(first)) == draw_order_digest(
        draw_units(second)
    )
    # Pinned cross-run order: changing the hash or sorting would change this.
    assert [
        (unit.customer_id, unit.lot_no) for unit in units
    ] == [("A", 3), ("B", 2), ("B", 1), ("A", 2), ("A", 1)]
    assert (
        draw_order_digest(units)
        == "b86d3d74c25467045e003b1d2f78e3e6e1673790f3addecae99de5bd2ce1709a"
    )


def test_different_seed_changes_the_order():
    a = base()
    b = create_allocation(
        short_leg(), 99, customers(("A", 3), ("B", 2))
    )
    assert draw_units(a) != draw_units(b)


def test_pending_lots_follow_draw_order_and_respect_customer_caps():
    allocation = base()
    allocation = set_assigned_lots(allocation, 3)
    order = draw_units(allocation)
    counts = {"A": 0, "B": 0}
    for unit in order[:3]:
        counts[unit.customer_id] += 1
    assert per_customer(allocation) == {
        customer_id: (0, counts[customer_id])
        for customer_id in ("A", "B")
    }
    assert sum(lots for _, lots in per_customer(allocation).values()) == 3


def test_assigned_count_is_capped_by_contracts_and_total_lots():
    allocation = base(contracts=2)
    assert allocation.max_assigned_lots == 2
    with pytest.raises(AllocationLimitError):
        set_assigned_lots(allocation, 3)

    plenty = base(contracts=100)
    assert plenty.max_assigned_lots == 5
    with pytest.raises(AllocationLimitError):
        set_assigned_lots(plenty, 6)


def test_invalid_correction_leaves_the_snapshot_untouched():
    allocation = base()
    before = summarize(allocation)
    with pytest.raises(AllocationLimitError):
        set_assigned_lots(allocation, 6)
    after = summarize(allocation)
    assert after == before
    assert allocation.version == 1


def test_ticketed_lots_count_towards_the_assigned_floor():
    allocation = set_assigned_lots(base(), 3)
    pending = per_customer(allocation)
    customer_id = next(item for item in pending if pending[item][1] > 0)
    allocation = issue_ticket(
        allocation, customer_id, 1, allocation.version, NOW
    )
    assert allocation.ticketed_lots == 1
    with pytest.raises(AllocationLimitError):
        set_assigned_lots(allocation, 0)
    lowered = set_assigned_lots(allocation, 1)
    assert lowered.assigned_lots == 1
    assert lowered.ticketed_lots == 1
    assert per_customer(lowered) == {
        customer_id: (1, 0),
        next(item for item in ("A", "B") if item != customer_id): (0, 0),
    }


def test_correction_refills_remaining_quota_around_existing_tickets():
    allocation = set_assigned_lots(base(), 4)
    # Issue to whichever customer the draw gave at least one pending lot.
    pending = {
        item.customer_id: item.pending_lots
        for item in summarize(allocation).customers
    }
    customer_id = next(
        item for item in pending if pending[item] > 0
    )
    allocation = issue_ticket(
        allocation, customer_id, 1, allocation.version, NOW
    )
    before = summarize(allocation)
    corrected = set_assigned_lots(allocation, 5)
    after = summarize(corrected)

    # The issued lot still counts, the extra quota is filled from the draw
    # order among lots that have not been ticketed.
    assert after.ticket_counts[customer_id] == 1
    assert after.ticket_counts == before.ticket_counts
    assert sum(item.pending_lots for item in after.customers) == (
        corrected.assigned_lots - corrected.ticketed_lots
    )


def test_ticket_requires_current_version_and_pending_lots():
    allocation = set_assigned_lots(base(), 3)
    with pytest.raises(StaleAllocationVersionError):
        issue_ticket(allocation, "A", 1, allocation.version + 1, NOW)

    issued = issue_ticket(allocation, "A", 1, allocation.version, NOW)
    # Issuing a ticket bumps the version, so replaying the old query is stale.
    with pytest.raises(StaleAllocationVersionError):
        issue_ticket(issued, "A", 1, allocation.version, NOW)
    with pytest.raises(StaleAllocationVersionError):
        issue_ticket(issued, "A", 1, issued.version + 1, NOW)

    with pytest.raises(CustomerNotFoundError):
        issue_ticket(issued, "missing", 1, issued.version, NOW)
    with pytest.raises(TicketLimitError):
        issue_ticket(issued, "A", 0, issued.version, NOW)

    pending = per_customer(issued)
    with pytest.raises(TicketLimitError):
        issue_ticket(
            issued,
            "A",
            pending["A"][1] + 1,
            issued.version,
            NOW,
        )


def test_ticket_cannot_exceed_the_customer_short_lots():
    allocation = set_assigned_lots(base(), 5)
    pending = per_customer(allocation)
    issued = issue_ticket(
        allocation, "B", pending["B"][1], allocation.version, NOW
    )
    with pytest.raises(TicketLimitError):
        issue_ticket(issued, "B", 1, issued.version, NOW)


def test_ticket_carries_strike_and_signed_cash_and_shares():
    call = set_assigned_lots(base(), 2)
    call = issue_ticket(call, "A", 1, call.version, NOW)
    ticket = call.tickets[0]
    assert ticket.strike_cents == 4800
    assert ticket.option_type == "call"
    assert ticket.cash_delta_cents == 4800 * 100
    assert ticket.shares_delta == -100

    put = create_allocation(
        short_leg(option_type="put", strike_cents=4700),
        20261127,
        customers(("A", 2)),
    )
    put = set_assigned_lots(put, 1)
    put = issue_ticket(put, "A", 1, put.version, NOW)
    ticket = put.tickets[0]
    assert ticket.cash_delta_cents == -4700 * 100
    assert ticket.shares_delta == 100


def test_allocation_inputs_are_validated():
    with pytest.raises(NotShortAssignmentError):
        create_allocation(
            Leg("L1", "long", "call", 100, 2, 1),
            1,
            customers(("A", 1)),
        )
    with pytest.raises(AllocationError):
        create_allocation(short_leg(), 1, customers(("A", 0)))
    with pytest.raises(AllocationError):
        create_allocation(short_leg(), 1, customers(("A", 1), ("A", 1)))
    with pytest.raises(AllocationError):
        create_allocation(short_leg(), 1, customers(("A", 600), ("B", 401)))
    with pytest.raises(AllocationError):
        create_allocation(short_leg(), -1, customers(("A", 1)))


def test_one_thousand_lots_stay_manageable():
    allocation = create_allocation(
        short_leg(contracts=1000),
        7,
        customers(*[(f"C{index}", 1) for index in range(1000)]),
    )
    assert len(draw_units(allocation)) == 1000
    allocation = set_assigned_lots(allocation, 1000)
    summary = summarize(allocation)
    assert sum(item.pending_lots for item in summary.customers) == 1000
