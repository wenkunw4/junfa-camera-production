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
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: F401  # 保留供其他模块引用 (inspector._inspect_point_phased 内部用)
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from apscheduler.executors.pool import ThreadPoolExecutor as APSThreadPoolExecutor
from apscheduler.events import EVENT_SCHEDULER_STARTED
from apscheduler.schedulers.blocking import BlockingScheduler

from src import __version__
from src.ai_provider import get_ai_provider
from src.config import AIProviderConfig, AppConfig
from src.feishu_api import FeishuAPI
from src.feishu_business import (
    extract_rule_code,
    get_active_points_for_site,
    get_ai_provider_override,
    get_release_for_site,
    report_current_version,
    report_upgrade_result,
)
from src.feishu_constants import FIELDS
from src.inspector import Inspector
from src.readiness import NOT_READY_EXIT, check_feishu, check_model, is_transient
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


def _explicit(obj: Any, name: str):
    """只读对象上真正赋过值的属性。MagicMock 对任意名字都会现造一个，不能拿来判断。"""
    raw = getattr(obj, "__dict__", None)
    if isinstance(raw, dict) and name in raw:
        return raw[name]
    return None


# ─── 模块级锁: 防止 _safe_global_tick 与 _inspect_single_point 重建调度时产生 race condition ───
_scheduler_rebuild_lock = threading.Lock()


# ─── BUG 24 修复: 手动触发首次巡检的并发数 ──────────────
# 王大人 7/7 10:55 拍板: 智谱 AI API 并发过高会被限流, 14 个点位用 5 个并发保守
# 14/5=3 批, 总耗时 ≈ 3 * 25s = 75s (vs 串行 17 分钟)
# 留 4 个 apscheduler worker 缓冲, 远低于 9 的瞬时压力上限
MANUAL_TRIGGER_MAX_WORKERS = 2   # BUG 26 王大人 7/7 12:06 拍板: 3→2, 14/2=7 批 × 30s ≈ 210s, 智谱+飞书都不限流


# ─── 全局兜底首次执行标记 (BUG 19 修复) ──────────────
# 启动后第一次 _safe_global_tick 执行时, 如果 _points_cache is None,
# 点位及频率未变时仅加载缓存；新增/删除/改频率时增量同步调度。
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
        "--site-name", default=None,
        help="标准地块（覆盖 config.site_name）",
    )
    p.add_argument(
        "--sub-plot", default=None,
        help="子地块（覆盖 config.sub_plot；空串表示无子地块）",
    )
    p.add_argument(
        "--self-check", action="store_true",
        help="自检后退出：加载配置 → 连飞书拉点位 → 解析大模型配置，"
             "全通过 exit 0。deploy/apply_update.py 用它验证新版本能不能吃下这台机器的配置",
    )
    p.add_argument(
        # v2.7 已废弃：身份改成 site_name + sub_plot。留着只为老的服务注册命令行不报错。
        "--inspection-unit", default=None,
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--as-service", action="store_true",
        help="以 Windows 服务方式运行（NSSM 注册时会带上；当前仅作标记）",
    )
    p.add_argument("--a15-preflight", action="store_true", help=argparse.SUPPRESS)
    return p.parse_args()


# ─── 组件组装（依赖注入）─────────────────────────


# ─── v2.6 大模型配置远端化 ──────────────────────────

#: 远端配置的本地缓存文件名（放在 config/ 下，与 .env 同级同权限）
#: WHY 不放 logs/ 或 /tmp：缓存内容含 API KEY，权限要求与 .env 一致。
_AI_CACHE_NAME = "ai_provider.cache.json"


def _ai_cache_path(config_path: str) -> Path:
    """缓存文件路径：<config.yaml 所在目录>/config/ai_provider.cache.json"""
    return Path(config_path).resolve().parent / "config" / _AI_CACHE_NAME


