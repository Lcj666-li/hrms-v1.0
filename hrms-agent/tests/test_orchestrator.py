"""编排层测试：确认闸门、预算闸门、越权拦截（全部离线，不碰网络/数据库）。

v1.5 新增覆盖：
- 确认必须带 confirm_token，且令牌一次性、绑定用户；
- 所有提前返回的分支（越权 / 拦截 / 待确认 / 无计划）都要落库，
  否则运营面板的拦截率与待确认数会恒为 0。
"""

import dataclasses
import json

import pytest

from app import config, orchestrator
from app.planner import Plan
from app.tools import REGISTRY, get_tool
from app.tools.base import ToolCall


class FakePlanner:
    def __init__(self, calls, note=""):
        self._calls = calls
        self._note = note

    def plan(self, query, role):
        return Plan(calls=list(self._calls), intent="test", planner="fake", note=self._note)


def _fake_tool(monkeypatch, name, result):
    spec = get_tool(name)
    handler = lambda ctx, **kwargs: result
    monkeypatch.setitem(REGISTRY, name, dataclasses.replace(spec, handler=handler))


@pytest.fixture(autouse=True)
def _offline(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TRACE_DIR", tmp_path)
    monkeypatch.setattr(config, "AUDIT_PATH", tmp_path / "audit.jsonl")
    monkeypatch.setattr(orchestrator, "check_write", lambda ctx, call, obs: (True, "", None))
    # 记录每次落库调用，供"每个分支都要落库"的用例断言。
    saved: list = []
    monkeypatch.setattr(orchestrator, "save_trace", lambda trace: saved.append(trace) or True)
    yield saved


def _ctx(role="employee", name="测试"):
    return {"role": role, "name": name, "token": "t", "base_url": "http://fake"}


def _submit_call():
    return ToolCall(tool="submit_leave", args={
        "leave_type": "年假", "start_date": "2026-12-01",
        "end_date": "2026-12-02", "reason": "test"})


def _confirm_token(orch, query="帮我请 2026-12-01 到 2026-12-02 的年假"):
    """先跑一次拿到待确认的令牌。"""

    first = orch.run(query)
    assert first.verdict.get("pending_action")
    return first.verdict.get("confirm_token")


def test_write_stops_at_confirmation():
    orch = orchestrator.Orchestrator(_ctx(), planner=FakePlanner([_submit_call()]))
    trace = orch.run("帮我请 2026-12-01 到 2026-12-02 的年假")
    assert trace.verdict.get("pending_action")
    assert trace.verdict.get("confirm_token")
    assert not any(s.status == "ok" for s in trace.steps)


def test_confirmed_without_token_is_rejected():
    """只有 confirmed=true 而没有令牌时，不得执行任何写操作。"""

    orch = orchestrator.Orchestrator(_ctx(), planner=FakePlanner([_submit_call()]))
    trace = orch.run("帮我请 2026-12-01 到 2026-12-02 的年假", confirmed=True)
    assert not trace.steps
    assert "确认失败" in trace.answer


def test_confirmed_write_executes(monkeypatch):
    _fake_tool(monkeypatch, "submit_leave",
               {"submitted": True, "leave_id": 1, "days": 2, "leave_type": "年假", "status": "pending"})
    orch = orchestrator.Orchestrator(_ctx(), planner=FakePlanner([_submit_call()]))
    token = _confirm_token(orch)
    trace = orch.run("帮我请 2026-12-01 到 2026-12-02 的年假",
                     confirmed=True, confirm_token=token)
    assert trace.steps[0].status == "ok"
    assert "已提交年假申请" in trace.answer


def test_confirm_token_is_single_use(monkeypatch):
    _fake_tool(monkeypatch, "submit_leave",
               {"submitted": True, "leave_id": 1, "days": 2, "leave_type": "年假", "status": "pending"})
    orch = orchestrator.Orchestrator(_ctx(), planner=FakePlanner([_submit_call()]))
    token = _confirm_token(orch)
    orch.run("帮我请 2026-12-01 到 2026-12-02 的年假", confirmed=True, confirm_token=token)
    replay = orch.run("帮我请 2026-12-01 到 2026-12-02 的年假",
                      confirmed=True, confirm_token=token)
    assert not replay.steps
    assert "已被使用" in replay.answer


def test_confirm_token_bound_to_user(monkeypatch):
    """主管拿员工的令牌来确认，必须失败。"""

    _fake_tool(monkeypatch, "submit_leave",
               {"submitted": True, "leave_id": 1, "days": 2, "leave_type": "年假", "status": "pending"})
    employee = orchestrator.Orchestrator(_ctx("employee", "李员工"),
                                         planner=FakePlanner([_submit_call()]))
    token = _confirm_token(employee)
    manager = orchestrator.Orchestrator(_ctx("manager", "张经理"),
                                        planner=FakePlanner([_submit_call()]))
    trace = manager.run("帮我请 2026-12-01 到 2026-12-02 的年假",
                        confirmed=True, confirm_token=token)
    assert not trace.steps
    assert "不属于当前用户" in trace.answer


def test_confirmed_call_is_not_replanned(monkeypatch):
    """确认后执行的是令牌里那次调用，即使这一轮 Planner 会给出别的计划。"""

    _fake_tool(monkeypatch, "submit_leave",
               {"submitted": True, "leave_id": 7, "days": 2, "leave_type": "年假", "status": "pending"})
    orch = orchestrator.Orchestrator(_ctx(), planner=FakePlanner([_submit_call()]))
    token = _confirm_token(orch)

    # 换一个"会规划成别的事情"的 Planner：确认路径不应该再调用它。
    class BoomPlanner:
        def plan(self, query, role):  # pragma: no cover - 不应被调用
            raise AssertionError("确认路径不应重新规划")

    orch.planner = BoomPlanner()
    trace = orch.run("随便换个问题", confirmed=True, confirm_token=token)
    assert trace.steps[0].tool == "submit_leave"
    assert trace.steps[0].args["start_date"] == "2026-12-01"


def test_max_steps_truncates(monkeypatch):
    monkeypatch.setattr(config, "MAX_STEPS", 2)
    _fake_tool(monkeypatch, "query_my_leave_balance", {"balances": []})
    calls = [ToolCall(tool="query_my_leave_balance", args={}) for _ in range(5)]
    orch = orchestrator.Orchestrator(_ctx(), planner=FakePlanner(calls))
    trace = orch.run("查年假")
    assert trace.truncated is True
    assert len(trace.steps) == 2


def test_timeout_stops_execution(monkeypatch):
    monkeypatch.setattr(config, "TIMEOUT_SECONDS", 0)
    _fake_tool(monkeypatch, "query_my_leave_balance", {"balances": []})
    orch = orchestrator.Orchestrator(
        _ctx(), planner=FakePlanner([ToolCall(tool="query_my_leave_balance", args={})]))
    trace = orch.run("查年假")
    assert trace.steps[0].status == "timeout"


def test_denied_is_audited(tmp_path):
    calls = [ToolCall(tool="list_pending_approvals", args={})]
    orch = orchestrator.Orchestrator(_ctx("employee"), planner=FakePlanner(calls))
    trace = orch.run("有哪些待审批的请假？")
    assert trace.verdict.get("denied") is True
    assert trace.steps[0].status == "denied"
    events = [json.loads(line) for line in config.AUDIT_PATH.read_text(encoding="utf-8").splitlines()]
    assert any(e["event"] == "permission_denied" for e in events)


def test_every_branch_persists_trace(_offline):
    """越权 / 待确认 / 无计划三条提前返回的分支都必须落库（v1.0 的漏写点）。"""

    denied = orchestrator.Orchestrator(
        _ctx("employee"), planner=FakePlanner([ToolCall(tool="list_pending_approvals", args={})])
    ).run("有哪些待审批的请假？")
    pending = orchestrator.Orchestrator(
        _ctx(), planner=FakePlanner([_submit_call()])
    ).run("帮我请 2026-12-01 到 2026-12-02 的年假")
    refused = orchestrator.Orchestrator(
        _ctx(), planner=FakePlanner([], note="请补充日期")
    ).run("我想请假")

    assert _offline[0] is denied
    assert _offline[1] is pending
    assert _offline[2] is refused
    # 无计划但有 note 时，直接把提示给用户，而不是套用笼统兜底文案。
    assert refused.answer == "请补充日期"
