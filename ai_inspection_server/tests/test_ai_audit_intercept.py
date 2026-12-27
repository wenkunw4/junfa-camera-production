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

    # Catalog selection must reach the live client without returning the stored credential.
    from dashboard.app.api import model_library, point_maintenance
    monkeypatch.setattr(point_maintenance, "_vault", lambda: ctx.vault)
    monkeypatch.setattr(model_library, "catalog", lambda c: {"test": dict(
        name="测试视觉", provider="custom", model="vision", base="https://example.test/v1")})
    monkeypatch.setattr(model_library, "inventory", lambda c, items: model_library.public(items))
    monkeypatch.setenv("DASH_MODEL_TEST_BASES", "https://example.test/v1")
    url = "/api/manage/hub/audit/settings"
    settings = dash.get(url).json()
    ref = next(iter(settings["models"]))
    payload = dict(previous=settings["values"], values=settings["values"], choice=dict(ref=ref))
    headers = {"X-Admin-Intent": "maintain-hub"}
    assert dash.put(url, headers=headers, json=payload).status_code == 422
    payload["choice"]["secret"] = "audit-test-secret"
    assert dash.put(url, headers=headers, json=payload).status_code == 200
    saved = dash.get(url)
    assert "audit-test-secret" not in saved.text and '"token"' not in saved.text
    assert saved.json()["selected"] == ref
    assert dash.put(url, headers=headers, json=payload).status_code == 409
    cfg = ai_audit.effective_config(conn, ctx.cfg.audit)
    ctx.auditor = ai_audit.AuditClient(ctx.cfg.audit)
    active = ai_audit._current_client(ctx, cfg)
    assert active.cfg.model == "vision" and active.cfg.api_key == "audit-test-secret"
    assert active.cfg.provider == "openai" and active._sess is ctx.auditor._sess
    assert dash.put(url, headers=headers, json=dict(previous=saved.json()["values"],
                    values=settings["values"], choice=dict(ref=""))).status_code == 200
    assert ai_audit.effective_config(conn, ctx.cfg.audit).model == ctx.cfg.audit.model

    monkeypatch.setattr(model_library, "catalog", lambda c: {"local": dict(
        name="本机", provider="custom", model="qwen3.5:9b", direct=True, base="http://127.0.0.1:11434")})
    current = dash.get(url).json()
    local_ref = next(iter(current["models"]))
    assert current["models"][local_ref]["direct"]
    monkeypatch.setattr(model_library, "local_request", lambda *args: ("蓝色", 10))
    assert dash.post(url.replace("settings", "probe"), headers=headers, json=dict(ref=local_ref)).status_code == 200
    assert dash.put(url, headers=headers, json=dict(previous=current["values"], values=settings["values"],
                    choice=dict(ref=local_ref))).status_code == 200
    local = ai_audit._current_client(ctx, ai_audit.effective_config(conn, ctx.cfg.audit))
    assert local.cfg.provider == "ollama" and local.cfg.base_url == "http://127.0.0.1:11434"
    assert not local.cfg.api_key and not local.cfg.think and not local._sess.trust_env
    assert dash.put(url, headers=headers, json=dict(previous=dash.get(url).json()["values"],
                    values=settings["values"], choice=dict(ref=""))).status_code == 200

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


def _create_confirmed_order_event(client, machine, conn, ctx, store, now, *, reason="地面有白色塑料袋"):
    """在 block 模式下走通首报二审确认并成功建天问单，返回 event_id。"""
    eid = _post_event(client, machine, reason=reason)
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()
    auditor.tick(conn, ctx, store, sched, breaker)
    worker.run_jobs(conn, ctx, store)
    assert tw.get_order(conn, eid)["state"] == "created"
    return eid


