"""报警事件化整链路：真流水线 + 假飞书 / 假模型 / 假摄像头（开发计划 M3 验收）

覆盖：新问题建记录 → 同一问题累加 → 漏判一轮被比对补上 → 连续两轮不在关闭；同点位第二个问题；
摄像头掉线不误关；模型调用失败本轮不写；人工改了复核员判定结果后重新建记录；取不到位置时走兜底；
飞书查询延迟不重复建；「正常+违规」规则；--once 周期汇总。
"""
from __future__ import annotations

import itertools
import json
import time
from copy import deepcopy
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

import src.event_writer as event_writer_mod
from src.ai_provider import AIJSONError, AIResult
from src.event_tracker import MAX_NAME_BOXES, Box, boxes_from_name
from src.feishu_constants import (
    FIELDS,
    REC_STATUS_FIRST,
    REC_STATUS_MULTI,
    REC_STATUS_NORMAL,
    REVIEW_RECOVERED,
    REVIEW_TRACKING,
)
from src.inspector import Inspector
from src.rtsp_capture import CaptureResult
from src.utils import FeishuError
from tests.conftest import TEST_PLOT, TEST_RULE_CODE, make_config, make_point, make_rule

TRASH = [100, 600, 200, 700]
CAR = [700, 200, 900, 400]


# ─── 假飞书：内存里的巡检记录表 + 花名册 + 模型配置 ─────────────────

class FakeFeishu:
    def __init__(self, cfg):
        self._cfg = cfg.feishu
        self.records: dict[str, dict] = {}
        self.files: dict[str, tuple[str, bytes]] = {}
        self.fail_query = False
        self.lag = False            # 新建的记录在下一次查询里还查不到
        self.fail_update = False
        self.local_names: list[str] = []
        self.stale: dict[str, dict] = {}
        self.tokens: dict[str, str] = {}
        self._ids = itertools.count(1)
        self.roster = [{"fields": {
            FIELDS.F_ROSTER_PLOT: TEST_PLOT,
            FIELDS.F_ROSTER_ENV_SUPERVISOR: [{"id": "ou_env", "name": "环境主管"}],
            FIELDS.F_ROSTER_ORDER_SUPERVISOR: [{"id": "ou_order", "name": "秩序主管"}],
            FIELDS.F_ROSTER_PROJECT_ENV: [{"id": "ou_penv", "name": "项目环境"}],
            FIELDS.F_ROSTER_DIRECTOR: [{"id": "ou_dir", "name": "地块主任"}],
            FIELDS.F_ROSTER_PROJECT_HEAD: [{"id": "ou_head", "name": "项目总"}],
        }}]

    # 读
    def list_records(self, table, filter_expr=None, sort=None, field_names=None,
                     page_size=100, with_automatic=False):
        if table == self._cfg.tables.records:
            if self.fail_query:
                raise FeishuError("飞书 500")
            out = []
            for r in self.records.values():
                if r.pop("hidden", False):
                    continue
                row = self._render(r)
                row["fields"].update(deepcopy(self.stale.get(r["record_id"], {})))   # 陈旧副本
                out.append(row)
            return out
        if table == self._cfg.tables.roster:
            return deepcopy(self.roster)
        return []

    def _render(self, r: dict) -> dict:
        f = deepcopy(r["fields"])
        for k in (FIELDS.F_REC_PHOTO, FIELDS.F_REC_RECOVERY_PHOTO):
            if k in f:
                f[k] = [{"file_token": p["file_token"], "name": self.files[p["file_token"]][0],
                         "size": 1, "type": "image/jpeg"} for p in f[k]]
        return {"record_id": r["record_id"], "fields": f, "created_time": r["created_time"]}

    def download_media(self, token: str) -> bytes:
        return self.files[token][1]

    def get_record(self, table, rid) -> dict:
        if rid not in self.records:
            raise FeishuError("飞书字段错误 1254043: RecordIdNotFound")
        return self._render(self.records[rid])

    # 写
    def upload_file(self, table, path, file_name=None) -> str:
        token = f"tok{next(self._ids)}"
        self.local_names.append(Path(path).name)
        self.files[token] = (file_name or Path(path).name, Path(path).read_bytes())
        return token

    def create_record(self, table, fields, client_token=None) -> str:
        if client_token and client_token in self.tokens:     # 飞书按 client_token 幂等
            return self.tokens[client_token]
        rid = f"rec{next(self._ids)}"
        self.records[rid] = {"record_id": rid, "fields": deepcopy(fields),
                             "created_time": int(time.time() * 1000), "hidden": self.lag}
        if client_token:
            self.tokens[client_token] = rid
        return rid

    def update_record(self, table, rid, fields) -> None:
        if self.fail_update:
            raise FeishuError("飞书 500")
        self.records[rid]["fields"].update(deepcopy(fields))

    # 断言用
    def tracking(self) -> list[dict]:
        return [r["fields"] for r in self.records.values()
                if r["fields"].get(FIELDS.F_REC_REVIEW) == REVIEW_TRACKING]

    def photo_names(self, fields: dict, key=FIELDS.F_REC_PHOTO) -> list[str]:
        return [self.files[p["file_token"]][0] for p in fields.get(key, [])]


