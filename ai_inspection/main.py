"""主程序入口：APScheduler 调度 + 异常兜底 + 优雅停机

WHY: 调度规则简单（点位级频率），用 APScheduler 即可。
     任何巡检周期异常都被 try-except 兜住，绝不让进程崩。

v2 增强：
- build_components 使用 get_ai_provider(cfg.ai_provider) 工厂方法
- 新增 --capture-source CLI 参数（覆盖 config）
- 新增 --inspection-unit CLI 参数（覆盖 config）

v2.3 增强（任务 1：频率字段生效 — 每个点位独立调度 Hot Queue）：
- build_per_point_scheduler：按 F_POINTS_FREQ 字段为每个点位创建独立 job
- 全局低频兜底 job：处理无 freq 字段的点位 + 定期刷新缓存 + 检测 revision 重建
- 热重载：点位/规则表 revision 变化时，移除所有 job 并按新点位重建
- parse_frequency 解析频率字段（支持 "30" / "30s" / "5min" / "1h"）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: F401  # 保留供其他模块引用 (inspector._inspect_point_phased 内部用)
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from apscheduler.executors.pool import ThreadPoolExecutor as APSThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler

from src.ai_provider import get_ai_provider
from src.config import AIProviderConfig, AppConfig
from src.feishu_api import FeishuAPI
from src.feishu_business import (
    get_active_points_for_units,
    get_ai_provider_override,
)
from src.feishu_constants import FIELDS
from src.inspector import Inspector
from src.notifier import Notifier
from src.rtsp_capture import RTSPCapture
from src.utils import (
    ConfigError,
    InspectionError,
    get_logger,
    parse_frequency,
    setup_logging,
)

log = get_logger("main")


# ─── 模块级锁: 防止 _safe_global_tick 与 _inspect_single_point 重建调度时产生 race condition ───
_scheduler_rebuild_lock = threading.Lock()


# ─── BUG 24 修复: 手动触发首次巡检的并发数 ──────────────
# 王大人 7/7 10:55 拍板: 智谱 AI API 并发过高会被限流, 14 个点位用 5 个并发保守
# 14/5=3 批, 总耗时 ≈ 3 * 25s = 75s (vs 串行 17 分钟)
# 留 4 个 apscheduler worker 缓冲, 远低于 9 的瞬时压力上限
MANUAL_TRIGGER_MAX_WORKERS = 2   # BUG 26 王大人 7/7 12:06 拍板: 3→2, 14/2=7 批 × 30s ≈ 210s, 智谱+飞书都不限流


# ─── 全局兜底首次执行标记 (BUG 19 修复) ──────────────
# 启动后第一次 _safe_global_tick 执行时, 如果 _points_cache is None,
# 仅加载点位到缓存, 不调用 _rebuild_scheduler_jobs。
# WHY: _point_table_revision 初始为 -1, 首次 _check_and_reload 后会从 -1 跳到真实值,
#      但此时 per-point 调度器已经被 build_per_point_scheduler 建好了,
#      再走 _rebuild_scheduler_jobs 会导致 14 个 add_job 全部 next_run_time=now()
#      只有前 7 个被触发, 后 7 个丢调度 (王大人 7/6 17:55 反馈)。
#      第二次执行时按正常流程重建 (revision 真变了才重建)。
_global_tick_first_run = True


# ─── CLI 解析 ──────────────────────────────────


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="AI 视频智能巡检系统",
    )
    p.add_argument(
        "--config", default="config.yaml",
        help="配置文件路径（默认 config.yaml）",
    )
    p.add_argument(
        "--once", action="store_true",
        help="只跑一次巡检周期后退出（用于调试/冒烟）",
    )
    p.add_argument(
        "--log-level", default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="日志级别（覆盖配置文件）",
    )
    p.add_argument(
        "--capture-source", default=None,
        choices=["camera", "screenshot"],
        help="截图源（覆盖 config.screenshot.source）",
    )
    p.add_argument(
        "--inspection-unit", default=None,
        help="巡检单位（v2.4.18+ 仅记录；改 config.yaml 即可）",
    )
    p.add_argument(
        "--as-service", action="store_true",
        help="以 Windows 服务方式运行（NSSM 注册时会带上；当前仅作标记）",
    )
    return p.parse_args()


# ─── 组件组装（依赖注入）─────────────────────────


# ─── v2.6 大模型配置远端化 ──────────────────────────

#: 远端配置的本地缓存文件名（放在 config/ 下，与 .env 同级同权限）
#: WHY 不放 logs/ 或 /tmp：缓存内容含 API KEY，权限要求与 .env 一致。
_AI_CACHE_NAME = "ai_provider.cache.json"


def _ai_cache_path(config_path: str) -> Path:
    """缓存文件路径：<config.yaml 所在目录>/config/ai_provider.cache.json"""
    return Path(config_path).resolve().parent / "config" / _AI_CACHE_NAME


def resolve_ai_config(
    cfg: AppConfig, feishu: FeishuAPI, config_path: str = "config.yaml",
) -> AIProviderConfig:
    """确定最终生效的大模型配置（v2.6）

    降级链（方案定稿 §6），任一级拿到完整可用配置即停：

      ① 飞书 models 表中本机地块那一行
      ② 本地缓存 config/ai_provider.cache.json（上次已知可用值）
      ③ 本地 config.yaml + .env（type/base_url/model 来自 yaml，KEY 来自环境变量）

    设计要点：
    - **全有或全无**：远端行不合法（身份字段缺失 / 非 https / KEY 池空）
      整行作废走下一级，绝不让半套配置生效。
    - **只有成功才写缓存**：缓存语义是"上次已知可用值"。
    - **最终仍要有 KEY**：validate() 里为远端加载放宽了 KEY 校验，
      校验点后移到这里 —— 三级都拿不到 KEY 时拒绝启动，不是取消校验。

    :raises ConfigError: 三级降级后仍无可用 API KEY
    """
    if not cfg.feishu.tables.models:
        return cfg.local_ai()               # 未配置该表 → 特性关闭（不改基准）

    # ⭐ 一律用本地原始快照做基准与兜底，绝不能用 cfg.ai_provider ——
    # 热切换后者已被替换成远端配置，会导致"回落本地"退到上次的远端值。
    #
    # 在这里自钉而不是靠调用方：本函数的首次调用必然发生在任何热切换之前
    # （启动时 build_components 调一次），所以此刻的 ai_provider 就是本地值。
    # 放在调用方钉容易漏 —— 手工构造 AppConfig 的路径就会绕过去。
    if cfg.local_ai_provider is None:
        cfg.local_ai_provider = cfg.ai_provider
    local = cfg.local_ai_provider
    site, src = cfg.resolve_site_name()
    if src != "config.site_name" and site:
        log.warning("v2.6: site_name 未配置，%s → %r", src, site)
    log.info("v2.6: 本机地块 = %r（来源: %s）", site, src)

    cache = _ai_cache_path(config_path)

    # ① 远端
    #
    # ⭐ 关键区分：「读不到」与「明确不用」是两回事，降级路径不同。
    #
    #   - 抛异常（飞书不可达 / API 出错）= 读不到 → 缓存是对的兜底，
    #     缓存语义就是"上次已知可用值"。
    #   - 返回 None（状态=无效 / 该行未填 / 表里没有本地块）= 飞书**明确表示**
    #     本地块不受远端管理 → 必须直接回落本地，并**清掉缓存**。
    #     否则「状态=无效」这个就地回滚开关会被陈旧缓存架空：
    #     运营把某地块置为无效想回滚，进程却继续用缓存里的旧远端配置。
    #     清缓存还让这个回滚是持久的 —— 之后飞书即使挂了也不会把它捡回来。
    try:
        remote = get_ai_provider_override(feishu, site)
    except Exception as e:  # 远端任何问题都不能挡住启动
        log.warning("v2.6: 远端大模型配置读取失败（%s），尝试本地缓存", e)
    else:
        if remote is None:
            _drop_ai_cache(cache)
            return _local_or_raise(cfg, site, "飞书明确本地块不使用远端配置")
        try:
            merged = local.with_overrides(remote)
        except ConfigError as e:
            # 行填错了（缺字段 / 非 https）—— 属失败而非指令，缓存仍是合理兜底
            log.error("v2.6: 地块 %r 的远端配置不合法（%s），尝试本地缓存", site, e)
        else:
            _warn_if_url_off_whitelist(merged)
            _write_ai_cache(cache, remote)
            log.info(
                "v2.6: 使用远端大模型配置 provider=%s model=%s keys=%d "
                "timeout=%ds qpm=%d conc=%d",
                merged.type, merged.model, len(merged.get_all_keys()),
                merged.request_timeout_sec, merged.qpm_limit, merged.max_concurrency,
            )
            return merged

    # ② 本地缓存（仅用于"读不到"或"填错了"，不用于"明确不用"）
    try:
        if cache.exists():
            merged = local.with_overrides(
                json.loads(cache.read_text(encoding="utf-8")),
            )
            _warn_if_url_off_whitelist(merged)
            log.warning(
                "v2.6: 使用本地缓存的大模型配置（上次已知可用值）model=%s keys=%d",
                merged.model, len(merged.get_all_keys()),
            )
            return merged
    except Exception as e:
        log.warning("v2.6: 本地缓存不可用（%s）", e)

    # ③ 本地 config.yaml + .env
    return _local_or_raise(cfg, site, "远端与缓存均不可用")


def _local_or_raise(cfg: AppConfig, site: str, why: str) -> AIProviderConfig:
    """回落到 config.yaml + .env；若连本地都没有 KEY 则拒绝启动

    WHY 要 raise：validate() 里为"KEY 可能来自远端"放宽了启动校验，
    校验点后移到这里 —— 是**后移**不是取消。
    """
    local = cfg.local_ai()
    if not local.get_all_keys():
        raise ConfigError(
            f"大模型 API KEY 三级降级后仍为空（{why}）："
            f"飞书 models 表无地块 {site!r} 的可用配置、无可用本地缓存、"
            "config.yaml/.env 也未配置 KEY"
        )
    log.warning(
        "v2.6: 回落 config.yaml 内置大模型配置（%s）model=%s",
        why, local.model,
    )
    return local


def _drop_ai_cache(path: Path) -> None:
    """清掉远端配置缓存（地块被明确移出远端管理时）"""
    try:
        if path.exists():
            path.unlink()
            log.info("v2.6: 已清除大模型配置缓存 %s", path)
    except OSError as e:
        log.warning("v2.6: 清除缓存失败（不影响运行）: %s", e)


def _warn_if_url_off_whitelist(ai_cfg: AIProviderConfig) -> None:
    """base_url 不在白名单时告警（不拦截）

    WHY 要告警：Key 与 base_url 同在表的一行里，能改表的人可以把
    base_url 指向自有端点，摄像头截图会连同 API Key 一起发过去。
    自建/私有化端点是合理场景，所以不拦截，但必须在日志里留痕。
    """
    if not ai_cfg.url_in_whitelist():
        log.warning(
            "v2.6 ⚠ 安全提示：base_url=%r 不在已知厂商白名单内。"
            "若非自建端点，请立即核查模型配置表是否被篡改。",
            ai_cfg.base_url,
        )


def _write_ai_cache(path: Path, remote: dict) -> None:
    """写缓存（失败不阻塞启动）"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(remote, ensure_ascii=False, indent=2), encoding="utf-8",
        )
    except OSError as e:
        log.warning("v2.6: 写大模型配置缓存失败（不影响运行）: %s", e)


