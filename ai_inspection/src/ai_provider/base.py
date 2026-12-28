"""AIProvider 抽象基类 + BaseAIProvider 通用实现

WHY: 把 v1 zhipu_client.py 里的限流 / 重试 / JSON 解析 / 异常映射逻辑
     抽到基类，让 4 个子类只关心厂商特定的 base_url / model 配置。
     子类通过 `analyze()` 公共接口对外提供服务。

设计：
- AIProvider：纯抽象，定义 `analyze()` 接口
- AIResult：返回值 dataclass
- BaseAIProvider：实现 analyze() 的完整流程（限流 → 重试 → 解析）
- 4 个子类继承 BaseAIProvider，零代码扩展（构造时传 cfg 即可）

v2.4 增强：同厂商多 KEY 轮询
- 60+ 小区部署时，每小区启动随机选 1 个 KEY（概率均分）
- 限流器 / 信号量按 KEY 独立（一个 KEY 限流不影响其他 KEY）
- 429 / 5xx 触发切下个 KEY（轮询）
- 所有 KEY 失败 → 抛 AllKeysExhaustedError
"""
from __future__ import annotations

import base64
import json
import random
import re
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from openai import APIConnectionError, APITimeoutError, OpenAI

from src.scene_format import CATEGORY_HINT
from src.config import AIProviderConfig
from src.rate_limit import TokenBucket
from src.utils import (
    AIJSONError,
    AllKeysExhaustedError,
    ZhipuAuthError,
    ZhipuError,
    ZhipuRateLimitError,
    LocalModelLimitError,
    ZhipuServerError,
    ZhipuTimeoutError,
    compute_backoff,
    get_logger,
)

log = get_logger("ai_provider")

# 业务常量
STATUS_NORMAL = "正常"
STATUS_VIOLATION = "违规"
STATUS_UNCERTAIN = "无法判断"
STATUS_NO_IMAGE = "无相关图像"
# 保守策略：以下两种状态都当作 "正常" 处理（reference 业务规则 §9.2）
_TREAT_AS_NORMAL = {STATUS_UNCERTAIN, STATUS_NO_IMAGE}


# ─── 数据结构 ──────────────────────────────────────────────


#: v3.0.2 问题类别。环境分保洁、绿化，其余都算秩序。
CATEGORIES = ("保洁", "绿化", "秩序")



def normalize_category(value: Any) -> str:
    """模型给的类别归一：只认保洁 / 绿化 / 秩序（容忍「环境-保洁」「绿化类」这类写法），其余当没给"""
    v = str(value or "").strip()
    for c in CATEGORIES:
        if c in v:
            return c
    return ""


@dataclass
class AIResult:
    """大模型分析结果

    :param status: 正常 / 违规 / 无法判断 / 无相关图像
    :param reason: 大模型返回的判定理由
    :param raw: 原始 JSON 响应（调试用）
    :param bboxes: 异常点坐标 (v2.4.50+ 框选用) - 0-1000 归一化坐标
    """

    status: str
    reason: str
    raw: str
    bboxes: list = field(default_factory=list)  # v2.4.50+ 王大人: 框选画图用
    #: v2.9.3 违规复核：框画偏了、整图确认确有问题 —— 违规成立，但不知道在哪（bboxes 为空）
    unplaced: bool = False
    #: v3.0.2 问题类别：保洁 / 绿化 / 秩序（中台模式才让模型给，建天问单按它选分类）；没给是空串
    category: str = ""
    scenes: list | None = None
    matched_rule_codes: list[str] = field(default_factory=list)
    scene_outcomes: dict[str, str] = field(default_factory=dict)


@dataclass
class _Stats:
    """调用统计（线程安全）"""

    total: int = 0
    success: int = 0
    failed: int = 0
    rate_limited: int = 0
    json_errors: int = 0
    total_latency_ms: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, success: bool, latency_ms: int,
               rate_limited: bool = False, json_error: bool = False) -> None:
        with self._lock:
            self.total += 1
            self.total_latency_ms += latency_ms
            if success:
                self.success += 1
            else:
                self.failed += 1
            if rate_limited:
                self.rate_limited += 1
            if json_error:
                self.json_errors += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            total = self.total
            if total == 0:
                return {
                    "total": 0, "success": 0, "failed": 0,
                    "rate_limited": 0, "json_errors": 0,
                    "avg_latency_ms": 0, "success_rate": 0.0,
                }
            return {
                "total": total,
                "success": self.success,
                "failed": self.failed,
                "rate_limited": self.rate_limited,
                "json_errors": self.json_errors,
                "avg_latency_ms": self.total_latency_ms // total,
                "success_rate": self.success / total,
            }


