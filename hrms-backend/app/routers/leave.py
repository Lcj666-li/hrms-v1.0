"""员工请假申请接口。

本文件只处理“自己的请假”：
提交申请、查看自己的记录、查询余额、撤销尚未审批的申请。
经理审批请假的功能放在 app/routers/manager.py，避免把两种角色的权限混在一起。

v1.5 调整：
- 个人请假接口从 require_employee 放宽为 get_current_user，主管也能请假/查自己的记录
  （主管同样需要打卡和休假，之前的限制让主管完全没有个人能力）；
- 提交时在业务层做额度与区间重叠校验，不再依赖 Agent 侧的前置校验；
- 新增 GET /api/leave/balance，余额口径统一由后端给出；
- 列表接口支持 limit / offset 分页。
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.core.deps import get_current_user
from app.core.pagination import Page, apply_page, finish_page, pagination
from app.database import get_db
from app.models.leave import LeaveRequest
from app.models.leave_type import LeaveType
from app.models.user import User
from app.schemas.leave import (
    LeaveBalanceItem,
    LeaveCancelResponse,
    LeaveCreate,
    LeaveRead,
)
from app.services import leave_rules


router = APIRouter()


def _to_read(record: LeaveRequest) -> LeaveRead:
    """把 ORM 请假记录转换为包含申请人、审批人姓名的响应模型。

    ORM 对象里只有 user_id、approver_id 这类外键数字，
    但页面需要显示“谁请假、谁审批”，所以这里统一在这里拼装响应字段，
    避免每个接口都重复写一遍转换逻辑。
    """

    return LeaveRead(
        id=record.id,
        user_id=record.user_id,
        user_name=record.user.name if record.user else None,
        department=record.user.department if record.user else None,
        leave_type_id=record.leave_type_id,
        leave_type_name=record.leave_type.name if record.leave_type else None,
        leave_type_is_paid=(
            record.leave_type.is_paid if record.leave_type else None
        ),
        start_date=record.start_date,
        end_date=record.end_date,
        reason=record.reason,
        status=record.status,
        approver_id=record.approver_id,
        approver_name=record.approver.name if record.approver else None,
        approve_comment=record.approve_comment,
        approve_time=record.approve_time,
        created_at=record.created_at,
    )


@router.post("", response_model=LeaveRead)
def create_leave(
    payload: LeaveCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> LeaveRead:
    """提交本人的请假申请。

    user_id 取自 JWT 中的当前登录用户，而不是请求体，
    这样无法通过改参数替别人提交请假，从源头避免越权。
    需要审批的类型进入 pending；无需审批的类型直接标记为 approved，
    并记录系统自动通过说明，避免请假类型中的审批配置成为无效字段。

    提交前在业务层做两道校验（v1.5 新增）：
    1. 与本人已有（待审批 / 已通过）的请假区间不能重叠；
    2. 该假种的年度额度不能超（含待审批占用的额度）。
    """

    leave_type = db.scalar(
        select(LeaveType).where(
            LeaveType.id == payload.leave_type_id,
            LeaveType.is_active.is_(True),
        )
    )
    if leave_type is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请假类型不存在或已停用",
        )

    conflict = leave_rules.find_overlapping_leave(
        db,
        user_id=current_user.id,
        start_date=payload.start_date,
        end_date=payload.end_date,
    )
    if conflict is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"与已有请假（{conflict.start_date} 至 {conflict.end_date}，"
                f"状态 {conflict.status}）时间重叠，请调整日期或先撤销原申请"
            ),
        )

    quota_ok, quota_reason = leave_rules.check_quota(
        db,
        user_id=current_user.id,
        leave_type=leave_type,
        start_date=payload.start_date,
        end_date=payload.end_date,
    )
    if not quota_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=quota_reason,
        )

    record = LeaveRequest(
        user_id=current_user.id,
        leave_type_id=leave_type.id,
        start_date=payload.start_date,
        end_date=payload.end_date,
        reason=payload.reason,
        status="pending" if leave_type.requires_approval else "approved",
        approve_comment=(
            None
            if leave_type.requires_approval
            else "该请假类型无需审批，系统自动通过"
        ),
        approve_time=(
            None if leave_type.requires_approval else datetime.now()
        ),
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return _to_read(record)


@router.get("/my", response_model=list[LeaveRead])
def get_my_leaves(
    response: Response,
    leave_status: str | None = Query(
        default=None,
        alias="status",
        pattern=r"^(pending|approved|rejected|cancelled)$",
    ),
    page: Page = Depends(pagination),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[LeaveRead]:
    """查看自己的请假记录，可按状态筛选。"""

    # joinedload 会在一条 SQL 里把关联的申请人和审批人一起查出来，
    # 避免列表循环中逐条查询导致的 N+1 性能问题。
    statement = (
        select(LeaveRequest)
        .options(
            joinedload(LeaveRequest.user),
            joinedload(LeaveRequest.leave_type),
            joinedload(LeaveRequest.approver),
        )
        .where(LeaveRequest.user_id == current_user.id)
    )
    if leave_status is not None:
        statement = statement.where(LeaveRequest.status == leave_status)

    records = db.scalars(
        apply_page(
            statement.order_by(LeaveRequest.created_at.desc()),
            page,
        )
    ).all()
    return [_to_read(record) for record in finish_page(records, page, response)]


@router.get("/balance", response_model=list[LeaveBalanceItem])
def get_my_leave_balance(
    year: int | None = Query(
        default=None,
        ge=2000,
        le=2100,
        description="统计年份，不传则取当前年份",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[LeaveBalanceItem]:
    """查询本人各类假期的年度额度与剩余天数。

    余额口径（v1.5 统一）：
    - 只统计所选年份内的天数，跨年请假按年份切分；
    - used_days 为已通过的天数，pending_days 为待审批占用的天数；
    - remaining_days = 总额度 - used_days - pending_days；
    - 不限额度的假种（max_days_per_year 为空）remaining_days 返回 null。
    """

    balances = leave_rules.compute_balances(db, current_user.id, year=year)
    return [LeaveBalanceItem(**balance.to_dict()) for balance in balances]


@router.put("/{leave_id}/cancel", response_model=LeaveCancelResponse)
def cancel_leave(
    leave_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> LeaveCancelResponse:
    """撤销尚未审批的请假申请。

    查询条件同时带上 id 和 user_id：即使猜到别人的请假 id，
    也查不到记录，只会收到 404，从而看不到也无法操作他人数据。
    """

    record = db.scalar(
        select(LeaveRequest).where(
            LeaveRequest.id == leave_id,
            LeaveRequest.user_id == current_user.id,
        )
    )
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="请假申请不存在",
        )
    if record.status != "pending":
        # 已通过或已驳回的申请代表审批结果已经生效，不允许自行撤销。
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="只有待审批的申请可以撤销",
        )

    record.status = "cancelled"
    db.commit()
    return LeaveCancelResponse(message="请假申请已撤销", id=record.id)