# ─── v2.6 热切换 ────────────────────────────────────
#
# WHY 用 TTL 而不是表 revision：get_table_revision() 是 list_fields +
# 全表 list_records，而模型配置表只有百来行且几乎不变，直接 list_records
# 更便宜。600s × 60 进程 = 360 次/小时，飞书配额毫无压力。
_AI_CFG_TTL_SEC = 600

_ai_swap_lock = threading.Lock()
_ai_cfg_last_check: float = 0.0
_ai_cfg_fingerprint: tuple | None = None
#: main() 里记下配置文件路径，供全局兜底 job 定位缓存文件
_config_path: str = "config.yaml"


def _ai_config_fingerprint(ai_cfg: AIProviderConfig) -> tuple:
    """配置指纹：任一项变化即需重建 provider

    KEY 用 sha256 前 16 位而非明文 —— 指纹会进日志。
    """
    joined = "|".join(sorted(ai_cfg.get_all_keys()))
    return (
        ai_cfg.type, ai_cfg.base_url, ai_cfg.model,
        hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16],
        ai_cfg.request_timeout_sec, ai_cfg.qpm_limit, ai_cfg.max_concurrency,
    )


def _maybe_swap_ai_provider(inspector: Inspector) -> bool:
    """按 TTL 复查远端大模型配置，有变化则重建 provider 并原子替换

    :return: 是否真的发生了切换

    为什么必须**重建实例**而不是改字段：BaseAIProvider.__init__ 里就把
    OpenAI client、每 KEY 的 TokenBucket 与 Semaphore 都建好了，
    改 cfg 的字段不会让它们生效。

    ⚠️ 已知且可接受的瑕疵：替换的瞬间，正在跑的 pipeline 线程持有的仍是旧
    引用，会用旧配置跑完当前这批（这正是我们要的"周期边界生效"）；但新旧
    两个 provider 的令牌桶会并存数秒，此期间实际 QPM 可能短暂翻倍。
    600 秒才可能发生一次，可接受 —— 排查限流时若看到瞬时超额，先看这里。

    任何一步失败都保持旧 provider 继续跑：热切换失败绝不能让巡检停摆。
    """
    global _ai_cfg_last_check, _ai_cfg_fingerprint
    cfg = inspector._cfg
    if not cfg.feishu.tables.models:
        return False
    with _ai_swap_lock:
        now = time.monotonic()
        if _ai_cfg_last_check and now - _ai_cfg_last_check < _AI_CFG_TTL_SEC:
            return False
        _ai_cfg_last_check = now
        try:
            new_cfg = resolve_ai_config(cfg, inspector._feishu, _config_path)
        except Exception as e:
            log.error("v2.6 热切换：解析配置失败，保持现有 provider: %s", e)
            return False
        fingerprint = _ai_config_fingerprint(new_cfg)
        if fingerprint == _ai_cfg_fingerprint:
            log.debug("v2.6 热切换：配置未变化")
            return False
        try:
            new_ai = get_ai_provider(new_cfg)
        except Exception as e:
            log.error(
                "v2.6 热切换：新配置构造 provider 失败，保持旧实例继续跑: %s", e,
            )
            return False
        old = cfg.ai_provider
        # 顺序有讲究：先换 AppConfig 那份，再换 provider 实例。
        # inspector.py 的 max_workers 读的是 cfg.ai_provider.max_concurrency，
        # 不是 provider 内部值，两处必须一起换。
        cfg.ai_provider = new_cfg
        inspector._ai = new_ai          # 引用赋值，原子
        _ai_cfg_fingerprint = fingerprint
        log.warning(
            "v2.6 热切换生效：%s/%s → %s/%s | keys %d→%d "
            "timeout %d→%d qpm %d→%d conc %d→%d",
            old.type, old.model, new_cfg.type, new_cfg.model,
            len(old.get_all_keys()), len(new_cfg.get_all_keys()),
            old.request_timeout_sec, new_cfg.request_timeout_sec,
            old.qpm_limit, new_cfg.qpm_limit,
            old.max_concurrency, new_cfg.max_concurrency,
        )
        return True