# ─── 抽象基类 ──────────────────────────────────────────────


class AIProvider(ABC):
    """大模型厂商抽象接口

    WHY: 业务层（inspector.py）只依赖本接口，不关心具体厂商。
         切换厂商 = 改 config.yaml，业务代码零改动。
    """

    @abstractmethod
    def analyze(self, image_bytes: bytes, prompt: str, point_id: str = "") -> AIResult:
        """分析单张图片

        :param image_bytes: 图片二进制（jpg/png）
        :param prompt: 大模型提示词
        :param point_id: 点位 ID（可选；v2.1 结构化日志需要）
        :return: AIResult
        :raises AIJSONError: 大模型返回无法解析（业务可降级为"正常"）
        :raises ZhipuTimeoutError / ZhipuRateLimitError / ZhipuServerError: 可重试
        :raises ZhipuAuthError: 401 不可重试
        """

    def ask(self, image_bytes: bytes, prompt: str, point_id: str = "") -> str:
        """发一张图 + 提示词，原样返回模型输出（回答格式由调用方自己解析）

        报警事件化的裁局部比对用：它问的是「上次的问题还在吗」，回答不是 status/reason 格式。
        """
        raise NotImplementedError(f"{type(self).__name__} 不支持 ask()")


# ─── 通用实现（4 家厂商共用）────────────────────────────────