class FakeCamera:
    """按当前「场景」画一张图：灰底上每个物体一个红块"""

    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.objects: list[list[int]] = []
        self.offline = False
        self._n = itertools.count(1)

    def capture_frame(self, point_id, url, detect_regions=None, point_status=""):
        if self.offline:
            return CaptureResult(False, None, "RTSP 鉴权失败", 5)
        img = Image.new("RGB", (1000, 600), (128, 128, 128))
        d = ImageDraw.Draw(img)
        for x1, y1, x2, y2 in self.objects:
            d.rectangle([x1, y1 * 0.6, x2, y2 * 0.6], fill=(220, 30, 30))
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / f"{point_id}_{next(self._n)}.jpg"
        img.save(path, "JPEG")
        return CaptureResult(True, str(path), None, 5)


class FakeAI:
    def __init__(self):
        self.result: AIResult | Exception = AIResult("正常", "画面正常", "{}")
        self.answers: list[str] = []
        self.asked: list[tuple[bytes, str]] = []          # 裁局部比对
        self.verify_answer = "是"                          # 违规复核默认确认，不改变原有用例的结论
        self.verified: list[tuple[bytes, str]] = []

    def analyze(self, image_bytes, prompt, point_id=""):
        self.prompts = getattr(self, "prompts", []) + [prompt]
        if isinstance(self.result, Exception):
            raise self.result
        return deepcopy(self.result)

    def ask(self, image_bytes, prompt, point_id=""):
        if '"违规"' in prompt:
            self.verified.append((image_bytes, prompt))
            a = self.verify_answer.pop(0) if isinstance(self.verify_answer, list) else self.verify_answer
            return json.dumps({"违规": a, "理由": ""}, ensure_ascii=False)
        self.asked.append((image_bytes, prompt))
        return json.dumps({"上次问题": self.answers.pop(0), "理由": ""}, ensure_ascii=False)


def violation(*boxes, reason="左下角有垃圾"):
    return AIResult("违规", reason, "{}", [{"label": "垃圾", "box_2d": b} for b in boxes])


NORMAL = AIResult("正常", "画面正常", "{}")


@pytest.fixture
def site(tmp_path):
    cfg = make_config(output_dir=str(tmp_path / "shots"))
    feishu = FakeFeishu(cfg)
    cam = FakeCamera(tmp_path / "shots")
    ai = FakeAI()
    ins = Inspector(cfg, feishu, ai, cam)
    point = make_point(**{FIELDS.F_POINTS_SCENE_CLASS: "环境类"})
    rules = {TEST_RULE_CODE: make_rule(**{FIELDS.F_RULES_FUNC_OWNER: [{"id": "ou_func"}]})}

    def round_(result=None, objects=None):
        if result is not None:
            ai.result = result
        if objects is not None:
            cam.objects = objects
        return ins._inspect_point_phased([point], rules)

    return feishu, cam, ai, ins, round_


# ─── 主线：一个问题从出现到消失 ───────────────────────────────

