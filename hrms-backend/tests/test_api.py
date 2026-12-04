"""后端接口测试（v1.5 新增）：请假校验、主管个人能力、自审批拦截、登录限流、分页。"""

from __future__ import annotations

from datetime import date

from app.core.rate_limit import FailureLimiter
from tests.conftest import (
    EMPLOYEE_ID,
    MANAGER_ID,
    add_leave,
    auth_headers,
    login,
)


# --- 请假提交：额度与重叠校验下沉到业务层 -------------------------------


def test_create_leave_rejects_overlap(client, db_session):
    add_leave(db_session, leave_id=1, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 1), end=date(2026, 12, 3), status="pending")
    token = login(client, "employee")

    resp = client.post(
        "/api/leave",
        json={"leave_type_id": 1, "start_date": "2026-12-02",
              "end_date": "2026-12-05", "reason": "重叠"},
        headers=auth_headers(token),
    )
    assert resp.status_code == 400
    assert "重叠" in resp.json()["detail"]


def test_create_leave_rejects_over_quota(client, db_session):
    add_leave(db_session, leave_id=1, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 1), end=date(2026, 12, 8), status="approved")  # 8 天
    token = login(client, "employee")

    resp = client.post(
        "/api/leave",
        json={"leave_type_id": 1, "start_date": "2026-12-10",
              "end_date": "2026-12-14", "reason": "超额"},
        headers=auth_headers(token),
    )
    assert resp.status_code == 400
    assert "额度不足" in resp.json()["detail"]


def test_create_leave_rejects_inactive_type(client):
    token = login(client, "employee")
    resp = client.post(
        "/api/leave",
        json={"leave_type_id": 3, "start_date": "2026-12-10",
              "end_date": "2026-12-11", "reason": "停用假种"},
        headers=auth_headers(token),
    )
    assert resp.status_code == 400