def _apply_biz_tables(cfg: AppConfig, remote: dict | None) -> bool:
    """把模型配置表那一行带下来的业务表 token/ID 回填进 cfg；真的改了才返回 True

    v2.8：装机只选地块，业务表 token/ID 不再手填。

    **两项必须都填了才生效** —— 只填一半会变成"新 base 的旧表"或反过来，
    那种半配状态比完全没配更难查（写记录时报表不存在，但日志只说写失败）。

    表里没这行、或那两列是空的 → 保持 config.yaml 的值。这条回落必须留着：
    171 行里任何一行没填，那台机器就完全写不了记录，比现在还糟。

    FeishuConfig.get_app_token() 是调用时才读这两个字段的，所以这里改完立刻
    生效，不用重建已经建好的 FeishuAPI 客户端。
    """
    if not remote:
        return False
    token = str(remote.get("_biz_app_token") or "").strip()
    table = str(remote.get("_biz_records_table") or "").strip()
    if not token or not table:
        if token or table:
            log.warning(
                "v2.8: 模型配置表的业务表字段只填了一半（token=%r, id=%r），"
                "两项都填才生效，本次沿用 config.yaml",
                token, table,
            )
        return False
    if (token, table) == (cfg.feishu.biz_app_token, cfg.feishu.tables.records):
        return False
    log.warning(
        "v2.8: 业务表由模型配置表下发：%s/%s → %s/%s",
        cfg.feishu.biz_app_token or "(空)", cfg.feishu.tables.records or "(空)",
        token, table,
    )
    cfg.feishu.biz_app_token = token
    cfg.feishu.tables.records = table
    return True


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
    sub_plot = cfg.sub_plot.strip()
    if src != "config.site_name" and site:
        log.warning("v2.6: site_name 未配置，%s → %r", src, site)
    log.info(
        "本机地块 = (%s, %s)（来源: %s）",
        site, sub_plot or "无子地块", src,
    )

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
        remote = get_ai_provider_override(feishu, site, sub_plot)
    except Exception as e:  # 远端任何问题都不能挡住启动
        log.warning("v2.6: 远端大模型配置读取失败（%s），尝试本地缓存", e)
    else:
        # v2.8 业务表下发：和大模型配置同一行带下来，装机不再手填。
        # 放在这里（而不是 with_overrides 里）是因为它属于 feishu 配置、
        # 不属于 ai_provider —— 而且大模型那行填错要整行作废回落，
        # 业务表填对了就该生效，两者的失效粒度不一样。
        _apply_biz_tables(cfg, remote)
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
    if _explicit(inspector, "_hub") is None and not cfg.feishu.tables.models:
        return False
    with _ai_swap_lock:
        now = time.monotonic()
        if _ai_cfg_last_check and now - _ai_cfg_last_check < _AI_CFG_TTL_SEC:
            return False
        _ai_cfg_last_check = now
        try:
            hub = _explicit(inspector, "_hub")
            if hub is not None:
                remote = hub.model_override()
                new_cfg = cfg.local_ai_provider.with_overrides(remote) if remote else cfg.local_ai_provider
            else:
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
    self_check: bool = False,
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
    if cfg.hub.enabled:
        from src.hub_client import HubError
        from src.hub_runtime import HubRuntime
        from src.utils import ConfigError
        hub = HubRuntime.open(cfg, pusher=not self_check)
        if os.getenv("JUNFA_A15_MODE") == "worker":
            hub.version = ""  # 每次交接重新获取完整配置和跟踪中的事件
        if not self_check:
            hub.app_version = __version__     # 有了版本号，后台心跳线程才开始发
        feishu.hub = hub
        try:
            hub.refresh(force=True)
            remote = hub.model_override()
            if remote:
                cfg.ai_provider = cfg.local_ai_provider.with_overrides(remote)
        except (ConfigError, HubError) as e:
            log.warning("中台模型配置暂不可用，沿用本地: %s", e)
        ai = get_ai_provider(cfg.ai_provider)
    else:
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
            rule_codes = {
                extract_rule_code(p.get("fields", {}).get(FIELDS.F_POINTS_RULE))
                for p in inspector._points_cache or []
            } - {""}
            from src.feishu_business import get_rules_by_codes
            try:
                hub = _explicit(inspector, "_hub")
                inspector._rules_cache = (
                    hub.rules() if hub is not None else get_rules_by_codes(inspector._feishu, rule_codes)
                )
                if hub is not None:
                    inspector._rules_cache = {c: inspector._rules_cache[c]
                                              for c in rule_codes if c in inspector._rules_cache}
            except InspectionError as e:
                log.error("加载规则失败，跳过点位 %s: %s", point_id, e)
                return
        # v2.4.50+ 王大人: 删了工单缓存 (工单表由王大人在多维表格里用自动化生成)
        # 单点位也走三段流水线，与首次启动、--once 同一条路径（v2.9 起写飞书是报警事件化）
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
    # 2) 状态/报错日志/最后检测时间变化也会触发 revision。
    # 频率未变的点位保留原 job 和 next_run_time，否则频繁状态写入会
    # 把正常点位的下次巡检一直向后推。job 执行时会读取最新点位缓存。
    changed_points = [
        p for p in new_points
        if p.get("record_id") and not _point_job_matches(scheduler, inspector, p)
    ]
    _add_per_point_jobs(scheduler, inspector, changed_points)


def _point_job_matches(
    scheduler: BlockingScheduler, inspector: Inspector, point: dict,
) -> bool:
    job = scheduler.get_job(f"point_{point.get('record_id')}")
    if job is None:
        return False
    freq = _resolve_point_frequency(
        point, inspector._cfg.schedule.default_point_freq_sec,
        inspector._cfg.schedule.min_point_freq_sec,
    )
    return getattr(job.trigger, "interval", None) == timedelta(seconds=freq)


# ─── v2.7 远程升级 ──────────────────────────────────────
#
# 结构刻意与上面的 v2.6 热切换保持一致：TTL 节流 + 独立锁 + 全程 try/except。
# 差别只在 TTL —— 升级是罕见事件，30 分钟查一次足够；模型配置 10 分钟一次
# 是因为它是"随时可能被运营改"的运行参数。
_UPGRADE_TTL_SEC = 1800
_upgrade_lock = threading.Lock()
_upgrade_last_check: float = 0.0
#: v3.0.4 起升级失败不再拉黑，记在 updates/FAILED_<版本>.json 里按次数退避重试：
#: 30 分钟、1 小时、2 小时，之后每 4 小时一次。发布表换了包（SHA256 变了）立刻重来。
#: 以前写 BLOCKED_<版本> 永不重试，金俊广场 1113 断网时下载失败就再没动过，表上也看不出来。
_UPGRADE_RETRY_BASE_SEC = 1800
_UPGRADE_RETRY_MAX_SEC = 4 * 3600
_UPGRADE_RETRY_SLACK_SEC = 300

#: 下载安装包的硬上限。业务包实测 ~100MB，500MB 足够，同时挡住
#: "URL 填错指向一个超大文件"把系统盘写满这种事故。
_UPGRADE_MAX_BYTES = 500 * 1024 * 1024
_UPGRADE_TIMEOUT_SEC = 60


def _install_dir() -> Path:
    """安装根目录 = main.py 所在目录"""
    return Path(__file__).resolve().parent


def _parse_version(v: str) -> tuple[int, ...]:
    """"2.7.1" → (2, 7, 1)；解析不了返回空元组（比较时恒小于任何真版本）"""
    parts = str(v).strip().lstrip("vV").split(".")
    try:
        return tuple(int(x) for x in parts)
    except (TypeError, ValueError):
        return ()


def _clear_legacy_blocks() -> None:
    """v3.0.4：删掉老版本留下的 updates/BLOCKED_* 拉黑标记（失败的版本改为按退避重试），
    以及不比本机新的版本的失败记录（已经升上来了或发布表撤回了，留着只会让状态页一直报失败）"""
    updates = _install_dir() / "updates"
    if not updates.is_dir():
        return
    cur = _parse_version(__version__)
    stale = list(updates.glob("BLOCKED_*")) + [
        f for f in updates.glob("FAILED_*.json") if _parse_version(f.stem[len("FAILED_"):]) <= cur]
    for marker in stale:
        try:
            marker.unlink()
            log.info("v3.0.4: 删掉 %s（拉黑标记不再使用 / 失败记录已过时）", marker.name)
        except OSError as e:
            log.warning("v3.0.4: 删 %s 失败: %s", marker.name, e)


