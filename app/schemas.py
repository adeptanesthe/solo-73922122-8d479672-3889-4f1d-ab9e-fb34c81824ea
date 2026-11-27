"""Pydantic request/response contracts for the trial-settlement API."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .domain import MAX_LEGS, MAX_LONG_CONTRACTS, SHARES_PER_CONTRACT
from .allocation import (
    MAX_ALLOCATION_CUSTOMERS,
    MAX_ALLOCATION_LOTS,
)


class LegInput(BaseModel):
    """一档期权：空头指派或可行权多头。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "leg_id": "L1",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 4500,
                "contracts": 4,
                "batch": 1,
                "accepted_lots": 1,
                "rejected_lots": 1,
            }
        },
    )

    leg_id: str = Field(
        min_length=1,
        max_length=40,
        description="档位标识，场景内唯一（大小写敏感）",
        examples=["L1"],
    )
    kind: Literal["short_assignment", "long"] = Field(
        description="short_assignment=空头已被指派；long=多头可行权（含已被柜台部分受理/拒绝的档）"
    )
    option_type: Literal["call", "put"] = Field(description="call=看涨，put=看跌")
    strike_cents: int = Field(
        ge=0, description="行权价，单位：整数分（例如 4500 = 45.00 元）"
    )
    contracts: int = Field(
        ge=1, le=1000, description=f"该档手数；每手 {SHARES_PER_CONTRACT} 股"
    )
    batch: Literal[1, 2] = Field(description="交收批次，必须为 1 或 2；两批依次轧差")
    accepted_lots: int = Field(
        default=0,
        ge=0,
        description="多头累计已受理手数；空头指派不得填写非零值",
    )
    rejected_lots: int = Field(
        default=0,
        ge=0,
        description="多头累计已拒绝手数；被拒手数不可再选",
    )

    @model_validator(mode="after")
    def _check_leg(self) -> "LegInput":
        if self.kind == "short_assignment" and (
            self.accepted_lots or self.rejected_lots
        ):
            raise ValueError(
                f"{self.leg_id}: 空头指派档不接受多头受理/拒绝回报"
            )
        if self.accepted_lots + self.rejected_lots > self.contracts:
            raise ValueError(
                f"{self.leg_id}: 累计受理 + 累计拒绝不得超过该档手数"
            )
        return self

    @property
    def is_long(self) -> bool:
        return self.kind == "long"


class ScenarioInput(BaseModel):
    """一次离线试算的输入快照。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "opening_cash_cents": 300000,
                "opening_shares": 0,
                "legs": [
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
                        "accepted_lots": 0,
                        "rejected_lots": 0,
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
                        "leg_id": "L3",
                        "kind": "long",
                        "option_type": "call",
                        "strike_cents": 4600,
                        "contracts": 2,
                        "batch": 2,
                        "accepted_lots": 0,
                        "rejected_lots": 1,
                    },
                ],
            }
        },
    )

    opening_cash_cents: int = Field(
        ge=0, description="期初可用现金，单位：整数分"
    )
    opening_shares: int = Field(ge=0, description="期初持股，单位：整数股")
    legs: list[LegInput] = Field(
        default_factory=list,
        max_length=MAX_LEGS,
        description=f"至多 {MAX_LEGS} 档期权（空头指派 + 多头）",
    )

    @model_validator(mode="after")
    def _check_scenario(self) -> "ScenarioInput":
        ids = [leg.leg_id for leg in self.legs]
        if len(ids) != len(set(ids)):
            raise ValueError("leg_id 必须唯一")
        long_contracts = sum(leg.contracts for leg in self.legs if leg.is_long)
        if long_contracts > MAX_LONG_CONTRACTS:
            raise ValueError(
                f"多头合计手数不得超过 {MAX_LONG_CONTRACTS}，当前为 {long_contracts}"
            )
        return self


class ReportInput(BaseModel):
    """对单个多头档位的累计回报更新；None 表示该计数不变。"""

    model_config = ConfigDict(extra="forbid")

    leg_id: str = Field(min_length=1, max_length=40)
    accepted_lots: int | None = Field(
        default=None, ge=0, description="新的累计已受理手数（只能增加或不变）"
    )
    rejected_lots: int | None = Field(
        default=None, ge=0, description="新的累计已拒绝手数（只能增加或不变）"
    )

    @model_validator(mode="after")
    def _check_present(self) -> "ReportInput":
        if self.accepted_lots is None and self.rejected_lots is None:
            raise ValueError("至少提供一个累计计数")
        return self


class ReportsInput(BaseModel):
    """一次提交多档累计回报；整批原子生效。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "reports": [
                    {"leg_id": "L1", "accepted_lots": 1, "rejected_lots": 1}
                ]
            }
        },
    )

    reports: list[ReportInput] = Field(
        min_length=1, max_length=MAX_LEGS, description="逐档累计回报"
    )