def build_components(
    cfg: AppConfig,
    config_path: str = "config.yaml",
) -> tuple[FeishuAPI, Any, RTSPCapture, Notifier | None]:
    """构造外部依赖适配器

    WHY: 依赖注入便于单测时用 mock 替换。
         ai_provider 用工厂方法创建（4 选 1）。

    v2.6: FeishuAPI 先构造，再用它读远端大模型配置 —— 两者无循环依赖，
          飞书凭证始终来自本地，不受远端影响。
    """
    global _ai_cfg_last_check, _ai_cfg_fingerprint, _config_path
    _config_path = config_path
    feishu = FeishuAPI(cfg.feishu)
    cfg.ai_provider = resolve_ai_config(cfg, feishu, config_path)
    ai = get_ai_provider(cfg.ai_provider)
    # 记下启动时的指纹与时刻，让首次热切换检查发生在一个完整 TTL 之后，
    # 而不是进程刚起来就再查一次飞书。
    _ai_cfg_fingerprint = _ai_config_fingerprint(cfg.ai_provider)
    _ai_cfg_last_check = time.monotonic()
    rtsp = RTSPCapture(cfg.screenshot, feishu=feishu)
    notifier: Notifier | None = None
    if cfg.notifier.enabled:
        notifier = Notifier(cfg.notifier)
    return feishu, ai, rtsp, notifier