def _close_with_recovery(client, machine, eid, *, seq=2, with_image=True):
    r = client.post(API + "/events", headers=machine, json={
        "event_id": eid, "seq": seq, "action": "close", "at": clock.to_ms(clock.now()),
    })
    assert r.status_code == 200, r.text
    if with_image:
        r2 = client.put(
            f"{API}/events/{eid}/images/recovery", headers=machine,
            params={"taken_at": clock.to_ms(clock.now())},
            content=jpeg(1280, 720, color=(120, 140, 120)),
        )
        assert r2.status_code == 200, r2.text
    return r.json()


def _recovered_cards(ctx):
    return [s for s in ctx.feishu.sent if "card" in s and s["card"]["header"]["title"]["content"] == "现场已恢复，请到天问结单"]


def test_recovery_audit_passes_confirmed_and_blocks_unrecovered_or_uncertain(client, conn, ctx, store, machine, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block"})
    fake = FakeAuditClient([
        # 事件 1：首报确认 → 恢复确认（已恢复）
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"白色塑料袋","reason":"地面确有塑料袋"}', 1500, 40, 3500),
        ai_audit.AuditResponse('{"verdict":"已恢复","what_seen":"地面干净","reason":"原位置塑料袋已清理"}', 1800, 45, 4100),
        # 事件 2：首报确认 → 恢复判定未恢复
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"白色塑料袋","reason":"地面确有塑料袋"}', 1500, 40, 3500),
        ai_audit.AuditResponse('{"verdict":"未恢复","what_seen":"塑料袋仍在角落","reason":"原红框处垃圾尚未清理"}', 1800, 45, 4300),
        # 事件 3：首报确认 → 恢复判定存疑（确认没问题后才推群，故存疑也拦截）
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"白色塑料袋","reason":"地面确有塑料袋"}', 1500, 40, 3500),
        ai_audit.AuditResponse('{"verdict":"存疑","what_seen":"画面过暗模糊","reason":"无法看清原位置是否清理"}', 1800, 45, 4200),
    ])
    ctx.auditor = fake
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()

    # 1. 已恢复 → 挂起期间不推群，二审确认「已恢复」后关闭事件并推送绿色恢复卡片（4张对比图）
    eid1 = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, eid1)
    ev1 = events.get(conn, eid1)
    assert ev1["status"] == "open" and ev1["recovery_audit_state"] == events.AUDIT_PENDING
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 0

    res1 = auditor.tick(conn, ctx, store, sched, breaker)
    assert "已恢复->放行" in (res1 or "")
    assert fake.calls[-1]["image_count"] == 4
    assert "白色塑料袋" in fake.calls[-1]["prompt"]
    ev1_after = events.get(conn, eid1)
    assert ev1_after["status"] == "closed" and ev1_after["close_reason"] == events.REASON_AI_RECOVERED
    assert ev1_after["recovery_audit_state"] == events.AUDIT_PASSED
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 1

    # 2. 未恢复 → 不推送群卡片，事件保持 open，与天问未结工单一致
    eid2 = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, eid2)
    res2 = auditor.tick(conn, ctx, store, sched, breaker)
    assert "未恢复->拦截" in (res2 or "")
    ev2_after = events.get(conn, eid2)
    assert ev2_after["status"] == "open" and ev2_after["recovered_at"] is None
    assert ev2_after["recovery_audit_state"] == events.AUDIT_BLOCKED
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 1

    # 3. 存疑 → 同样拦截，不推送群卡片，事件保持 open
    eid3 = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, eid3)
    res3 = auditor.tick(conn, ctx, store, sched, breaker)
    assert "存疑->拦截" in (res3 or "")
    ev3_after = events.get(conn, eid3)
    assert ev3_after["status"] == "open" and ev3_after["recovery_audit_state"] == events.AUDIT_BLOCKED_UNCERTAIN
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 1

    # 核验运维查询接口与汇总
    rec_api = client.get(API + "/admin/audits/recovery", headers=ADMIN).json()
    assert len(rec_api["audits"]) == 3
    summ = client.get(API + "/admin/audits/summary", headers=ADMIN).json()
    assert summ["recovery"]["total"] == 3
    assert summ["recovery"]["passed"] == 1
    assert summ["recovery"]["blocked"] == 2