def test_new_problem_creates_one_tracking_record(site) -> None:
    feishu, _, _, _, round_ = site
    assert round_(violation(TRASH), [TRASH]) == 1
    [rec] = feishu.tracking()
    assert rec[FIELDS.F_REC_STATUS] == REC_STATUS_FIRST
    assert rec[FIELDS.F_REC_ALARM_STREAK] == 1
    assert rec[FIELDS.F_REC_AI_REASON] == "左下角有垃圾"
    assert rec[FIELDS.F_REC_POINT] == "20260910001"
    assert FIELDS.F_REC_DURATION in rec
    [name] = feishu.photo_names(rec)
    assert boxes_from_name(name) == [Box(*TRASH)]              # 坐标写进文件名
    # 责任人：环境类取环境列；职能负责人来自规则；推送群没配置就不写
    assert rec[FIELDS.F_REC_OWNER] == [{"id": "ou_env"}]
    assert rec[FIELDS.F_REC_PROJECT_OWNER] == [{"id": "ou_penv"}]
    assert rec[FIELDS.F_REC_FUNC_OWNER] == [{"id": "ou_func"}]
    assert FIELDS.F_REC_PUSH_GROUP not in rec


def test_same_problem_accumulates_on_the_same_record(site) -> None:
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    first_photo = feishu.tracking()[0][FIELDS.F_REC_PHOTO][0]["file_token"]
    round_(violation([110, 610, 210, 710]), [TRASH])
    round_(violation(TRASH), [TRASH])
    [rec] = feishu.tracking()
    assert rec[FIELDS.F_REC_ALARM_STREAK] == 3
    assert rec[FIELDS.F_REC_STATUS] == REC_STATUS_MULTI
    tokens = [p["file_token"] for p in rec[FIELDS.F_REC_PHOTO]]
    assert len(tokens) == 2 and tokens[1] == first_photo         # 第 2 张保留首次报警图
    assert tokens[0] != first_photo                              # 第 1 张换成最新
    assert rec[FIELDS.F_REC_AI_REASON] == "左下角有垃圾"          # 结论保留首次
    assert ai.asked == []                                        # 位置对上就不比对


def test_missed_detection_is_confirmed_by_compare(site) -> None:
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    photo = feishu.tracking()[0][FIELDS.F_REC_PHOTO]
    ai.answers = ["在"]
    round_(NORMAL, [TRASH])
    [rec] = feishu.tracking()
    assert rec[FIELDS.F_REC_ALARM_STREAK] == 2
    assert rec[FIELDS.F_REC_PHOTO] == photo                      # 补漏判不换照片
    [(pair, prompt)] = ai.asked
    assert Image.open(__import__("io").BytesIO(pair)).size == (1932, 720)
    assert "上次的问题：左下角有垃圾" in prompt


def test_two_gone_rounds_close_the_event(site) -> None:
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    ai.answers = ["不在", "不在"]
    round_(NORMAL, [])
    assert len(feishu.tracking()) == 1                           # 一轮不在还不关
    round_(NORMAL, [])
    assert feishu.tracking() == []
    [rec] = [r["fields"] for r in feishu.records.values()]
    assert rec[FIELDS.F_REC_STATUS] == REC_STATUS_NORMAL
    assert rec[FIELDS.F_REC_REVIEW] == REVIEW_RECOVERED
    assert len(rec[FIELDS.F_REC_RECOVERY_PHOTO]) == 1
    round_(NORMAL, [])                                           # 关闭后不再比对
    assert len(ai.asked) == 2


def test_present_between_gone_rounds_restarts_count(site) -> None:
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    ai.answers = ["不在", "在", "不在"]
    for _ in range(3):
        round_(NORMAL, [])
    assert len(feishu.tracking()) == 1


def test_unclear_compare_does_nothing(site) -> None:
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    before = deepcopy(feishu.tracking())
    ai.answers = ["看不清"]
    round_(NORMAL, [])
    assert feishu.tracking() == before


def test_second_problem_at_same_point_gets_its_own_record(site) -> None:
    feishu, _, _, _, round_ = site
    round_(violation(TRASH), [TRASH])
    round_(violation(TRASH, CAR), [TRASH, CAR])
    recs = feishu.tracking()
    assert len(recs) == 2
    latest = {tuple(boxes_from_name(feishu.photo_names(r)[0])) for r in recs}
    assert latest == {(Box(*TRASH),), (Box(*CAR),)}              # 各自只记自己的框


def test_several_new_boxes_in_one_round_make_one_record(site) -> None:
    feishu, _, _, _, round_ = site
    round_(violation(TRASH, CAR), [TRASH, CAR])
    assert len(feishu.tracking()) == 1


# ─── 不该动的时候不动 ─────────────────────────────────────────