# ─── 单次巡检（用于 --once 和测试）────────────────


def run_once(
    inspector: Inspector, notifier: Notifier | None,
) -> int:
    """跑一次巡检周期，返回退出码（0=成功，1=失败）"""
    log.info("========== 开始单次巡检 ==========")
    t0 = time.monotonic()
    try:
        report = inspector.run_cycle()
    except Exception as e:  # 兜底：run_cycle 内部已 try-except，这里是最后防线
        log.exception("巡检周期异常")
        if notifier:
            notifier.alert("巡检周期失败", str(e))
        return 1
    duration = time.monotonic() - t0
    log.info("========== 巡检完成 (%ds) ==========", int(duration))
    if notifier:
        try:
            notifier.push_summary(report)
        except Exception as e:
            log.warning("推送摘要失败: %s", e)
    return 0


# ─── Per-Point 调度（v2.3 任务 1）─────────────────


def _resolve_point_frequency(
    point: dict,
    default_sec: int,
    min_sec: int,
) -> int:
    """解析单点位的频率（秒）

    :param point: 点位 dict（含 fields 字段）
    :param default_sec: 默认频率（点位无 freq 字段时用）
    :param min_sec: 最小频率（防误配）
    :return: 频率（秒）
    """
    raw = point.get("fields", {}).get(FIELDS.F_POINTS_FREQ)
    if raw is None or raw == "":
        freq_sec = default_sec
    else:
        try:
            freq_sec = parse_frequency(raw)
        except Exception as e:
            log.warning(
                "点位 %s 频率字段 parse 失败: %s | raw=%r，使用默认 %ds",
                point.get("record_id"), e, raw, default_sec,
            )
            freq_sec = default_sec
    if freq_sec < min_sec:
        log.warning(
            "点位 %s 频率 %ds < 最小限制 %ds，已修正为 %ds",
            point.get("record_id"), freq_sec, min_sec, min_sec,
        )
        freq_sec = min_sec
    return freq_sec


def _inspect_single_point(inspector: Inspector, point_id: str) -> None:
    """单点位巡检（被调度器调用）

    WHY: 频率独立调度后，每个 job 只跑自己负责的点位。
         复用 inspector 内部缓存（rules / workorder_ids）避免重复查询。

    :param inspector: Inspector 实例
    :param point_id: 点位 record_id
    """
    try:
        # 从缓存里查这个点位
        point = inspector._points_cache_by_id.get(point_id) if inspector._points_cache_by_id else None
        if not point:
            log.warning("点位 %s 不在缓存，跳过本次调度", point_id)
            return
        # 确保规则缓存有
        if not inspector._rules_cache:
            # 重新拉一次
            rule_ids = list({
                Inspector._extract_link_id(p.get("fields", {}).get(FIELDS.F_POINTS_RULE))
                for p in inspector._points_cache or []
            } - {None})
            from src.feishu_business import get_rules_by_ids
            try:
                inspector._rules_cache = get_rules_by_ids(inspector._feishu, rule_ids)
            except InspectionError as e:
                log.error("加载规则失败，跳过点位 %s: %s", point_id, e)
                return
        # v2.4.50+ 王大人: 删了工单缓存 (工单表由王大人在多维表格里用自动化生成)
        # BUG 35 修法 (王大人 2026-07-08 11:25 拍板): 后续周期也走 BUG 32+34 pipeline 模式
        # 之前 _inspect_point 走 get_latest + _sm.decide + _execute_action 旧状态机,
        # 与 build_per_point_scheduler 首次触发的 _inspect_point_phased 行为不一致
        # (首次走 BUG 32 pipeline + BUG 34 简化覆盖, 后续走旧 3 步 + 状态机 + NOOP 旧措辞)。
        # 统一改为 _inspect_point_phased([point], rules), 单点位走 3 阶段流水线,
        # 行为与首次启动完全一致:
        #   - 不查 get_latest_record_for_point_rule
        #   - 不调 _sm.decide
        #   - 不调 _execute_action
        #   - 阶段 3 走 BUG 34 简化: upload → inline decide_simple → atomic create_record
        triggered = inspector._inspect_point_phased(
            [point], inspector._rules_cache,
        )
        if triggered <= 0:
            log.debug("点位 %s 调度触发: pipeline 跳过 (triggered=%d)", point_id, triggered)
        else:
            log.info("点位 %s 调度触发: pipeline 完成 (triggered=%d)", point_id, triggered)
    except Exception as e:
        log.exception("点位 %s 调度失败: %s", point_id, e)