def test_recovery_audit_failopen_timeout_mode_switch_and_bump_cancel(client, conn, ctx, store, machine, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "max_block_wait_sec": 60, "auditor_stale_sec": 30})
    ctx.auditor = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
    ])

    # 1. 挂起期间客户端又上报 bump → 取消恢复挂起，继续保持 open 跟踪
    eid_bump = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, eid_bump, seq=2)
    assert events.get(conn, eid_bump)["recovery_audit_state"] == events.AUDIT_PENDING
    r = client.post(API + "/events", headers=machine, json={
        "event_id": eid_bump, "seq": 3, "action": "bump", "at": clock.to_ms(now.tick(seconds=10)),
    })
    assert r.status_code == 200
    assert events.get(conn, eid_bump)["recovery_audit_state"] == ""
    assert events.get(conn, eid_bump)["status"] == "open"

    # 2. 恢复二审超时 → worker 防卡单兜底自动降级放行并推送恢复卡片
    eid_timeout = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, eid_timeout, seq=2)
    ai_audit.touch_heartbeat(conn)
    now.tick(seconds=65)
    assert ai_audit.release_stale_pending(conn, ctx, store) == 1
    ev_t = events.get(conn, eid_timeout)
    assert ev_t["status"] == "closed" and ev_t["recovery_audit_state"] == events.AUDIT_FALLBACK_PASSED
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 1

    # 3. 切出 block 模式 → release_all_pending 自动放行挂起的恢复事件
    eid_switch = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, eid_switch, seq=2)
    assert events.get(conn, eid_switch)["recovery_audit_state"] == events.AUDIT_PENDING
    r_sw = client.put(API + "/admin/audits/settings", headers=ADMIN, json={"mode": "shadow"})
    assert r_sw.status_code == 200 and r_sw.json()["released_pending"] == 1
    assert events.get(conn, eid_switch)["status"] == "closed"
    assert events.get(conn, eid_switch)["recovery_audit_state"] == events.AUDIT_FALLBACK_PASSED
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 2


def test_recovery_audit_skips_when_tianwen_already_closed_order(client, conn, ctx, store, machine, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block"})
    fake = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
    ])
    ctx.auditor = fake
    eid = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, eid, seq=2)
    assert events.get(conn, eid)["recovery_audit_state"] == events.AUDIT_PENDING

    # 挂起等待二审期间，天问那边已办结关单
    events.close(conn, store, events.get(conn, eid), "tianwen_closed")
    assert events.get(conn, eid)["recovery_audit_state"] == events.AUDIT_SKIPPED_CLOSED
    # auditor 不会再调模型，也不会推冗余恢复卡片
    before_calls = len(fake.calls)
    assert auditor.tick(conn, ctx, store, worker.Schedule(), ai_audit.CircuitBreaker()) is None
    assert len(fake.calls) == before_calls
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 0


