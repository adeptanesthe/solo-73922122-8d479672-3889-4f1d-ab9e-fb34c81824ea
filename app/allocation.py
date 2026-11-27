"""Pure offline allocation logic for a short-assignment tier.

A clearing clerk allocates a short-assignment tier to customers without any
network access to the counter.  For one tier the clerk records:

* each customer's expiring short lots (at most 1,000 in total);
* a seed that fixes a reproducible, lot-by-lot draw order.

The counter then reports a cumulative number of assigned lots.  Lots already
covered by an issued settlement instruction count towards that number; the
remaining quota is filled from the not-yet-issued lots in the fixed draw
order.  A ticket can only be issued for lots that are currently waiting to be
issued, and a ticket request must name the allocation version it was based on
so that a concurrent correction or ticket cannot silently invalidate it.

The module is dependency-free apart from :mod:`app.domain`, so the rules can
be tested without FastAPI.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from .domain import (
    SHORT_ASSIGNMENT,
    Leg,
    short_assignment_cash_delta,
    short_assignment_shares_delta,
)

MAX_ALLOCATION_CUSTOMERS = 1000
MAX_ALLOCATION_LOTS = 1000


class AllocationError(ValueError):
    """Base class for allocation rule violations."""


class NotShortAssignmentError(AllocationError):
    """The leg is not a short-assignment tier."""


class AllocationAlreadyExistsError(AllocationError):
    """An allocation is already configured for the leg."""


class AllocationLimitError(AllocationError):
    """The cumulative assigned count is outside its allowed range."""


class CustomerNotFoundError(AllocationError):
    """A ticket names a customer that is not in the allocation."""


class StaleAllocationVersionError(AllocationError):
    """The request was based on an outdated allocation snapshot."""


class TicketLimitError(AllocationError):
    """The requested ticket exceeds the customer's pending lots."""


@dataclass(frozen=True)
class AllocationCustomer:
    customer_id: str
    short_lots: int


@dataclass(frozen=True)
class DrawUnit:
    """One drawable lot in the fixed per-lot lottery order."""

    position: int
    customer_id: str
    lot_no: int


@dataclass(frozen=True)
class Ticket:
    """An issued settlement instruction for one customer."""

    ticket_id: str
    seq: int
    issued_at: datetime
    customer_id: str
    lots: int
    leg_id: str
    option_type: str
    strike_cents: int
    batch: int

    @property
    def cash_delta_cents(self) -> int:
        """Signed cash: positive means the clerk receives cash."""

        return short_assignment_cash_delta(
            self.option_type, self.strike_cents, self.lots
        )

    @property
    def shares_delta(self) -> int:
        """Signed shares: positive means the clerk receives shares."""

        return short_assignment_shares_delta(self.option_type, self.lots)


@dataclass(frozen=True)
class Allocation:
    """Immutable allocation state for one short-assignment tier."""

    leg_id: str
    option_type: str
    strike_cents: int
    batch: int
    contracts: int
    seed: int
    customers: tuple[AllocationCustomer, ...]
    assigned_lots: int = 0
    tickets: tuple[Ticket, ...] = ()
    version: int = 1
    next_ticket_seq: int = 1

    @property
    def total_short_lots(self) -> int:
        return sum(customer.short_lots for customer in self.customers)

    @property
    def max_assigned_lots(self) -> int:
        """Cumulative assignment can never exceed either bound."""

        return min(self.contracts, self.total_short_lots)

    @property
    def ticketed_lots(self) -> int:
        return sum(ticket.lots for ticket in self.tickets)


@dataclass(frozen=True)
class CustomerSummary:
    customer_id: str
    short_lots: int
    ticketed_lots: int
    pending_lots: int

    @property
    def allocated_lots(self) -> int:
        return self.ticketed_lots + self.pending_lots


@dataclass(frozen=True)
class AllocationSummary:
    allocation: Allocation
    customers: tuple[CustomerSummary, ...]
    pending_by_customer: Mapping[str, int]
    ticket_counts: Mapping[str, int]
    draw_units: tuple[DrawUnit, ...]
    draw_order_digest: str


