"""中台视觉大模型影子审核与每日误判日报（app.ai_audit）离线测试。"""
from __future__ import annotations

import datetime as dt
import json
import uuid

from app import ai_audit, clock, config, db, events, worker
from app.channels import tianwen as tw
from conftest import ADMIN, API, PLOT_A, jpeg


class FakeAuditClient:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def ask(self, prompt: str, images_bytes: list) -> ai_audit.AuditResponse:
        self.calls.append({"prompt": prompt, "image_count": len(images_bytes), "sizes": [len(b) for b in images_bytes]})
        if not self.responses:
            return ai_audit.AuditResponse(
                content='{"verdict":"误判","what_seen":"地面反光","reason":"环氧地坪灯光反光，非积水"}',
                prompt_tokens=1500, eval_tokens=55, cost_ms=4800,
            )
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _post_event_with_image(client, machine, boxes=None, reason="车库地面有积水", category="保洁"):
    eid = str(uuid.uuid4())
    boxes = boxes if boxes is not None else [{"label": "淹水", "box_2d": [200, 300, 600, 700]}]
    r = client.post(API + "/events", headers=machine, json={
        "event_id": eid, "seq": 1, "action": "create", "at": clock.to_ms(clock.now()),
        "point_record_id": "recP1", "point_name": "1 栋垃圾房", "unit_name": "云中苑环境",
        "rule_code": "20260624001", "scene": "环境类", "ai_status": "违规",
        "ai_reason": reason, "category": category, "boxes": boxes,
    })
    assert r.status_code == 200, r.text
    r = client.put(
        f"{API}/events/{eid}/images/first", headers=machine,
        params={"taken_at": clock.to_ms(clock.now()), "boxes": json.dumps(boxes, ensure_ascii=False)},
        content=jpeg(1280, 720),
    )
    assert r.status_code == 200, r.text
    return eid


def test_config_audit_env_bool_and_defaults(monkeypatch, tmp_path):
    empty_cfg = tmp_path / "missing.yaml"
    cfg = config.load(empty_cfg)
    assert cfg.audit.enabled is False
    assert cfg.audit.mode == "shadow"
    assert cfg.audit.provider == "ollama"
    assert cfg.audit.model == "qwen3.8:27b-q4_K_M"
    assert cfg.audit.think is False
    assert cfg.audit.daily_report_hour == 9

    monkeypatch.setenv("AI_INSPECTION_AUDIT_ENABLED", "0")
    monkeypatch.setenv("AI_INSPECTION_AUDIT_THINK", "false")
    cfg = config.load(empty_cfg)
    assert cfg.audit.enabled is False
    assert cfg.audit.think is False

    monkeypatch.setenv("AI_INSPECTION_AUDIT_ENABLED", "1")
    monkeypatch.setenv("AI_INSPECTION_AUDIT_THINK", "true")
    monkeypatch.setenv("AI_INSPECTION_AUDIT_PROVIDER", "openai")
    monkeypatch.setenv("AI_INSPECTION_AUDIT_MODEL", "glm-4.6v")
    monkeypatch.setenv("AI_INSPECTION_AUDIT_TIMEOUT_SEC", "45")
    monkeypatch.setenv("AI_INSPECTION_AUDIT_REPORT_HOUR", "8")
    cfg = config.load(empty_cfg)
    assert cfg.audit.enabled is True
    assert cfg.audit.think is True
    assert cfg.audit.provider == "openai"
    assert cfg.audit.model == "glm-4.6v"
    assert cfg.audit.timeout_sec == 45
    assert cfg.audit.daily_report_hour == 8