def _add_per_point_jobs(
    scheduler: BlockingScheduler,
    inspector: Inspector,
    points: list[dict],
) -> int:
    """为每个点位添加调度 job

    :return: 成功添加的 job 数
    """
    default_sec = inspector._cfg.schedule.default_point_freq_sec
    min_sec = inspector._cfg.schedule.min_point_freq_sec
    added = 0
    n = 0
    n_total = len([p for p in points if p.get("record_id")])
    for point in points:
        point_id = point.get("record_id")
        if not point_id:
            continue
        freq_sec = _resolve_point_frequency(point, default_sec, min_sec)
        job_id = f"point_{point_id}"
        # 如果同 id 已存在，先移除（防重）
        try:
            scheduler.remove_job(job_id)
        except Exception:
            pass
        try:
            # BUG 23 修复: 不再传 next_run_time=now(), 改为不传 (None)
            # 原因 (王大人 7/7 10:17 反馈): apscheduler 瞬时处理上限只有 9 个 job,
            # 不管怎么分批 (1 个一批 + 200ms 间隔 BUG 22) 怎么间隔,
            # 14 个 job 里前 9 个能跑, 第 10-14 个全部被 apscheduler 吞掉。
            # 证据 (王大人 7/7 10:17:26 日志): 14 个 add_job 实际只触发 9 个,
            # 5 个丢调度 (recvozJJ9Zo8uo, recvozJJ9Zzhtr, recvnws4ujKxZq,
            # recvnxb5o9B2Dd, recvnxb6nmuMUy)。
            # 修法: 不强制 next_run_time, 让 job 按 freq_sec 周期自然运行。
            # 首次触发由 build_per_point_scheduler 手动调用 _inspect_single_point 完成,
            # 走正常的截图→AI→写飞书流程 (不再依赖 apscheduler 的即时触发)。

            # BUG 44 修复: 错开 next_run_time (防御性), 避免 26 个 job 同一秒触发
            # 原因 (王大人 7/14 15:42 拍板): 即使配了 ThreadPoolExecutor(max_workers=50),
            # 极端情况 (100 小区/2500 点位) 仍可能瞬时密集触发, 错开 2s/个更稳。
            # 蔷薇苑 26 个点位错开 50s, 全部进入正常调度。
            _stagger = n * 2
            n += 1
            _next_run = datetime.now() + timedelta(seconds=freq_sec + _stagger)
            scheduler.add_job(
                _inspect_single_point,
                "interval",
                seconds=freq_sec,
                id=job_id,
                args=[inspector, point_id],
                max_instances=1,         # 同点位同时只跑 1 次
                coalesce=True,           # 错过的周期合并
                next_run_time=_next_run, # BUG 44: 错开 2s/个
            )
            log.info(
                "点位 %s 调度: 每 %ds (BUG 23: 首次触发由 build_per_point_scheduler 手动调用, BUG 44: 错开 %ds, 索引 %d/%d)",
                point_id, freq_sec, _stagger, n, n_total,
            )
            added += 1
        except Exception as e:
            # BUG 18 修复: 捕获 ConflictingIdError 等异常,
            # 避免单个点位失败打断整个重建流程, 且不再被静默吞掉
            log.exception("点位 %s 调度添加失败: %s | freq=%ds", point_id, e, freq_sec)
    return added


def _rebuild_scheduler_jobs(
    scheduler: BlockingScheduler,
    inspector: Inspector,
    new_points: list[dict],
) -> None:
    """重建调度 jobs：清理不在新点位列表里的旧 jobs, 添加/更新新点位的 jobs。

    WHY: 替代 remove_all_jobs() 避免与正在运行的 _inspect_single_point 产生 race condition。
    BUG 18 修复: remove_all_jobs() 会原子性地移除所有 jobs（含正在跑的）,
    随后 _add_per_point_jobs add_job 时旧 job 还未释放锁 → ConflictingIdError,
    导致部分点位 add 失败被静默吞掉。
    """
    new_job_ids = {f"point_{p.get('record_id')}" for p in new_points if p.get("record_id")}
    # 1) 清理不在新点位列表里的旧 jobs (点位移除/重命名场景)
    for job in scheduler.get_jobs():
        if job.id.startswith("point_") and job.id not in new_job_ids:
            try:
                scheduler.remove_job(job.id)
            except Exception as e:
                log.warning("清理旧 job 失败 %s: %s", job.id, e)
    # 2) 添加/更新新点位的 jobs (内部 add_job 已用 try/except 包裹)
    _add_per_point_jobs(scheduler, inspector, new_points)


