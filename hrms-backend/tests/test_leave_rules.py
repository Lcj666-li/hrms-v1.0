"""请假业务规则测试（v1.5 新增）。

覆盖 v1.0 完全没有的额度与重叠校验，以及余额口径：
- 只统计所选年份，跨年请假按年份切分；
- 待审批占用额度；
- 不限额度的假种 remaining 为 None。
"""

from __future__ import annotations

from datetime import date

import pytest

from app.models.leave_type import LeaveType
from app.services import leave_rules
from tests.conftest import EMPLOYEE_ID, add_leave


def test_days_inclusive_and_year_clipping():
    assert leave_rules.days_inclusive(date(2026, 12, 1), date(2026, 12, 3)) == 3
    # 跨年：12-28~01-31 在 2026 年只有 4 天，在 2027 年有 31 天
    assert leave_rules.days_within_year(date(2026, 12, 28), date(2027, 1, 31), 2026) == 4
    assert leave_rules.days_within_year(date(2026, 12, 28), date(2027, 1, 31), 2027) == 31
    # 完全不在该年
    assert leave_rules.days_within_year(date(2026, 12, 28), date(2027, 1, 31), 2025) == 0


def test_days_inclusive_rejects_reversed_range():
    with pytest.raises(ValueError):
        leave_rules.days_inclusive(date(2026, 12, 3), date(2026, 12, 1))


def test_balance_counts_approved_and_pending(db_session):
    add_leave(db_session, leave_id=1, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 1), end=date(2026, 12, 3), status="approved")
    add_leave(db_session, leave_id=2, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 10), end=date(2026, 12, 11), status="pending")

    balances = {b.code: b for b in leave_rules.compute_balances(db_session, EMPLOYEE_ID, year=2026)}
    annual = balances["annual"]
    assert annual.total_days == 10
    assert annual.used_days == 3
    assert annual.pending_days == 2
    assert annual.remaining_days == 5


def test_balance_ignores_other_years_and_cancelled(db_session):
    add_leave(db_session, leave_id=1, user_id=EMPLOYEE_ID,
              start=date(2025, 6, 1), end=date(2025, 6, 5), status="approved")
    add_leave(db_session, leave_id=2, user_id=EMPLOYEE_ID,
              start=date(2026, 3, 1), end=date(2026, 3, 2), status="cancelled")

    balances = {b.code: b for b in leave_rules.compute_balances(db_session, EMPLOYEE_ID, year=2026)}
    assert balances["annual"].used_days == 0
    assert balances["annual"].remaining_days == 10


def test_balance_for_unlimited_type_is_none(db_session):
    balances = {b.code: b for b in leave_rules.compute_balances(db_session, EMPLOYEE_ID, year=2026)}
    personal = balances["personal"]
    assert personal.total_days is None
    assert personal.remaining_days is None


def test_balance_skips_inactive_types(db_session):
    codes = {b.code for b in leave_rules.compute_balances(db_session, EMPLOYEE_ID, year=2026)}
    assert "old" not in codes


def test_find_overlapping_leave(db_session):
    add_leave(db_session, leave_id=1, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 1), end=date(2026, 12, 3), status="pending")

    # 完全不重叠
    assert leave_rules.find_overlapping_leave(
        db_session, EMPLOYEE_ID, date(2026, 12, 4), date(2026, 12, 5)
    ) is None
    # 部分重叠
    assert leave_rules.find_overlapping_leave(
        db_session, EMPLOYEE_ID, date(2026, 12, 2), date(2026, 12, 5)
    ) is not None
    # 已撤销的不算
    add_leave(db_session, leave_id=2, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 20), end=date(2026, 12, 21), status="cancelled")
    assert leave_rules.find_overlapping_leave(
        db_session, EMPLOYEE_ID, date(2026, 12, 20), date(2026, 12, 21)
    ) is None


def test_check_quota_blocks_over_limit(db_session):
    annual = db_session.get(LeaveType, 1)
    add_leave(db_session, leave_id=1, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 1), end=date(2026, 12, 8), status="approved")  # 8 天

    # 8 + 2 = 10，正好用满 → 允许
    ok, reason = leave_rules.check_quota(
        db_session, EMPLOYEE_ID, annual, date(2026, 12, 10), date(2026, 12, 11)
    )
    assert ok is True and reason == ""

    # 8 + 3 = 11 > 10 → 拦截
    ok, reason = leave_rules.check_quota(
        db_session, EMPLOYEE_ID, annual, date(2026, 12, 10), date(2026, 12, 12)
    )
    assert ok is False
    assert "额度不足" in reason


def test_check_quota_counts_pending(db_session):
    annual = db_session.get(LeaveType, 1)
    add_leave(db_session, leave_id=1, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 1), end=date(2026, 12, 8), status="pending")  # 8 天待审批

    ok, _ = leave_rules.check_quota(
        db_session, EMPLOYEE_ID, annual, date(2026, 12, 10), date(2026, 12, 12)
    )
    assert ok is False  # 8 + 3 > 10


def test_check_quota_passes_for_unlimited_type(db_session):
    personal = db_session.get(LeaveType, 2)
    ok, reason = leave_rules.check_quota(
        db_session, EMPLOYEE_ID, personal, date(2026, 12, 1), date(2026, 12, 31)
    )
    assert ok is True and reason == ""


def test_check_quota_uses_year_of_start_date(db_session):
    """跨年请假按起始年份的额度算，不会把整段天数压到一年头上。"""

    annual = db_session.get(LeaveType, 1)
    ok, _ = leave_rules.check_quota(
        db_session, EMPLOYEE_ID, annual, date(2026, 12, 28), date(2027, 1, 31)
    )
    # 2026 年只占 4 天，额度 10 天 → 通过（2027 年的额度由后端在提交时另行校验）
    assert ok is True
