"""测试公共 fixture（v2.7 新增）

WHY: 改一次点位表 schema 要动 20 个测试文件 —— 每个文件都手搭自己的
point/rule dict，字段名散落各处。v2.7 把点位表整个换掉时这件事变得很痛，
所以把构造集中到这里，下次 schema 变更只动这一个文件。

工厂产出的都是**新表结构**（tblwHKS6ZNVRgtpo）：标准地块 + 子地块 +
规则编码文本，没有「巡检单位」link。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import (  # noqa: E402
    AIProviderConfig,
    AppConfig,
    FeishuConfig,
    FeishuTables,
    LoggingConfig,
    NotifierConfig,
    ScheduleConfig,
    ScreenshotConfig,
)
from src.feishu_constants import FIELDS  # noqa: E402

#: 测试统一用的地块身份。子地块默认空 —— 137 个地块里只有逸天峰拆了子地块，
#: 空才是常态，默认就该测常态。
TEST_PLOT = "测试地块"
TEST_SUB_PLOT = ""
TEST_RULE_CODE = "20260624003"


def make_point(
    record_id: str = "rec_point_1",
    *,
    name: str = "测试摄像头",
    plot: str = TEST_PLOT,
    sub_plot: str = TEST_SUB_PLOT,
    rule_code: str | None = TEST_RULE_CODE,
    link: str = "rtsp://admin:pwd@10.0.0.1:554/Streaming/Channels/101",
    status: str | None = None,
    record_type: str = "截图",
    freq: str = "300",
    work_start: str = "",
    work_dur: str = "24",
    auto: str = "20260910001",
    **extra: Any,
) -> dict:
    """造一条新表结构的点位记录

    :param rule_code: 走查找引用的真实形状 [{"number": ..., "sequence": ...}]；
                      传 None 表示"点位没关联规则"
    :param status: None = 字段留空（按约定视为有效）
    """
    fields: dict[str, Any] = {
        FIELDS.F_POINTS_NAME: name,
        FIELDS.F_POINTS_PLOT: plot,
        FIELDS.F_POINTS_SUBPLOT: sub_plot,
        FIELDS.F_POINTS_LINK: link,
        FIELDS.F_POINTS_RECORD_TYPE: record_type,
        FIELDS.F_POINTS_FREQ: freq,
        FIELDS.F_POINTS_WORK_START: work_start,
        FIELDS.F_POINTS_WORK_DUR: work_dur,
        FIELDS.F_POINTS_AUTO: auto,
    }
    if rule_code is not None:
        # 查找引用(19) 的真实回参形状，别在测试里简化成裸字符串 ——
        # 简化掉就测不出 extract_rule_code 到底有没有被正确调用
        fields[FIELDS.F_POINTS_RULE] = [
            {"number": rule_code, "sequence": "1"},
        ]
    if status is not None:
        fields[FIELDS.F_POINTS_STATUS] = status
    fields.update(extra)
    return {"record_id": record_id, "fields": fields}


def make_rule(
    record_id: str = "rec_rule_1",
    *,
    code: str = TEST_RULE_CODE,
    scene: str = "环境卫生",
    prompt: str = "测试用 prompt",
    record_mode: str = "仅记录违规",
    status: str | None = None,
    **extra: Any,
) -> dict:
    """造一条规则记录（规则编码是自动编号，飞书回的是字符串）"""
    fields: dict[str, Any] = {
        FIELDS.F_RULES_AUTO: code,
        FIELDS.F_RULES_SCENE: scene,
        FIELDS.F_RULES_PROMPT: prompt,
        FIELDS.F_RULES_RECORD_MODE: record_mode,
    }
    if status is not None:
        fields[FIELDS.F_RULES_STATUS] = status
    fields.update(extra)
    return {"record_id": record_id, "fields": fields}


def make_config(
    *,
    site_name: str = TEST_PLOT,
    sub_plot: str = TEST_SUB_PLOT,
    output_dir: str = "/tmp/ai_inspection_test/screenshots",
    **over: Any,
) -> AppConfig:
    """造一份能跑的 AppConfig（不读 config.yaml、不碰环境变量）"""
    kwargs: dict[str, Any] = {
        "feishu": FeishuConfig(
            app_token="U7BCbPxHeaA9ZLsnXU9cPVSanag",
            app_id="cli_test",
            app_secret="secret_test",
            tables=FeishuTables(
                units="tbl_units",
                points="tbl_points",
                rules="tbl_rules",
                records="tbl_records",
                orders="tbl_orders",
            ),
        ),
        "ai_provider": AIProviderConfig(
            type="zhipu",
            api_key="test_key_" + "x" * 30,
            api_key_env="AI_API_KEY",
            base_url="https://test.bigmodel.cn/api/paas/v4",
            model="GLM-4.6V",
            max_concurrency=2,
            retry_backoff=[0.01, 0.02, 0.04],
            request_timeout_sec=5,
        ),
        "screenshot": ScreenshotConfig(source="camera", output_dir=output_dir),
        "schedule": ScheduleConfig(),
        "notifier": NotifierConfig(),
        "logging": LoggingConfig(),
        "site_name": site_name,
        "sub_plot": sub_plot,
    }
    kwargs.update(over)
    return AppConfig(**kwargs)


@pytest.fixture
def point() -> dict:
    return make_point()


@pytest.fixture
def rule() -> dict:
    return make_rule()


@pytest.fixture
def app_config() -> AppConfig:
    return make_config()