def test_parse_verdict_variants():
    assert ai_audit.parse_verdict('{"verdict":"误判","what_seen":"反光","reason":"地面反光"}') == ("误判", "反光", "地面反光")
    assert ai_audit.parse_verdict('<think>先看下{"verdict":"误判"}</think>\n```json\n{"verdict":"确认","what_seen":"塑料袋","reason":"地面清晰可见塑料袋"}\n```') == (
        "确认", "塑料袋", "地面清晰可见塑料袋"
    )
    assert ai_audit.parse_verdict('{"verdict":"误报","what_seen":"车位内","reason":"正常停放"}')[0] == "误判"
    assert ai_audit.parse_verdict('{"verdict":"无法判断","what_seen":"太模糊","reason":"看不清"}')[0] == "存疑"
    assert ai_audit.parse_verdict('{"verdict":"确认|误判|存疑","what_seen":"","reason":""}')[0] == "解析失败"
    assert ai_audit.parse_verdict("完全不是 JSON")[0] == "解析失败"


def test_crop_boxes_and_build_images(conn, store, client, machine, now):
    boxes = [
        {"label": "垃圾", "box_2d": [100, 100, 200, 200]},
        {"label": "违停车", "box_2d": [500, 400, 800, 750]},
        {"label": "淹水", "box_2d": [50, 500, 300, 900]},
    ]
    eid = _post_event_with_image(client, machine, boxes=boxes)
    row = store.get_row(conn, eid, "first")
    assert len(ai_audit.build_images(store, row, boxes, max_crops=2)) == 3
    assert len(ai_audit.build_images(store, row, [], max_crops=2)) == 1


def test_audit_client_ollama_and_openai():
    calls_logged = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeSession:
        def __init__(self, payload):
            self.payload = payload
            self.last = None

        def post(self, url, json=None, headers=None, timeout=None, allow_redirects=False):
            self.last = {"url": url, "json": json, "headers": headers, "timeout": timeout}
            return FakeResp(self.payload)

    s1 = FakeSession({"message": {"content": '{"verdict":"误判","what_seen":"反光","reason":"非积水"}'},
                      "prompt_eval_count": 1520, "eval_count": 48})
    c1 = ai_audit.AuditClient(
        config.AuditConfig(enabled=True, provider="ollama", base_url="http://127.0.0.1:11434",
                           model="qwen3.8:27b-q4_K_M", think=False, timeout_sec=25),
        on_call=lambda *a: calls_logged.append(a), session=s1,
    )
    r1 = c1.ask("审核提示词", [b"img1", b"img2"])
    assert s1.last["url"] == "http://127.0.0.1:11434/api/chat"
    assert s1.last["json"]["think"] is False
    assert len(s1.last["json"]["messages"][0]["images"]) == 2
    assert r1.prompt_tokens == 1520 and r1.eval_tokens == 48
    assert calls_logged[-1][0] == "ai_audit" and calls_logged[-1][3] == "0"

    s2 = FakeSession({"choices": [{"message": {"content": '{"verdict":"确认","what_seen":"垃圾","reason":"清晰可见"}'}}],
                      "usage": {"prompt_tokens": 1800, "completion_tokens": 42}})
    c2 = ai_audit.AuditClient(
        config.AuditConfig(enabled=True, provider="openai", base_url="https://open.bigmodel.cn/api/paas/v4",
                           model="glm-4.6v", api_key="sk-test"),
        on_call=lambda *a: calls_logged.append(a), session=s2,
    )
    r2 = c2.ask("审核提示词", [b"img1"])
    assert s2.last["url"] == "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    assert s2.last["headers"]["Authorization"] == "Bearer sk-test"
    assert s2.last["json"]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert r2.prompt_tokens == 1800 and r2.eval_tokens == 42