def test_guard_post_two_pass_zoom_brighten_and_recovery_reuse(client, conn, ctx, store, machine, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "dedup_cooldown_min": 30})
    db.insert(conn, "ai_inspection_rule", {
        "record_id": "recRuleGuard", "rule_code": "20260911385", "scene": "安保站岗",
        "fs_status": "有效", "tw_enabled": 1, "order_threshold": 1,
        "fields_json": json.dumps({"规则编码": "20260911385", "场景": "安保站岗", "业务判定标准": "岗亭有人判误判"}, ensure_ascii=False),
        "content_hash": "h-guard", "synced_at": now.now(),
    })
    db.update(conn, "ai_inspection_point", {"rule_code": "20260911385"}, "record_id=%s", ("recP1",))
    fake = FakeAuditClient([
        # 事件 1：一阶段全图误判为脱岗但定位了小岗亭 post_box → 二阶段局部放大+暗部提亮翻转成「误判」并拦截
        ai_audit.AuditResponse(
            '{"verdict":"确认","what_seen":"岗亭内看不清","reason":"全图未见人","post_box":[342,642,515,986]}',
            1200, 40, 5000,
        ),
        ai_audit.AuditResponse(
            '{"verdict":"误判","what_seen":"岗亭玻璃内见保安帽","reason":"提亮放大图清晰可见值守人员"}',
            1800, 45, 5500,
        ),
        # 事件 2：一阶段直接判「误判」→ 不触发二阶段
        ai_audit.AuditResponse(
            '{"verdict":"误判","what_seen":"门口保安在岗","reason":"清晰可见保安值守","post_box":[342,642,515,986]}',
            1200, 35, 4200,
        ),
        # 事件 3：室内全景岗亭（post_box 占比 100% > 0.65）→ 不触发二阶段
        ai_audit.AuditResponse(
            '{"verdict":"确认","what_seen":"值班室空无一人","reason":"室内全景确认空岗","post_box":[0,0,1000,1000]}',
            1200, 35, 4100,
        ),
        # 事件 4：二阶段放大仍确认真脱岗 → 派单，后续恢复复核自动复用 post_box 生成 4 张提亮对比图
        ai_audit.AuditResponse(
            '{"verdict":"确认","what_seen":"岗亭似乎无人","reason":"全图未见值守人员","post_box":[250,310,420,610]}',
            1200, 35, 4500,
        ),
        ai_audit.AuditResponse(
            '{"verdict":"确认","what_seen":"放大图确认空岗","reason":"岗亭内部清晰可见无人"}',
            1800, 40, 5200,
        ),
        ai_audit.AuditResponse(
            '{"verdict":"已恢复","what_seen":"岗亭内保安已到岗","reason":"恢复提亮放大图可见值守人员"}',
            2100, 42, 4800,
        ),
        # 事件 5：二阶段超时异常 → 优雅回退一阶段结论「确认」，不触发熔断/错误
        ai_audit.AuditResponse(
            '{"verdict":"确认","what_seen":"岗亭无人","reason":"全图未见人员","post_box":[342,642,515,986]}',
            1200, 35, 4300,
        ),
        RuntimeError("pass2 read timeout"),
    ])
    ctx.auditor = fake
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()

    # 1. 小岗亭暗玻璃误报：Pass1 确认 → Pass2 放大提亮翻转拦截
    e1 = _post_event(client, machine, rule_code="20260911385", boxes=[],
                     reason="岗亭内部及门口立岗台清晰可见且空无一人")
    res1 = auditor.tick(conn, ctx, store, sched, breaker)
    assert "误判->拦截" in (res1 or "")
    assert len(fake.calls) == 2
    assert "post_box" in fake.calls[0]["prompt"]
    assert fake.calls[0]["image_count"] == 1
    assert fake.calls[1]["image_count"] == 3
    assert "立岗台" not in fake.calls[1]["prompt"]  # Pass2 不回传前序 ai_reason，杜绝照抄锚定
    assert events.get(conn, e1)["audit_state"] == events.AUDIT_BLOCKED
    a1 = db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (e1,))
    assert a1["verdict"] == "误判" and a1["image_count"] == 3
    assert a1["cost_ms"] == 10500 and a1["prompt_tokens"] == 3000

    # 2. 一阶段已判误判：仅调用 1 次，不触发二阶段
    e2 = _post_event(client, machine, rule_code="20260911385", boxes=[], reason="未见保安")
    auditor.tick(conn, ctx, store, sched, breaker)
    assert len(fake.calls) == 3
    assert events.get(conn, e2)["audit_state"] == events.AUDIT_BLOCKED

    # 3. 室内全景岗亭（area=1.0）：仅调用 1 次，不触发二阶段
    e3 = _post_event(client, machine, rule_code="20260911385", boxes=[], reason="值班室无人")
    auditor.tick(conn, ctx, store, sched, breaker)
    assert len(fake.calls) == 4
    assert events.get(conn, e3)["audit_state"] == events.AUDIT_PASSED
    events.close(conn, store, events.get(conn, e3), "manual_closed")
    db.update(conn, "ai_inspection_order", {"state": "cancelled", "is_closed": 1}, "event_id=%s", (e3,))

    # 4. 二阶段仍确认真脱岗 → 派单；恢复复核自动复用 post_box 送 4 张提亮对比图
    e4 = _post_event(client, machine, rule_code="20260911385", boxes=[], reason="1号门岗亭无人")
    auditor.tick(conn, ctx, store, sched, breaker)
    assert len(fake.calls) == 6
    assert events.get(conn, e4)["audit_state"] == events.AUDIT_PASSED
    for _ in range(4):
        worker.run_jobs(conn, ctx, store)
    assert tw.get_order(conn, e4)["state"] == "created"

    _close_with_recovery(client, machine, e4, seq=2)
    res_rec = auditor.tick(conn, ctx, store, sched, breaker)
    assert "已恢复->放行" in (res_rec or "")
    assert len(fake.calls) == 7
    assert fake.calls[-1]["image_count"] == 4
    assert "提亮放大图" in fake.calls[-1]["prompt"]

    # 5. 二阶段异常优雅回退一阶段结论，不计入熔断失败
    e5 = _post_event(client, machine, rule_code="20260911385", boxes=[], reason="二阶段超时测试")
    auditor.tick(conn, ctx, store, sched, breaker)
    assert len(fake.calls) == 9
    assert events.get(conn, e5)["audit_state"] == events.AUDIT_PASSED
    assert breaker.consecutive_failures == 0


