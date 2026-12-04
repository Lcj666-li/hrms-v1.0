"""进程内失败限流：用于登录接口防爆破。

设计取舍：
- 只统计"失败"的尝试，登录成功后立即清空该 key 的记录，避免正常用户被误伤；
- 进程内滑动窗口，多实例部署需要网关或 Redis（与 Agent 侧限流同样的限制）；
- key 由调用方拼装（登录用 用户名 + 客户端 IP），命中后抛 429 并带 Retry-After。
"""

from __future__ import annotations

import time
from collections import deque


class FailureLimiter:
    """在 window_seconds 秒内最多允许 max_failures 次失败。"""

    def __init__(self, max_failures: int, window_seconds: int) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}

    def _prune(self, key: str, now: float) -> deque[float]:
        window = self._hits.setdefault(key, deque())
        while window and now - window[0] > self.window_seconds:
            window.popleft()
        if not window:
            # 空窗口顺手删掉 key，避免长期运行后字典无限增长。
            self._hits.pop(key, None)
            window = self._hits.setdefault(key, deque())
        return window

    def retry_after(self, key: str) -> int:
        """已超限时返回还需等待的秒数；未超限返回 0。"""

        now = time.time()
        window = self._prune(key, now)
        if len(window) < self.max_failures:
            return 0
        return int(self.window_seconds - (now - window[0])) + 1

    def record_failure(self, key: str) -> None:
        now = time.time()
        self._prune(key, now).append(now)

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)