class LegOut(BaseModel):
    leg_id: str
    kind: Literal["short_assignment", "long"]
    option_type: Literal["call", "put"]
    strike_cents: int
    contracts: int
    batch: int
    accepted_lots: int
    rejected_lots: int
    exercisable_lots: int = Field(
        description="仍可由本次试算选择行权的手数（多头 = 手数 - 已受理 - 已拒绝）"
    )


class BatchBalanceOut(BaseModel):
    batch: int
    cash_delta_cents: int
    shares_delta: int
    ending_cash_cents: int
    ending_shares: int


class LegPlanOut(BaseModel):
    leg_id: str
    settled_lots: int = Field(description="本次试算实际交收手数")
    additional_exercise_lots: int = Field(
        description="除累计已受理外，本次追加行权的手数（空头/已受理为 0）"
    )


class EvaluationOut(BaseModel):
    feasible: bool
    reason: str | None = Field(
        default=None, description="无解原因；当前仅 share_shortfall"
    )
    message: str
    minimum_top_up_cents: int | None = Field(
        description="最少期初补款；无解时为 null"
    )
    opening_cash_cents: int
    opening_shares: int
    funded_cash_cents: int | None = Field(
        description="期初可用现金 + 补款；无解时为 null"
    )
    total_additional_exercise_lots: int
    leg_plans: list[LegPlanOut]
    batches: list[BatchBalanceOut]
    final_cash_cents: int | None
    final_shares: int | None
    best_case_ending_shares: list[int] | None = Field(
        default=None,
        description=(
            "仅无解时给出：无论追加多少行权手数，各交收批次可达到的最好期末持股；"
            "负值即为无法补足的缺券数"
        ),
    )


class ScenarioOut(BaseModel):
    scenario_id: str
    created_at: datetime
    opening_cash_cents: int
    opening_shares: int
    legs: list[LegOut]
    evaluation: EvaluationOut


class ReportRecordOut(BaseModel):
    seq: int
    reported_at: datetime
    leg_id: str
    accepted_lots: int = Field(description="生效后的累计受理手数")
    rejected_lots: int = Field(description="生效后的累计拒绝手数")
    submitted_accepted_lots: int | None
    submitted_rejected_lots: int | None
    feasible: bool
    minimum_top_up_cents: int | None


class ReportHistoryOut(BaseModel):
    scenario_id: str
    reports: list[ReportRecordOut]


class AllocationCustomerInput(BaseModel):
    """一户到期空头手数。"""

    model_config = ConfigDict(extra="forbid")

    customer_id: str = Field(
        min_length=1, max_length=64, description="客户号，分派内唯一"
    )
    short_lots: int = Field(
        ge=1,
        le=1000,
        description="该户到期空头手数；各户合计至多 1000 手",
    )