def _safe_global_tick(
    inspector: Inspector,
    scheduler: BlockingScheduler,
) -> None:
    """全局兜底 job：负责热重载检测 + 缓存刷新 + 调度重建

    职责：
    1) 调用 inspector._check_and_reload() 检测 revision 变化
    2) 刷新 workorder 缓存（防止工单去重缓存长期不更新）
    3) 若点位缓存被清空（revision 变化），从 API 重新拉点位 + 重建 jobs

    BUG 18 修复：整个函数体用 _scheduler_rebuild_lock 保护，避免与
    正在运行的 _inspect_single_point 产生 race condition。

    BUG 19 修复：首次执行（_global_tick_first_run=True）时,
    如果 _points_cache is None, 仅加载点位到缓存, 不重建调度。
    WHY: 启动后 _point_table_revision=-1, 首次 _check_and_reload() 会
         跳到真实 revision 值, 判定 "变化", _points_cache 被设为 None。
         但此时 build_per_point_scheduler 已经建好 per-point 调度器,
         再 _rebuild_scheduler_jobs 会 14 个 add_job 全部 next_run_time=now()
         → 前 7 个触发, 后 7 个丢调度。首次仅刷缓存, 第二次才允许重建。
    """
    global _global_tick_first_run
    # v2.6 热切换：放在调度锁**之外**——它要访问飞书，可能耗时数秒，
    # 不该延长 _scheduler_rebuild_lock 的持有时间。自带 try/except 与
    # TTL 节流，失败不影响后续的点位热重载。
    try:
        _maybe_swap_ai_provider(inspector)
    except Exception as e:
        log.exception("v2.6 热切换检查异常（不影响巡检）: %s", e)
    try:
        with _scheduler_rebuild_lock:
            # 1) revision 检查
            inspector._check_and_reload()
            # 2) v2.4.50+ 王大人: 删了 workorder 缓存
            # 3) 若点位缓存被清空（revision 变化或首次启动），重新加载 + 重建 jobs
            if inspector._points_cache is None:
                try:
                    _units_list = [u.strip() for u in ",".join(inspector._cfg.inspection_units).replace("，", ",").split(",") if u.strip()]
                    new_points = get_active_points_for_units(
                        inspector._feishu, _units_list,
                    )
                except InspectionError as e:
                    log.error("全局兜底：加载点位失败: %s", e)
                    return
                inspector._points_cache = new_points
                inspector._points_cache_by_id = {p["record_id"]: p for p in new_points}
                # BUG 19 修复: 首次执行仅刷缓存, 不重建调度 (per-point 调度器已建好)
                if _global_tick_first_run:
                    _global_tick_first_run = False
                    log.info(
                        "全局兜底：首次执行, 已加载点位缓存 (%d 个), 跳过重建调度",
                        len(new_points),
                    )
                    return
                # 重建 jobs (不使用 remove_all_jobs, 避免 race condition)
                _rebuild_scheduler_jobs(scheduler, inspector, new_points)
                # 重新加全局兜底（自己）
                _schedule_global_tick(scheduler, inspector)
                log.info(
                    "全局兜底：已重建调度（%d 个点位）", len(new_points),
                )
    except Exception as e:
        log.exception("全局兜底执行失败: %s", e)


def _schedule_global_tick(
    scheduler: BlockingScheduler,
    inspector: Inspector,
) -> None:
    """注册全局兜底 job"""
    if scheduler.get_job("global_tick") is not None:
        scheduler.remove_job("global_tick")
    # 全局兜底频率 = 默认点位频率 / 2（确保缓存刷新比点位巡检更频繁）
    # 兜底频率不能 < 60 秒（防止太频繁的 API 调用）
    fallback_sec = max(
        60, inspector._cfg.schedule.default_point_freq_sec // 2,
    )
    scheduler.add_job(
        _safe_global_tick,
        "interval",
        seconds=fallback_sec,
        id="global_tick",
        args=[inspector, scheduler],
        max_instances=1,
        coalesce=True,
        next_run_time=datetime.now(),
    )
    log.info("全局兜底调度: 每 %ds", fallback_sec)