def test_camera_offline_never_closes(site) -> None:
    feishu, cam, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    cam.offline = True
    for _ in range(5):
        round_(NORMAL, [])
    assert len(feishu.tracking()) == 1 and ai.asked == []


@pytest.mark.parametrize("failure", [TimeoutError("网关超时"), AIJSONError("坏 JSON")])
def test_model_failure_writes_nothing(site, failure) -> None:
    feishu, _, _, _, round_ = site
    round_(violation(TRASH), [TRASH])
    before = deepcopy(feishu.records)
    round_(failure, [])
    assert feishu.records == before


@pytest.mark.parametrize("status", ["无法判断", "无相关图像"])
def test_uncertain_round_writes_nothing(site, status) -> None:
    feishu, _, _, _, round_ = site
    round_(violation(TRASH), [TRASH])
    before = deepcopy(feishu.records)
    round_(AIResult(status, "太暗", "{}"), [])
    assert feishu.records == before


def test_query_failure_skips_the_round(site) -> None:
    feishu, _, _, _, round_ = site
    feishu.fail_query = True
    round_(violation(TRASH), [TRASH])
    assert feishu.records == {}


def test_normal_round_without_open_record_writes_nothing(site) -> None:
    feishu, _, ai, _, round_ = site
    round_(NORMAL, [])
    assert feishu.records == {} and feishu.files == {} and ai.asked == []


# ─── 兜底 ──────────────────────────────────────────────────

def test_feishu_lag_does_not_duplicate(site) -> None:
    """刚建的记录飞书下一次还查不到 —— 不补上就会同一个问题再建一条、再派一张单"""
    feishu, _, _, _, round_ = site
    feishu.lag = True
    round_(violation(TRASH), [TRASH])
    feishu.lag = False
    round_(violation(TRASH), [TRASH])
    [rec] = feishu.tracking()
    assert rec[FIELDS.F_REC_ALARM_STREAK] == 2


def test_human_review_change_starts_a_new_event(site) -> None:
    """复核员判为误报（改了复核员判定结果）→ 记录移出跟踪，之后再识别到重新建

    ⭐ 刚建的记录在本地缓存里（补飞书查询延迟），人工在下一轮之前就改掉也得认：
    评审发现过缓存让被人关掉的记录「复活」—— 继续累加次数、触发升级推送。"""
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    [rid] = feishu.records
    feishu.records[rid]["fields"][FIELDS.F_REC_REVIEW] = "正常"
    round_(violation(TRASH), [TRASH])
    assert len(feishu.records) == 2 and len(feishu.tracking()) == 1
    assert feishu.records[rid]["fields"][FIELDS.F_REC_ALARM_STREAK] == 1   # 被人工关掉的不再动
    ai.answers = ["不在", "不在"]
    round_(NORMAL, [])
    round_(NORMAL, [])
    assert feishu.records[rid]["fields"][FIELDS.F_REC_REVIEW] == "正常"    # 人工结论不被覆盖


def test_deleted_fresh_record_pauses_then_recovers(site, monkeypatch) -> None:
    """刚建的记录被删：取不到时先不写（也可能是还没同步，不能当成删了去重复建），
    本地缓存过期后照常判断、建新记录"""
    feishu, _, _, _, round_ = site
    round_(violation(TRASH), [TRASH])
    [rid] = feishu.records
    del feishu.records[rid]
    round_(violation(TRASH), [TRASH])
    assert feishu.records == {}
    later = time.monotonic() + event_writer_mod.RECENT_TTL_SEC + 1
    monkeypatch.setattr(event_writer_mod.time, "monotonic", lambda: later)
    round_(violation(TRASH), [TRASH])
    assert len(feishu.tracking()) == 1


def test_human_closed_record_not_revived_by_stale_query(site) -> None:
    """核对过「已被人工移出跟踪」的记录，之后陈旧的查询结果里又冒出来也不认"""
    feishu, _, _, _, round_ = site
    round_(violation(TRASH), [TRASH])
    [rid] = feishu.records
    feishu.records[rid]["fields"][FIELDS.F_REC_REVIEW] = "正常"
    round_(violation(TRASH), [TRASH])                      # 核对后丢掉，另建一条
    feishu.stale[rid] = {FIELDS.F_REC_REVIEW: REVIEW_TRACKING}
    round_(violation(TRASH), [TRASH])
    assert feishu.records[rid]["fields"][FIELDS.F_REC_ALARM_STREAK] == 1