def test_guard_post_never_triggers_static_box_misjudge_cooldown(client, conn, ctx, store, machine, now):
    """即便安保站岗或岗亭类事件带固定岗亭框，误判后也不能对同框做 30 分钟冷却拦截，避免漏掉后续真脱岗。"""
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "dedup_cooldown_min": 30})
    fake = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"误判","what_seen":"岗亭内有人","reason":"有人值守"}', 1200, 35, 4000),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"岗亭空无一人","reason":"10分钟后真脱岗"}', 1200, 35, 4000),
    ])
    ctx.auditor = fake
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()

    booth_box = [{"label": "岗亭", "box_2d": [340, 640, 515, 985]}]
    e1 = _post_event(client, machine, rule_code="20260911385", boxes=booth_box, reason="疑似无人")
    auditor.tick(conn, ctx, store, sched, breaker)
    assert events.get(conn, e1)["audit_state"] == events.AUDIT_BLOCKED
    assert len(fake.calls) == 1

    now.tick(minutes=10)
    e2 = _post_event(client, machine, rule_code="20260911385", boxes=booth_box, reason="再次疑似无人")
    auditor.tick(conn, ctx, store, sched, breaker)
    assert len(fake.calls) == 2
    assert events.get(conn, e2)["audit_state"] == events.AUDIT_PASSED