def build_per_point_scheduler(
    inspector: Inspector,
    points: list[dict],
) -> BlockingScheduler:
    """按点位频率独立调度（v2.3 任务 1）

    WHY: 不同点位有不同的巡检频率需求（地下车库 5min，大堂 30min）。
         v2.2 用全局 interval_minutes 一刀切，配置了 freq=300（5min）的
         点位被强制按 10min 跑。v2.3 改为 per-point 调度。

    :param inspector: Inspector 实例
    :param points: 点位列表
    :return: 配置好的 BlockingScheduler
    """
    # BUG 44 修复: 配 ThreadPoolExecutor + misfire_grace_time
    # 原因 (王大人 7/14 15:42 拍板): apscheduler 默认 ThreadPoolExecutor(max_workers=10),
    # 26 个 job 同一秒触发时 10 个 worker 启动后 16 个进 queue 等待,
    # 前 10 个跑 ~20s 后 16 个启动, 但 misfire_grace_time=1 (默认 1 秒) → 16 个被
    # 误判 missed drop。修法: max_workers=50 (100 小区也够) + misfire_grace_time=30。
    # 修法 A: 配 executor (核心修法)
    scheduler = BlockingScheduler(
        timezone="Asia/Shanghai",
        executors={
            "default": APSThreadPoolExecutor(max_workers=50),
        },
        job_defaults={
            "coalesce": True,         # 错过的周期合并
            "max_instances": 1,        # 同点位同时只跑 1 次
            "misfire_grace_time": 30,  # BUG 44: 30s grace, 避免误判 missed
        },
    )
    # 把点位灌到 inspector 缓存
    inspector._points_cache = list(points)
    inspector._points_cache_by_id = {p["record_id"]: p for p in points}
    # 为每个点位加 job (BUG 23: 首次触发走手动调用, BUG 44: 错开 2s/个)
    added = _add_per_point_jobs(scheduler, inspector, points)
    # 注册全局兜底（热重载 + 缓存刷新）
    _schedule_global_tick(scheduler, inspector)
    # BUG 23 修复: 手动触发每个点位的首次巡检
    # WHY: apscheduler 瞬时处理上限只有 9 个 job (王大人 7/7 10:17 证据),
    #      不能再靠 next_run_time=now() 让 apscheduler 同时处理 14 个 job
    #      (上次的 1 个一批 + 200ms 间隔 BUG 22 修法仍不够)。
    #      改为: _add_per_point_jobs 不传 next_run_time, job 按 freq_sec 周期自然运行,
    #      首次巡检在调度器启动前手动调用 _inspect_single_point 触发,
    #      走正常的截图→AI→写飞书流程 (不再依赖 apscheduler 即时调度)。

    # BUG 24 修复: 手动触发改为 ThreadPoolExecutor 并发执行 (王大人 7/7 10:55 拍板)
    # WHY: BUG 23 修法是逐个串行调用 _inspect_single_point, 14 个点位共 17 分钟
    #      (王大人 7/7 10:38:22 证据: 每点 ~2 分钟, 14 点 = 28 分钟)。
    #      BUG 23 修法丢掉了原 9 点位并发的能力 (王大人贴的 7/7 10:37:26 之前版本日志:
    #      9 点位 27s 跑完, BUG 23 改成 17+ 分钟)。
    #      BUG 24/25/26 修法: ThreadPoolExecutor 包整个 _inspect_single_point,
    #      max_workers=2 (王大人 7/7 12:06 拍板: 3→2 智谱+飞书都不限流, 14/2=7 批 ≈ 210s)。
    #      14/2=7 批, 每批 ~30s (含 screenshot+AI+write), 总耗时 ≈ 210s (比串行快 5 倍)。
    #      BUG 27 验证 (王大人 7/7 13:50 拍板): 仍太慢 + 智谱+飞书在 2 worker 下仍会偶发限流。
    #      BUG 27 修法: 不用 ThreadPoolExecutor 包整个 _inspect_single_point,
    #      改为调用 inspector._inspect_point_phased 分 3 阶段并发:
    #        - 阶段 1: 14 并发截图 (RTSP 不限流)
    #        - 阶段 2: 串行 AI (智谱单点 OK, 不限流)
    #        - 阶段 3: 串行写入飞书 (飞书单点 OK, 不限流)
    #      14 个点位总耗时: 2s + 14×15s + 14×2s ≈ 240s ≈ 4 分钟 (比 BUG 24 7 批 210s 更快 + 稳)。
    # 关键约束: 不动 src/inspector.py 现有方法 (_inspect_point / _inspect_point_locked /
    #           _execute_action / _sm.decide / _cycle_locks_guard 等核心黑名单),
    #           只复用新增的 _inspect_point_phased 作为新入口。
    trigger_t0 = time.monotonic()  # 0 个点位时也要有初值, 避免 trigger_dur 计算报错
    if points:
        log.info(
            "BUG 29 修复: 分阶段并发触发 %d 个点位的首次巡检 "
            "(阶段1=14并发截图, 阶段2=5并发纯AI, 阶段3=5并发飞书写入+1254607退避重试)",
            len(points),
        )
        try:
            triggered = inspector._inspect_point_phased(
                points, inspector._rules_cache,
            )
            failed = 0  # _inspect_point_phased 内部已 try/except 隔离
        except Exception as e:  # noqa: BLE001 - 调度器入口兜底
            log.exception("BUG 27: _inspect_point_phased 整体异常: %s", e)
            triggered = 0
            failed = len(points)
    else:
        triggered = 0
        failed = 0
    trigger_dur = time.monotonic() - trigger_t0
    log.info(
        "Per-Point 调度器已就绪: %d 个点位 + 1 个全局兜底, 首次巡检分阶段完成 "
        "(成功 %d / 失败 %d / 耗时 %ds, 阶段2纯AI+阶段3飞书退避重试, BUG 29)",
        added, triggered, failed, int(trigger_dur),
    )
    return scheduler