class AllocationInput(BaseModel):
    """为一档空头指派建立离线分派：客户空头手数 + 复算种子。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "seed": 20261127,
                "customers": [
                    {"customer_id": "C001", "short_lots": 3},
                    {"customer_id": "C002", "short_lots": 2},
                    {"customer_id": "C003", "short_lots": 1},
                ],
            }
        },
    )

    seed: int = Field(
        ge=0,
        le=2**53 - 1,
        description=(
            "抽签种子；同一批客户手数 + 种子固定同一份逐手顺序。"
            "上限 2^53-1，保证浏览器 / JavaScript 一次性精确传值"
        ),
    )
    customers: list[AllocationCustomerInput] = Field(
        min_length=1,
        max_length=MAX_ALLOCATION_CUSTOMERS,
        description=(
            f"各户到期空头手数，合计至多 {MAX_ALLOCATION_LOTS} 手"
        ),
    )

    @model_validator(mode="after")
    def _check_total(self) -> "AllocationInput":
        ids = [customer.customer_id for customer in self.customers]
        if len(ids) != len(set(ids)):
            raise ValueError("customer_id 必须唯一")
        total = sum(customer.short_lots for customer in self.customers)
        if total > MAX_ALLOCATION_LOTS:
            raise ValueError(
                f"各户空头手数合计不得超过 {MAX_ALLOCATION_LOTS}，当前为 {total}"
            )
        return self


class AssignedLotsInput(BaseModel):
    """登记或更正柜台累计指派数。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"example": {"assigned_lots": 4, "expected_version": 1}},
    )

    assigned_lots: int = Field(
        ge=0,
        description=(
            "柜台累计指派手数：不得低于已签发手数，不得超过该档手数与各户"
            "空头合计的较小值"
        ),
    )
    expected_version: int | None = Field(
        default=None,
        ge=1,
        description="可选：分派版本；填写时若版本已变化则退回整笔更正",
    )


class TicketInput(BaseModel):
    """按户签发一张交收指令。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {"customer_id": "C001", "lots": 2, "expected_version": 1}
        },
    )

    customer_id: str = Field(min_length=1, max_length=64)
    lots: int = Field(ge=1, description="签发手数；不得超过该户待签发手数")
    expected_version: int = Field(
        ge=1,
        description=(
            "查询名单时得到的分派版本；若此后累计数被更正或签发过新指令，"
            "本次签发作废并要求重新查询"
        ),
    )


class DrawUnitOut(BaseModel):
    position: int = Field(description="从 1 开始的抽签位次")
    customer_id: str
    lot_no: int = Field(description="该户第几手")


class CustomerAllocationOut(BaseModel):
    customer_id: str
    short_lots: int = Field(description="该户到期空头手数")
    ticketed_lots: int = Field(description="已签发指令覆盖的手数")
    pending_lots: int = Field(description="当前待签发手数")
    allocated_lots: int = Field(
        description="按累计指派数分到该户的手数（已签发 + 待签发）"
    )


class TicketOut(BaseModel):
    ticket_id: str
    seq: int
    issued_at: datetime
    customer_id: str
    lots: int
    leg_id: str
    option_type: Literal["call", "put"]
    strike_cents: int
    batch: int
    cash_delta_cents: int = Field(
        description="按该档行权价和方向计算的钱券收付：现金为正表示收钱"
    )
    shares_delta: int = Field(
        description="按该档行权价和方向计算的钱券收付：持股为正表示收券"
    )


class AllocationOut(BaseModel):
    scenario_id: str
    leg_id: str
    option_type: Literal["call", "put"]
    strike_cents: int
    batch: int
    contracts: int = Field(description="该档手数")
    seed: int
    version: int = Field(description="分派版本；签发时必须回传")
    assigned_lots: int = Field(description="柜台累计指派手数")
    min_assigned_lots: int = Field(description="下限：已签发手数")
    max_assigned_lots: int = Field(
        description="上限：该档手数与各户空头合计手数的较小值"
    )
    total_short_lots: int = Field(description="各户空头手数合计")
    ticketed_lots: int = Field(description="已签发指令合计手数")
    pending_lots: int = Field(description="尚未签发的总待签发手数")
    draw_order_digest: str = Field(
        description="逐手抽签顺序的指纹；同种子同客户手数可复算比对"
    )
    draw_order: list[DrawUnitOut] = Field(
        description="固定下来的逐手抽签顺序（按位次），可复算核对"
    )
    customers: list[CustomerAllocationOut]
    tickets: list[TicketOut] = Field(description="已签发指令，按签发顺序")


class AllocationTicketOut(BaseModel):
    allocation: AllocationOut
    ticket: TicketOut


class DemoAllocationOut(BaseModel):
    scenario_id: str
    allocation: AllocationOut

