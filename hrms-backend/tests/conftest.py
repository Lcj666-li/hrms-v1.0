"""后端测试的公共夹具。

v1.0 的后端没有任何测试用例（已知短板之一）。这里用内存 SQLite + FastAPI
TestClient 搭一个最小可运行环境：不需要 MySQL，也不需要起服务。

注意：模型里的主键是 BigInteger，SQLite 不会自动生成，所以夹具里的种子数据
一律显式给 id。
"""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import get_password_hash
from app.database import Base, get_db
from app.main import app

# 显式导入全部模型，确保 Base.metadata 里注册了所有表。
from app.models.attendance import Attendance  # noqa: F401
from app.models.department import Department
from app.models.leave import LeaveRequest
from app.models.leave_type import LeaveType
from app.models.notice import Notice  # noqa: F401
from app.models.position import Position
from app.models.role import Role
from app.models.salary import SalaryRecord  # noqa: F401
from app.models.user import User

# 仅测试夹具自用：与 init.sql 的演示口令、数据库口令都无关，测试库是内存 SQLite。
DEMO_PASSWORD = "Hrms@Demo2026"

MANAGER_ID = 1
EMPLOYEE_ID = 2


def _seed(db: Session) -> None:
    db.add_all(
        [
            Role(id=1, code="employee", name="员工"),
            Role(id=2, code="manager", name="经理"),
            Department(id=1, name="技术部"),
            Position(id=1, department_id=1, name="开发工程师"),
            LeaveType(
                id=1,
                code="annual",
                name="年假",
                is_paid=True,
                max_days_per_year=10,
                requires_approval=True,
                is_active=True,
            ),
            LeaveType(
                id=2,
                code="personal",
                name="事假",
                is_paid=False,
                max_days_per_year=None,  # 不限额度
                requires_approval=True,
                is_active=True,
            ),
            LeaveType(
                id=3,
                code="old",
                name="已停用假种",
                is_paid=False,
                max_days_per_year=5,
                requires_approval=True,
                is_active=False,
            ),
            User(
                id=MANAGER_ID,
                username="manager",
                password_hash=get_password_hash(DEMO_PASSWORD),
                role_id=2,
                name="张经理",
                department_id=1,
                position_id=1,
                is_active=True,
            ),
            User(
                id=EMPLOYEE_ID,
                username="employee",
                password_hash=get_password_hash(DEMO_PASSWORD),
                role_id=1,
                name="李员工",
                department_id=1,
                position_id=1,
                is_active=True,
            ),
        ]
    )
    db.commit()


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    # SQLite 不会给 BIGINT 主键自增（只有 INTEGER PRIMARY KEY 才是 rowid 别名），
    # 这里在测试环境里把主键类型换成 Integer，生产模型保持 BigInteger 不变。
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if column.primary_key and isinstance(column.type, BigInteger):
                column.type = Integer()

    Base.metadata.create_all(engine)
    session_factory = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, future=True
    )
    session = session_factory()
    _seed(session)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def client(db_session):
    def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def login(client: TestClient, username: str, password: str = DEMO_PASSWORD) -> str:
    """登录并返回 access_token。"""

    resp = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def add_leave(
    db: Session,
    *,
    leave_id: int,
    user_id: int,
    leave_type_id: int = 1,
    start: date,
    end: date,
    status: str = "pending",
) -> LeaveRequest:
    record = LeaveRequest(
        id=leave_id,
        user_id=user_id,
        leave_type_id=leave_type_id,
        start_date=start,
        end_date=end,
        reason="测试",
        status=status,
    )
    db.add(record)
    db.commit()
    return record