def test_unverifiable_fresh_record_skips_the_round(site, monkeypatch) -> None:
    """查询里没有、单独核对又失败：宁可这一轮不写，也不能重复建或改错记录"""
    feishu, _, _, _, round_ = site
    feishu.lag = True
    round_(violation(TRASH), [TRASH])
    feishu.lag = True                                     # 下一次查询仍查不到

    def broken(table, rid):
        raise FeishuError("飞书 500")
    monkeypatch.setattr(feishu, "get_record", broken)
    before = deepcopy(feishu.records)
    for r in before.values():
        r.pop("hidden", None)
    round_(violation(TRASH), [TRASH])
    for r in feishu.records.values():
        r.pop("hidden", None)
    assert feishu.records == before


def test_partially_detected_group_does_not_spawn_duplicate(site) -> None:
    """⭐ 三袋垃圾这一轮只框到两袋：记录的位置不能缩水，否则下一轮再框到第三袋就多建一条、多派一张单"""
    feishu, _, _, _, round_ = site
    round_(violation(TRASH, CAR), [TRASH, CAR])
    round_(violation(TRASH), [TRASH, CAR])                # 这一轮漏了 CAR
    round_(violation(TRASH, CAR), [TRASH, CAR])           # CAR 又框到了
    [rec] = feishu.tracking()
    assert rec[FIELDS.F_REC_ALARM_STREAK] == 3


def test_many_boxes_still_recorded(site) -> None:
    """⭐ 一次框十几个：文件名不能超长（飞书 250 字符、Windows 路径 260 字符），否则这轮违规整个丢掉"""
    feishu, _, _, _, round_ = site
    boxes = [[i * 60, 100, i * 60 + 50, 200] for i in range(16)]
    round_(violation(*boxes), boxes)
    [rec] = feishu.tracking()
    [name] = feishu.photo_names(rec)
    assert len(name) < 250 and len(boxes_from_name(name)) == 16 <= MAX_NAME_BOXES
    assert all("__box_" not in n for n in feishu.local_names)  # 本地文件用短名


def test_create_retry_does_not_duplicate(site) -> None:
    """飞书其实已经建好、却回了可重试的错误：带同一个 client_token 重发，不会多建一条"""
    feishu, _, _, ins, round_ = site
    ins._FEISHU_DATA_NOT_READY_BASE_DELAY_SEC = 0
    real_create = feishu.create_record
    calls = []

    def flaky_create(table, fields, client_token=None):
        calls.append(client_token)
        rid = real_create(table, fields, client_token=client_token)
        if len(calls) == 1:
            raise FeishuError("飞书 400: {\"code\":1254607,\"msg\":\"Data not ready\"}")
        return rid
    feishu.create_record = flaky_create
    round_(violation(TRASH), [TRASH])
    assert len(calls) == 2 and calls[0] == calls[1] and calls[0]
    assert len(feishu.records) == 1


def test_violation_without_boxes_skips_compare(site) -> None:
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    round_(AIResult("违规", "有垃圾", "{}", []), [TRASH])
    assert ai.asked == []
    assert feishu.tracking()[0][FIELDS.F_REC_ALARM_STREAK] == 2


def test_violation_without_boxes_then_blind_recovery(site) -> None:
    """模型判违规却没给框：照片没有坐标 → 之后取不到位置，按单图连续 3 轮正常关闭"""
    feishu, _, ai, _, round_ = site
    round_(AIResult("违规", "有垃圾", "{}", []), [TRASH])
    [rec] = feishu.tracking()
    assert "__box_" not in feishu.photo_names(rec)[0]
    round_(NORMAL, [])
    round_(NORMAL, [])
    assert len(feishu.tracking()) == 1
    round_(NORMAL, [])
    assert feishu.tracking() == [] and ai.asked == []


def test_blind_record_gets_position_from_next_violation(site) -> None:
    feishu, _, ai, _, round_ = site
    round_(AIResult("违规", "有垃圾", "{}", []), [TRASH])
    round_(violation(CAR), [CAR])                         # 不新建，累加到取不到位置的那条
    [rec] = feishu.tracking()
    assert rec[FIELDS.F_REC_ALARM_STREAK] == 2
    assert boxes_from_name(feishu.photo_names(rec)[0]) == [Box(*CAR)]
    ai.answers = ["在"]
    round_(NORMAL, [CAR])                                 # 有位置了，下一轮就能比对
    assert len(ai.asked) == 1