def test_create_leave_ok_and_shows_in_balance(client):
    token = login(client, "employee")
    resp = client.post(
        "/api/leave",
        json={"leave_type_id": 1, "start_date": "2026-12-10",
              "end_date": "2026-12-11", "reason": "休息"},
        headers=auth_headers(token),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"

    balance = client.get("/api/leave/balance", headers=auth_headers(token)).json()
    annual = next(item for item in balance if item["code"] == "annual")
    assert annual["pending_days"] == 2
    assert annual["remaining_days"] == 8


def test_balance_endpoint_reports_year(client):
    token = login(client, "employee")
    balance = client.get(
        "/api/leave/balance", params={"year": 2026}, headers=auth_headers(token)
    ).json()
    assert all(item["year"] == 2026 for item in balance)


# --- 主管个人能力：v1.5 起主管也能打卡 / 请假 / 查自己的薪资 ------------


def test_manager_can_check_in(client):
    token = login(client, "manager")
    resp = client.post("/api/attendance/check-in", headers=auth_headers(token))
    assert resp.status_code == 200
    assert resp.json()["data"]["user_name"] == "张经理"


def test_manager_can_query_own_attendance(client):
    token = login(client, "manager")
    resp = client.get("/api/attendance/my", headers=auth_headers(token))
    assert resp.status_code == 200


def test_manager_can_submit_own_leave(client):
    token = login(client, "manager")
    resp = client.post(
        "/api/leave",
        json={"leave_type_id": 1, "start_date": "2026-12-15",
              "end_date": "2026-12-16", "reason": "主管也要休假"},
        headers=auth_headers(token),
    )
    assert resp.status_code == 200
    assert resp.json()["user_id"] == MANAGER_ID


def test_employee_still_cannot_use_manager_endpoints(client):
    token = login(client, "employee")
    resp = client.get("/api/manager/leave/pending", headers=auth_headers(token))
    assert resp.status_code == 403


# --- 主管不能审批自己的请假单 ------------------------------------------


def test_manager_cannot_approve_own_leave(client, db_session):
    add_leave(db_session, leave_id=9, user_id=MANAGER_ID,
              start=date(2026, 12, 20), end=date(2026, 12, 21), status="pending")
    token = login(client, "manager")

    resp = client.put(
        "/api/manager/leave/9/approve",
        json={"comment": "自己批自己"},
        headers=auth_headers(token),
    )
    assert resp.status_code == 403
    assert "自己" in resp.json()["detail"]


def test_manager_can_approve_employee_leave(client, db_session):
    add_leave(db_session, leave_id=10, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 22), end=date(2026, 12, 23), status="pending")
    token = login(client, "manager")

    resp = client.put(
        "/api/manager/leave/10/approve",
        json={"comment": "同意"},
        headers=auth_headers(token),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "approved"
    assert resp.json()["approver_name"] == "张经理"


def test_approve_twice_is_rejected(client, db_session):
    add_leave(db_session, leave_id=11, user_id=EMPLOYEE_ID,
              start=date(2026, 12, 24), end=date(2026, 12, 25), status="pending")
    token = login(client, "manager")
    first = client.put("/api/manager/leave/11/approve", json={"comment": "同意"},
                       headers=auth_headers(token))
    assert first.status_code == 200
    second = client.put("/api/manager/leave/11/approve", json={"comment": "再批一次"},
                        headers=auth_headers(token))
    assert second.status_code == 400


# --- 登录失败限流 ------------------------------------------------------


def test_login_rate_limit_returns_429(client, monkeypatch):
    from app.routers import auth as auth_router

    limiter = FailureLimiter(max_failures=3, window_seconds=300)
    monkeypatch.setattr(auth_router, "LOGIN_LIMITER", limiter)

    for _ in range(3):
        resp = client.post("/api/auth/login",
                           json={"username": "employee", "password": "wrong"})
        assert resp.status_code == 401

    blocked = client.post("/api/auth/login",
                          json={"username": "employee", "password": "wrong"})
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_login_success_resets_failures(client, monkeypatch):
    from app.routers import auth as auth_router

    limiter = FailureLimiter(max_failures=3, window_seconds=300)
    monkeypatch.setattr(auth_router, "LOGIN_LIMITER", limiter)

    for _ in range(2):
        client.post("/api/auth/login", json={"username": "employee", "password": "wrong"})
    assert login(client, "employee")  # 成功登录清空计数

    for _ in range(2):
        resp = client.post("/api/auth/login",
                           json={"username": "employee", "password": "wrong"})
        assert resp.status_code == 401  # 还没到 3 次，未被限流


def test_failure_limiter_window_and_reset():
    limiter = FailureLimiter(max_failures=2, window_seconds=60)
    assert limiter.retry_after("k") == 0
    limiter.record_failure("k")
    assert limiter.retry_after("k") == 0
    limiter.record_failure("k")
    assert limiter.retry_after("k") > 0
    limiter.reset("k")
    assert limiter.retry_after("k") == 0


# --- 列表分页 ----------------------------------------------------------


def test_list_endpoints_support_limit_offset(client, db_session):
    for i in range(1, 6):
        add_leave(db_session, leave_id=100 + i, user_id=EMPLOYEE_ID,
                  start=date(2026, 11, i), end=date(2026, 11, i), status="approved")
    token = login(client, "employee")

    resp = client.get("/api/leave/my", params={"limit": 2, "offset": 0},
                      headers=auth_headers(token))
    assert resp.status_code == 200
    assert len(resp.json()) == 2
    assert resp.headers["X-Has-More"] == "true"

    last = client.get("/api/leave/my", params={"limit": 10, "offset": 0},
                      headers=auth_headers(token))
    assert last.headers["X-Has-More"] == "false"


def test_limit_is_capped(client):
    token = login(client, "employee")
    resp = client.get("/api/leave/my", params={"limit": 9999}, headers=auth_headers(token))
    assert resp.status_code == 422  # 超过上限直接拒绝，而不是返回巨量数据


# --- 安全响应头 --------------------------------------------------------


def test_security_headers_present(client):
    resp = client.get("/api/health")
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
