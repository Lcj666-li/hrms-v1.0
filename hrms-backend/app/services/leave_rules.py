"""请假业务规则：天数计算、额度校验、区间重叠校验、余额计算。

为什么放在后端而不是 Agent：
- Agent 只是众多调用方之一，前端页面、未来的开放接口都能直接调后端；
- 额度与重叠属于数据一致性约束，必须由业务系统自己保证，
  否则绕过 Agent 直接调 REST 就能超额请假、提交重叠请假。

本模块只做纯业务计算与查询，不依赖 FastAPI，便于单测。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.leave import LeaveRequest
from app.models.leave_type import LeaveType

# 计入"已占用额度"的请假状态：已通过的生效，待审批的占位（避免重复提交超额度）。
OCCUPYING_STATUSES = ("pending", "approved")


def days_inclusive(start: date, end: date) -> int:
    """按自然日计算请假天数（含首尾）。"""

    if end < start:
        raise ValueError("结束日期不能早于开始日期")
    return (end - start).days + 1


def days_within_year(start: date, end: date, year: int) -> int:
    """只统计落在指定年份内的天数，跨年请假按年份切分。"""

    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)
    clipped_start = max(start, year_start)
    clipped_end = min(end, year_end)
    if clipped_end < clipped_start:
        return 0
    return days_inclusive(clipped_start, clipped_end)


@dataclass(frozen=True)
class LeaveBalance:
    """某一类假期在某一年的额度使用情况。"""

    leave_type_id: int
    code: str
    name: str
    is_paid: bool
    year: int
    total_days: float | None
    used_days: float
    pending_days: float
    remaining_days: float | None

    def to_dict(self) -> dict:
        return {
            "leave_type_id": self.leave_type_id,
            "code": self.code,
            "leave_type": self.name,
            "is_paid": self.is_paid,
            "year": self.year,
            "total_days": self.total_days,
            "used_days": self.used_days,
            "pending_days": self.pending_days,
            "remaining_days": self.remaining_days,
        }


def _occupying_leaves(
    db: Session,
    user_id: int,
    leave_type_id: int | None = None,
) -> list[LeaveRequest]:
    """取出该用户仍占用额度的请假单（待审批 + 已通过）。"""

    statement = select(LeaveRequest).where(
        LeaveRequest.user_id == user_id,
        LeaveRequest.status.in_(OCCUPYING_STATUSES),
    )
    if leave_type_id is not None:
        statement = statement.where(LeaveRequest.leave_type_id == leave_type_id)
    return list(db.scalars(statement).all())


def compute_balances(
    db: Session,
    user_id: int,
    year: int | None = None,
    include_inactive: bool = False,
) -> list[LeaveBalance]:
    """计算某用户某年各类假期的额度使用情况。

    total_days 为 None 表示该假种不限额度（如事假），remaining_days 也随之返回 None。
    """

    target_year = year or date.today().year
    statement = select(LeaveType)
    if not include_inactive:
        statement = statement.where(LeaveType.is_active.is_(True))
    leave_types = list(db.scalars(statement.order_by(LeaveType.id.asc())).all())

    leaves = _occupying_leaves(db, user_id)
    used: dict[int, int] = {}
    pending: dict[int, int] = {}
    for record in leaves:
        days = days_within_year(record.start_date, record.end_date, target_year)
        if days <= 0:
            continue
        if record.status == "pending":
            pending[record.leave_type_id] = pending.get(record.leave_type_id, 0) + days
        else:
            used[record.leave_type_id] = used.get(record.leave_type_id, 0) + days

    balances: list[LeaveBalance] = []
    for leave_type in leave_types:
        total = (
            float(leave_type.max_days_per_year)
            if leave_type.max_days_per_year is not None
            else None
        )
        used_days = float(used.get(leave_type.id, 0))
        pending_days = float(pending.get(leave_type.id, 0))
        remaining = (
            round(total - used_days - pending_days, 1) if total is not None else None
        )
        balances.append(
            LeaveBalance(
                leave_type_id=leave_type.id,
                code=leave_type.code,
                name=leave_type.name,
                is_paid=leave_type.is_paid,
                year=target_year,
                total_days=total,
                used_days=used_days,
                pending_days=pending_days,
                remaining_days=remaining,
            )
        )
    return balances


def find_overlapping_leave(
    db: Session,
    user_id: int,
    start_date: date,
    end_date: date,
    exclude_leave_id: int | None = None,
) -> LeaveRequest | None:
    """查找与给定区间重叠且仍有效的请假单（待审批 / 已通过）。"""

    statement = select(LeaveRequest).where(
        LeaveRequest.user_id == user_id,
        LeaveRequest.status.in_(OCCUPYING_STATUSES),
        LeaveRequest.start_date <= end_date,
        LeaveRequest.end_date >= start_date,
    )
    if exclude_leave_id is not None:
        statement = statement.where(LeaveRequest.id != exclude_leave_id)
    return db.scalar(statement.order_by(LeaveRequest.start_date.asc()))


def check_quota(
    db: Session,
    user_id: int,
    leave_type: LeaveType,
    start_date: date,
    end_date: date,
    exclude_leave_id: int | None = None,
) -> tuple[bool, str]:
    """校验本次请假是否超出该假种的年度额度。

    返回 (是否通过, 不通过时的中文原因)。不限额度的假种直接通过。
    """

    if leave_type.max_days_per_year is None:
        return True, ""

    year = start_date.year
    need = days_within_year(start_date, end_date, year)
    occupied = 0
    for record in _occupying_leaves(db, user_id, leave_type.id):
        if exclude_leave_id is not None and record.id == exclude_leave_id:
            continue
        occupied += days_within_year(record.start_date, record.end_date, year)

    total = float(Decimal(leave_type.max_days_per_year))
    if occupied + need > total:
        remaining = max(total - occupied, 0)
        return False, (
            f"{leave_type.name}额度不足：{year} 年额度 {total:g} 天，"
            f"已占用 {occupied:g} 天（含待审批），本次申请 {need:g} 天，"
            f"剩余可用 {remaining:g} 天"
        )
    return True, ""