def test_close_write_failure_closes_on_next_gone(site) -> None:
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    ai.answers = ["不在", "不在", "不在"]
    round_(NORMAL, [])
    feishu.fail_update = True
    round_(NORMAL, [])
    feishu.fail_update = False
    assert len(feishu.tracking()) == 1
    round_(NORMAL, [])                                    # 不用从头再数两轮
    assert feishu.tracking() == []


# ─── 其他 ──────────────────────────────────────────────────

def test_both_mode_still_records_normal_rounds(site) -> None:
    feishu, cam, ai, ins, _ = site
    point = make_point(**{FIELDS.F_POINTS_SCENE_CLASS: "环境类"})
    rules = {TEST_RULE_CODE: make_rule(record_mode="正常+违规")}
    ai.result = NORMAL
    ins._inspect_point_phased([point], rules)
    [rec] = [r["fields"] for r in feishu.records.values()]
    assert rec[FIELDS.F_REC_STATUS] == REC_STATUS_NORMAL
    assert FIELDS.F_REC_REVIEW not in rec                          # 不参与事件跟踪


def test_screenshots_never_kept_locally(site, tmp_path) -> None:
    _, cam, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    ai.answers = ["不在"]
    round_(NORMAL, [])
    round_(TimeoutError("x"), [])
    assert list(cam.out_dir.glob("*")) == []


def test_order_scene_uses_order_owner(site) -> None:
    feishu, _, ai, ins, _ = site
    point = make_point(**{FIELDS.F_POINTS_SCENE_CLASS: "秩序类"})
    ai.result = violation(TRASH)
    ins._inspect_point_phased([point], {TEST_RULE_CODE: make_rule()})
    [rec] = feishu.tracking()
    assert rec[FIELDS.F_REC_OWNER] == [{"id": "ou_order"}]
    assert FIELDS.F_REC_PROJECT_OWNER not in rec                    # 花名册里这一格是空的


def test_stale_event_logged_once_a_day(site, caplog) -> None:
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    [rid] = feishu.records
    feishu.records[rid]["created_time"] -= 25 * 3600 * 1000
    with caplog.at_level("WARNING"):
        round_(violation(TRASH), [TRASH])
        round_(violation(TRASH), [TRASH])
    assert sum("[事件汇总]" in m for m in caplog.messages) == 1


def test_run_cycle_uses_the_same_pipeline(site) -> None:
    feishu, _, ai, ins, _ = site
    ins._enable_hot_reload = False
    later = f"{(time.localtime().tm_hour + 2) % 24:02d}:00"          # 两小时后才上班
    ins._points_cache = [make_point(),
                         make_point("rec_point_2", auto="20260910002", work_start=later, work_dur="1")]
    ins._rules_cache = {TEST_RULE_CODE: make_rule()}
    ai.result = violation(TRASH)
    report = ins.run_cycle()
    assert report.total_points == 2
    assert report.normal_skipped == 1                              # 非工作时间
    assert report.first_alarm == 1 and report.failed == 0
    assert report.screenshot_success == 1 and report.ai_success == 1 and report.write_success == 1
    assert len(feishu.tracking()) == 1


def test_run_cycle_counts_capture_failures(site) -> None:
    """--once 的周期汇总要把截图失败算进失败数，不能报得比实际好"""
    _, cam, _, ins, _ = site
    ins._enable_hot_reload = False
    ins._points_cache = [make_point()]
    ins._rules_cache = {TEST_RULE_CODE: make_rule()}
    cam.offline = True
    report = ins.run_cycle()
    assert report.failed == 1 and report.screenshot_success == 0


def test_points_without_rule_or_prompt_are_skipped(site) -> None:
    feishu, _, ai, ins, _ = site
    ai.result = violation(TRASH)
    no_rule = make_point(rule_code=None)
    other_rule = make_point("rec_point_3", rule_code="不存在")
    empty_prompt_rules = {TEST_RULE_CODE: make_rule(prompt="")}
    assert ins._inspect_point_phased([no_rule, other_rule], {TEST_RULE_CODE: make_rule()}) == 0
    assert ins._inspect_point_phased([make_point()], empty_prompt_rules) == 0
    assert feishu.records == {}


# ─── v2.9.2 违规复核（试点首批误报）─────────────────────────────