class BaseAIProvider(AIProvider):
    """4 家厂商的通用实现（限流 + 重试 + JSON 解析）

    WHY: 4 家都用 OpenAI 兼容协议，差异只在 base_url/model/api_key。
         把所有公共逻辑集中在此，子类仅需继承即可获得完整能力。

    公开方法：analyze()（实现 ABC）
    公开方法：treat_as_normal()（业务层判断保守策略）
    公开方法：get_stats()（监控用）
    公开方法：load_image_file()（便捷工具）

    私有方法：_call_with_retry() / _openai_compatible_analyze() /
              _map_exception() / _parse_response() / _save_bad_response()
    """

    def __init__(self, cfg: AIProviderConfig):
        self._cfg = cfg
        # ⭐v2.4：多 KEY 池（启动时随机选 1 个 KEY）
        self._key_pool: list[str] = cfg.get_all_keys()
        if not self._key_pool:
            raise ZhipuError(
                f"{cfg.type} 未配置任何 API KEY（api_keys / api_key 均空）"
            )
        self._key_idx: int = self._init_key_idx()
        self._key_lock = threading.Lock()  # KEY 切换并发安全
        # 默认 client（启动时选中的 KEY）
        self._client = OpenAI(
            api_key=self._key_pool[self._key_idx],
            base_url=cfg.base_url, max_retries=0,
        )
        # ⭐v2.4：限流器按 KEY 独立（一个 KEY 限流不影响其他 KEY）
        self._rate_limiters: dict[str, TokenBucket] = {
            k: TokenBucket(
                capacity=cfg.qpm_limit,
                refill_rate=cfg.qpm_limit / 60.0,
            )
            for k in self._key_pool
        }
        # ⭐v2.4：并发信号量按 KEY 独立
        self._concurrency_semaphores: dict[str, threading.Semaphore] = {
            k: threading.Semaphore(cfg.max_concurrency)
            for k in self._key_pool
        }
        # 默认 bucket / semaphore 指向当前 KEY（兼容旧测试访问）
        self._bucket = self._rate_limiters[self._key_pool[self._key_idx]]
        self._semaphore = self._concurrency_semaphores[self._key_pool[self._key_idx]]
        self._stats = _Stats()

    # ─── v2.4 多 KEY 池：内部辅助方法 ─────────────────────

    def _init_key_idx(self) -> int:
        """启动时随机选 1 个 KEY（60+ 小区概率均分）

        WHY: 随机分摊避免 N 个进程同时选中同一个 KEY。
             同一 KEY 在同一时刻被触发的概率 ≈ 1/N。
        """
        return random.randint(0, len(self._key_pool) - 1)

    def _current_key(self) -> str:
        """返回当前正在用的 KEY（锁内读取保证一致）"""
        with self._key_lock:
            return self._key_pool[self._key_idx]

    def _next_key(self) -> str:
        """轮询切到下一个 KEY（锁内原子切换）

        WHY: 一个 KEY 触发 429/5xx 时，轮询切到下个 KEY。
             不同 KEY 的限流器 / 信号量独立，互不干扰。

        v2.4：重建 OpenAI client（确保连接 / 鉴权 header 都换到新 KEY）
        """
        with self._key_lock:
            self._key_idx = (self._key_idx + 1) % len(self._key_pool)
            new_key = self._key_pool[self._key_idx]
            # 重建 client（新 KEY 的 api_key 生效）
            self._client = OpenAI(api_key=new_key, base_url=self._cfg.base_url, max_retries=0)
            # 同步默认 bucket / semaphore（兼容旧测试访问）
            self._bucket = self._rate_limiters[new_key]
            self._semaphore = self._concurrency_semaphores[new_key]
            return new_key

    @property
    def provider_type(self) -> str:
        """厂商类型（公开只读）

        WHY: v2.6 起 provider 实例会在运行时被整体替换（远端配置热切换），
             业务层若继续摸 `_ai._cfg.type` 这类私有属性，换实例后容易读到
             不一致的状态。对外只暴露这个属性。
        """
        return self._cfg.type

    def get_current_key(self) -> str:
        """对外暴露当前 KEY（监控 / 日志用）"""
        return self._current_key()

    def get_key_pool_size(self) -> int:
        """返回 KEY 池大小（监控用）"""
        return len(self._key_pool)

    # ─── 公开方法（API 契约）──────────────────────────────

    def analyze(self, image_bytes: bytes, prompt: str, point_id: str = "") -> AIResult:
        """分析图片（公开入口）

        每轮巡检只请求一次，异常交由巡检流水线上报。
        """
        return self._guarded_call(image_bytes, prompt, point_id, self._parse_response, single_attempt=True)

    def ask(self, image_bytes: bytes, prompt: str, point_id: str = "") -> str:
        """与 analyze 同一套限流、重试、切 KEY，只是不解析、原样返回模型输出"""
        return self._guarded_call(image_bytes, prompt, point_id, str)

    def _guarded_call(self, image_bytes: bytes, prompt: str, point_id: str, parse, single_attempt=False) -> Any:
        timeout = self._cfg.request_timeout_sec
        # 限流 + 并发：使用当前 KEY 的资源
        key = self._current_key()
        bucket = self._rate_limiters[key]
        semaphore = self._concurrency_semaphores[key]
        gate = getattr(self, "fleet_limit", None)
        managed = callable(getattr(gate, "budget", None))
        if managed:
            gate.budget(timeout, review=not single_attempt)
            timeout = gate.remaining(timeout)
            if timeout <= 0:
                gate.expire()
        if not bucket.acquire(blocking=True, timeout=timeout):
            raise LocalModelLimitError("ai_local_qpm", "客户端每分钟请求配额等待超时")
        if managed:
            timeout = gate.remaining(timeout)
            if timeout <= 0:
                gate.expire()
        if not semaphore.acquire(blocking=True, timeout=timeout):
            raise LocalModelLimitError("ai_local_concurrency", "客户端并发槽位等待超时")
        try:
            if single_attempt or managed:
                if managed:
                    timeout = self._cfg.request_timeout_sec
                started = time.monotonic()
                try:
                    content = self._openai_compatible_analyze(base64.b64encode(image_bytes).decode("ascii"), prompt, timeout)
                    result = parse(content)
                except Exception as exc:
                    self._stats.record(success=False, latency_ms=int((time.monotonic()-started)*1000),
                                       rate_limited=isinstance(exc, ZhipuRateLimitError), json_error=isinstance(exc, AIJSONError))
                    if isinstance(exc, (ZhipuRateLimitError, ZhipuServerError)) and len(self._key_pool) > 1:
                        self._next_key()  # 后续点位使用备用密钥，本轮不重发。
                    raise
                self._stats.record(success=True, latency_ms=int((time.monotonic()-started)*1000))
                return result
            return self._call_with_retry(image_bytes, prompt, timeout,
                                         point_id=point_id, parse=parse)
        finally:
            semaphore.release()

    def treat_as_normal(self, status: str) -> bool:
        """判断 status 是否应保守当作"正常"处理

        WHY: 业务规则（reference §9.2）—— "无法判断" / "无相关图像" 视为正常。
             inspector.py 在 catch AIJSONError 时也用同样的保守策略。
        """
        return status in _TREAT_AS_NORMAL

    def get_stats(self) -> dict[str, Any]:
        """获取调用统计（成功率、平均延迟、限流次数）

        v2.4 增强：返回 KEY 池信息（key_pool_size / current_key_prefix）
        """
        s = self._stats.snapshot()
        s["bucket_available"] = self._bucket.available()
        s["provider_type"] = self._cfg.type
        s["key_pool_size"] = len(self._key_pool)
        s["current_key_prefix"] = self._current_key()[:8]
        return s

    @staticmethod
    def load_image_file(path: str) -> bytes:
        """从文件读图片字节（业务便捷方法，跨平台用 pathlib）"""
        from pathlib import Path
        return Path(path).read_bytes()

    # ─── 内部方法：重试 + 调用 + 解析 ─────────────────────

    def _call_with_retry(
        self, image_bytes: bytes, prompt: str, timeout: float, point_id: str = "",
        parse=None,
    ) -> AIResult:
        """带重试的实际 API 调用（重试 5xx / 429 / 超时）

        WHY: 5xx / 429 / 超时都是临时性错误，重试可能成功；
             JSON 解析失败不重试（prompt 可能有问题，重试只会重复错误）。

        v2.4：增加 KEY 轮询
        - 429 / 5xx 时：先重试当前 KEY（max_retries 次），重试仍失败
          才切下个 KEY。所有 KEY 都失败 → 抛 AllKeysExhaustedError。
        - 1xx 超时：纯重试（仍是当前 KEY）—— 超时可能是网络抖动。

        v2.4 铁柱修复：每 KEY 独立 attempt 计数（切换 KEY 时重置），
        避免切 KEY 后多走一次重试导致 side_effects 耗尽。
        """
        parse = parse or self._parse_response
        image_b64 = base64.b64encode(image_bytes).decode("ascii")
        backoff_seq = self._cfg.retry_backoff
        last_err: Exception | None = None
        # ⭐v2.4 铁柱修复：每 KEY 独立 attempt 计数
        # 切 KEY 时重置为 0（一个 KEY 走 max_retries+1 次后切下个 KEY）
        key_attempt: dict[str, int] = {k: 0 for k in self._key_pool}
        max_attempts_per_key = self._cfg.max_retries + 1
        total_attempts = len(self._key_pool) * max_attempts_per_key
        switched_keys: set[str] = set()
        for attempt in range(total_attempts):
            current_key = self._current_key()
            t0 = time.monotonic()
            try:
                content = self._openai_compatible_analyze(image_b64, prompt, timeout)
                latency_ms = int((time.monotonic() - t0) * 1000)
                result = parse(content)
                self._stats.record(success=True, latency_ms=latency_ms)
                log.info(
                    "[step=2/3] AI 分析成功: point=%s key=%s status=%s dur=%dms",
                    point_id, current_key[:8], getattr(result, "status", "原文"), latency_ms,
                )
                return result
            except AIJSONError:
                # JSON 解析失败：不重试不切 KEY（prompt 问题）
                latency_ms = int((time.monotonic() - t0) * 1000)
                self._stats.record(
                    success=False, latency_ms=latency_ms, json_error=True,
                )
                log.warning(
                    "[step=2/3] AI 分析失败: point=%s key=%s err=JSON解析失败 dur=%dms (不重试)",
                    point_id, current_key[:8], latency_ms,
                )
                raise
            except ZhipuTimeoutError as e:
                # ⭐超时：重试当前 KEY（不切 KEY——可能是网络抖动）
                last_err = e
                latency_ms = int((time.monotonic() - t0) * 1000)
                self._stats.record(success=False, latency_ms=latency_ms)
                if attempt < total_attempts - 1:
                    delay = (backoff_seq[attempt % len(backoff_seq)]
                             if backoff_seq
                             else compute_backoff(attempt))
                    log.warning(
                        "[step=2/3] AI 超时: point=%s key=%s dur=%dms "
                        "(attempt %d, %.1fs 后重试)",
                        point_id, current_key[:8], latency_ms,
                        attempt + 1, delay,
                    )
                    time.sleep(delay)
                    continue
                log.warning(
                    "[step=2/3] AI 超时: point=%s key=%s 重试 %d 次仍失败",
                    point_id, current_key[:8], self._cfg.max_retries,
                )
                raise
            except (ZhipuRateLimitError, ZhipuServerError) as e:
                # ⭐v2.4：429 / 5xx 切下个 KEY
                last_err = e
                latency_ms = int((time.monotonic() - t0) * 1000)
                self._stats.record(
                    success=False, latency_ms=latency_ms,
                    rate_limited=isinstance(e, ZhipuRateLimitError),
                )
                # ⭐v2.4 铁柱修复：每 KEY 独立计数
                local_attempt = key_attempt.get(current_key, 0)
                key_attempt[current_key] = local_attempt + 1
                if local_attempt < self._cfg.max_retries:
                    delay = (backoff_seq[local_attempt]
                             if local_attempt < len(backoff_seq)
                             else compute_backoff(local_attempt))
                    log.warning(
                        "[step=2/3] AI 失败: point=%s key=%s err=%s dur=%dms "
                        "(本 KEY attempt %d/%d, %.1fs 后重试)",
                        point_id, current_key[:8], e, latency_ms,
                        local_attempt + 1, self._cfg.max_retries, delay,
                    )
                    time.sleep(delay)
                    continue
                # 当前 KEY 重试耗尽 → 切下个 KEY
                new_key = self._next_key()
                switched_keys.add(current_key)
                if new_key == current_key:
                    # KEY 池只有 1 个 KEY / 已轮了一圈
                    if len(self._key_pool) == 1:
                        # 单 KEY 模式 → 保持原有行为（抛原异常）
                        log.warning(
                            "[step=2/3] AI 失败: point=%s key=%s err=%s dur=%dms "
                            "(单 KEY 重试 %d 次仍失败)",
                            point_id, current_key[:8], e, latency_ms,
                            self._cfg.max_retries,
                        )
                        raise e
                    log.error(
                        "[step=2/3] AI 失败: point=%s 所有 KEY 重试耗尽，抛 AllKeysExhaustedError",
                        point_id,
                    )
                    raise AllKeysExhaustedError(
                        f"{self._cfg.type} 所有 KEY 重试耗尽，最后错误: {e}"
                    ) from e
                log.warning(
                    "[step=2/3] KEY 切换: %s -> %s (err=%s, attempt %d)",
                    current_key[:8], new_key[:8], e, attempt + 1,
                )
                # ⭐ 切 KEY 后重置新 KEY 的 attempt 计数（新 KEY 是首次调用）
                key_attempt[new_key] = 0
                continue
            except ZhipuAuthError:
                # 鉴权失败：不重试不切 KEY（KEY 本身错了）
                latency_ms = int((time.monotonic() - t0) * 1000)
                self._stats.record(success=False, latency_ms=latency_ms)
                log.warning(
                    "[step=2/3] AI 分析失败: point=%s key=%s err=鉴权失败 dur=%dms (不重试)",
                    point_id, current_key[:8], latency_ms,
                )
                raise

        if last_err:
            if len(self._key_pool) > 1:
                raise AllKeysExhaustedError(
                    f"{self._cfg.type} 所有 KEY 都失败: {last_err}"
                ) from last_err
            raise last_err
        raise ZhipuError(f"{self._cfg.type} 调用失败：未知原因")

    def _openai_compatible_analyze(
        self, image_b64: str, prompt: str, timeout: float,
    ) -> str:
        """OpenAI 兼容协议的实际 API 调用（4 家厂商统一）

        WHY: 智谱 / 通义 / 豆包 / 文心 都暴露 /chat/completions 端点
             且都接受 base64 编码的图片 url。协议相同，参数相同。
        """
        from contextlib import nullcontext
        with getattr(self, "fleet_limit", nullcontext()) as gate:
            if callable(getattr(gate, "remaining", None)):
                timeout = gate.remaining(timeout)
                if timeout <= 0:
                    raise ZhipuTimeoutError("本轮请求已过期")
            if getattr(self, "direct_ollama", False):
                from src.ollama_chat import analyze
                try:
                    return analyze(self._cfg.model, image_b64, prompt, timeout, self.inspection_options)
                except (TimeoutError, ValueError) as exc:
                    error = ZhipuTimeoutError if isinstance(exc, TimeoutError) else ZhipuError
                    raise error(str(exc)) from None
            return self._send_vision(image_b64, prompt, timeout)

    def _send_vision(self, image_b64, prompt, timeout):
        options = getattr(self, "inspection_options", None)
        try:
            resp = self._client.chat.completions.create(
                model=self._cfg.model,
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{image_b64}"
                            },
                        },
                    ],
                }],
                response_format={"type": "json_object"},
                **({"extra_body": options} if options else {}),
                timeout=timeout,
            )
        except Exception as e:  # openai SDK 异常统一映射到我们的异常层级
            raise self._map_exception(e) from e
        try:
            content = resp.choices[0].message.content
        except (AttributeError, IndexError, KeyError) as e:
            raise ZhipuError(
                f"{self._cfg.type} 返回结构异常: {e} | {resp}"
            ) from e
        if not content:
            raise ZhipuError(f"{self._cfg.type} 返回内容为空: {resp}")
        return content

    # ⭐ BUG 46: 关键词兜底用的措辞白名单
    # 必须是"明确表达该语义"的措辞，不能用裸关键词：
    # - 裸 "rate" 会命中 "generate"（模型侧 "failed to generate" 被误判为限流）
    # - 裸 "key"  会命中错误正文里普遍存在的 "api_key" 字段名
    _RATE_LIMIT_PHRASES = (
        "rate limit", "ratelimit", "rate_limit",
        "too many requests", "quota exceeded", "concurrency limit",
    )
    _AUTH_PHRASES = (
        "invalid api key", "incorrect api key", "invalid_api_key",
        "api key not valid", "invalid authentication",
        "unauthorized", "authentication", "authorization",
        "无效的 api key", "鉴权失败",
    )

    @staticmethod
    def _map_exception(e: Exception) -> ZhipuError:
        """把 openai SDK 异常映射到我们的异常层级

        分类优先级（⭐ BUG 46 修法）：
          1. SDK 的 status_code / 异常类型 —— 权威，无歧义
          2. 措辞白名单兜底 —— 仅用于非 openai SDK 抛出的异常

        WHY 要改：旧版是纯子串匹配，有两处会造成生产事故的误判——

        - `"key" in err_str` → 归为 ZhipuAuthError → **不重试、不切 KEY、直接放弃**。
          而 openai SDK 的 4xx/5xx 错误正文里普遍带 `api_key` 字段名，
          于是「服务端 500 且正文提到 api_key」会被当成鉴权失败而放弃重试。
          大模型配置改为从飞书多维表下发后，这条会放大成全网故障：
          某个 Key 粘贴时多个空格 → 返回的错误必然含 `api_key` 字样 →
          整个 KEY 池的轮询容错完全失效，日志却写着「鉴权失败」。

        - `"rate" in err_str` → 归为限流。而 "generate" 里就含 "rate"，
          模型侧 "failed to generate" 会被误判成限流去做退避重试。

        另外旧版把 "500"/"502" 当子串找，"timed out after 500ms" 这类文本
        也会命中；现在改为按独立数字（\b 边界）提取状态码。
        """
        # ── 1) SDK 权威信息优先 ──────────────────────
        status = getattr(e, "status_code", None)
        if isinstance(status, int):
            return BaseAIProvider._from_status(status, e)
        if isinstance(e, APITimeoutError):
            return ZhipuTimeoutError(f"请求超时: {e}")
        if isinstance(e, APIConnectionError):
            # 连接失败属可重试的临时故障（注意 APITimeoutError 是其子类，已在上面拦截）
            return ZhipuServerError(f"连接失败: {e}")

        # ── 2) 措辞兜底（非 SDK 异常，如自建 client / 单测桩）──
        err = str(e).lower()
        if "timeout" in err or "timed out" in err:
            return ZhipuTimeoutError(f"请求超时: {e}")
        m = re.search(r"\b([45]\d\d)\b", err)
        if m:
            return BaseAIProvider._from_status(int(m.group(1)), e)
        if any(p in err for p in BaseAIProvider._RATE_LIMIT_PHRASES):
            return ZhipuRateLimitError(f"限流: {e}")
        if any(p in err for p in BaseAIProvider._AUTH_PHRASES):
            return ZhipuAuthError(f"鉴权失败: {e}")
        return ZhipuError(f"调用异常: {e}")

    @staticmethod
    def _from_status(status: int, e: Exception) -> ZhipuError:
        """按 HTTP 状态码归类（⭐ BUG 46）

        重试语义：
          401/403 → 不重试不切 KEY（KEY 本身错了，换一个也未必对，且切了会掩盖问题）
          408/429 → 可重试；429 还会触发切 KEY
          5xx     → 可重试 + 切 KEY
          其余 4xx → 不可重试（参数错/模型不存在），但**不是鉴权失败**，
                     不能让它冒充 AuthError 把 KEY 轮询逻辑短路掉
        """
        if status in (401, 403):
            return ZhipuAuthError(f"鉴权失败({status}): {e}")
        if status == 408:
            return ZhipuTimeoutError(f"请求超时({status}): {e}")
        if status == 429:
            return ZhipuRateLimitError(f"限流({status}): {e}")
        if 500 <= status < 600:
            return ZhipuServerError(f"{status}: {e}")
        return ZhipuError(f"请求错误({status}): {e}")

    def _parse_response(self, content: str) -> AIResult:
        """解析 JSON 响应；解析失败抛 AIJSONError

        WHY: 4 家厂商约定返回 {"status": "...", "reason": "..."} 格式。
             解析失败不重试（prompt 可能有问题）—— 由业务层降级为"正常"。

        ⭐ BUG 45 修复（王大人 2026-07-14 17:00 拍板）：
        zhipu GLM-4.1V-Thinking-Flash 在 thinking 模式下偶发输出残缺：
        - 多了 <|begin_of_box|> 前缀（zhipu 内部 box 标记泄露）
        - 缺开头 {
        - 缺 "reason" 字段的开头引号（只输出 reason":"...）
        修法：_normalize_response() 容错修复 4 类异常，normalize 后再 json.loads。
        兜底：normalize 后仍解析失败时，用正则提取 reason/status/bboxes。
        """
        if not content:
            self._save_bad_response(content or "")
            raise AIJSONError("AI 返回内容为空")

        # ⭐ BUG 45: 先 normalize 修复残缺 JSON
        normalized = self._normalize_response(content)
        try:
            data = json.loads(normalized)
        except json.JSONDecodeError as e:
            # 兜底: 用正则提取 reason/status/bboxes
            extracted = self._extract_fields_fallback(normalized)
            if extracted is not None:
                log.warning(
                    "BUG 45: json.loads 失败, 改用正则提取: err=%s | raw=%s",
                    e, normalized[:200],
                )
                status, reason, bboxes = extracted
                return AIResult(status=status, reason=reason, raw=content, bboxes=bboxes)
            log.warning("返回非 JSON: %s | raw=%s", e, content[:200])
            self._save_bad_response(content)
            raise AIJSONError(f"JSON 解析失败: {e}") from e
        if not isinstance(data, dict):
            # 兜底: dict 形态不对也走正则
            extracted = self._extract_fields_fallback(normalized)
            if extracted is not None:
                status, reason, bboxes = extracted
                return AIResult(status=status, reason=reason, raw=content, bboxes=bboxes)
            self._save_bad_response(content)
            raise AIJSONError(f"返回非 dict: {data}")

        # 多标签结果需在点位侧按已绑定编码校验，不能依据模型自报的总状态派单。
        if isinstance(data.get("scenes"), list) and "status" not in data:
            return AIResult(status=STATUS_UNCERTAIN, reason="", raw=content, scenes=data["scenes"])

        status = str(data.get("status", "")).strip()
        reason = str(data.get("reason", "")).strip()

        if status not in (
            STATUS_NORMAL, STATUS_VIOLATION,
            STATUS_UNCERTAIN, STATUS_NO_IMAGE,
        ):
            log.warning("返回未知 status=%r, reason=%r", status, reason)
            status = STATUS_UNCERTAIN

        # v2.4.50+ 王大人: 解析 bboxes (智谱 GLM-4.6V 返回 0-1000 归一化坐标)
        bboxes_raw = data.get("bboxes", [])
        if not isinstance(bboxes_raw, list):
            bboxes_raw = []
        return AIResult(status=status, reason=reason, raw=content, bboxes=bboxes_raw,
                        category=normalize_category(data.get("category")),
                        scenes=data.get("scenes") if isinstance(data.get("scenes"), list) else None)

    @staticmethod
    def _normalize_response(content: str) -> str:
        """⭐ BUG 45: 修复 zhipu thinking mode 偶发输出的残缺 JSON

        处理 4 类异常（按顺序）：
        1. 去 <|begin_of_box|> / <|end_of_box|> 前缀后缀
        2. 缺开头 {  → 补 {
        3. "reason":"..." 缺引号  → 补 {"reason":
        4. 完全没有 { → 整段包成 {"reason": ..., "status": "无法判断"}

        对正常 JSON 输入完全无影响（prefix 已 { 就直接返回）。
        """
        if not content:
            return content
        s = content.strip()
        if s.startswith("```") and s.endswith("```"):
            s = s[3:-3].strip()
        # 1. 去 <|begin_of_box|> 前缀
        s = re.sub(r"<\|begin_of_box\|>\s*", "", s)
        # 2. 去 <|end_of_box|> 后缀
        s = re.sub(r"\s*<\|end_of_box\|>", "", s)
        # 3. 缺开头 { → 补 {
        if s and not s.startswith("{"):
            if s.startswith("reason") or s.startswith("'reason'") or s.startswith('"reason"'):
                # "reason":"..." → {"reason":"..." (缺 {)
                s = "{" + s
            else:
                # 找第一个 { 的位置
                idx = s.find("{")
                if idx > 0:
                    s = s[idx:]
                elif idx < 0:
                    # 完全没有 { → 包成保守结果
                    return (
                        '{"reason": ' + json.dumps(s, ensure_ascii=False)
                        + ', "status": "无法判断", "bboxes": []}'
                    )
        return s

    @staticmethod
    def _extract_fields_fallback(content: str) -> tuple[str, str, list] | None:
        """⭐ BUG 45 兜底: 用正则提取 reason/status/bboxes

        当 _normalize_response + json.loads 都失败时（如 } 缺失），
        用宽松正则从残缺文本里抠出 reason 字段值。

        返回 (status, reason, bboxes) 或 None（完全提取不出）。
        """
        if not content:
            return None
        # 提取 reason: 匹配 "reason"\s*:\s*"..." 或 'reason'\s*:\s*'...'
        m = re.search(
            r'["\']?reason["\']?\s*:\s*["\']([^"\']*)["\']',
            content,
        )
        if not m:
            return None
        reason = m.group(1).strip()
        # 提取 status
        status = STATUS_UNCERTAIN  # 保守
        m2 = re.search(
            r'["\']?status["\']?\s*:\s*["\']([^"\']*)["\']',
            content,
        )
        if m2:
            s = m2.group(1).strip()
            if s in (
                STATUS_NORMAL, STATUS_VIOLATION,
                STATUS_UNCERTAIN, STATUS_NO_IMAGE,
            ):
                status = s
        # 提取 bboxes (简化: 返回空, 框选不影响判定)
        return (status, reason, [])

    @staticmethod
    def _save_bad_response(content: str) -> None:
        """保存大模型坏样本到 /tmp/ai_inspection/bad_responses/

        WHY: 解析失败的样本是宝贵的调试材料，保留供人工分析。
             落盘失败不能阻塞业务（OSError 静默吞掉）。
        """
        from pathlib import Path
        try:
            d = Path("/tmp/ai_inspection/bad_responses")
            d.mkdir(parents=True, exist_ok=True)
            ts = int(time.time() * 1000)
            (d / f"bad_{ts}.txt").write_text(content, encoding="utf-8")
        except OSError:
            pass  # 静默：坏样本落盘失败不影响业务