def _failure_path(ver: str) -> Path:
    return _install_dir() / "updates" / f"FAILED_{ver}.json"


def _retry_delay(count: int) -> int:
    return min(_UPGRADE_RETRY_BASE_SEC * 2 ** max(count - 1, 0), _UPGRADE_RETRY_MAX_SEC)


def _read_failure(ver: str, sha256: str) -> dict | None:
    """这个版本、这个包之前失败的记录；发布表换了包（SHA256 不同）就当没失败过"""
    try:
        data = json.loads(_failure_path(ver).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("sha256") and sha256 and str(data["sha256"]).lower() != sha256.lower():
        return None
    return data


def _retry_wait_sec(ver: str, sha256: str) -> float:
    """离下次允许重试还有多少秒；0 = 现在就可以试"""
    data = _read_failure(ver, sha256)
    if not data:
        return 0.0
    try:
        count, last = int(data.get("count") or 1), float(data.get("at") or 0)
    except (TypeError, ValueError):
        return 0.0
    now = time.time()
    if last > now + _UPGRADE_RETRY_SLACK_SEC:
        return 0.0      # 记录时电脑时间偏快、后来校正了：这条不作数，这一轮就试（再失败会按校正后的时间重记）
    delay = _retry_delay(count)
    wait = last + delay - now
    # 留 5 分钟余量：失败时间记在下载之后，比这次检查晚几分钟，不留余量每档会白等一个检查周期
    if wait <= _UPGRADE_RETRY_SLACK_SEC:
        return 0.0
    return wait


def _upgrade_failed(inspector: Inspector, rel: dict, reason: str) -> None:
    """升级在本机这一侧失败（下载、校验、解压、拉更新器）：记次数、回写结果，到点再试"""
    ver, sha = rel["version"], str(rel.get("sha256") or "")
    prev = _read_failure(ver, sha) or {}
    try:
        count = int(prev.get("count") or 0) + 1
    except (TypeError, ValueError):
        count = 1
    now = time.time()
    try:
        path = _failure_path(ver)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"count": count, "at": now, "sha256": sha, "reason": reason[:500]},
                                   ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log.error("v3.0.4: 写升级失败记录失败（下次检查会照常重试）: %s", e)
    retry_at = time.strftime("%H:%M", time.localtime(now + _retry_delay(count)))
    summary = (f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(now))} {__version__}→{ver} "
               f"失败（第{count}次，{retry_at} 后自动重试）")
    log.error("v3.0.4: 升级到 %s 失败（第 %d 次），%s 后重试。原因: %s", ver, count, retry_at, reason)
    record_id = str(rel.get("record_id") or "")
    try:
        hub = _explicit(inspector, "_hub")
        if hub is not None:
            hub.note_upgrade(record_id, summary, reason)
            hub.maybe_heartbeat(__version__, force=True)
        elif record_id:
            report_upgrade_result(inspector._feishu, record_id, summary, err_log=reason)
    except Exception as e:  # noqa: BLE001 - 回写失败不影响下次重试
        log.warning("v3.0.4: 升级失败结果回写失败: %s", e)


def _download_and_verify(url: str, dest: Path, sha256: str) -> bool:
    """流式下载 + SHA256 校验；校验不过一律删文件返回 False"""
    tmp = dest.with_suffix(dest.suffix + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "ai-inspection-updater"})
        with urllib.request.urlopen(req, timeout=_UPGRADE_TIMEOUT_SEC) as resp, \
                tmp.open("wb") as fh:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > _UPGRADE_MAX_BYTES:
                    raise ValueError(
                        f"安装包超过 {_UPGRADE_MAX_BYTES // 1024 // 1024}MB 上限，已中止",
                    )
                digest.update(chunk)
                fh.write(chunk)
    except Exception as e:
        log.error("v2.7: 下载失败: %s", e)
        tmp.unlink(missing_ok=True)
        return False

    got = digest.hexdigest()
    if got != sha256.lower():
        # ⭐ 校验不过绝不解压、绝不安装、绝不重试。
        # 哈希不符是发布事故或中间人，不是瞬时故障 —— 重试只会每 30 分钟
        # 重下一次同一个坏包。恢复路径是**用新版本号**重新发布
        # （同一个版本号换了字节，本身就是个 bug）。
        log.error("v2.7: SHA256 不匹配！期望 %s，实际 %s", sha256.lower(), got)
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(dest)
    log.info("v2.7: 安装包已下载并校验通过: %s (%.1f MB)", dest.name, total / 1024 / 1024)
    return True