def test_rejected_violation_creates_nothing(site) -> None:
    """模型判违规、复核答「否」：不建记录（观云海 10-10：框在树冠上判「垃圾桶满溢」）"""
    feishu, _, ai, _, round_ = site
    ai.verify_answer = "否"
    assert round_(violation(TRASH), [TRASH]) == 0
    assert feishu.records == {}
    [(crop, prompt), (whole, whole_prompt)] = ai.verified                   # 局部否 → 整图再问一次
    assert Image.open(__import__("io").BytesIO(crop)).size == (960, 720)   # 先送框所在的一块
    assert "散落废弃物" in prompt                                            # 按「垃圾」标签问
    assert Image.open(__import__("io").BytesIO(whole)).size == (1000, 600)  # 再送整张原图
    assert whole_prompt.startswith("这是一张监控画面。")


def test_confirmed_violation_creates_record(site) -> None:
    feishu, _, ai, _, round_ = site
    assert round_(violation(TRASH), [TRASH]) == 1
    assert len(feishu.tracking()) == 1 and len(ai.verified) == 1


def test_rejected_violation_counts_as_normal_for_open_records(site) -> None:
    """复核全否定 = 本轮正常：已有记录照常比对，连续两轮不在就关"""
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    ai.verify_answer = "否"
    ai.answers = ["不在", "不在"]
    round_(violation(CAR), [])
    round_(violation(CAR), [])
    assert feishu.tracking() == [] and len(ai.asked) == 2
    assert len(feishu.records) == 1                            # 被否定的 CAR 没建记录


def test_violation_without_boxes_is_not_verified(site) -> None:
    feishu, _, ai, _, round_ = site
    ai.verify_answer = "否"
    round_(violation(), [])
    assert ai.verified == [] and len(feishu.tracking()) == 1    # 没框没法复核，照旧建


def test_both_mode_rejected_violation_records_normal(site) -> None:
    """「正常+违规」规则：复核否定后按正常另记一条，结论注明复核否定"""
    feishu, _, ai, ins, _ = site
    ai.result, ai.verify_answer = violation(TRASH), "否"
    ins._inspect_point_phased([make_point()], {TEST_RULE_CODE: make_rule(record_mode="正常+违规")})
    [rec] = [r["fields"] for r in feishu.records.values()]
    assert rec[FIELDS.F_REC_STATUS] == REC_STATUS_NORMAL
    assert rec[FIELDS.F_REC_AI_REASON].startswith("复核否定：")


def _finishes(fn, timeout=10.0):
    """流水线卡死时测试不能跟着挂住：放到线程里跑，超时算失败"""
    import threading
    out: dict = {}
    t = threading.Thread(target=lambda: out.setdefault("v", fn()), daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), "流水线卡死了"
    return out.get("v")


def test_partial_rejection_draws_only_confirmed_box(site) -> None:
    feishu, _, ai, _, round_ = site
    ai.verify_answer = ["否", "是"]           # 两个框同属「垃圾」：一个局部否、一个局部是 → 框没漂，否的直接删
    round_(violation(TRASH, CAR, reason="有垃圾，有违停"), [TRASH, CAR])
    [rec] = feishu.tracking()
    [name] = feishu.photo_names(rec)
    assert boxes_from_name(name) == [Box(*CAR)]
    assert rec[FIELDS.F_REC_AI_REASON] == "有垃圾，有违停（复核排除：垃圾）"


def test_nan_box_does_not_hang_pipeline(site) -> None:
    """模型给 NaN 坐标：以前在写飞书线程里被兜住，复核挪到大模型线程后不能把它拖死"""
    feishu, _, ai, ins, round_ = site
    ai.result = AIResult("违规", "有垃圾", "{}", [{"label": "垃圾", "box_2d": [float("nan"), 1, 2, 3]}])
    _finishes(lambda: round_())
    assert ai.verified == [] and len(feishu.tracking()) == 1      # 定位不了 = 违规没给框，照旧


def test_check_error_falls_back_to_original_result(site, monkeypatch) -> None:
    import src.inspector as inspector_mod
    feishu, _, _, _, round_ = site

    def boom(*a, **k):
        raise RuntimeError("复核模块出 bug")
    monkeypatch.setattr(inspector_mod, "check_violation", boom)
    assert _finishes(lambda: round_(violation(TRASH), [TRASH])) == 1
    assert len(feishu.tracking()) == 1


