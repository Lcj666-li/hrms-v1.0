"""Agent 服务配置。"""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

HRMS_BASE_URL = os.getenv("HRMS_BASE_URL", "http://127.0.0.1:8000")
KB_BASE_URL = os.getenv("KB_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
KB_SUBJECT = os.getenv("KB_SUBJECT", "")


def _pick_key() -> str:
    for name in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY", "OPENAI_API_KEY"):
        value = os.getenv(name)
        if value:
            return value
    return ""


LLM_API_KEY = _pick_key()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat")

MAX_STEPS = int(os.getenv("AGENT_MAX_STEPS", "4"))
TIMEOUT_SECONDS = float(os.getenv("AGENT_TIMEOUT", "20"))
MAX_TOKENS = int(os.getenv("AGENT_MAX_TOKENS", "8000"))
# 每个用户每分钟最多请求数（防刷、控成本）
RATE_LIMIT_PER_MINUTE = int(os.getenv("AGENT_RATE_LIMIT", "30"))

# v1.5：写操作确认令牌有效期（秒）与签名密钥。
# 密钥留空时使用进程内随机密钥（重启后旧令牌失效）；多实例部署必须显式配置。
CONFIRM_TTL_SECONDS = int(os.getenv("AGENT_CONFIRM_TTL", "300"))
CONFIRM_SECRET = os.getenv("AGENT_CONFIRM_SECRET", "")

# v1.5：默认 Planner。README 一直写"默认 Hybrid"，但 v1.0 代码里 Orchestrator
# 默认用的是 LLMPlanner；这里改成真正可配置，默认 hybrid（规则命中 0 token）。
PLANNER = os.getenv("AGENT_PLANNER", "hybrid").strip().lower() or "hybrid"

# v1.5：监听地址与跨域来源不再硬编码。
SERVER_HOST = os.getenv("AGENT_HOST", "127.0.0.1")
SERVER_PORT = int(os.getenv("AGENT_PORT", "8010"))
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "AGENT_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if origin.strip()
]

# trace 落库（独立库，避免动 HRMS 业务表）
# 默认值里的密码是占位符，请通过 .env 的 AGENT_MYSQL_DSN 覆盖。
MYSQL_DSN = os.getenv(
    "AGENT_MYSQL_DSN",
    "mysql+pymysql://root:change-me@127.0.0.1:3306/hrms_agent?charset=utf8mb4",
)

TRACE_DIR = Path(os.getenv("AGENT_TRACE_DIR", str(BASE_DIR / "traces")))
TRACE_DIR.mkdir(parents=True, exist_ok=True)
AUDIT_PATH = BASE_DIR / "traces" / "audit.jsonl"

# 鉴权：正式模式必须带 JWT；DEMO_MODE 仅用于本地演示与评测
AUTH_REQUIRED = os.getenv("AGENT_AUTH_REQUIRED", "true").lower() in ("1", "true", "yes")
DEMO_MODE = os.getenv("AGENT_DEMO_MODE", "false").lower() in ("1", "true", "yes")

# 演示账号口令仅用于本地演示与评测，对应 init.sql seed 的演示数据。
# 注意：它必须与数据库口令不同——两者曾共用同一个弱口令并已泄露到公开历史。
DEMO_PASSWORD = os.getenv("HRMS_DEMO_PASSWORD", "Hrms@Demo2026")

DEMO_ACCOUNTS = {
    "manager": (os.getenv("HRMS_MANAGER_USER", "manager"), os.getenv("HRMS_MANAGER_PASSWORD", DEMO_PASSWORD)),
    "employee": (os.getenv("HRMS_EMPLOYEE_USER", "employee"), os.getenv("HRMS_EMPLOYEE_PASSWORD", DEMO_PASSWORD)),
}
