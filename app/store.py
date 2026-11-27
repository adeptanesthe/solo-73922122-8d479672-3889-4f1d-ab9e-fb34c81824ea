"""In-memory scenario and counter-report store."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Iterable

from .allocation import (
    Allocation,
    AllocationAlreadyExistsError,
    AllocationCustomer,
    StaleAllocationVersionError,
    Ticket,
    create_allocation,
    issue_ticket,
    set_assigned_lots,
)
from .domain import Leg, SettlementResult, UnknownLegError, calculate


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ReportEvent:
    seq: int
    reported_at: datetime
    leg_id: str
    submitted_accepted_lots: int | None
    submitted_rejected_lots: int | None
    accepted_lots: int
    rejected_lots: int
    feasible: bool
    minimum_top_up_cents: int | None


@dataclass
class Scenario:
    scenario_id: str
    created_at: datetime
    opening_cash_cents: int
    opening_shares: int
    legs: tuple[Leg, ...]
    reports: list[ReportEvent] = field(default_factory=list)
    allocations: dict[str, Allocation] = field(default_factory=dict)
    next_seq: int = 1

    def evaluate(self) -> SettlementResult:
        return calculate(self.opening_cash_cents, self.opening_shares, self.legs)


class ScenarioNotFoundError(KeyError):
    pass


class AllocationNotFoundError(KeyError):
    pass


class Store:
    """Thread-safe in-memory store.

    The trial calculator is offline and single-process, so no external
    database is required.  Reports are append-only: once accepted, a report
    event is never rewritten, and the current leg counters are a projection of
    the latest accepted reports.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._scenarios: dict[str, Scenario] = {}

    def create(
        self,
        opening_cash_cents: int,
        opening_shares: int,
        legs: Iterable[Leg],
    ) -> Scenario:
        with self._lock:
            scenario = Scenario(
                scenario_id=uuid.uuid4().hex,
                created_at=utcnow(),
                opening_cash_cents=opening_cash_cents,
                opening_shares=opening_shares,
                legs=tuple(legs),
            )
            # Fail fast on invalid combinations (share shortfall is a valid
            # business outcome, but rule violations are not).
            scenario.evaluate()
            self._scenarios[scenario.scenario_id] = scenario
            return scenario

    def get(self, scenario_id: str) -> Scenario:
        with self._lock:
            scenario = self._scenarios.get(scenario_id)
            if scenario is None:
                raise ScenarioNotFoundError(scenario_id)
            return scenario

    def list(self) -> list[Scenario]:
        with self._lock:
            return sorted(
                self._scenarios.values(),
                key=lambda scenario: scenario.created_at,
                reverse=True,
            )

    def apply_reports(
        self,
        scenario_id: str,
        updates: Iterable[tuple[str, int | None, int | None]],
    ) -> tuple[Scenario, list[ReportEvent]]:
        """Validate and commit cumulative reports, then re-evaluate.

        If any update is invalid, no leg counter and no report event changes.
        """

        with self._lock:
            scenario = self._scenarios.get(scenario_id)
            if scenario is None:
                raise ScenarioNotFoundError(scenario_id)

            return self._apply_reports_locked(scenario, updates)

    def _apply_reports_locked(
        self,
        scenario: Scenario,
        updates: Iterable[tuple[str, int | None, int | None]],
    ) -> tuple[Scenario, list[ReportEvent]]:
        updates = list(updates)

        # Imported lazily to keep the store free of domain-validation details
        # in its public signature.
        from .domain import apply_cumulative_reports

        new_legs = apply_cumulative_reports(scenario.legs, updates)
        candidate = replace(scenario, legs=new_legs)
        result = candidate.evaluate()

        events: list[ReportEvent] = []
        seq = scenario.next_seq
        for leg_id, accepted, rejected in updates:
            leg = next(leg for leg in new_legs if leg.leg_id == leg_id)
            events.append(
                ReportEvent(
                    seq=seq,
                    reported_at=utcnow(),
                    leg_id=leg_id,
                    submitted_accepted_lots=accepted,
                    submitted_rejected_lots=rejected,
                    accepted_lots=leg.accepted_lots,
                    rejected_lots=leg.rejected_lots,
                    feasible=result.feasible,
                    minimum_top_up_cents=result.minimum_top_up_cents,
                )
            )
            seq += 1

        candidate.reports = scenario.reports + events
        candidate.next_seq = seq
        self._scenarios[scenario.scenario_id] = candidate
        return candidate, events

    def _scenario_locked(self, scenario_id: str) -> Scenario:
        scenario = self._scenarios.get(scenario_id)
        if scenario is None:
            raise ScenarioNotFoundError(scenario_id)
        return scenario

    def _mutable_copy(self, scenario: Scenario) -> Scenario:
        """Copy a scenario with its allocations mapping detached."""

        return replace(scenario, allocations=dict(scenario.allocations))

    def _leg_locked(self, scenario: Scenario, leg_id: str) -> Leg:
        for leg in scenario.legs:
            if leg.leg_id == leg_id:
                return leg
        raise UnknownLegError(f"leg {leg_id}: unknown leg")

    def create_allocation(
        self,
        scenario_id: str,
        leg_id: str,
        seed: int,
        customers: Iterable[AllocationCustomer],
    ) -> Allocation:
        """Create the allocation snapshot for one short-assignment tier."""

        with self._lock:
            scenario = self._mutable_copy(self._scenario_locked(scenario_id))
            if leg_id in scenario.allocations:
                raise AllocationAlreadyExistsError(
                    f"leg {leg_id}: 该档已建立离线分派"
                )
            leg = self._leg_locked(scenario, leg_id)
            allocation = create_allocation(leg, seed, customers)
            scenario.allocations[leg_id] = allocation
            self._scenarios[scenario_id] = scenario
            return allocation

    def get_allocation(self, scenario_id: str, leg_id: str) -> Allocation:
        with self._lock:
            scenario = self._scenario_locked(scenario_id)
            allocation = scenario.allocations.get(leg_id)
            if allocation is None:
                raise AllocationNotFoundError(
                    f"leg {leg_id}: 该档尚未建立离线分派"
                )
            return allocation

    def update_assigned_lots(
        self,
        scenario_id: str,
        leg_id: str,
        assigned_lots: int,
        expected_version: int | None,
    ) -> Allocation:
        """Register or correct the cumulative assigned count atomically."""

        with self._lock:
            scenario = self._mutable_copy(self._scenario_locked(scenario_id))
            allocation = scenario.allocations.get(leg_id)
            if allocation is None:
                raise AllocationNotFoundError(
                    f"leg {leg_id}: 该档尚未建立离线分派"
                )
            if expected_version is not None and expected_version != allocation.version:
                raise StaleAllocationVersionError(
                    f"分派版本已变化（当前 {allocation.version}，请求 "
                    f"{expected_version}），请重新查询名单"
                )
            updated = set_assigned_lots(allocation, assigned_lots)
            scenario.allocations[leg_id] = updated
            self._scenarios[scenario_id] = scenario
            return updated

    def issue_ticket(
        self,
        scenario_id: str,
        leg_id: str,
        customer_id: str,
        lots: int,
        expected_version: int,
    ) -> tuple[Allocation, Ticket]:
        """Issue one ticket under the allocation lock."""

        with self._lock:
            scenario = self._mutable_copy(self._scenario_locked(scenario_id))
            allocation = scenario.allocations.get(leg_id)
            if allocation is None:
                raise AllocationNotFoundError(
                    f"leg {leg_id}: 该档尚未建立离线分派"
                )
            updated = issue_ticket(
                allocation, customer_id, lots, expected_version, utcnow()
            )
            scenario.allocations[leg_id] = updated
            self._scenarios[scenario_id] = scenario
            return updated, updated.tickets[-1]

    def clear(self) -> None:
        with self._lock:
            self._scenarios.clear()

    def delete(self, scenario_id: str) -> None:
        with self._lock:
            if scenario_id not in self._scenarios:
                raise ScenarioNotFoundError(scenario_id)
            del self._scenarios[scenario_id]