# ─── 调度模式 ──────────────────────────────────


def run_scheduler(
    inspector: Inspector, notifier: Notifier | None,
    interval_minutes: int,
) -> int:
    """APScheduler 阻塞调度模式

    v2.3 改造：使用 per-point 调度（每个点位按 F_POINTS_FREQ 字段独立调度）。
    interval_minutes 参数保留为兼容 v2 --once 之外的语义。
    实际调度频率由 config.schedule.default_point_freq_sec 控制全局兜底。
    """
    # 启动期加载点位 + 规则
    try:
        _units_list = [u.strip() for u in ",".join(inspector._cfg.inspection_units).replace("，", ",").split(",") if u.strip()]
        points = get_active_points_for_units(
            inspector._feishu, _units_list,
        )
    except InspectionError as e:
        log.error("启动期加载点位失败: %s", e)
        return 1
    log.info("启动期加载到 %d 个点位", len(points))

    # 预加载规则
    try:
        rule_ids = list({
            Inspector._extract_link_id(p.get("fields", {}).get(FIELDS.F_POINTS_RULE))
            for p in points
        } - {None})
        from src.feishu_business import get_rules_by_ids
        rules = get_rules_by_ids(inspector._feishu, rule_ids)
        inspector._rules_cache = rules
        # v2.4.50+ 王大人: 删了工单缓存
        # v2.4.31: 预查 revision 后立即重载点位, 不等全局兜底
        # 预查只是为了让 _point_table_revision 初始化, 但点位的 work_start
        # 等字段需要在 pre-load 时就用最新值, 不能等全局兜底
        try:
            _units_list = [u.strip() for u in ",".join(inspector._cfg.inspection_units).replace("，", ",").split(",") if u.strip()]
            points = get_active_points_for_units(
                inspector._feishu, _units_list,
            )
            inspector._points_cache = list(points)
            inspector._points_cache_by_id = {p["record_id"]: p for p in points}
            log.info("预加载点位缓存 (%d 个), 包含最新 work_start/work_dur", len(points))
        except InspectionError as e:
            log.warning("预加载点位缓存失败: %s (兑底将重试)", e)
    except InspectionError as e:
        log.warning("启动期预加载部分失败: %s（兜底将重试）", e)
        # 兜底时仍会重试加载

    # 构造 per-point 调度器
    scheduler = build_per_point_scheduler(inspector, points)

    def _shutdown(signum: int, _frame: Any) -> None:
        log.info("收到信号 %d，开始优雅停机...", signum)
        try:
            scheduler.shutdown(wait=False)
        except Exception as e:
            log.warning("调度器停机异常: %s", e)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("调度器已停止")
    return 0


# ─── 入口 ──────────────────────────────────


def main() -> int:
    args = parse_args()
    # 1) 加载配置
    try:
        cfg = AppConfig.load(args.config)
    except ConfigError as e:
        print(f"配置加载失败: {e}", file=sys.stderr)
        return 1

    # 2) CLI 覆盖（v2 新增）
    if args.capture_source is not None:
        cfg.screenshot.source = args.capture_source
        log.info("CLI 覆盖 screenshot.source = %s", args.capture_source)
    # v2.4.18+ 不再通过 CLI 覆盖 inspection_units，改 config.yaml 即可
    if args.inspection_unit is not None:
        log.info("CLI inspection-unit=%s 已忽略（v2.4.18+ 由 config.yaml 统一管理）", args.inspection_unit)

    # 3) 初始化日志
    log_level = args.log_level or cfg.logging.level
    setup_logging(
        level=log_level,
        log_file=cfg.logging.file or None,
        max_size_mb=cfg.logging.max_size_mb,
        backup_count=cfg.logging.backup_count,
    )
    log.info("AI 视频智能巡检系统启动，配置: %s", args.config)
    log.info("巡检单位: %s", ", ".join(cfg.inspection_units))
    log.info("大模型: %s (%s)", cfg.ai_provider.type, cfg.ai_provider.model)
    log.info("截图源: %s", cfg.screenshot.source)
    log.info("调度: %s", "once" if args.once else f"per-point (default={cfg.schedule.default_point_freq_sec}s)")

    # 4) 构造组件
    try:
        feishu, ai, rtsp, notifier = build_components(cfg, args.config)
    except Exception as e:
        log.exception("组件初始化失败")
        return 1

    # 5) 预热 token（启动失败能尽早暴露）
    try:
        # 触发 token 拉取
        _ = feishu._get_token()  # noqa: SLF001
        log.info("飞书 token 预热成功")
    except Exception as e:
        log.error("飞书 token 预热失败: %s", e)
        return 1

    # 6) 构造 Inspector
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier)

    # 7) 运行
    if args.once:
        return run_once(inspector, notifier)
    return run_scheduler(inspector, notifier, cfg.schedule.interval_minutes)


if __name__ == "__main__":
    sys.exit(main())
