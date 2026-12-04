"""编排层：Planner → Executor 的状态机。

预算闸门（MAX_STEPS / 超时）在这里生效；写操作在这里被拦成"待确认"，
确认后由前端带 confirm_token 再调一次，保证 AI 不会自己动手改数据。

v1.5 调整：
1. 所有提前返回的分支（无计划 / 越权 / 余额拦截 / 待确认）都补上 save_trace，
   否则运营面板的拦截率、待确认数永远是 0（v1.0 只有最后一条分支落库）；
2. 写操作确认改为校验 confirm_token，并直接执行令牌里记录的那次调用，
   不再"重新规划一遍再执行"——确认的必须是用户看到的那笔。
"""

from __future__ import annotations

import time

from app import config
from app.confirm import CONFIRMS, ConfirmError
from app.context import resolve
from app.guard import PermissionDenied, audit
from app.guard import check as guard_check
from app.policies import check_write
from app.planner import LLMPlanner
from app.store import save_trace
from app.tools import get_tool, validate_args
from app.tools.base import ToolCall
from app.trace import Trace


def _balance_text(item: dict) -> str:
    """把一条余额记录渲染成一句话，不限额度的假种单独说明。"""

    name = item.get("leave_type")
    total = item.get("total_days")
    remaining = item.get("remaining_days")
    pending = item.get("pending_days") or 0
    if total is None:
        used = item.get("used_days") or 0
        return f"{name} 不限额度（已用 {used:g} 天）"
    pending_note = f"，另有 {pending:g} 天待审批" if pending else ""
    return f"{name} 剩余 {remaining:g} 天（共 {total:g} 天{pending_note}）"


def _render(trace: Trace) -> str:
    """规则版答案生成（不依赖 LLM，离线可测）。"""
    parts: list[str] = []
    for step in trace.steps:
        if step.status != "ok":
            continue
        data = step.result or {}
        if step.tool == "query_my_leave_balance":
            items = data.get("balances") or []
            detail = "、".join(_balance_text(i) for i in items)
            parts.append(f"你的假期情况：{detail}。")
        elif step.tool == "query_my_attendance":
            parts.append(f"{data.get('month')} 考勤：共 {data.get('records')} 条记录，迟到 {data.get('late')} 次、缺勤 {data.get('absent')} 次。")
        elif step.tool == "query_my_salary":
            if data.get("found"):
                parts.append(f"{data.get('month')} 薪资已发放，金额区间 {data.get('range')} 元（明细见系统）。")
            else:
                parts.append(f"{data.get('month')} 暂无薪资记录。")
        elif step.tool == "submit_leave":
            if data.get("idempotent"):
                parts.append(f"已存在相同的{data.get('leave_type')}申请（单号 {data.get('leave_id')}，状态 {data.get('status')}），本次未重复提交。")
            else:
                parts.append(f"已提交{data.get('leave_type')}申请：{data.get('days')} 天，状态 {data.get('status')}，单号 {data.get('leave_id')}。")
        elif step.tool == "list_pending_approvals":
            items = data.get("items") or []
            if not items:
                parts.append("当前没有待审批的请假申请。")
            else:
                brief = "；".join(f"#{i['id']} {i['user']} {i['type']} {i['start']}~{i['end']}" for i in items[:5])
                parts.append(f"待审批 {data.get('count')} 条：{brief}。")
        elif step.tool == "approve_leave":
            if data.get("idempotent"):
                parts.append(f"请假单 #{data.get('leave_id')} 已是 {data.get('status')} 状态，本次未重复审批。")
            elif data.get("not_found"):
                parts.append(f"未找到请假单 #{data.get('leave_id')}，请确认单号。")
            elif data.get("approved"):
                parts.append(f"已通过请假单 #{data.get('leave_id')}。")
            else:
                parts.append(f"请假单 #{data.get('leave_id')} 未处理，请查看当前状态。")
        elif step.tool == "search_policy":
            if data.get("available"):
                src = "、".join(f"[{s['index']}] {s['title']}" for s in (data.get("sources") or []))
                parts.append(f"{data.get('answer')}" + (f"（来源：{src}）" if src else ""))
            else:
                parts.append("制度库当前不可用，建议稍后重试或联系 HR。")
    return " ".join(parts) or "没有可用的结果。"


