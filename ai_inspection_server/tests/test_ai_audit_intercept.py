"""中台二审全量拦截模式、方案 A 单一真源提示词、独立审核进程与后台接口测试。"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from contextlib import contextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import ai_audit, auditor, clock, config_source, configpkg, db, events, outbox, rule_prompts, worker
from app.channels import tianwen as tw
from conftest import ADMIN, API, PLOT_A, jpeg


class FakeAuditClient:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def ask(self, prompt: str, images_bytes: list, *, timeout_sec: int | None = None) -> ai_audit.AuditResponse:
        self.calls.append({
            "prompt": prompt,
            "image_count": len(images_bytes),
            "timeout_sec": timeout_sec,
        })
        if not self.responses:
            return ai_audit.AuditResponse(
                content='{"verdict":"误判","what_seen":"黄色地锁","reason":"属于车位固定地锁，命中豁免"}',
                prompt_tokens=1400, eval_tokens=50, cost_ms=4200,
            )
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _setup_tianwen_site(client):
    r = client.patch(
        API + "/admin/sites", headers=ADMIN,
        json={"plot": PLOT_A, "channel": "tianwen", "mirror_feishu": True, "tw_owner_id": "COMM-1"},
    )
    assert r.status_code == 200, r.text


def _post_event(client, machine, *, rule_code="20260624001", boxes=None, reason="地面发现疑似垃圾",
                with_image=True, point_record_id="recP1"):
    eid = str(uuid.uuid4())
    boxes = [{"label": "垃圾", "box_2d": [200, 300, 320, 420]}] if boxes is None else boxes
    r = client.post(API + "/events", headers=machine, json={
        "event_id": eid, "seq": 1, "action": "create", "at": clock.to_ms(clock.now()),
        "point_record_id": point_record_id, "point_name": "1 栋垃圾房", "unit_name": "云中苑环境",
        "rule_code": rule_code, "scene": "环境类", "ai_status": "违规",
        "ai_reason": reason, "category": "保洁", "boxes": boxes,
    })
    assert r.status_code == 200, r.text
    if with_image:
        r = client.put(
            f"{API}/events/{eid}/images/first", headers=machine,
            params={"taken_at": clock.to_ms(clock.now()), "boxes": json.dumps(boxes, ensure_ascii=False)},
            content=jpeg(1280, 720),
        )
        assert r.status_code == 200, r.text
    return eid


def test_rule_source_switch_only_stops_rules_sync(monkeypatch):
    monkeypatch.delenv("AI_INSPECTION_CONFIG_SOURCE", raising=False)
    monkeypatch.delenv("AI_INSPECTION_RULE_SOURCE", raising=False)
    assert config_source.database_owned("rules") is False
    assert config_source.database_owned("points") is False
    assert config_source.event_mirror_enabled() is True

    monkeypatch.setenv("AI_INSPECTION_RULE_SOURCE", "database")
    assert config_source.database_owned("rules") is True
    assert config_source.database_owned("points") is False
    assert config_source.database_owned("models") is False
    assert config_source.database_owned("roster") is False
    assert config_source.event_mirror_enabled() is True

    monkeypatch.setenv("AI_INSPECTION_RULE_SOURCE", "bad_value")
    try:
        config_source.database_owned("rules")
        assert False, "should reject invalid AI_INSPECTION_RULE_SOURCE"
    except RuntimeError:
        pass


def test_rule_prompts_split_compose_and_single_source(conn, ctx, client, machine):
    legacy = (
        "角色：地下车库综合巡检 AI。\n"
        "## 环境卫生判定\n"
        "发现散落垃圾判违规；黄色车位地锁豁免不算垃圾。\n\n"
        "## 坐标规范\n"
        "归一化坐标 [x1, y1, x2, y2]\n"
        "## 输出格式（严格 JSON）\n"
        '{"status":"正常|违规","bboxes":[{"label":"垃圾","box_2d":[100,100,200,200]}]}'
    )
    # 模拟飞书富文本分段形态（每段自带换行符）
    feishu_rich = [{"type": "text", "text": ln + "\n"} for ln in legacy.splitlines()]
    criteria, shell = rule_prompts.split_legacy_prompt(rule_prompts.raw_prompt_text({"Prompts": feishu_rich}))
    assert "黄色车位地锁豁免不算垃圾" in criteria
    assert "bboxes" not in criteria
    assert shell.startswith("## 坐标规范")
    assert "".join(legacy.split()) == "".join(rule_prompts.compose_client_prompt(criteria, shell).split())

    # 写入方案 A 两段结构到规则表
    synced = rule_prompts.sync_rule_fields({
        "规则编码": "20260624001", "场景": "公区环境卫生", "摄像头位置分类": "环境类",
        "业务判定标准": criteria, "客户端输出要求": shell, "状态": "有效",
    })
    db.update(conn, "ai_inspection_rule", {"fields_json": json.dumps(synced, ensure_ascii=False)},
              "rule_code=%s", ("20260624001",))
    configpkg.clear_cache()

    # 客户端配置包自动获得完整拼装的 Prompts（含 bboxes 外壳）
    _, pkg = configpkg.get(conn, ctx, PLOT_A, "")
    client_prompt = pkg["rules"]["20260624001"]["fields"]["Prompts"]
    assert "黄色车位地锁豁免不算垃圾" in client_prompt
    assert "## 坐标规范" in client_prompt and "box_2d" in client_prompt

    # 中台二审仅注入业务判定标准，不含 bboxes/box_2d 客户端外壳
    ev = {
        "plot": PLOT_A, "sub_plot": "云中苑", "point_name": "B1-01",
        "category": "保洁", "scene": "环境类", "rule_code": "20260624001",
        "rule_name": "公区环境卫生", "ai_reason": "发现垃圾",
    }
    audit_prompt = ai_audit.build_prompt(ev, [{"label": "垃圾", "box_2d": [100, 100, 200, 200]}], 2, conn=conn)
    assert "黄色车位地锁豁免不算垃圾" in audit_prompt
    assert "box_2d" not in audit_prompt
    assert "## 坐标规范" not in audit_prompt


def test_block_mode_misjudge_intercepts_all_side_effects(client, machine, conn, ctx, store, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block"})
    ctx.auditor = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"误判","what_seen":"黄色地锁","reason":"固定车位地锁，命中豁免"}', 1350, 48, 5100),
    ])

    eid = _post_event(client, machine, reason="通道有黄色垃圾")
    ev = events.get(conn, eid)
    assert ev["audit_state"] == events.AUDIT_PENDING
    assert tw.get_order(conn, eid) is None
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE event_id=%s", (eid,)) == 0

    # 挂起期间收到 bump，依然不能提前派单或镜像写飞书
    r = client.post(API + "/events", headers=machine, json={
        "event_id": eid, "seq": 2, "action": "bump", "count": 2, "at": clock.to_ms(now.tick(seconds=10)),
        "point_record_id": "recP1", "point_name": "1 栋垃圾房", "rule_code": "20260624001",
        "ai_reason": "仍有黄色物体", "boxes": [{"label": "垃圾", "box_2d": [200, 300, 320, 420]}],
    })
    assert r.status_code == 200
    assert tw.get_order(conn, eid) is None
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE event_id=%s", (eid,)) == 0

    # 独立审核进程执行拦截
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()
    msg = auditor.tick(conn, ctx, store, sched, breaker)
    assert msg and "拦截" in msg

    ev = events.get(conn, eid)
    assert ev["audit_state"] == events.AUDIT_BLOCKED
    assert ev["status"] == "closed"
    assert ev["close_reason"] == events.REASON_AI_AUDIT_MISJUDGE
    assert ev["is_misjudge"] == 1
    assert tw.get_order(conn, eid) is None
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE event_id=%s", (eid,)) == 0
    assert len(ctx.tianwen.created) == 0
    assert len(ctx.feishu.sent) == 0

    # 配置包应把已拦截事件放入 closed_events，通知现场停止跟踪
    _, pkg = configpkg.get(conn, ctx, PLOT_A, "")
    assert any(c["event_id"] == eid and c["reason"] == events.REASON_AI_AUDIT_MISJUDGE for c in pkg["closed_events"])


def test_block_mode_confirm_and_uncertain_release_to_dispatch(client, machine, conn, ctx, store, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block"})
    ctx.auditor = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"黑色垃圾袋","reason":"地面清晰散落垃圾袋"}', 1400, 50, 4500),
        ai_audit.AuditResponse('{"verdict":"存疑","what_seen":"远处暗影物体","reason":"画质模糊难以完全排除"}', 1410, 52, 4800),
    ])
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()

    e_confirm = _post_event(client, machine, reason="地面散落垃圾袋")
    now.tick(seconds=5)
    e_uncertain = _post_event(client, machine, reason="远景疑似杂物", boxes=[{"label": "垃圾", "box_2d": [700, 600, 780, 680]}])

    auditor.tick(conn, ctx, store, sched, breaker)
    auditor.tick(conn, ctx, store, sched, breaker)

    assert events.get(conn, e_confirm)["audit_state"] == events.AUDIT_PASSED
    assert events.get(conn, e_uncertain)["audit_state"] == events.AUDIT_PASSED_UNCERTAIN

    # 主 worker 消费发件箱，两条均应正常建天问单 + 发飞书群卡片
    worker.run_jobs(conn, ctx, store)
    worker.run_jobs(conn, ctx, store)
    assert tw.get_order(conn, e_confirm)["state"] == "created"
    assert tw.get_order(conn, e_uncertain)["state"] == "created"
    assert len(ctx.tianwen.created) == 2
    stats = ai_audit.summary(conn)
    assert stats["audit_completed"] == 2
    assert stats["audit_passed_and_sent"] == 1
    assert stats["released"] == 2 and stats["blocked"] == 0
    assert len(ai_audit.list_audits(conn, outcome="released")) == 2
    assert [row["event_id"] for row in ai_audit.list_audits(conn, outcome="sent")] == [e_confirm]


def test_block_mode_fail_open_on_error_parse_fail_and_circuit_open(client, machine, conn, ctx, store, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "breaker_threshold": 2, "breaker_pause_sec": 180})
    fake = FakeAuditClient([
        RuntimeError("ollama read timeout"),
        ai_audit.AuditResponse("不是合法JSON", 1200, 20, 3000),
        RuntimeError("ollama 500"),
        ai_audit.AuditResponse('{"verdict":"误判","what_seen":"不应被调用","reason":"熔断中不应调用"}', 100, 10, 100),
    ])
    ctx.auditor = fake
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()

    e1 = _post_event(client, machine, reason="异常1")
    e2 = _post_event(client, machine, reason="解析失败2", boxes=[{"label": "垃圾", "box_2d": [600, 200, 700, 300]}])
    e3 = _post_event(client, machine, reason="异常3触发熔断", boxes=[{"label": "垃圾", "box_2d": [100, 600, 200, 700]}])
    e4 = _post_event(client, machine, reason="熔断中直接放行", boxes=[{"label": "垃圾", "box_2d": [750, 750, 850, 850]}])

    for _ in range(4):
        auditor.tick(conn, ctx, store, sched, breaker)

    # 4 条全部降级放行，且第 4 条未调模型（熔断直接放行）
    for eid in (e1, e2, e3, e4):
        assert events.get(conn, eid)["audit_state"] == events.AUDIT_FALLBACK_PASSED
        assert tw.get_order(conn, eid) is not None
    assert len(fake.calls) == 3
    a4 = db.one(conn, "SELECT status FROM ai_inspection_audit WHERE event_id=%s", (e4,))
    assert a4["status"] == "circuit_open"

    worker.run_jobs(conn, ctx, store)
    assert len(ctx.tianwen.created) == 4


def test_worker_fail_open_when_auditor_stale_or_timeout(client, machine, conn, ctx, store, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "auditor_stale_sec": 30, "max_block_wait_sec": 90})
    # 没有审核进程心跳，事件等待超过 auditor_stale_sec 后主 worker 兜底放行
    eid = _post_event(client, machine, reason="真实火情")
    assert tw.get_order(conn, eid) is None

    now.tick(seconds=35)
    released = ai_audit.release_stale_pending(conn, ctx, store)
    assert released == 1
    assert events.get(conn, eid)["audit_state"] == events.AUDIT_FALLBACK_PASSED
    assert tw.get_order(conn, eid) is not None
    audit_row = db.one(conn, "SELECT status FROM ai_inspection_audit WHERE event_id=%s", (eid,))
    assert audit_row["status"] == "timeout"

    # 审核进程有心跳但单条审核超时（> max_block_wait_sec），同样兜底放行
    ai_audit.touch_heartbeat(conn)
    eid2 = _post_event(client, machine, reason="长时间未完成", boxes=[{"label": "垃圾", "box_2d": [650, 650, 750, 750]}])
    now.tick(seconds=95)
    ai_audit.touch_heartbeat(conn)
    assert ai_audit.release_stale_pending(conn, ctx, store) == 1
    assert events.get(conn, eid2)["audit_state"] == events.AUDIT_FALLBACK_PASSED


def test_nearby_box_dedup_cooldown_and_rescue_invalidates_dedup(client, machine, conn, ctx, store, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "dedup_cooldown_min": 30})
    fake = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"误判","what_seen":"黄色地锁","reason":"车位地锁豁免"}', 1300, 40, 4100),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"新位置垃圾","reason":"通道右侧有塑料袋"}', 1350, 45, 4300),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"无框报警","reason":"确认异常"}', 1200, 40, 3900),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"人工捞回后重审","reason":"重新送审确认"}', 1300, 40, 4000),
    ])
    ctx.auditor = fake
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()

    # 1. 首次误判
    e1 = _post_event(client, machine, boxes=[{"label": "垃圾", "box_2d": [200, 300, 300, 400]}])
    auditor.tick(conn, ctx, store, sched, breaker)
    assert events.get(conn, e1)["audit_state"] == events.AUDIT_BLOCKED
    assert len(fake.calls) == 1

    # 2. 5 分钟后同点位同规则邻近框 → 冷却拦截，零 GPU 调用
    now.tick(minutes=5)
    e2 = _post_event(client, machine, boxes=[{"label": "垃圾", "box_2d": [210, 310, 310, 410]}])
    auditor.tick(conn, ctx, store, sched, breaker)
    assert events.get(conn, e2)["audit_state"] == events.AUDIT_BLOCKED
    assert db.one(conn, "SELECT status FROM ai_inspection_audit WHERE event_id=%s", (e2,))["status"] == "dedup_blocked"
    assert len(fake.calls) == 1

    # 3. 同点位不同位置新框 → 正常调用模型并放行
    e3 = _post_event(client, machine, boxes=[{"label": "垃圾", "box_2d": [750, 700, 860, 820]}])
    auditor.tick(conn, ctx, store, sched, breaker)
    assert events.get(conn, e3)["audit_state"] == events.AUDIT_PASSED
    assert len(fake.calls) == 2

    # 4. 无框事件 → 不做位置冷却，正常调模型
    e4 = _post_event(client, machine, boxes=[])
    auditor.tick(conn, ctx, store, sched, breaker)
    assert events.get(conn, e4)["audit_state"] == events.AUDIT_PASSED
    assert len(fake.calls) == 3

    # 5. 人工捞回 e1 → 失效冷却，后续同框事件必须重新走模型
    events.rescue_blocked(conn, e1, ctx=ctx, store=store, actor="admin", note="实为真垃圾")
    assert events.get(conn, e1)["audit_state"] == events.AUDIT_RESCUED
    assert events.get(conn, e1)["status"] == "open"
    assert tw.get_order(conn, e1) is not None

    e5 = _post_event(client, machine, boxes=[{"label": "垃圾", "box_2d": [205, 305, 305, 405]}])
    auditor.tick(conn, ctx, store, sched, breaker)
    assert len(fake.calls) == 4
    assert events.get(conn, e5)["audit_state"] == events.AUDIT_PASSED


def test_client_recovers_before_audit_skips_cleanly(client, machine, conn, ctx, store, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block"})
    fake = FakeAuditClient()
    ctx.auditor = fake

    eid = _post_event(client, machine, reason="短暂物体")
    r = client.post(API + "/events", headers=machine, json={
        "event_id": eid, "seq": 2, "action": "close", "at": clock.to_ms(now.tick(seconds=10)),
        "point_record_id": "recP1", "point_name": "1 栋垃圾房", "rule_code": "20260624001",
    })
    assert r.status_code == 200
    ev = events.get(conn, eid)
    assert ev["status"] == "closed"
    assert ev["audit_state"] == events.AUDIT_SKIPPED_CLOSED
    assert auditor.tick(conn, ctx, store, worker.Schedule(), ai_audit.CircuitBreaker()) is None
    assert len(fake.calls) == 0
    assert tw.get_order(conn, eid) is None


def test_dashboard_audit_settings_records_rescue_and_rule_editor(conn, ctx, store, client, machine, monkeypatch, now):
    from dashboard.app.api import config_maintenance, hub_maintenance
    from dashboard.app.api.auth import CurrentUser, load_user
    from dashboard.app import hub_records

    _setup_tianwen_site(client)

    @contextmanager
    def session(_, autocommit=False):
        if autocommit:
            yield conn
        else:
            with db.transaction(conn):
                yield conn

    for mod in (config_maintenance, hub_maintenance):
        monkeypatch.setattr(mod.db, "session", session)
        monkeypatch.setattr(mod.db, "query", db.query)
        monkeypatch.setattr(mod.db, "one", lambda c, s, a=(): db.one(c, s.removesuffix(" FOR UPDATE"), a))
        monkeypatch.setattr(mod.db, "scalar", db.scalar)
        monkeypatch.setattr(mod.db, "execute", db.execute)
    monkeypatch.setattr(config_maintenance, "_vault", lambda: ctx.vault)

    # 兼容 SQLite 的 FOR UPDATE 去除 & 同步双路径导入的 clock.now
    from ai_inspection_server.app import clock as pkg_clock
    monkeypatch.setattr(pkg_clock, "now", now.now)
    orig_one = db.one
    monkeypatch.setattr(events.db, "one", lambda c, s, a=(): orig_one(c, s.removesuffix(" FOR UPDATE"), a))

    app = FastAPI()
    app.state.cfg = ctx.cfg
    app.include_router(config_maintenance.router)
    app.include_router(hub_maintenance.router)
    app.dependency_overrides[load_user] = lambda: CurrentUser(1, "admin", "admin", True, [])
    dash = TestClient(app)

    # 1. 规则编辑表单返回方案 A 两段字段，仅改「业务判定标准」即同步两端
    rules_list = dash.get("/api/manage/config/rules").json()
    rule_key = rules_list[0]["item_key"]
    form = dash.get("/api/manage/config/rules/form", params={"key": rule_key}).json()
    labels = [f["label"] for f in form["fields"]]
    assert "业务判定标准" in labels and "客户端输出要求" in labels
    r = dash.post(
        "/api/manage/config/rules",
        headers={"X-Admin-Intent": "maintain-config"},
        json={
            "key": rule_key, "version": form["version"],
            "changes": {
                "业务判定标准": "新标准：黄色地锁豁免，散落塑料袋判违规。",
                "客户端输出要求": "## 输出格式\n{\"status\":\"正常|违规\",\"bboxes\":[]}",
            },
        },
    )
    assert r.status_code == 200, r.text
    _, pkg = configpkg.get(conn, ctx, PLOT_A, "")
    assert "黄色地锁豁免" in pkg["rules"]["20260624001"]["fields"]["Prompts"]
    assert "## 输出格式" in pkg["rules"]["20260624001"]["fields"]["Prompts"]

    # 2. 二审配置切换为 block（带占位符校验）
    st = dash.get("/api/manage/hub/audit/settings").json()
    bad = dash.put(
        "/api/manage/hub/audit/settings",
        headers={"X-Admin-Intent": "maintain-hub"},
        json={"values": {"mode": "block", "prompt_template": "缺少必要占位符"}, "previous": st["values"]},
    )
    assert bad.status_code == 422

    ok = dash.put(
        "/api/manage/hub/audit/settings",
        headers={"X-Admin-Intent": "maintain-hub"},
        json={"values": {"mode": "block", "timeout_sec": 45, "dedup_cooldown_min": 30}, "previous": st["values"]},
    )
    assert ok.status_code == 200 and ok.json()["mode"] == "block"

    # 3. 拦截一条事件 + 验证列表与人工捞回
    ctx.auditor = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"误判","what_seen":"反光","reason":"地面反光"}', 1300, 40, 4100),
    ])
    eid = _post_event(client, machine, reason="地面反光")
    auditor.tick(conn, ctx, store, worker.Schedule(), ai_audit.CircuitBreaker())

    # 额外造一条未审完的 pending 事件，测试切回 shadow 自动释放
    eid_pending = _post_event(client, machine, reason="待审事件", with_image=False)

    rec = dash.get("/api/manage/hub/audit/records", params={"audit_state": "blocked"}).json()
    assert len(rec["audits"]) == 1
    assert rec["audits"][0]["event_id"] == eid
    assert rec["summary"]["blocked"] == 1

    # 人工捞回
    resc = dash.post(
        f"/api/manage/hub/audit/records/{eid}/rescue",
        headers={"X-Admin-Intent": "maintain-hub"},
        json={"note": "确认为真实积水"},
    )
    assert resc.status_code == 200 and resc.json()["audit_state"] == events.AUDIT_RESCUED
    assert tw.get_order(conn, eid) is not None

    # 切回影子模式：自动释放 pending 事件
    st2 = dash.get("/api/manage/hub/audit/settings").json()
    back = dash.put(
        "/api/manage/hub/audit/settings",
        headers={"X-Admin-Intent": "maintain-hub"},
        json={"values": {"mode": "shadow"}, "previous": st2["values"]},
    )
    assert back.status_code == 200
    assert back.json()["released_pending"] == 1
    assert events.get(conn, eid_pending)["audit_state"] == events.AUDIT_FALLBACK_PASSED

    # 验证 hub_records 过滤 pending/blocked 的纯逻辑
    assert hub_records._status(events.get(conn, eid))[2] == "AI跟踪中"


def test_split_rule_prompts_tool_plan_and_apply(conn, ctx, machine):
    import sys
    from pathlib import Path
    tools_dir = Path(__file__).resolve().parents[1] / "tools"
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    import split_rule_prompts as tool

    raw_prompt = (
        "角色：环境卫生巡检 AI。\n"
        "【违规判定】地面有散落塑料袋。\n"
        "【坐标规范】\n归一化 0-1000\n"
        "【输出 JSON】\n{\"status\":\"违规\",\"bboxes\":[]}"
    )
    db.update(
        conn, "ai_inspection_rule",
        {"fields_json": json.dumps({"规则编码": "20260624001", "场景": "公区环境卫生", "Prompts": raw_prompt}, ensure_ascii=False)},
        "rule_code=%s", ("20260624001",),
    )
    rows = db.query(conn, "SELECT record_id, rule_code, scene, fs_status, fields_json FROM ai_inspection_rule WHERE is_deleted=0 ORDER BY rule_code")
    plans = tool.plan_split(rows)
    assert len(plans) == 2 and all(p["action"] == "split" and p["roundtrip_ok"] for p in plans)
    assert tool.apply_plans(conn, ctx.vault, plans) == 2

    # 再次执行应幂等跳过
    rows2 = db.query(conn, "SELECT record_id, rule_code, scene, fs_status, fields_json FROM ai_inspection_rule WHERE is_deleted=0 ORDER BY rule_code")
    plans2 = tool.plan_split(rows2)
    assert all(p["action"] == "skip_already_split" for p in plans2)
    assert tool.apply_plans(conn, ctx.vault, plans2) == 0
