"""写操作前置校验：把业务规则从模型手里拿回来。

模型可以"想"提交请假，但"能不能提交"由代码判断：
- 先查余额（必要时自动补一次工具调用，这就是多跳）；
- 余额不足直接拒绝，并给出替代建议；
- 通过后再走人工确认。

v1.5 说明：额度与重叠的**最终**校验已经下沉到业务后端
（hrms-backend/app/services/leave_rules.py）。这里保留前置校验的目的只是
"别让用户白点一次确认"——明知余额不够就直接告知，而不是弹一张注定被后端拒绝的确认卡片。
"""

from __future__ import annotations

from datetime import date, datetime

from app.tools.hrms import LEAVE_TYPE_ALIAS, query_my_leave_balance


def _days(start: str, end: str) -> int:
    d1 = datetime.strptime(str(start), "%Y-%m-%d").date()
    d2 = datetime.strptime(str(end), "%Y-%m-%d").date()
    return (d2 - d1).days + 1


def _days_within_year(start: str, end: str, year: int) -> int:
    """只统计落在该年份内的天数，和后端余额口径保持一致。

    跨年请假（例如 12-28 到次年 1-31）如果按整段天数去比当前年额度，
    会被误判成余额不足；后端是按年份切分统计的，这里必须对齐。
    """

    d1 = datetime.strptime(str(start), "%Y-%m-%d").date()
    d2 = datetime.strptime(str(end), "%Y-%m-%d").date()
    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)
    clipped_start = max(d1, year_start)
    clipped_end = min(d2, year_end)
    if clipped_end < clipped_start:
        return 0
    return (clipped_end - clipped_start).days + 1


def check_write(ctx: dict, call, observations: list[dict]) -> tuple[bool, str, dict | None]:
    """返回 (是否允许, 拒绝原因, 补充观察)。

    observations 是已执行步骤的结果，policy 可以复用，避免重复调用工具。
    """

    if call.tool != "submit_leave":
        return True, "", None

    args = call.args
    leave_code = LEAVE_TYPE_ALIAS.get(str(args["leave_type"]).strip(), str(args["leave_type"]).strip())

    balance = None
    for item in observations:
        data = item.get("result") or {}
        for row in data.get("balances") or []:
            if row.get("code") == leave_code:
                balance = row
                break
        if balance:
            break

    extra = None
    if balance is None:
        # 多跳：写操作前自动补一次余额查询
        fetched = query_my_leave_balance(ctx)
        extra = {"tool": "query_my_leave_balance", "result": fetched, "why": "写操作前置校验"}
        for row in fetched.get("balances") or []:
            if row.get("code") == leave_code:
                balance = row
                break

    if balance is None:
        return True, "", extra   # 查不到就放行，交给后端与人工确认

    remaining = balance.get("remaining_days")
    if remaining is None:
        # 不限额度的假种（如事假）：后端不做额度限制，这里也放行。
        # v1.0 把 None 当成 0，会把不限额度的假种全部拦掉。
        return True, "", extra

    remaining = float(remaining)
    # 与后端一致：按余额所属年份切分天数，跨年请假不整段算到当前年头上。
    year = balance.get("year")
    need = (
        _days_within_year(args["start_date"], args["end_date"], int(year))
        if year
        else _days(args["start_date"], args["end_date"])
    )
    if need <= 0:
        return True, "", extra
    if remaining < need:
        return False, (
            f"{balance.get('leave_type')}余额不足：剩余 {remaining:g} 天，申请 {need} 天。"
            f"可以改成请 {remaining:g} 天{balance.get('leave_type')}，或改用其它假种。"
        ), extra
    return True, "", extra