def test_shadow_mode_never_blocks_and_skips_history(client, machine, conn, ctx, store, now):
    client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "channel": "feishu"})
    old_eid = _post_event_with_image(client, machine, reason="旧事件积水")
    client.patch(API + "/admin/sites", headers=ADMIN,
                 json={"plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "COMM-1"})
    now.tick(seconds=10)

    ctx.cfg.audit.enabled = True
    ctx.cfg.audit.mode = "shadow"
    ctx.cfg.audit.cooldown_sec = 1
    fake = FakeAuditClient()
    ctx.auditor = fake
    sched = worker.Schedule()
    breaker = ai_audit.CircuitBreaker()

    # 首次 tick 记下水位（不回扫旧事件，也不对未启用前的昨天发空日报）
    worker.tick(conn, ctx, store, sched, audit_breaker=breaker)
    assert len(fake.calls) == 0
    assert db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (old_eid,)) is None
    assert len(ctx.feishu.sent) == 0

    now.tick(seconds=5)
    new_eid = _post_event_with_image(client, machine, reason="车库地面存在液态积水层")
    sched._next.clear()
    worker.tick(conn, ctx, store, sched, audit_breaker=breaker)

    # 第一轮 tick 完成天问建单并入队首报通知；由于仍有待发通知，影子审核主动让路
    ev = events.get(conn, new_eid)
    order = tw.get_order(conn, new_eid)
    assert ev["status"] == "open" and ev["is_misjudge"] == 0
    assert order["state"] == "created"
    assert len(ctx.tianwen.created) == 1
    assert db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (new_eid,)) is None

    # 第二轮 tick 发完通知、发件箱清空后，影子审核自动执行落库，但不关闭事件、不取消工单
    sched._next.clear()
    worker.tick(conn, ctx, store, sched, audit_breaker=breaker)
    assert events.get(conn, new_eid)["status"] == "open"
    assert tw.get_order(conn, new_eid)["state"] == "created"

    row = db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (new_eid,))
    assert row is not None
    assert row["mode"] == "shadow"
    assert row["status"] == "done"
    assert row["verdict"] == "误判"
    assert row["image_count"] == 2
    assert row["what_seen"] == "地面反光"
    assert "液态积水" in row["event_ai_reason"]

    # 再次 tick 不重复审核同一事件
    sched._next.clear()
    worker.tick(conn, ctx, store, sched, audit_breaker=breaker)
    assert len(fake.calls) == 1


def test_shadow_retry_and_circuit_breaker(client, machine, conn, ctx, store, now):
    ctx.cfg.audit.enabled = True
    ctx.cfg.audit.max_attempts = 2
    ctx.cfg.audit.retry_delay_sec = 60
    ai_audit.ensure_since(conn)

    now.tick(seconds=5)
    e1 = _post_event_with_image(client, machine, reason="测试失败重试")
    fake = FakeAuditClient([RuntimeError("ollama timeout"), RuntimeError("ollama timeout")])
    ctx.auditor = fake
    breaker = ai_audit.CircuitBreaker(fail_threshold=2, pause_sec=300)

    ai_audit.run_shadow_step(conn, ctx, store, breaker)
    row = db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (e1,))
    assert row["status"] == "retry" and row["attempts"] == 1
    assert breaker.allow() is True

    now.tick(seconds=30)
    assert ai_audit.pick_next(conn, ctx.cfg.audit) is None

    now.tick(seconds=40)
    ai_audit.run_shadow_step(conn, ctx, store, breaker)
    row = db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (e1,))
    assert row["status"] == "error" and row["attempts"] == 2
    assert breaker.allow() is False

    now.tick(seconds=5)
    _post_event_with_image(client, machine, reason="熔断期间的新事件")
    assert ai_audit.run_shadow_step(conn, ctx, store, breaker) is None
    assert len(fake.calls) == 2