def _unit_rank(seed: int, customer_id: str, lot_no: int) -> str:
    """Stable per-lot rank: SHA-256 over an unambiguous JSON tuple.

    Using a hash of ``[seed, customer_id, lot_no]`` instead of a language
    random generator makes the order reproducible across implementations and
    Python versions.
    """

    payload = json.dumps(
        [seed, customer_id, lot_no],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def draw_units(allocation: Allocation) -> tuple[DrawUnit, ...]:
    """The fixed per-lot draw order derived from the seed and customer lots."""

    ranked: list[tuple[str, str, int]] = []
    for customer in allocation.customers:
        for lot_no in range(1, customer.short_lots + 1):
            ranked.append(
                (_unit_rank(allocation.seed, customer.customer_id, lot_no),
                 customer.customer_id,
                 lot_no)
            )
    ranked.sort(key=lambda item: (item[0], item[1], item[2]))
    return tuple(
        DrawUnit(position=index + 1, customer_id=item[1], lot_no=item[2])
        for index, item in enumerate(ranked)
    )


def draw_order_digest(units: Sequence[DrawUnit]) -> str:
    """Fingerprint of a draw order, so two runs can be compared compactly."""

    canonical = "|".join(
        f"{unit.customer_id}#{unit.lot_no}" for unit in units
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _ticketed_unit_counts(allocation: Allocation) -> dict[str, int]:
    counts: dict[str, int] = {
        customer.customer_id: 0 for customer in allocation.customers
    }
    for ticket in allocation.tickets:
        counts[ticket.customer_id] += ticket.lots
    return counts


def summarize(allocation: Allocation) -> AllocationSummary:
    """Compute per-customer pending lots and the current draw allocation.

    Tickets consume each customer's earliest lots in the draw order.  The
    remaining quota (``assigned_lots - already ticketed``) is then taken from
    the earliest not-yet-ticketed lots in the same order.  This is exactly the
    documented rule: already issued lots still count, the rest is filled from
    the unsigned lots in the original draw order.
    """

    units = draw_units(allocation)
    ticket_counts = _ticketed_unit_counts(allocation)

    ticketed_units: set[tuple[str, int]] = set()
    consumed: dict[str, int] = {
        customer_id: 0 for customer_id in ticket_counts
    }
    for unit in units:
        if consumed[unit.customer_id] < ticket_counts[unit.customer_id]:
            ticketed_units.add((unit.customer_id, unit.lot_no))
            consumed[unit.customer_id] += 1

    remaining = allocation.assigned_lots - allocation.ticketed_lots
    pending: dict[str, int] = {
        customer.customer_id: 0 for customer in allocation.customers
    }
    for unit in units:
        if remaining <= 0:
            break
        if (unit.customer_id, unit.lot_no) in ticketed_units:
            continue
        pending[unit.customer_id] += 1
        remaining -= 1

    summaries = tuple(
        CustomerSummary(
            customer_id=customer.customer_id,
            short_lots=customer.short_lots,
            ticketed_lots=ticket_counts[customer.customer_id],
            pending_lots=pending[customer.customer_id],
        )
        for customer in allocation.customers
    )
    return AllocationSummary(
        allocation=allocation,
        customers=summaries,
        pending_by_customer=pending,
        ticket_counts=ticket_counts,
        draw_units=units,
        draw_order_digest=draw_order_digest(units),
    )


def validate_customers(
    customers: Iterable[AllocationCustomer],
) -> tuple[AllocationCustomer, ...]:
    ordered = tuple(customers)
    if not ordered:
        raise AllocationError("至少需要一个客户")
    if len(ordered) > MAX_ALLOCATION_CUSTOMERS:
        raise AllocationError(
            f"客户数不得超过 {MAX_ALLOCATION_CUSTOMERS}"
        )
    ids = [customer.customer_id for customer in ordered]
    if len(ids) != len(set(ids)):
        raise AllocationError("customer_id 必须唯一")
    for customer in ordered:
        if not customer.customer_id:
            raise AllocationError("customer_id 不得为空")
        if customer.short_lots < 1:
            raise AllocationError("各户空头手数必须为正整数")
    total = sum(customer.short_lots for customer in ordered)
    if total > MAX_ALLOCATION_LOTS:
        raise AllocationError(
            f"各户空头手数合计不得超过 {MAX_ALLOCATION_LOTS}，当前为 {total}"
        )
    return ordered


def create_allocation(
    leg: Leg,
    seed: int,
    customers: Iterable[AllocationCustomer],
) -> Allocation:
    """Build the initial allocation snapshot for a short-assignment leg."""

    if leg.kind != SHORT_ASSIGNMENT:
        raise NotShortAssignmentError(
            f"leg {leg.leg_id}: 只有空头指派档可以建立离线分派"
        )
    if seed < 0:
        raise AllocationError("种子必须为非负整数")
    validated = validate_customers(customers)
    return Allocation(
        leg_id=leg.leg_id,
        option_type=leg.option_type,
        strike_cents=leg.strike_cents,
        batch=leg.batch,
        contracts=leg.contracts,
        seed=seed,
        customers=validated,
        assigned_lots=0,
        tickets=(),
        version=1,
        next_ticket_seq=1,
    )


def set_assigned_lots(
    allocation: Allocation, assigned_lots: int
) -> Allocation:
    """Register or correct the counter's cumulative assigned count.

    A correction is atomic: either the whole new count is accepted or the
    previous snapshot (including the version) is left untouched.  The count
    may not fall below the lots already ticketed and may not exceed both the
    tier's contract count and the customers' total expiring short lots.
    """

    if assigned_lots < 0:
        raise AllocationLimitError("累计指派数不得为负数")
    ticketed = allocation.ticketed_lots
    if assigned_lots < ticketed:
        raise AllocationLimitError(
            f"累计指派数 {assigned_lots} 不得低于已签发手数 {ticketed}"
        )
    maximum = allocation.max_assigned_lots
    if assigned_lots > maximum:
        raise AllocationLimitError(
            f"累计指派数 {assigned_lots} 超过上限 {maximum}"
            f"（该档 {allocation.contracts} 手与各户空头合计 "
            f"{allocation.total_short_lots} 手的较小值）"
        )
    if assigned_lots == allocation.assigned_lots:
        return allocation
    return replace(
        allocation,
        assigned_lots=assigned_lots,
        version=allocation.version + 1,
    )


def issue_ticket(
    allocation: Allocation,
    customer_id: str,
    lots: int,
    expected_version: int,
    now: datetime,
) -> Allocation:
    """Issue one settlement instruction after checking the snapshot version.

    The version check comes first so a clerk who looked at an outdated roster
    is told to re-query instead of receiving a silently different allocation.
    """

    if expected_version != allocation.version:
        raise StaleAllocationVersionError(
            f"分派版本已变化（当前 {allocation.version}，请求 "
            f"{expected_version}），请重新查询名单后再签发"
        )
    if lots < 1:
        raise TicketLimitError("签发手数必须为正整数")
    if not any(
        customer.customer_id == customer_id
        for customer in allocation.customers
    ):
        raise CustomerNotFoundError(f"未知客户：{customer_id}")

    summary = summarize(allocation)
    pending = summary.pending_by_customer[customer_id]
    if lots > pending:
        raise TicketLimitError(
            f"客户 {customer_id} 待签发 {pending} 手，不能签发 {lots} 手"
        )

    ticket = Ticket(
        ticket_id=uuid.uuid4().hex,
        seq=allocation.next_ticket_seq,
        issued_at=now,
        customer_id=customer_id,
        lots=lots,
        leg_id=allocation.leg_id,
        option_type=allocation.option_type,
        strike_cents=allocation.strike_cents,
        batch=allocation.batch,
    )
    return replace(
        allocation,
        tickets=allocation.tickets + (ticket,),
        version=allocation.version + 1,
        next_ticket_seq=allocation.next_ticket_seq + 1,
    )