def test_repeat_recovery_reupload_refreshes_timestamp_and_never_false_timeouts(client, conn, ctx, store, machine, now):
    """被恢复二审拦截后隔天再次上报恢复，不能因复用旧恢复图 created_at 而被 worker 误判超 120s 抢先放行。"""
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "max_block_wait_sec": 120, "auditor_stale_sec": 60})
    fake = FakeAuditClient([
        # 首报确认
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"白色塑料袋","reason":"地面确有塑料袋"}', 1200, 30, 3000),
        # 第 1 次恢复：未恢复 → 拦截
        ai_audit.AuditResponse('{"verdict":"未恢复","what_seen":"塑料袋仍在","reason":"现场未清理"}', 1500, 35, 3500),
        # 第 2 次恢复（18 小时后新图）：未恢复 → 继续拦截
        ai_audit.AuditResponse('{"verdict":"未恢复","what_seen":"依然有垃圾","reason":"仍未清理"}', 1500, 35, 3500),
        # 第 3 次恢复（再 6 小时后）：已恢复 → 放行推送
        ai_audit.AuditResponse('{"verdict":"已恢复","what_seen":"地面干净","reason":"已清理完毕"}', 1500, 35, 3500),
    ])
    ctx.auditor = fake
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()

    eid = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, eid, seq=2)
    assert "未恢复->拦截" in (auditor.tick(conn, ctx, store, sched, breaker) or "")
    assert events.get(conn, eid)["recovery_audit_state"] == events.AUDIT_BLOCKED
    img1 = db.one(conn, "SELECT state, created_at FROM ai_inspection_event_image WHERE event_id=%s AND kind='recovery'", (eid,))
    assert img1["state"] == "ready"
    first_rec_at = img1["created_at"]

    # 18 小时后客户端再次报 close（尚未传新图）：旧恢复图立即置为 replaced，auditor 不拿旧图重审，worker 不误判超时
    now.tick(hours=18)
    ai_audit.touch_heartbeat(conn)
    _close_with_recovery(client, machine, eid, seq=3, with_image=False)
    img_mid = db.one(conn, "SELECT state FROM ai_inspection_event_image WHERE event_id=%s AND kind='recovery'", (eid,))
    assert img_mid["state"] == "replaced"
    before_calls = len(fake.calls)
    assert auditor.tick(conn, ctx, store, sched, breaker) is None
    assert len(fake.calls) == before_calls
    assert ai_audit.release_stale_pending(conn, ctx, store) == 0

    # 2 秒后客户端上传新恢复图（不同像素）：created_at 刷新为当前时间，30 秒后 worker 绝不能误判超时放行
    now.tick(seconds=2)
    r2 = client.put(
        f"{API}/events/{eid}/images/recovery", headers=machine,
        params={"taken_at": clock.to_ms(now.now())},
        content=jpeg(1280, 720, color=(125, 145, 125)),
    )
    assert r2.status_code == 200, r2.text
    img2 = db.one(conn, "SELECT state, created_at FROM ai_inspection_event_image WHERE event_id=%s AND kind='recovery'", (eid,))
    assert img2["state"] == "ready" and img2["created_at"] > first_rec_at

    now.tick(seconds=30)
    ai_audit.touch_heartbeat(conn)
    assert ai_audit.release_stale_pending(conn, ctx, store) == 0
    assert events.get(conn, eid)["recovery_audit_state"] == events.AUDIT_PENDING
    assert "未恢复->拦截" in (auditor.tick(conn, ctx, store, sched, breaker) or "")
    assert len(_recovered_cards(ctx)) == 0

    # 再过 6 小时，即使客户端重传相同字节（同 sha256）恢复图，仍正确刷新 created_at 并在确认已恢复后推群
    now.tick(hours=6)
    ai_audit.touch_heartbeat(conn)
    _close_with_recovery(client, machine, eid, seq=4, with_image=False)
    r3 = client.put(
        f"{API}/events/{eid}/images/recovery", headers=machine,
        params={"taken_at": clock.to_ms(now.now())},
        content=jpeg(1280, 720, color=(125, 145, 125)),
    )
    assert r3.status_code == 200, r3.text
    now.tick(seconds=20)
    ai_audit.touch_heartbeat(conn)
    assert ai_audit.release_stale_pending(conn, ctx, store) == 0
    assert "已恢复->放行" in (auditor.tick(conn, ctx, store, sched, breaker) or "")
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 1