def test_admin_audit_endpoints_and_feedback_crosstab(client, machine, conn, ctx, store, now):
    client.patch(API + "/admin/sites", headers=ADMIN,
                 json={"plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "COMM-1"})
    ctx.cfg.audit.enabled = True
    ai_audit.ensure_since(conn)
    now.tick(seconds=5)

    fake = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"误判","what_seen":"反光","reason":"地面反光"}', 1400, 50, 4200),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"沙袋","reason":"红布堆积"}', 1450, 52, 4600),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"塑料袋","reason":"散落垃圾"}', 1500, 48, 5100),
        ai_audit.AuditResponse('{"verdict":"误判","what_seen":"小纸屑","reason":"疑似污渍"}', 1380, 45, 4900),
    ])
    ctx.auditor = fake

    e_mj_hit = _post_event_with_image(client, machine, reason="反光误报")
    e_mj_miss = _post_event_with_image(client, machine, reason="防汛沙袋")
    e_ok_keep = _post_event_with_image(client, machine, reason="真实垃圾")
    e_ok_kill = _post_event_with_image(client, machine, reason="小垃圾被误杀")

    worker.run_jobs(conn, ctx, store)
    for eid in (e_mj_hit, e_mj_miss, e_ok_keep, e_ok_kill):
        ai_audit.audit_event(conn, ctx, store, eid)

    db.update(conn, "ai_inspection_order", {"handling_status": 2, "ai_misjudge_note": "地面反光"},
              "event_id=%s", (e_mj_hit,))
    db.update(conn, "ai_inspection_event", {"is_misjudge": 1}, "event_id=%s", (e_mj_miss,))
    db.update(conn, "ai_inspection_order", {"handling_status": 1}, "event_id=%s", (e_ok_keep,))
    db.update(conn, "ai_inspection_order", {"handling_status": 1}, "event_id=%s", (e_ok_kill,))

    r = client.get(API + "/admin/audits/summary", headers=ADMIN, params={"days": 7})
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["total"] == 4
    assert s["by_verdict"] == {"误判": 2, "确认": 2}
    assert s["reject_rate"] == 0.5
    assert s["vs_feedback"]["confirmed_misjudge"] == {"total": 2, "reject": 1, "uncertain": 0, "confirm": 1, "other": 0}
    assert s["vs_feedback"]["completed_order"] == {"total": 2, "confirm": 1, "reject": 1, "uncertain": 0, "other": 0}

    r = client.get(API + "/admin/audits/daily", headers=ADMIN, params={"date": now.now().date().isoformat()})
    assert r.status_code == 200
    d = r.json()
    assert d["events_total"] == 4 and d["audited_done"] == 4
    assert len(d["potential_false_kills"]) == 1 and d["potential_false_kills"][0]["event_id"] == e_ok_kill
    assert len(d["missed_misjudges"]) == 1 and d["missed_misjudges"][0]["event_id"] == e_mj_miss

    r = client.get(API + "/admin/audits", headers=ADMIN, params={"verdict": "误判"})
    assert r.status_code == 200
    assert {i["event_id"] for i in r.json()["audits"]} == {e_mj_hit, e_ok_kill}

    r = client.get(API + "/admin/overview", headers=ADMIN)
    assert r.status_code == 200
    assert r.json()["audit"]["today_total"] == 4
    assert r.json()["audit"]["today_reject"] == 2


