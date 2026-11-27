"""FastAPI application for the offline options-expiry trial calculator."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, status

from . import __version__
from .allocation import (
    Allocation,
    AllocationCustomer,
    AllocationError,
    CustomerNotFoundError,
    Ticket,
    summarize,
)
from .domain import (
    CumulativeReportError,
    DomainError,
    Leg,
    ReportOnShortError,
    SettlementResult,
    UnknownLegError,
)
from .schemas import (
    AllocationInput,
    AllocationOut,
    AllocationTicketOut,
    AssignedLotsInput,
    BatchBalanceOut,
    CustomerAllocationOut,
    DemoAllocationOut,
    DrawUnitOut,
    EvaluationOut,
    LegOut,
    LegPlanOut,
    ReportHistoryOut,
    ReportRecordOut,
    ReportsInput,
    ScenarioInput,
    ScenarioOut,
    TicketInput,
    TicketOut,
)
from .store import (
    AllocationNotFoundError,
    ReportEvent,
    Scenario,
    ScenarioNotFoundError,
    Store,
)

app = FastAPI(
    title="期权到期轧差试算 API",
    version=__version__,
    description=(
        "离线试算每单一只股票的期权到期交收：按柜台最新累计回报，求最少期初补款、"
        "各档追加行权手数，以及两个交收批次结束后的现金与持股余额。\n\n"
        "所有金额均为整数分，每手 100 股。\n\n"
        "**演示流程**：在 `ops` 分组执行 `POST /demo/scenarios` 一键建演示单 → "
        "把返回的 `scenario_id` 填进 `POST /scenarios/{scenario_id}/reports` 的"
        "累计受理/拒绝回报 → 响应里的 `evaluation` 即重算结果；柜台回报历史见 "
        "`GET /scenarios/{scenario_id}/reports`。\n\n"
        "**空头分派演示**：`POST /demo/allocations` 建演示单并为 S1 空头档建立"
        "离线分派 → `GET /scenarios/{scenario_id}/legs/S1/allocation` 查名单与 "
        "`version` → 按户 `POST .../tickets` 签发 → "
        "`PUT .../allocation/assigned-lots` 下调累计指派后旧版本签发会被退回。"
    ),
    openapi_tags=[
        {"name": "scenarios", "description": "建单、查询、重算"},
        {"name": "reports", "description": "柜台累计受理/拒绝回报"},
        {
            "name": "allocations",
            "description": "空头指派档的离线分派：逐手抽签、累计指派、按户签发",
        },
        {"name": "ops", "description": "健康检查与元信息"},
    ],
)

_store = Store()


_DEMO_SCENARIO = ScenarioInput(
    opening_cash_cents=300_000,
    opening_shares=0,
    legs=[
        {
            "leg_id": "S1",
            "kind": "short_assignment",
            "option_type": "call",
            "strike_cents": 4800,
            "contracts": 2,
            "batch": 1,
        },
        {
            "leg_id": "L1",
            "kind": "long",
            "option_type": "call",
            "strike_cents": 4500,
            "contracts": 4,
            "batch": 1,
        },
        {
            "leg_id": "S2",
            "kind": "short_assignment",
            "option_type": "put",
            "strike_cents": 4700,
            "contracts": 1,
            "batch": 2,
        },
        {
            "leg_id": "L2",
            "kind": "long",
            "option_type": "put",
            "strike_cents": 4600,
            "contracts": 2,
            "batch": 2,
        },
    ],
)


def get_store() -> Store:
    return _store


StoreDep = Annotated[Store, Depends(get_store)]
ScenarioId = Annotated[str, Path(min_length=1, max_length=64)]


def _domain_error(error: DomainError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=str(error),
    )


def _leg_out(leg: Leg) -> LegOut:
    return LegOut(
        leg_id=leg.leg_id,
        kind=leg.kind,
        option_type=leg.option_type,
        strike_cents=leg.strike_cents,
        contracts=leg.contracts,
        batch=leg.batch,
        accepted_lots=leg.accepted_lots,
        rejected_lots=leg.rejected_lots,
        exercisable_lots=leg.exercisable_lots,
    )


def _evaluation_out(result: SettlementResult) -> EvaluationOut:
    return EvaluationOut(
        feasible=result.feasible,
        reason=result.reason,
        message=result.message,
        minimum_top_up_cents=result.minimum_top_up_cents,
        opening_cash_cents=result.opening_cash_cents,
        opening_shares=result.opening_shares,
        funded_cash_cents=result.funded_cash_cents,
        total_additional_exercise_lots=result.total_additional_exercise_lots,
        leg_plans=[
            LegPlanOut(
                leg_id=plan.leg_id,
                settled_lots=plan.settled_lots,
                additional_exercise_lots=plan.additional_exercise_lots,
            )
            for plan in result.leg_plans
        ],
        batches=[
            BatchBalanceOut(
                batch=balance.batch,
                cash_delta_cents=balance.cash_delta_cents,
                shares_delta=balance.shares_delta,
                ending_cash_cents=balance.ending_cash_cents,
                ending_shares=balance.ending_shares,
            )
            for balance in result.batches
        ],
        final_cash_cents=result.final_cash_cents,
        final_shares=result.final_shares,
        best_case_ending_shares=(
            list(result.best_case_ending_shares)
            if result.best_case_ending_shares is not None
            else None
        ),
    )


def _scenario_out(scenario: Scenario) -> ScenarioOut:
    return ScenarioOut(
        scenario_id=scenario.scenario_id,
        created_at=scenario.created_at,
        opening_cash_cents=scenario.opening_cash_cents,
        opening_shares=scenario.opening_shares,
        legs=[_leg_out(leg) for leg in scenario.legs],
        evaluation=_evaluation_out(scenario.evaluate()),
    )


def _report_out(event: ReportEvent) -> ReportRecordOut:
    return ReportRecordOut(
        seq=event.seq,
        reported_at=event.reported_at,
        leg_id=event.leg_id,
        accepted_lots=event.accepted_lots,
        rejected_lots=event.rejected_lots,
        submitted_accepted_lots=event.submitted_accepted_lots,
        submitted_rejected_lots=event.submitted_rejected_lots,
        feasible=event.feasible,
        minimum_top_up_cents=event.minimum_top_up_cents,
    )


def _ticket_out(ticket: Ticket) -> TicketOut:
    return TicketOut(
        ticket_id=ticket.ticket_id,
        seq=ticket.seq,
        issued_at=ticket.issued_at,
        customer_id=ticket.customer_id,
        lots=ticket.lots,
        leg_id=ticket.leg_id,
        option_type=ticket.option_type,
        strike_cents=ticket.strike_cents,
        batch=ticket.batch,
        cash_delta_cents=ticket.cash_delta_cents,
        shares_delta=ticket.shares_delta,
    )


def _allocation_out(
    scenario_id: str, allocation: Allocation
) -> AllocationOut:
    summary = summarize(allocation)
    return AllocationOut(
        scenario_id=scenario_id,
        leg_id=allocation.leg_id,
        option_type=allocation.option_type,
        strike_cents=allocation.strike_cents,
        batch=allocation.batch,
        contracts=allocation.contracts,
        seed=allocation.seed,
        version=allocation.version,
        assigned_lots=allocation.assigned_lots,
        min_assigned_lots=allocation.ticketed_lots,
        max_assigned_lots=allocation.max_assigned_lots,
        total_short_lots=allocation.total_short_lots,
        ticketed_lots=allocation.ticketed_lots,
        pending_lots=sum(
            customer.pending_lots for customer in summary.customers
        ),
        draw_order_digest=summary.draw_order_digest,
        draw_order=[
            DrawUnitOut(
                position=unit.position,
                customer_id=unit.customer_id,
                lot_no=unit.lot_no,
            )
            for unit in summary.draw_units
        ],
        customers=[
            CustomerAllocationOut(
                customer_id=customer.customer_id,
                short_lots=customer.short_lots,
                ticketed_lots=customer.ticketed_lots,
                pending_lots=customer.pending_lots,
                allocated_lots=customer.allocated_lots,
            )
            for customer in summary.customers
        ],
        tickets=[_ticket_out(ticket) for ticket in allocation.tickets],
    )


@app.get("/health", tags=["ops"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.post(
    "/scenarios",
    response_model=ScenarioOut,
    status_code=status.HTTP_201_CREATED,
    tags=["scenarios"],
    summary="建立离线试算单并返回首次试算结果",
)
def create_scenario(payload: ScenarioInput, store: StoreDep) -> ScenarioOut:
    return _create(payload, store)


def _create(payload: ScenarioInput, store: Store) -> ScenarioOut:
    legs = [
        Leg(
            leg_id=leg.leg_id,
            kind=leg.kind,
            option_type=leg.option_type,
            strike_cents=leg.strike_cents,
            contracts=leg.contracts,
            batch=leg.batch,
            accepted_lots=leg.accepted_lots,
            rejected_lots=leg.rejected_lots,
        )
        for leg in payload.legs
    ]
    try:
        scenario = store.create(
            payload.opening_cash_cents, payload.opening_shares, legs
        )
    except DomainError as error:
        raise _domain_error(error) from error
    return _scenario_out(scenario)


@app.get(
    "/scenarios",
    response_model=list[ScenarioOut],
    tags=["scenarios"],
    summary="列出已有试算单（最新在前）",
)
def list_scenarios(store: StoreDep) -> list[ScenarioOut]:
    return [_scenario_out(scenario) for scenario in store.list()]


@app.post(
    "/demo/scenarios",
    response_model=ScenarioOut,
    status_code=status.HTTP_201_CREATED,
    tags=["ops"],
    summary="一键建立演示单：/docs 里直接 Try it out 后即可演示回报重算",
)
def create_demo_scenario(store: StoreDep) -> ScenarioOut:
    return _create(_DEMO_SCENARIO, store)


@app.get(
    "/scenarios/{scenario_id}",
    response_model=ScenarioOut,
    tags=["scenarios"],
    summary="按最新柜台回报重算并返回试算单",
)
def get_scenario(scenario_id: ScenarioId, store: StoreDep) -> ScenarioOut:
    try:
        scenario = store.get(scenario_id)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    return _scenario_out(scenario)


@app.post(
    "/scenarios/{scenario_id}/reports",
    response_model=ScenarioOut,
    tags=["reports"],
    summary="录入累计受理/拒绝回报并立即重算",
    responses={
        403: {"description": "该档为空头指派，不接受多头回报"},
        404: {"description": "试算单不存在"},
        409: {"description": "累计计数减少或合计超过该档手数"},
    },
)
def submit_reports(
    payload: ReportsInput,
    scenario_id: ScenarioId,
    store: StoreDep,
) -> ScenarioOut:
    updates = [
        (report.leg_id, report.accepted_lots, report.rejected_lots)
        for report in payload.reports
    ]
    try:
        scenario, _ = store.apply_reports(scenario_id, updates)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    except ReportOnShortError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except UnknownLegError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except CumulativeReportError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except DomainError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(error)
        ) from error
    return _scenario_out(scenario)


@app.get(
    "/scenarios/{scenario_id}/reports",
    response_model=ReportHistoryOut,
    tags=["reports"],
    summary="查看柜台回报历史（含每次回报后的试算摘要）",
)
def list_reports(scenario_id: ScenarioId, store: StoreDep) -> ReportHistoryOut:
    try:
        scenario = store.get(scenario_id)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    return ReportHistoryOut(
        scenario_id=scenario.scenario_id,
        reports=[_report_out(event) for event in scenario.reports],
    )


@app.delete(
    "/scenarios/{scenario_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["scenarios"],
    summary="删除试算单（演示用）",
)
def delete_scenario(scenario_id: ScenarioId, store: StoreDep) -> None:
    try:
        store.delete(scenario_id)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error


@app.post(
    "/demo/allocations",
    response_model=DemoAllocationOut,
    status_code=status.HTTP_201_CREATED,
    tags=["ops"],
    summary="一键演示：建演示单、为 S1 档建立分派并登记累计指派至上限",
)
def create_demo_allocation(store: StoreDep) -> DemoAllocationOut:
    scenario = _create(_DEMO_SCENARIO, store)
    scenario_id = scenario.scenario_id
    with _allocation_errors():
        store.create_allocation(
            scenario_id,
            "S1",
            seed=20261127,
            customers=[
                AllocationCustomer(customer_id="C001", short_lots=3),
                AllocationCustomer(customer_id="C002", short_lots=2),
                AllocationCustomer(customer_id="C003", short_lots=1),
            ],
        )
        allocation = store.update_assigned_lots(
            scenario_id, "S1", 2, expected_version=None
        )
    return DemoAllocationOut(
        scenario_id=scenario_id,
        allocation=_allocation_out(scenario_id, allocation),
    )


@contextmanager
def _allocation_errors() -> Iterator[None]:
    """Map allocation rule violations onto the documented HTTP contract."""

    try:
        yield
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    except (
        AllocationNotFoundError,
        UnknownLegError,
        CustomerNotFoundError,
    ) as error:
        # KeyError messages are repr-quoted; use the bare message.
        message = error.args[0] if error.args else str(error)
        raise HTTPException(status_code=404, detail=message) from error
    except AllocationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post(
    "/scenarios/{scenario_id}/legs/{leg_id}/allocation",
    response_model=AllocationOut,
    status_code=status.HTTP_201_CREATED,
    tags=["allocations"],
    summary="为空头指派档登记各户空头手数并固定逐手抽签顺序",
    responses={
        404: {"description": "试算单或档位不存在"},
        409: {"description": "该档不是空头指派，或已建立过分派"},
    },
)
def create_allocation_endpoint(
    payload: AllocationInput,
    scenario_id: ScenarioId,
    leg_id: Annotated[str, Path(min_length=1, max_length=40)],
    store: StoreDep,
) -> AllocationOut:
    customers = [
        AllocationCustomer(
            customer_id=customer.customer_id, short_lots=customer.short_lots
        )
        for customer in payload.customers
    ]
    with _allocation_errors():
        allocation = store.create_allocation(
            scenario_id, leg_id, payload.seed, customers
        )
    return _allocation_out(scenario_id, allocation)


@app.get(
    "/scenarios/{scenario_id}/legs/{leg_id}/allocation",
    response_model=AllocationOut,
    tags=["allocations"],
    summary="查询各户待签发手数与已签发指令（含钱券收付）",
    responses={404: {"description": "试算单、档位或分派不存在"}},
)
def get_allocation_endpoint(
    scenario_id: ScenarioId,
    leg_id: Annotated[str, Path(min_length=1, max_length=40)],
    store: StoreDep,
) -> AllocationOut:
    with _allocation_errors():
        allocation = store.get_allocation(scenario_id, leg_id)
    return _allocation_out(scenario_id, allocation)


@app.put(
    "/scenarios/{scenario_id}/legs/{leg_id}/allocation/assigned-lots",
    response_model=AllocationOut,
    tags=["allocations"],
    summary="登记或更正柜台累计指派数（超界整笔退回）",
    responses={
        404: {"description": "试算单、档位或分派不存在"},
        409: {"description": "低于已签发手数或超过上限，整笔更正不生效"},
    },
)
def update_assigned_lots_endpoint(
    payload: AssignedLotsInput,
    scenario_id: ScenarioId,
    leg_id: Annotated[str, Path(min_length=1, max_length=40)],
    store: StoreDep,
) -> AllocationOut:
    with _allocation_errors():
        allocation = store.update_assigned_lots(
            scenario_id,
            leg_id,
            payload.assigned_lots,
            payload.expected_version,
        )
    return _allocation_out(scenario_id, allocation)


@app.post(
    "/scenarios/{scenario_id}/legs/{leg_id}/tickets",
    response_model=AllocationTicketOut,
    status_code=status.HTTP_201_CREATED,
    tags=["allocations"],
    summary="按户签发交收指令；需带查询时的分派版本",
    responses={
        404: {"description": "试算单、档位、分派或客户不存在"},
        409: {"description": "版本已过期、签发手数超过待签发手数或分派未建立"},
    },
)
def issue_ticket_endpoint(
    payload: TicketInput,
    scenario_id: ScenarioId,
    leg_id: Annotated[str, Path(min_length=1, max_length=40)],
    store: StoreDep,
) -> AllocationTicketOut:
    with _allocation_errors():
        allocation, ticket = store.issue_ticket(
            scenario_id,
            leg_id,
            payload.customer_id,
            payload.lots,
            payload.expected_version,
        )
    return AllocationTicketOut(
        allocation=_allocation_out(scenario_id, allocation),
        ticket=_ticket_out(ticket),
    )
