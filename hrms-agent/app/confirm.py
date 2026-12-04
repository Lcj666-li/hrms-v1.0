"""写操作确认令牌（v1.5 新增）。

v1.0 的问题：`confirmed=true` 只是一个无状态标志。前端把原问题重发一次，
Agent 重新跑 Planner——如果这一轮规划出的工具或参数和用户看到的
`pending_action` 不一样（LLM 有波动、上下文变了），等于"确认的不是看到的那笔"。

v1.5 的做法：
1. 首次拦下写操作时，把「谁 + 哪个工具 + 哪些参数 + 过期时间」打包签名成
   confirm_token，连同 pending_action 一起返回；
2. 确认时前端必须回传这个 token；
3. 服务端验签、核对用户与角色、核对未过期、且**一次性使用**；
4. 验证通过后**直接执行 token 里记录的那次调用**，不再重新规划——
   用户确认的到底是什么，由签名保证，而不是由模型这一轮的心情决定。

令牌格式：base64url(payload_json) + "." + HMAC-SHA256(payload_json)
payload 对客户端是可见的（本来就是用户自己的数据），但改一个字节签名就对不上。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass

from app import config

# 确认令牌有效期（秒）：足够用户看清参数，又不至于长期有效被复用。
DEFAULT_TTL_SECONDS = 300


def _load_secret() -> bytes:
    configured = (config.CONFIRM_SECRET or "").strip()
    if configured:
        return configured.encode("utf-8")
    # 未配置时用进程内随机密钥：安全性不降，只是服务重启后旧 token 失效，
    # 用户重新问一次即可。生产环境建议显式配置，保证多实例互相认可令牌。
    return secrets.token_bytes(32)


_SECRET = _load_secret()


def _sign(raw: bytes) -> str:
    return hmac.new(_SECRET, raw, hashlib.sha256).hexdigest()


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


@dataclass(frozen=True)
class PendingAction:
    """一次待确认的写操作。"""

    tool: str
    args: dict
    user: str
    role: str
    expires_at: float


class ConfirmError(Exception):
    """确认令牌无效：签名不符、已过期、已使用或不属于当前用户。"""


class ConfirmStore:
    """签发 + 校验 + 单次消费确认令牌。"""

    def __init__(self, ttl_seconds: int | None = None) -> None:
        self.ttl_seconds = ttl_seconds or config.CONFIRM_TTL_SECONDS or DEFAULT_TTL_SECONDS
        self._used: dict[str, float] = {}

    def _prune_used(self, now: float) -> None:
        for token in [t for t, exp in self._used.items() if exp <= now]:
            self._used.pop(token, None)

    def issue(self, tool: str, args: dict, user: str, role: str) -> tuple[str, float]:
        """签发令牌，返回 (token, 过期时间戳)。"""

        expires_at = time.time() + self.ttl_seconds
        payload = {
            "tool": tool,
            "args": args,
            "user": user,
            "role": role,
            "exp": expires_at,
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        return f"{_b64encode(raw)}.{_sign(raw)}", expires_at

    def consume(self, token: str, user: str, role: str) -> PendingAction:
        """校验并消费令牌，返回当时记录的那次调用。

        校验失败抛 ConfirmError；成功后该 token 立即作废（防重放）。
        """

        if not token or "." not in token:
            raise ConfirmError("确认令牌缺失或格式错误")
        encoded, _, signature = token.rpartition(".")
        try:
            raw = _b64decode(encoded)
        except Exception as exc:  # base64 解码失败
            raise ConfirmError("确认令牌格式错误") from exc

        # 先验签，再解析内容：签名不过的 payload 一律不可信。
        if not hmac.compare_digest(_sign(raw), signature):
            raise ConfirmError("确认令牌签名无效，请重新发起")

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfirmError("确认令牌内容无法解析") from exc

        now = time.time()
        self._prune_used(now)
        expires_at = float(payload.get("exp") or 0)
        if expires_at <= now:
            raise ConfirmError("确认令牌已过期，请重新发起")
        if token in self._used:
            raise ConfirmError("确认令牌已被使用，请重新发起")
        if payload.get("user") != user or payload.get("role") != role:
            raise ConfirmError("确认令牌不属于当前用户，请重新发起")

        tool = payload.get("tool")
        args = payload.get("args")
        if not isinstance(tool, str) or not isinstance(args, dict):
            raise ConfirmError("确认令牌内容不完整")

        self._used[token] = expires_at
        return PendingAction(
            tool=tool,
            args=dict(args),
            user=user,
            role=role,
            expires_at=expires_at,
        )


CONFIRMS = ConfirmStore()