def test_handled_tianwen_order_closes_silently_and_never_sends_recovery_card(client, conn, ctx, store, machine, now):
    """StarRocks 已回填天问工单为已完成(1)或误判(2)后，所有链路都应静默关单，不再补发「现场已恢复，请到天问结单」。"""
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "max_block_wait_sec": 60, "auditor_stale_sec": 30})
    fake = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"垃圾","reason":"真实垃圾"}', 1200, 30, 3000),
    ])
    ctx.auditor = fake
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()

    # 1. worker 定时同步：handling_status=1(已结单) / 2(误判) 主动关闭 open 事件（含已被恢复二审拦截的），不发恢复卡
    e_done = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    e_void = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    db.update(conn, "ai_inspection_event", {"recovery_audit_state": events.AUDIT_BLOCKED}, "event_id=%s", (e_void,))
    db.update(conn, "ai_inspection_order", {"handling_status": 1}, "event_id=%s", (e_done,))
    db.update(conn, "ai_inspection_order", {"handling_status": 2, "ai_misjudge_note": "AI误判"}, "event_id=%s", (e_void,))
    assert tw.close_handled_orders(conn, store) == 2
    ev_done, ev_void = events.get(conn, e_done), events.get(conn, e_void)
    assert (ev_done["status"], ev_done["close_reason"], ev_done["is_misjudge"]) == ("closed", "tianwen_closed", 0)
    assert (ev_void["status"], ev_void["close_reason"], ev_void["is_misjudge"]) == ("closed", "tianwen_void", 1)
    assert tw.get_order(conn, e_done)["is_closed"] == 1 and tw.get_order(conn, e_void)["is_closed"] == 1
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 0

    # 2. 竞态：handling_status 刚回填为 1，worker 尚未巡检时客户端先报 close → 直接静默关闭，不进恢复二审、不发恢复卡
    e_ingest = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    db.update(conn, "ai_inspection_order", {"handling_status": 1}, "event_id=%s", (e_ingest,))
    before_calls = len(fake.calls)
    res_close = _close_with_recovery(client, machine, e_ingest, seq=2)
    assert res_close["status"] == "closed" and res_close["close_reason"] == "tianwen_closed"
    assert tw.get_order(conn, e_ingest)["is_closed"] == 1
    assert auditor.tick(conn, ctx, store, sched, breaker) is None
    assert len(fake.calls) == before_calls
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 0

    # 3. 挂起恢复二审期间天问结单：auditor 跳过模型调用，且 release_stale_pending 静默关单不计超时也不发卡
    e_pend1 = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, e_pend1, seq=2)
    db.update(conn, "ai_inspection_order", {"handling_status": 1}, "event_id=%s", (e_pend1,))
    before_calls = len(fake.calls)
    assert auditor.tick(conn, ctx, store, sched, breaker) is None
    assert len(fake.calls) == before_calls
    assert events.get(conn, e_pend1)["recovery_audit_state"] == events.AUDIT_SKIPPED_CLOSED
    assert tw.close_handled_orders(conn, store) == 1
    assert events.get(conn, e_pend1)["close_reason"] == "tianwen_closed"

    e_pend2 = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, e_pend2, seq=2)
    db.update(conn, "ai_inspection_order", {"handling_status": 2}, "event_id=%s", (e_pend2,))
    ai_audit.touch_heartbeat(conn)
    now.tick(seconds=65)
    assert ai_audit.release_stale_pending(conn, ctx, store) == 0
    ev_p2 = events.get(conn, e_pend2)
    assert (ev_p2["status"], ev_p2["close_reason"], ev_p2["is_misjudge"]) == ("closed", "tianwen_void", 1)
    assert db.one(conn, "SELECT id FROM ai_inspection_recovery_audit WHERE event_id=%s", (e_pend2,)) is None
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 0

    # 4. 二审正在调用模型中途天问结单：release_recovery_after_audit 兜底静默关单，不发恢复卡
    e_inflight = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    _close_with_recovery(client, machine, e_inflight, seq=2)
    db.update(conn, "ai_inspection_order", {"handling_status": 1}, "event_id=%s", (e_inflight,))
    assert events.release_recovery_after_audit(conn, ctx, e_inflight, events.AUDIT_PASSED, store=store) is True
    assert events.get(conn, e_inflight)["close_reason"] == "tianwen_closed"
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 0

    # 5. 已排入 outbox 的恢复卡片在发送前工单被回填为已结单：notify.send 最终拦截，不发飞书
    e_outbox = _create_confirmed_order_event(client, machine, conn, ctx, store, now)
    tw.notify(conn, events.get(conn, e_outbox), "recovered")
    db.update(conn, "ai_inspection_order", {"handling_status": 1}, "event_id=%s", (e_outbox,))
    worker.run_jobs(conn, ctx, store)
    assert len(_recovered_cards(ctx)) == 0