def test_dead_ai_thread_does_not_hang_pipeline(site, monkeypatch) -> None:
    """大模型线程在 try 之外出异常退出：下游照样收到结束信号，这一批结束、不卡死"""
    feishu, _, _, ins, round_ = site
    monkeypatch.setattr(ins, "_resolve_unit_name", lambda fields: 1 / 0)
    assert _finishes(lambda: round_(violation(TRASH), [TRASH])) == 0
    assert feishu.records == {}


def test_dead_ai_thread_leftover_screenshots_deleted(site, monkeypatch, tmp_path) -> None:
    """大模型线程死了，排在后面的点位截图没人处理：这一批结束时删掉（本地不存图）"""
    _, _, _, ins, _ = site
    monkeypatch.setattr(ins, "_resolve_unit_name", lambda fields: 1 / 0)
    points = [make_point(f"rec_point_{i}") for i in range(4)]
    _finishes(lambda: ins._inspect_point_phased(points, {TEST_RULE_CODE: make_rule()}))
    assert len(list((tmp_path / "shots").glob("*.jpg"))) <= 1      # 只有死的那一刻手上那张



def test_drifted_box_rescued_by_whole_image(site) -> None:
    """框画偏了：局部否、整图是 → 照常建记录，但不画那个错框（10-14 空港「监控室门口」）"""
    feishu, _, ai, _, round_ = site
    ai.verify_answer = ["否", "是"]
    assert round_(violation(TRASH), [TRASH]) == 1
    [rec] = feishu.tracking()
    assert len(ai.verified) == 2
    [name] = feishu.photo_names(rec)
    assert boxes_from_name(name) is None                           # 没有坐标：下一轮框对了再补位置


def test_drift_rescue_with_open_record_compares_instead_of_creating(site) -> None:
    """已有记录在跟踪时框画偏了、整图确认有问题：按正常轮次比对已有记录（答「在」累加），不新建"""
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])                                 # 记录 A，位置在 TRASH
    ai.verify_answer = ["否", "是"]                                    # 本轮框画到了 CAR 那边：局部否、整图是
    ai.answers = ["在"]
    round_(violation(CAR), [TRASH])
    [rec] = feishu.tracking()
    assert rec[FIELDS.F_REC_ALARM_STREAK] == 2 and len(ai.asked) == 1


def test_drift_rescue_compares_every_open_record(site) -> None:
    """两条不相干的记录在跟踪：两条都照常比对，不把这次报警硬算到最新那条上"""
    feishu, _, ai, _, round_ = site
    round_(violation(TRASH), [TRASH])
    round_(violation(TRASH, CAR), [TRASH, CAR])                       # CAR 不在 TRASH 附近 → 第二条记录
    assert len(feishu.tracking()) == 2
    counts = sorted(r[FIELDS.F_REC_ALARM_STREAK] for r in feishu.tracking())
    ai.verify_answer = ["否", "是"]
    ai.answers = ["在", "在"]
    round_(violation([450, 50, 550, 150]), [TRASH, CAR])              # 框漂到空处：局部否、整图是
    assert len(feishu.tracking()) == 2 and len(ai.asked) == 2
    assert sorted(r[FIELDS.F_REC_ALARM_STREAK] for r in feishu.tracking()) == [c + 1 for c in counts]


# ─── v3.0.2 问题类别 ───────────────────────────────

def test_category_hint_only_in_hub_mode(tmp_path) -> None:
    from types import SimpleNamespace
    from src.ai_provider.base import CATEGORY_HINT
    cfg = make_config(output_dir=str(tmp_path / "shots"))
    ai = FakeAI()
    ins = Inspector(cfg, FakeFeishu(cfg), ai, FakeCamera(tmp_path / "shots"))
    rules = {TEST_RULE_CODE: make_rule(**{FIELDS.F_RULES_PROMPT: "看垃圾，输出 JSON"})}
    ins._inspect_point_phased([make_point()], rules)
    assert ai.prompts[-1] == "看垃圾，输出 JSON"                      # 飞书模式：提示词原样
    ins._hub = SimpleNamespace()
    ins._inspect_point_phased([make_point()], rules)
    assert ai.prompts[-1] == "看垃圾，输出 JSON" + CATEGORY_HINT       # 中台模式：要类别