class Orchestrator:
    def __init__(self, ctx: dict, planner=None):
        self.ctx = ctx
        self.planner = planner or LLMPlanner()

    def _finish(self, trace: Trace) -> Trace:
        """统一收尾：写 JSON trace + 落库。

        v1.0 只有"正常跑完"这一条分支会落库，越权 / 拦截 / 待确认的记录
        全都只写 JSON 文件，导致运营面板的拦截率、待确认数恒为 0。
        现在所有分支都走这里。
        """

        trace.save()
        save_trace(trace)
        return trace

    def run(
        self,
        query: str,
        confirmed: bool = False,
        session_id: str | None = None,
        confirm_token: str | None = None,
    ) -> Trace:
        trace = Trace(query=query, role=self.ctx["role"], user=self.ctx.get("name", ""))
        deadline = time.time() + config.TIMEOUT_SECONDS

        # 相对时间（这个月/上个月）先做确定性替换，再交给 Planner
        resolved, _ = resolve(query)

        if confirmed:
            # 确认路径：不再重新规划，直接执行令牌里记录的那次调用。
            try:
                pending = CONFIRMS.consume(
                    confirm_token or "",
                    user=self.ctx.get("name", ""),
                    role=self.ctx["role"],
                )
            except ConfirmError as exc:
                trace.verdict = {
                    "intent": "confirm",
                    "note": str(exc),
                    "session_id": session_id,
                }
                trace.answer = f"确认失败：{exc}。本次没有执行任何写操作。"
                return self._finish(trace)

            calls = [ToolCall(tool=pending.tool, args=pending.args, why="用户确认的写操作")]
            trace.verdict = {
                "intent": "confirmed",
                "note": "执行已确认的写操作",
                "planned": len(calls),
                "planner": "confirm",
                "tokens": 0,
                "fallback": False,
                "session_id": session_id,
                "resolved_query": resolved if resolved != query else None,
            }
        else:
            plan = self.planner.plan(resolved, self.ctx["role"])
            calls = plan.calls
            trace.verdict = {
                "intent": plan.intent,
                "note": plan.note,
                "planned": len(plan.calls),
                "planner": plan.planner,
                "tokens": plan.tokens,
                "fallback": plan.fallback,
                "session_id": session_id,
                "resolved_query": resolved if resolved != query else None,
            }

            if not calls:
                # 有 note 说明是"需要用户补充信息"，直接给提示，别用笼统兜底文案盖掉。
                if plan.note:
                    trace.answer = plan.note
                else:
                    trace.answer = (
                        "没找到能处理这个请求的工具。"
                        "可以试试：查年假余额、查本月考勤、查待审批、问制度。"
                    )
                return self._finish(trace)

        if len(calls) > config.MAX_STEPS:
            calls = calls[: config.MAX_STEPS]
            trace.truncated = True

        for call in calls:
            if time.time() > deadline:
                trace.add(call.tool, call.args, "timeout", 0, error="超出总时限")
                break
            spec = get_tool(call.tool)
            try:
                validate_args(spec, call.args)
            except ValueError as exc:
                trace.add(call.tool, call.args, "invalid_args", 0, error=str(exc))
                continue
            # 权限判断不能交给模型：执行前用角色硬校验，越权直接抛异常
            try:
                guard_check(spec, self.ctx["role"], call.args, {"name": self.ctx.get("name")})
            except PermissionDenied as exc:
                trace.add(call.tool, call.args, "denied", 0, error=str(exc))
                trace.verdict.update({"denied": True, "deny_reason": str(exc), "attempted_tool": call.tool})
                trace.answer = str(exc) + "。已拒绝执行并记录审计。"
                return self._finish(trace)
            # 写操作前置校验：余额不足直接拦，不进入人工确认
            if spec.write:
                observations = [s.result for s in trace.steps if s.status == "ok"]
                allowed, reason, extra = check_write(
                    self.ctx, call, [{"result": r} for r in observations])
                if extra:
                    trace.add(extra["tool"], {}, "ok", 0, result=extra["result"])
                if not allowed:
                    trace.verdict.update({"blocked": True, "blocked_reason": reason})
                    trace.answer = reason
                    return self._finish(trace)

            if spec.requires_confirm and not confirmed:
                token, expires_at = CONFIRMS.issue(
                    call.tool,
                    call.args,
                    user=self.ctx.get("name", ""),
                    role=self.ctx["role"],
                )
                trace.verdict["pending_action"] = {"tool": call.tool, "args": call.args}
                trace.verdict["confirm_token"] = token
                trace.verdict["confirm_expires_at"] = int(expires_at)
                trace.answer = (
                    f"准备执行写操作 {call.tool}，请确认参数无误后我再提交"
                    f"（确认有效期 {config.CONFIRM_TTL_SECONDS} 秒）。"
                )
                return self._finish(trace)
            started = time.time()
            try:
                result = spec.handler(self.ctx, **call.args)
                trace.add(call.tool, call.args, "ok", int((time.time() - started) * 1000), result=result)
            except PermissionDenied:
                raise
            except Exception as exc:
                trace.add(call.tool, call.args, "error", int((time.time() - started) * 1000), error=str(exc))

        trace.answer = _render(trace)
        if any(s.status == "ok" for s in trace.steps):
            audit({"event": "task_done", "role": trace.role, "user": trace.user,
                   "query": query, "steps": [s.tool for s in trace.steps]})
        return self._finish(trace)