def test_daily_morning_report_card_schedule_and_send(client, machine, conn, ctx, store, now):
    client.patch(API + "/admin/sites", headers=ADMIN,
                 json={"plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "COMM-1"})
    ctx.cfg.audit.enabled = True
    ctx.cfg.audit.daily_report_hour = 9
    ctx.auditor = FakeAuditClient([
        ai_audit.AuditResponse('{"verdict":"误判","what_seen":"地坪反光","reason":"灯光反光非积水"}', 1400, 50, 4500),
        ai_audit.AuditResponse('{"verdict":"确认","what_seen":"散落垃圾袋","reason":"通道地面有塑料袋"}', 1420, 48, 4700),
    ])
    sched = worker.Schedule()

    # 第 1 天 10:00 启用影子审核，产生 2 条事件并完成审核
    worker.tick(conn, ctx, store, sched)  # 记水位，且跳过对前一天的空日报
    assert len(ctx.feishu.sent) == 0

    now.tick(seconds=10)
    e1 = _post_event_with_image(client, machine, reason="地面反光当积水")
    e2 = _post_event_with_image(client, machine, reason="通道有塑料袋")
    worker.run_jobs(conn, ctx, store)
    worker.run_jobs(conn, ctx, store)  # 排空建单后入队的首报群通知
    ai_audit.audit_event(conn, ctx, store, e1)
    ai_audit.audit_event(conn, ctx, store, e2)
    db.update(conn, "ai_inspection_order", {"handling_status": 2, "ai_misjudge_note": "反光"}, "event_id=%s", (e1,))
    db.update(conn, "ai_inspection_order", {"handling_status": 1}, "event_id=%s", (e2,))
    ctx.feishu.sent.clear()

    # 次日 08:30（未到 09:00）：不发日报
    now.t = dt.datetime(2026, 11, 11, 8, 30, 0)
    sched._next.clear()
    worker.tick(conn, ctx, store, sched)
    assert len(ctx.feishu.sent) == 0

    # 次日 09:05（到达 09:00）：日报入队并在下一轮发往运维群
    now.t = dt.datetime(2026, 11, 11, 9, 5, 0)
    sched._next.clear()
    worker.tick(conn, ctx, store, sched)
    worker.run_jobs(conn, ctx, store)

    ops_cards = [m for m in ctx.feishu.sent if m["chat"] == "oc_ops" and "card" in m]
    assert len(ops_cards) == 1
    card = ops_cards[0]["card"]
    assert "2026-11-10" in card["header"]["title"]["content"]
    body = card["elements"][0]["text"]["content"]
    assert "完成审核 **2** 条" in body
    assert "拟拦截误判 **1（50.0%）**" in body
    assert "一线反馈误判 **1** 条（已审 1：命中误判 1" in body
    assert "地坪反光" in body

    # 当天再次 tick 不重复推送
    now.t = dt.datetime(2026, 11, 11, 10, 0, 0)
    sched._next.clear()
    worker.tick(conn, ctx, store, sched)
    worker.run_jobs(conn, ctx, store)
    assert len([m for m in ctx.feishu.sent if m["chat"] == "oc_ops" and "card" in m]) == 1


def test_purge_old_audits(client, machine, conn, ctx, store, now):
    ctx.cfg.audit.enabled = True
    ctx.auditor = FakeAuditClient()
    eid = _post_event_with_image(client, machine, reason="老审核记录")
    ai_audit.audit_event(conn, ctx, store, eid)

    assert ai_audit.purge_old(conn, keep_days=180) == 0
    now.tick(days=181)
    assert ai_audit.purge_old(conn, keep_days=180) == 1
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_audit") == 0


def test_manage_cli_audit_once_report_and_daily(client, machine, conn, cfg, store, now, monkeypatch, capsys):
    import contextlib
    from app import manage

    eid = _post_event_with_image(client, machine, reason="地面有反光")

    @contextlib.contextmanager
    def fake_session(*_a, **_kw):
        yield conn

    monkeypatch.setattr(manage.config, "load", lambda *_a, **_kw: cfg)
    monkeypatch.setattr(manage.db, "session", fake_session)
    monkeypatch.setattr("app.images.make_store", lambda _c: store)
    monkeypatch.setattr(ai_audit, "AuditClient", lambda *_a, **_kw: FakeAuditClient())

    assert manage.main(["audit-once", "--event-id", "AIX-" + eid]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["event_id"] == eid and out1["verdict"] == "误判" and out1["image_count"] == 2

    assert manage.main(["audit-report", "--days", "7", "--limit", "5"]) == 0
    out2 = capsys.readouterr().out
    assert "影子审核汇总" in out2 and "拟拦截率=100.0%" in out2 and eid[:8] in out2

    assert manage.main(["audit-daily-report", "--date", now.now().date().isoformat()]) == 0
    out3 = capsys.readouterr().out
    assert "昨日误判识别与影子审核日报" in out3 and "拟拦截误判 1（100.0%）" in out3


def test_separate_review_templates():
    import pytest
    values = ai_audit.validate_settings({
        "prompt_template": ai_audit.DEFAULT_PROMPT_TMPL,
        "recovery_template": ai_audit.RECOVERY_PROMPT_TMPL,
        "daily_report_hour": -1, "max_crops": 0,
    })
    assert values["max_crops"] == 0
    text = ai_audit.build_recovery_prompt({"plot": "示例"}, has_orig=True, has_crops=False,
        orig_seen="地面杂物", template="{orig_seen} / {image_hint} / {rule_criteria}")
    assert text.startswith("地面杂物 / ")
    for bad in ["{image_hint}", "{{image_hint}} {rule_criteria}", "{image_hint} {rule_criteria} {labels}"]:
        with pytest.raises(ValueError):
            ai_audit.validate_settings({"recovery_template": bad})