# ─── 工厂方法 ──────────────────────────────────────────────


def get_ai_provider(cfg: AIProviderConfig) -> AIProvider:
    """根据 config 创建对应的 AIProvider 实例

    :param cfg: AIProviderConfig（type 决定具体实现）
    :return: AIProvider 实例
    :raises ConfigError: 未知厂商类型
    """
    # 延迟导入避免循环依赖
    from src.utils import ConfigError

    if cfg.type == "zhipu":
        from src.ai_provider.zhipu import ZhipuProvider
        return ZhipuProvider(cfg)
    if cfg.type == "tongyi":
        from src.ai_provider.tongyi import TongyiProvider
        return TongyiProvider(cfg)
    if cfg.type == "doubao":
        from src.ai_provider.doubao import DoubaoProvider
        return DoubaoProvider(cfg)
    if cfg.type == "wenxin":
        from src.ai_provider.wenxin import WenxinProvider
        return WenxinProvider(cfg)
    # 王大人 2026-07-10 13:52 拍板 (BUG 38b): 不支持的 type fallback 到 BaseAIProvider
    # 因为 4 家厂商差异只在 base_url/model/api_key, 用 OpenAI 兼容 SDK 任意 type 都能跑
    # 这样 openai / anthropic / azure / custom / moonshot / deepseek / kimi / ... 都能用
    return BaseAIProvider(cfg)