def _spawn_updater(updater: Path, install_dir: Path, ver: str) -> bool:
    """拉起分离的更新器进程

    DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP 只让更新器不挂控制台、不吃 Ctrl+C；
    它仍是本进程的子进程，`nssm stop` 按父进程 ID 杀进程树时照样会被带走 ——
    机器停在"旧服务已停、新服务没起"。所以更新器启动后会再拉起一层自己、
    本层立即退出（见 deploy/apply_update.relaunch_detached），脱离本服务的进程树。
    """
    python_exe = install_dir / "python" / "python.exe"
    if not python_exe.exists():
        python_exe = Path(sys.executable)
    flags = 0
    if sys.platform == "win32":
        flags = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )
    try:
        subprocess.Popen(
            [str(python_exe), str(updater),
             "--install-dir", str(install_dir), "--version", ver],
            cwd=str(updater.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except Exception as e:
        log.error("v2.7: 拉起更新器失败: %s", e)
        return False
    log.warning(
        "v2.7: 更新器已拉起（目标 %s）。本进程继续巡检，直到更新器停掉本服务。", ver,
    )
    return True


_HEARTBEAT_TTL_SEC = 1800
_heartbeat_lock = threading.Lock()
_heartbeat_last: float = 0.0


def _maybe_report_heartbeat(inspector: Inspector) -> bool:
    """按 TTL 刷新版本发布表里的「上报时间」，让它真的代表"最近一次还活着"

    WHY 要周期性而不是只在启动时写一次：只写一次的话，一台健康跑了三个月的
    机器和三个月前挂掉的机器，时间戳长得一模一样 —— 那个字段就白加了。

    两层节流各防一件事：
      - 这里的进程内 TTL（30 分钟）防的是正常运行时的写入频率；
      - report_current_version 里看表内时间戳的 min_interval 防的是
        NSSM 崩溃自启（每次都是新进程，进程内 TTL 拦不住）。
    """
    global _heartbeat_last
    cfg = inspector._cfg
    hub = _explicit(inspector, "_hub")
    if hub is not None:
        return hub.maybe_heartbeat(__version__)
    if not cfg.feishu.tables.releases:
        return False
    with _heartbeat_lock:
        now = time.monotonic()
        if _heartbeat_last and now - _heartbeat_last < _HEARTBEAT_TTL_SEC:
            return False
        _heartbeat_last = now
        return report_current_version(
            inspector._feishu, *cfg.plot_key(), __version__,
        )


def _maybe_self_upgrade(inspector: Inspector) -> bool:
    """按 TTL 检查版本发布表；需要升级就下载+校验+拉起更新器

    :return: 是否真的拉起了更新器

    本函数只负责"决定要不要升 + 把包准备好 + 拉起分离进程"，随后立刻返回，
    巡检照常跑。真正的停服务/换目录/起新服务由 deploy/apply_update.py 做 ——
    运行中的进程没法覆盖自己正在用的文件，这是 Windows 的硬约束。
    """
    global _upgrade_last_check
    cfg = inspector._cfg
    if _explicit(inspector, "_hub") is None and not cfg.feishu.tables.releases:
        return False
    with _upgrade_lock:
        now = time.monotonic()
        interval = 120 if getattr(inspector,"relay_mode",False) is True else _UPGRADE_TTL_SEC
        if _upgrade_last_check and now - _upgrade_last_check < interval:
            return False
        _upgrade_last_check = now

        hub = _explicit(inspector, "_hub")
        if hub is not None:
            rel = hub.release_for_upgrade()
        else:
            rel = get_release_for_site(inspector._feishu, *cfg.plot_key())
        if not rel:
            return False

        ver = rel["version"]
        cur, target = _parse_version(__version__), _parse_version(ver)
        if not target:
            log.error("v2.7: 目标版本 %r 解析不了，跳过", ver)
            return False
        if target == cur:
            log.debug("v2.7: 已经是目标版本 %s", ver)
            return False
        if target < cur:
            # 自动降级是回滚决策，需要人：老包未必读得懂新表结构。
            log.warning(
                "v2.7: 发布表要求 %s → %s，是降级，已忽略（不支持自动降级，请人工处理）",
                __version__, ver,
            )
            return False
        # 失败过的版本按退避重试。更新器那一侧（换服务、自检）的失败也记在同一个文件里
        wait = _retry_wait_sec(ver, str(rel.get("sha256") or ""))
        if wait > 0:
            log.info("v3.0.4: %s 上次升级失败，%d 分钟后再试", ver, int(wait // 60) + 1)
            return False

        log.warning("v2.7: 检测到新版本 %s → %s，开始下载", __version__, ver)
        install_dir = _install_dir()
        work = install_dir / "updates" / ver
        pkg = work / "pkg.zip"
        if not _download_and_verify(rel["url"], pkg, rel["sha256"]):
            _upgrade_failed(inspector, rel, "下载或 SHA256 校验失败（网络不通、超时或包不对）")
            return False

        payload = work / "payload"
        try:
            if payload.exists():
                shutil.rmtree(payload)
            with zipfile.ZipFile(pkg) as zf:
                zf.extractall(payload)
        except Exception as e:
            _upgrade_failed(inspector, rel, f"解压失败: {e}")
            return False

        root = _find_payload_root(payload)
        if root is None:
            _upgrade_failed(inspector, rel, "包里找不到 main.py / src / deploy，不是有效的业务包")
            return False
        got_ver = (root / "VERSION").read_text(encoding="utf-8").strip() \
            if (root / "VERSION").exists() else ""
        if got_ver != ver:
            _upgrade_failed(inspector, rel, f"包里的 VERSION 是 {got_ver!r}，与目标版本对不上")
            return False

        # 更新器必须住在它要操作的目录树**之外** —— 它马上就要覆盖 deploy/
        updater = work / "apply_update.py"
        try:
            shutil.copy2(root / "deploy" / "apply_update.py", updater)
        except OSError as e:
            _upgrade_failed(inspector, rel, f"取不出更新器脚本: {e}")
            return False

        # 记下这次升级是从哪一行飞书记录来的，新版本起来后照着回写结果
        try:
            (work / "pending.json").write_text(json.dumps({
                "version": ver,
                "from": __version__,
                "record_id": rel.get("record_id", ""),
                "sha256": rel.get("sha256", ""),
                "at": time.time(),
            }, ensure_ascii=False), encoding="utf-8")
        except OSError as e:
            log.warning("v2.7: 写 pending.json 失败（升级结果将无法回写飞书）: %s", e)

        spawned = _spawn_updater(updater, install_dir, ver)
        if spawned:
            global _updater_spawned_at
            _updater_spawned_at = time.monotonic()
        return spawned


_HUB_ENROLL_TTL_SEC = 600
_hub_enroll_last_check: float = 0.0
#: 本进程拉起更新器的时刻。更新器一开始就把 config.yaml/.env 拷去新目录，
#: 这之后再接入中台，新版本带走的是接入前的配置。
_updater_spawned_at: float = 0.0
_hub_enroll_lock = threading.Lock()


def _maybe_enroll_hub(inspector: Inspector) -> bool:
    """v3.0.1：版本发布表里填了「中台接入码」就自己接入中台。返回是否已切换（调用方要重启进程）。"""
    global _hub_enroll_last_check
    cfg = inspector._cfg
    if _explicit(inspector, "_hub") is not None or not cfg.feishu.tables.releases or not _config_path:
        return False
    with _hub_enroll_lock:
        now = time.monotonic()
        if _hub_enroll_last_check and now - _hub_enroll_last_check < _HUB_ENROLL_TTL_SEC:
            return False
        _hub_enroll_last_check = now
        from src.feishu_business import get_release_row, release_from_fields
        from src.hub_enroll import Enroller, code_from_fields
        if _updater_spawned_at and now - _updater_spawned_at < 2 * 3600:
            log.info("v3.0.1: 正在远程升级，接入中台等升级完成后再做")
            return False
        row = get_release_row(inspector._feishu, *cfg.plot_key())
        fields = (row or {}).get("fields") or {}
        code = code_from_fields(fields)
        if not code:
            return False
        record_id = str((row or {}).get("record_id") or "")
        # 发布表上还有没升的版本：先升级。升级和接入同时做，新目录会带走接入前的配置。
        rel = release_from_fields(fields, record_id, *cfg.plot_key())
        if rel and _parse_version(rel["version"]) > _parse_version(__version__) \
                and _read_failure(rel["version"], str(rel.get("sha256") or "")) is None:
            # 这个版本升级失败过就不等它了，先接入中台（升级照常按退避重试）
            log.info("v3.0.1: 发布表上有待升级的 %s，先升级，接入中台留给新版本", rel["version"])
            return False
        enroller = Enroller(
            install_dir=_install_dir(), config_path=Path(_config_path),
            plot=cfg.plot_key()[0], sub_plot=cfg.plot_key()[1], version=__version__,
            events=inspector._events,
            report=lambda result, err: report_upgrade_result(inspector._feishu, record_id, result, err_log=err),
        )
        return enroller.run(code).state == "switched"


def _restart_into_hub_mode() -> None:
    """配置已经改好。退出进程，nssm（AppExit Default Restart）5 秒后按新配置拉起。"""
    log.warning("已接入巡检中台，进程退出，服务管理器会按新配置重启")
    for handler in logging.getLogger().handlers + logging.getLogger("ai_inspection").handlers:
        try:
            handler.flush()
        except Exception:  # noqa: BLE001
            pass
    os._exit(0)


def _find_payload_root(payload: Path) -> "Path | None":
    """在解压出来的目录里找业务包根（有的包多套一层顶层目录）"""
    for cand in [payload, *[d for d in payload.iterdir() if d.is_dir()]]:
        if (cand / "main.py").exists() and (cand / "src").is_dir() \
                and (cand / "deploy" / "apply_update.py").exists():
            return cand
    return None


def _report_pending_upgrade(feishu: FeishuAPI) -> None:
    """启动时把上一次升级的结果回写飞书

    WHY 由新版本启动时写、而不是更新器写：更新器够不到飞书 ——
    它正在替换的就是 src 树，解 .env 要的凭证链在它手上是断的。
    这里复用已经建好的客户端，一次升级一个 PUT。
    """
    updates = _install_dir() / "updates"
    if not updates.is_dir():
        return
    for result_file in sorted(updates.glob("*/result.json")):
        try:
            data = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.warning("v2.7: 读升级结果失败 %s: %s", result_file, e)
            continue
        record_id = str(data.get("record_id") or "")
        ok = bool(data.get("ok"))
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(data.get("at") or time.time()))
        retry = "" if ok else str(data.get("retry") or "")
        summary = (
            f"{ts} {data.get('from', '?')}→{data.get('version', '?')} "
            f"{'成功' if ok else '失败'}{f'（{retry}）' if retry else ''}"
        )
        err_log = "" if ok else str(data.get("reason") or "")
        hub = _explicit(feishu, "hub")
        if hub is not None:
            hub.note_upgrade(record_id, summary, err_log)
            if not hub.maybe_heartbeat(__version__, force=True):
                continue
        elif record_id:
            if not report_upgrade_result(feishu, record_id, summary, err_log=err_log):
                continue                  # 留着文件，下一轮再写
        else:
            log.info("v2.7: 升级结果（无飞书记录可回写）: %s", summary)
        try:
            result_file.unlink()
        except OSError:
            pass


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

    首次刷新点位及频率未变时保留调度；有变化时增量同步。
    后续状态变化同样不会重置已有点位的 next_run_time，避免取图状态
    写回飞书引起频繁重建，导致其他点位一直等不到下一次执行。
    """
    global _global_tick_first_run
    hub = _explicit(inspector, "_hub")
    if hub is not None:
        hub.note_tick()
    # v2.6 热切换：放在调度锁**之外**——它要访问飞书，可能耗时数秒，
    # 不该延长 _scheduler_rebuild_lock 的持有时间。自带 try/except 与
    # TTL 节流，失败不影响后续的点位热重载。
    try:
        _maybe_swap_ai_provider(inspector)
    except Exception as e:
        log.exception("v2.6 热切换检查异常（不影响巡检）: %s", e)
    # v2.7 自动升级：同样放在调度锁**之外**、自带 try/except、自带 TTL 节流。
    # 理由与热切换一模一样：要访问飞书可能耗时数秒，不该延长
    # _scheduler_rebuild_lock 的持有时间；失败绝不能让巡检停摆。
    try:
        if os.getenv("JUNFA_A15_MODE") != "worker":
            _maybe_self_upgrade(inspector)
    except Exception as e:
        log.exception("v2.7 升级检查异常（不影响巡检）: %s", e)
    try:
        if _maybe_enroll_hub(inspector):
            _restart_into_hub_mode()
    except Exception as e:
        log.exception("v3.0.1 接入中台异常（不影响巡检）: %s", e)
    try:
        _maybe_report_heartbeat(inspector)
    except Exception as e:
        log.exception("v2.7 心跳上报异常（不影响巡检）: %s", e)
    # 升级结果不能只在启动时回写：更新器在新服务通过健康检查**之后**才写 result.json，
    # 闸门失败时老服务也一直在跑、不会重启 —— 只读启动那一次，飞书上永远是空的。
    try:
        _report_pending_upgrade(inspector._feishu)
    except Exception as e:
        log.exception("v2.7 升级结果回写异常（不影响巡检）: %s", e)
    try:
        with _scheduler_rebuild_lock:
            # 1) revision 检查
            inspector._check_and_reload()
            # 2) v2.4.50+ 王大人: 删了 workorder 缓存
            # 3) 若点位缓存被清空（revision 变化或首次启动），重新加载 + 重建 jobs
            if inspector._points_cache is None:
                try:
                    hub = _explicit(inspector, "_hub")
                    new_points = hub.points() if hub is not None else get_active_points_for_site(
                        inspector._feishu, *inspector._cfg.plot_key(),
                    )
                except InspectionError as e:
                    log.error("全局兜底：加载点位失败: %s", e)
                    return
                inspector._points_cache = new_points
                inspector._points_cache_by_id = {p["record_id"]: p for p in new_points}
                # 首次执行只有在点位及频率都未变时才跳过同步。
                # 启动截图期间可能新增点位，不能把新点位只放进缓存却不建 job。
                if _global_tick_first_run:
                    _global_tick_first_run = False
                    expected_ids = {f"point_{p['record_id']}" for p in new_points}
                    actual_ids = {j.id for j in scheduler.get_jobs() if j.id.startswith("point_")}
                    if expected_ids == actual_ids and all(
                        _point_job_matches(scheduler, inspector, p) for p in new_points
                    ):
                        log.info(
                            "全局兜底：首次执行，点位及频率未变，保留现有调度 (%d 个)",
                            len(new_points),
                        )
                        return
                # 重建 jobs (不使用 remove_all_jobs, 避免 race condition)
                _rebuild_scheduler_jobs(scheduler, inspector, new_points)
                # global_tick 自己不需要重建，保留原触发时间。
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


def _write_service_health(path: Path, run_id: str, started_at: float) -> None:
    """调度器开始运行后发布心跳；自检和一次性巡检不发布。

    更新器检查同一进程连续更新心跳，而非仅凭早期启动日志判断成功。
    路径固定在本安装目录，不依赖可能指向旧目录的 logging.file。
    """
    tmp = path.with_suffix(f".{run_id}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({
            "version": __version__, "run_id": run_id, "pid": os.getpid(),
            "started_at": started_at, "heartbeat_at": time.time(),
        }), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:
        # Windows 上更新器恰好在读时 replace 会报共享冲突，5s 后下一拍会补上
        log.warning("服务心跳写入失败（下一拍重试）: %s", e)


def _clear_service_health(path: Path, run_id: str) -> None:
    try:
        if json.loads(path.read_text(encoding="utf-8")).get("run_id") == run_id:
            path.unlink(missing_ok=True)
    except (OSError, ValueError, AttributeError):
        pass


def _startup_points_and_rules(inspector: Inspector) -> tuple[list[dict], dict]:
    """服务启动时的点位和规则。中台模式不得回退去调飞书列表。"""
    hub = _explicit(inspector, "_hub")
    if hub is not None:
        points = hub.points()
        rules = hub.rules()
        codes = {
            extract_rule_code(p.get("fields", {}).get(FIELDS.F_POINTS_RULE))
            for p in points
        } - {""}
        return points, {code: rules[code] for code in codes if code in rules}
    points = get_active_points_for_site(inspector._feishu, *inspector._cfg.plot_key())
    codes = {
        extract_rule_code(p.get("fields", {}).get(FIELDS.F_POINTS_RULE))
        for p in points
    } - {""}
    from src.feishu_business import get_rules_by_codes
    return points, get_rules_by_codes(inspector._feishu, codes)


def run_scheduler(
    inspector: Inspector, notifier: Notifier | None,
    interval_minutes: int,
) -> int:
    """APScheduler 阻塞调度模式

    v2.3 改造：使用 per-point 调度（每个点位按 F_POINTS_FREQ 字段独立调度）。
    interval_minutes 参数保留为兼容 v2 --once 之外的语义。
    实际调度频率由 config.schedule.default_point_freq_sec 控制全局兜底。
    """
    # 启动期加载点位 + 规则。中台模式只读本地缓存，不碰飞书。
    try:
        points, rules = _startup_points_and_rules(inspector)
    except InspectionError as e:
        log.error("启动期加载点位失败: %s", e)
        return 1
    log.info("启动期加载到 %d 个点位", len(points))

    try:
        inspector._rules_cache = rules
        # v2.4.50+ 王大人: 删了工单缓存
        # v2.4.31: 预查 revision 后立即重载点位, 不等全局兜底
        # 预查只是为了让 _point_table_revision 初始化, 但点位的 work_start
        # 等字段需要在 pre-load 时就用最新值, 不能等全局兜底
        # v2.7: 原来这里又拉了一次点位（同样的参数、紧挨着上面那次），
        # 纯属重复调用。上面 points 就是最新的，直接进缓存即可。
        inspector._points_cache = list(points)
        inspector._points_cache_by_id = {p["record_id"]: p for p in points}
        log.info("预加载点位缓存 (%d 个), 包含最新 work_start/work_dur", len(points))
    except InspectionError as e:
        log.warning("启动期预加载部分失败: %s（兜底将重试）", e)
        # 兜底时仍会重试加载

    # 构造 per-point 调度器
    scheduler = build_per_point_scheduler(inspector, points)
    health_path = (Path.cwd() if os.getenv("JUNFA_A15_MODE") == "worker" else _install_dir()) / "logs" / "service_health.json"
    run_id, started_at = uuid.uuid4().hex, time.time()
    # 心跳走专用单线程执行器 + 5s 宽限：巡检把默认池 50 个 worker 占满时
    # 心跳不能跟着排队 —— 更新器把超过 15s 没刷新当作不健康。
    scheduler.add_executor(APSThreadPoolExecutor(max_workers=1), alias="service_health")
    scheduler.add_job(
        _write_service_health, "interval", seconds=5, id="service_health",
        args=[health_path, run_id, started_at], max_instances=1, coalesce=True,
        executor="service_health", misfire_grace_time=5,
    )
    scheduler.add_listener(
        lambda event: _write_service_health(health_path, run_id, started_at),
        EVENT_SCHEDULER_STARTED,
    )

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
    finally:
        _clear_service_health(health_path, run_id)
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

    if not cfg.hub.enabled:
        print("此版本需要接入巡检中台。请先使用后台签发的接入码完成接入。", file=sys.stderr)
        return NOT_READY_EXIT if args.self_check else 1

    # 2) CLI 覆盖（v2 新增）
    if args.capture_source is not None:
        cfg.screenshot.source = args.capture_source
        log.info("CLI 覆盖 screenshot.source = %s", args.capture_source)
    if args.site_name is not None:
        cfg.site_name = args.site_name.strip()
    if args.sub_plot is not None:
        cfg.sub_plot = args.sub_plot.strip()
    if args.inspection_unit is not None:
        log.warning(
            "--inspection-unit 已废弃（v2.7 改用 --site-name / --sub-plot），本次忽略: %s",
            args.inspection_unit,
        )

    # 3) 初始化日志
    log_level = args.log_level or cfg.logging.level
    setup_logging(
        level=log_level,
        log_file=cfg.logging.file or None,
        max_size_mb=cfg.logging.max_size_mb,
        backup_count=cfg.logging.backup_count,
    )
    # 这是启动尝试日志，不代表服务就绪。升级验证使用调度器的持续心跳。
    log.info("启动 v%s | AI 视频智能巡检系统，配置: %s", __version__, args.config)
    log.info("本机地块: %s / %s", cfg.site() or "（未配置）", cfg.sub_plot or "无子地块")
    log.info("大模型: %s (%s)", cfg.ai_provider.type, cfg.ai_provider.model)
    log.info("截图源: %s", cfg.screenshot.source)
    log.info("调度: %s", "once" if args.once else f"per-point (default={cfg.schedule.default_point_freq_sec}s)")

    from src.central_capture import CentralCapture, is_worker, relay_only, serve, SITE
    if is_worker() and cfg.plot_key() != (SITE, SITE):
        raise ConfigError("中台试点限定伊顿庄园A15")
    if sys.platform == "win32" or not is_worker():
        from src.hub_runtime import HubRuntime
        from src.hub_client import HubClient, HubError
        from src.rtsp_capture import RTSPCapture
        from types import SimpleNamespace
        import threading
        if args.self_check or getattr(args,"a15_preflight",False):
            try:
                client = HubClient(cfg.hub.base_url,cfg.hub.token,timeout=10)
                readiness = client._request("GET","/frames/ready")
                if readiness.get("model_ready") is False:
                    log.error("中台模型配置不完整，请检查状态、接口地址、模型和 Key")
                    return NOT_READY_EXIT
                if not RTSPCapture._find_ffmpeg() or not readiness.get("ready"):
                    log.error("转发自检失败：检查 FFmpeg、中台调度状态及唯一终端登记")
                    return NOT_READY_EXIT
                package = client._request("GET","/config",params={"relay":1})["config"]
                if (package["plot"],package["sub_plot"]) != cfg.plot_key():
                    log.error("转发终端与中台登记地块不一致")
                    return NOT_READY_EXIT
                log.info("纯转发自检通过，%d 个点位",len(package["points"]))
                return 0
            except (HubError,KeyError,OSError) as exc:
                log.error("转发自检失败 %s",exc)
                return NOT_READY_EXIT
        runtime = HubRuntime.open(cfg, pusher=False)
        runtime.flush()
        if runtime.store.counts()["outbox_pending"]:
            log.error("仍有待上传的历史事件，本次不切换")
            return NOT_READY_EXIT
        runtime.relay_mode = True
        runtime.version = ""
        runtime.refresh(force=True)
        if not runtime.version or not runtime.package or (runtime.package.get("plot"),runtime.package.get("sub_plot")) != cfg.plot_key():
            log.error("未取得匹配的纯转发配置，等待服务重试")
            return NOT_READY_EXIT
        runtime.start_pusher()
        def upgrades():
            adapter=SimpleNamespace(_cfg=cfg,_hub=runtime,_feishu=SimpleNamespace(hub=runtime),relay_mode=True)
            while not runtime._stop.wait(15):
                try:
                    _report_pending_upgrade(adapter._feishu)
                    if _maybe_self_upgrade(adapter):
                        runtime._stop.wait(300)
                except Exception:
                    log.exception("转发终端更新检查失败")
        threading.Thread(target=upgrades,name="relay-upgrade",daemon=True).start()
        log.info("已进入纯转发模式，共 %d 路",len(runtime.package["points"]))
        run_id = uuid.uuid4().hex
        started = time.time()
        path = _install_dir() / "logs" / "service_health.json"
        try:
            serve(runtime, __version__, lambda: _write_service_health(path, run_id, started))
        finally:
            runtime.stop_threads()
            _clear_service_health(path, run_id)
        return 0

    # 4) 构造组件
    try:
        feishu, ai, rtsp, notifier = build_components(cfg, args.config, self_check=args.self_check)
    except Exception as e:
        log.exception("组件初始化失败")
        # 自检时多半是飞书暂时读不到（远端配置、缓存都拿不到）：按没就绪，不拉黑，下一轮再试
        return NOT_READY_EXIT if args.self_check else 1

    # 5) 预热。中台模式不连飞书，配置在 build_components 里已经拉过一次。
    if not cfg.hub.enabled:
        try:
            _ = feishu._get_token()  # noqa: SLF001
            log.info("飞书 token 预热成功")
        except Exception as e:
            log.error("飞书 token 预热失败: %s", e)
            return NOT_READY_EXIT if args.self_check else 1

    if is_worker():
        if not feishu.hub.model_override() or feishu.hub.stale or feishu.hub.fetched_at < feishu.hub.started_at:
            raise ConfigError("中台试点需要有效模型配置")
        rtsp = CentralCapture(cfg, feishu)
    # 6) 构造 Inspector
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier)

    # 7) v2.7 自检模式：deploy/apply_update.py 用它验证"新版本能不能吃下
    #    这台机器的配置"。必须是**一次性前台进程**，不能并行起一个服务 ——
    #    新旧两个服务同时在跑会对同一批点位重复巡检、往飞书写重复记录。
    if args.self_check:
        return _self_check(inspector)

    # 8) v2.7 上报本机版本 + 回写上一次升级的结果
    #    版本上报放在这里而不是更新器里：更新器够不到飞书（它正在替换 src 树）。
    #    升级完新版本起来走的就是这条路，所以"升级后同步新版本"是自动的。
    try:
        _clear_legacy_blocks()
        if cfg.hub.enabled:
            feishu.hub.maybe_heartbeat(__version__, force=True)
        else:
            report_current_version(feishu, *cfg.plot_key(), __version__)
        _report_pending_upgrade(feishu)
    except Exception as e:
        log.warning("v2.7: 版本上报/升级结果回写异常（不影响运行）: %s", e)

    # 9) 运行
    if args.once:
        return run_once(inspector, notifier)
    return run_scheduler(inspector, notifier, cfg.schedule.interval_minutes)


#: 自检碰上飞书临时出错（1254607 Data not ready 等）时的等待：35 个地块同时升级时更容易碰上，
#: 每次「没就绪」都要再等下一个 30 分钟。飞书部分最多到自检开始后 120 秒就不再等
#: （最后一次请求本身、读表、大模型检查还要时间，合计留在更新器给自检的 300 秒以内；
#: 超时同样按没就绪处理，不拉黑）
_SELF_CHECK_RETRY_WAITS = (10, 20, 30, 30, 30)
_SELF_CHECK_FEISHU_BUDGET_SEC = 120


def _self_check(inspector: Inspector) -> int:
    """升级前置自检：配置能加载、飞书能连、点位能拉、报警事件化的表结构和大模型都就绪

    比 deploy/check_config.py 多一步"真的连一次飞书"。check_config 只做
    静态校验（YAML 合法、字段齐全、路径可写），而升级最怕的恰恰是
    "配置看着没问题，但新代码按新表结构一拉，一个点位都没有"。

    :return: 0 = 全部通过，非 0 = 新版本别上
    """
    cfg = inspector._cfg
    site, sub_plot = cfg.plot_key()
    log.info("自检: v%s | 地块 (%s, %s)", __version__, site, sub_plot or "无子地块")
    hub = _explicit(inspector, "_hub")
    if hub is not None:
        problems = hub.self_check()
        if os.environ.get("JUNFA_FRESH_INSTALL") == "1":
            problems = [problem for problem in problems if "没有下发可巡检点位" not in problem]
        model_problem = check_model(cfg.ai_provider)
        if model_problem:
            problems.append(model_problem)
        if problems:
            for problem in problems:
                log.error("自检失败: %s", problem)
            only_points = all("没有下发可巡检点位" in problem for problem in problems)
            return 1 if only_points else NOT_READY_EXIT
        log.info("自检通过: %d 个点位，中台可达", len(hub.points()))
        return 0
    deadline = time.monotonic() + _SELF_CHECK_FEISHU_BUDGET_SEC
    waits = iter(_SELF_CHECK_RETRY_WAITS)

    def _wait_and_retry(what: str, err: Any) -> bool:
        """飞书临时出错：还有时间就等一会儿、返回 True；没时间了返回 False"""
        wait = next(waits, None)
        if wait is None or time.monotonic() + wait > deadline:
            return False
        log.warning("自检: %s，%d 秒后再试（多个地块同时升级时飞书常临时出错）: %s", what, wait, err)
        time.sleep(wait)
        return True

    while True:
        try:
            points = get_active_points_for_site(inspector._feishu, site, sub_plot)
            break
        except Exception as e:
            if not _wait_and_retry("拉点位出错", e):
                # 飞书临时出错（如 1254607 Data not ready）不是包坏了：按没就绪，不拉黑，下一轮再试
                log.error("自检失败: 拉点位出错（多半是飞书暂时不可用，稍后自动再试）: %s", e)
                return NOT_READY_EXIT
    if not points:
        # 0 个点位在严格匹配下是最常见的"配置对不上"表现，
        # 让升级停在这里，比升上去之后空转好。
        log.error(
            "自检失败: 地块 (%s, %s) 一个可用点位都没有 —— "
            "检查 tables.points 是否指向新表、site_name/sub_plot 是否与表里的值完全一致",
            site, sub_plot or "无子地块",
        )
        return 1
    rule_codes = {
        extract_rule_code(p.get("fields", {}).get(FIELDS.F_POINTS_RULE))
        for p in points
    } - {""}
    # v2.9 报警事件化：飞书表结构、推送群、大模型都到位才允许切换
    if not cfg.feishu.tables.models:
        # 只能现场改 config.yaml，远程改表修不好 —— 按硬失败处理（记失败、按退避重试，别每 30 分钟重下一次包）
        log.error("自检失败: config.yaml 没有配置模型配置表（tables.models），取不到推送群和业务表")
        return 1
    while True:
        problems = check_feishu(inspector._feishu, cfg)
        transient = [p for p in problems if is_transient(p)]
        # 同时还有缺字段之类的结构问题：等了结果也还是没就绪，不等
        if not transient or len(transient) < len(problems) \
                or not _wait_and_retry("读飞书表出错", "；".join(transient)):
            break
    model_problem = check_model(cfg.ai_provider)
    if model_problem:
        problems.append(model_problem)
    if problems:
        for p in problems:
            log.error("自检失败: %s", p)
        # 没就绪 ≠ 包有问题：更新器见到这个退出码只中止这一次、不拉黑，改好后下一轮自动再升
        return NOT_READY_EXIT
    log.info("自检通过: %d 个点位, %d 条规则编码, 飞书表与大模型就绪", len(points), len(rule_codes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
