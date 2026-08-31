"""通用限流原语

WHY: 令牌桶是通用原语，大模型 / 飞书 / 其他外部限流都能复用。
     单独文件避免 ai_provider/base.py 超过 300 行。
"""
from __future__ import annotations

import threading
import time


class TokenBucket:
    """线程安全的令牌桶限流

    capacity:    桶容量
    refill_rate: 每秒补充令牌数

    使用：
        bucket = TokenBucket(capacity=60, refill_rate=1.0)
        if bucket.acquire(blocking=True, timeout=30):
            do_request()
    """

    def __init__(self, capacity: int, refill_rate: float):
        self._capacity = capacity
        self._rate = refill_rate
        self._tokens = float(capacity)
        self._last_refill = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        """取 1 个令牌

        :param blocking: True=阻塞等待；False=立刻返回
        :param timeout: 最长等待时间（None=无限）
        :return: True=拿到令牌；False=超时
        """
        with self._lock:
            self._refill()
            if self._tokens >= 1:
                self._tokens -= 1
                return True
            if not blocking:
                return False
            wait = (1 - self._tokens) / self._rate
            if timeout is not None and wait > timeout:
                return False
        # 释放锁后 sleep，避免阻塞其他线程
        if blocking:
            time.sleep(wait)
            with self._lock:
                self._refill()
                if self._tokens >= 1:
                    self._tokens -= 1
                    return True
                return False
        return False

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_refill
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        self._last_refill = now

    def available(self) -> float:
        """当前可用令牌数（监控/单测用）"""
        with self._lock:
            self._refill()
            return self._tokens
