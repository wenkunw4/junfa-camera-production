"""天问渠道：建单、防重复、查证、状态同步、提醒"""
from __future__ import annotations

import datetime as dt
import hashlib
import uuid

import pytest

from app import db, worker
from app.channels import tianwen as tw
from app.config import TianwenConfig
from conftest import ADMIN, API, BIZ_APP, BIZ_TABLE, PLOT_A
from test_events_feishu import event, new_event, put_image, send

RULE = "20260624001"


def order(conn, eid):
    return db.one(conn, "SELECT * FROM ai_inspection_order WHERE event_id=%s", (eid,))


def run_all(conn, ctx, store, now, rounds=3):
    """把到期的任务跑完（任务会再排出新任务）"""
    for _ in range(rounds):
        now.tick(seconds=31)
        worker.run_jobs(conn, ctx, store)


def cards(ctx, title_part=""):
    return [s for s in ctx.feishu.sent if "card" in s and title_part in s["card"]["header"]["title"]["content"]]


@pytest.fixture
def tw_site(client, machine):
    """观云海切到天问渠道，映射配齐"""
    assert client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "OWNER-1", "tw_room_id": "ROOM-1",
        "tw_cust_id": "CUST-1"}).status_code == 200
    assert client.patch(API + "/admin/rules/" + RULE, headers=ADMIN, json={
        "tw_type_value": "100000092", "sla_minutes": 120}).status_code == 200
    return machine


def alarm(client, machine, conn, ctx, store, now):
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    run_all(conn, ctx, store, now)
    return eid


# ── 签名与请求格式 ──

def test_signature_is_md5_of_escaped_attribute_date_token(now):
    c = tw.TianwenClient(TianwenConfig(token="20211020IncidentAccept_JF"))
    attr = c.attribute([("ownerID", "A&B"), ("workOrderContent", "<垃圾>")])
    assert attr == "<Attributes><ownerID>A&amp;B</ownerID><workOrderContent>&lt;垃圾&gt;</workOrderContent></Attributes>"
    expected = hashlib.md5((attr + "20261110" + "20211020IncidentAccept_JF").encode("utf-8")).hexdigest()
    assert c.sign(attr) == expected
    now.tick(hours=14)                                    # 跨过午夜，签名跟着日期变
    assert c.sign(attr) != expected


def test_client_classifies_failures(monkeypatch, now):
    import requests
    c = tw.TianwenClient(TianwenConfig(token="t"))
    seen = {}

    class Resp:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            if isinstance(self.payload, Exception):
                raise self.payload
            return self.payload

    def fake_get(url, timeout):
        seen["url"] = url
        return Resp(seen["payload"])

    monkeypatch.setattr(c._sess, "get", fake_get)
    seen["payload"] = {"code": 0, "msg": "报事成功！", "data": [{"workOrderID": "198513000000009723"}]}
    kw = dict(owner_id="O", room_id="R", cust_id="C", content="内容 & 符号", rec_time=now.now(),
              type_value="1", reserve=now.now(), image_urls=["https://x/a.jpg?m=1&sig=s"])
    assert c.create_order(**kw) == "198513000000009723"
    assert "Command=SaveIncidentAccept" in seen["url"] and "%3CAttributes%3E" in seen["url"]
    assert "10000000001" in seen["url"] and " " not in seen["url"]
    seen["payload"] = {"code": 1, "msg": "房屋不存在"}
    with pytest.raises(tw.TianwenError):
        c.create_order(**kw)
    seen["payload"] = ValueError("not json")
    with pytest.raises(tw.TianwenUncertain):
        c.create_order(**kw)
    seen["payload"] = {"code": 0, "data": []}
    with pytest.raises(tw.TianwenUncertain):
        c.create_order(**kw)
    monkeypatch.setattr(c._sess, "get", lambda url, timeout: (_ for _ in ()).throw(requests.Timeout()))
    with pytest.raises(tw.TianwenUncertain):
        c.create_order(**kw)


# ── 建单 ──

def test_first_alarm_creates_one_order_with_expected_fields(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    o = order(conn, eid)
    assert (o["state"], o["tw_order_id"], o["attempts"]) == ("created", "W0001", 1)
    sent, = ctx.tianwen.created
    assert (sent["owner_id"], sent["room_id"], sent["cust_id"], sent["type_value"]) == (
        "OWNER-1", "ROOM-1", "CUST-1", "100000092")
    ev = event(conn, eid)
    assert sent["rec_time"] == ev["first_alarm_at"]
    assert sent["reserve"] == ev["first_alarm_at"] + dt.timedelta(minutes=120) == o["due_at"]
    assert "AIX-" + eid in sent["content"] and PLOT_A in sent["content"] and "垃圾满溢" in sent["content"]
    assert len(sent["image_urls"]) == 1 and "/img/%s/first.jpg" % eid in sent["image_urls"][0]
    assert ctx.feishu.table(BIZ_APP, BIZ_TABLE) == {}                 # 天问渠道默认不写飞书业务表
    card, = cards(ctx, "AI 巡检发现问题")
    assert card["chat"] == "oc_groupA" and "W0001" in str(card["card"])


def test_bumps_never_create_second_order(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    for seq in (2, 3, 4):
        send(client, tw_site, eid, seq, "bump")
    run_all(conn, ctx, store, now)
    assert len(ctx.tianwen.created) == 1
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_order") == 1
    titles = [c["card"]["header"]["title"]["content"] for c in cards(ctx, "持续未处理")]
    assert titles == ["问题持续未处理（第 2 次报警）", "问题持续未处理（第 3 次报警）", "问题持续未处理（第 4 次报警）"]
    assert "<at id=ou_env></at>" in str(cards(ctx, "第 2 次")[0]["card"])       # 第 2 次 @ 责任人
    assert "<at id=ou_director></at>" in str(cards(ctx, "第 4 次")[0]["card"])  # 第 4 次 @ 地块主任


def test_threshold_two_orders_on_second_alarm(client, conn, ctx, store, tw_site, now):
    client.patch(API + "/admin/rules/" + RULE, headers=ADMIN, json={"order_threshold": 2})
    eid = alarm(client, tw_site, conn, ctx, store, now)
    assert order(conn, eid) is None and len(cards(ctx, "AI 巡检发现问题")) == 1   # 没到阈值：只提醒
    send(client, tw_site, eid, 2, "bump")
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "created" and len(ctx.tianwen.created) == 1
    assert len(cards(ctx, "AI 巡检发现问题")) == 2                                # 建单后再发一条带工单号的


def test_missing_mapping_parks_order_until_ops_fills_it(client, conn, ctx, store, machine, now):
    client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "channel": "tianwen"})
    eid = alarm(client, machine, conn, ctx, store, now)
    o = order(conn, eid)
    assert o["state"] == "pending_config" and "天问项目" in o["last_error"] and "天问分类" in o["last_error"]
    assert ctx.tianwen.created == []                                  # 不发不完整的请求
    assert any("待配置" in s.get("text", "") for s in ctx.feishu.sent)
    client.patch(API + "/admin/rules/" + RULE, headers=ADMIN, json={"tw_type_value": "100000092"})
    r = client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "tw_owner_id": "OWNER-1", "tw_room_id": "ROOM-1", "tw_cust_id": "CUST-1"})
    assert r.json()["requeued"] == 1
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "created"


def test_order_waits_for_image_at_most_five_minutes(client, conn, ctx, store, tw_site, now):
    eid = new_event(client, tw_site)
    run_all(conn, ctx, store, now)
    assert ctx.tianwen.created == [] and order(conn, eid)["state"] == "pending"
    now.tick(minutes=5)
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "created" and ctx.tianwen.created[0]["image_urls"] == []


def test_explicit_failure_retries_then_goes_manual(client, conn, ctx, store, tw_site, now):
    ctx.cfg.tianwen.max_attempts = 2
    ctx.tianwen.next_error = tw.TianwenError(1, "房屋不存在")
    eid = new_event(client, tw_site)
    put_image(client, tw_site, eid)
    worker.run_jobs(conn, ctx, store)
    assert order(conn, eid)["state"] == "failed"                      # 天问明确说失败：可以放心重发
    job = db.one(conn, "SELECT * FROM ai_inspection_outbox WHERE kind='tw_create'")
    assert job["state"] == "pending" and job["next_run_at"] > now.now()
    ctx.tianwen.next_error = tw.TianwenError(1, "房屋不存在")
    run_all(conn, ctx, store, now)
    run_all(conn, ctx, store, now)
    o = order(conn, eid)
    assert o["state"] == "manual" and len(ctx.tianwen.created) == 2
    failed, = cards(ctx, "建单失败")
    assert failed["chat"] == "oc_ops" and "房屋不存在" in str(failed["card"])
    run_all(conn, ctx, store, now)
    assert len(ctx.tianwen.created) == 2                              # 转人工后不再自动重发


def test_daily_limit_holds_orders(client, conn, ctx, store, tw_site, now):
    ctx.cfg.tianwen.daily_limit = 1
    a = alarm(client, tw_site, conn, ctx, store, now)
    b = alarm(client, tw_site, conn, ctx, store, now)
    assert order(conn, a)["state"] == "created" and order(conn, b)["state"] == "pending"
    assert len(ctx.tianwen.created) == 1


# ── 防重复：结果不明时先查证 ──

def test_timeout_but_tianwen_got_it_links_instead_of_resending(client, conn, ctx, store, tw_site, now):
    ctx.tianwen.next_error = tw.TianwenUncertain("Read timed out")
    ctx.tianwen.accept_on_error = True
    eid = alarm(client, tw_site, conn, ctx, store, now)
    o = order(conn, eid)
    assert (o["state"], o["tw_order_id"]) == ("created", "W0001")
    assert len(ctx.tianwen.created) == 1 and len(ctx.tianwen.orders) == 1


def test_timeout_and_tianwen_never_got_it_resends_after_second_check(client, conn, ctx, store, tw_site, now):
    ctx.tianwen.next_error = tw.TianwenUncertain("Read timed out")
    eid = alarm(client, tw_site, conn, ctx, store, now)
    o = order(conn, eid)
    assert (o["state"], o["verify_count"]) == ("verifying", 1)        # 查了一次没有：先不重发
    assert len(ctx.tianwen.created) == 1
    now.tick(minutes=10)
    run_all(conn, ctx, store, now)
    o = order(conn, eid)
    assert (o["state"], o["tw_order_id"], o["attempts"]) == ("created", "W0001", 2)
    assert len(ctx.tianwen.orders) == 1


def test_multiple_matches_go_to_manual(client, conn, ctx, store, tw_site, now):
    ctx.tianwen.next_error = tw.TianwenUncertain("断连")
    ctx.tianwen.accept_on_error = True
    eid = new_event(client, tw_site)
    ctx.tianwen.orders.append({"workOrderID": "W9999", "workOrderContent": "x 事件号 AIX-" + eid,
                               "workOrderState": "未分派", "ownerID": "OWNER-1"})
    put_image(client, tw_site, eid)
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "manual" and len(ctx.tianwen.created) == 1


def test_restart_while_sending_goes_to_verify(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    db.update(conn, "ai_inspection_order", {"state": "sending", "tw_order_id": ""}, "event_id=%s", (eid,))
    assert tw.recover_sending(conn) == 1
    run_all(conn, ctx, store, now)
    assert (order(conn, eid)["state"], order(conn, eid)["tw_order_id"]) == ("created", "W0001")
    assert len(ctx.tianwen.created) == 1


# ── 状态同步与提醒 ──

def test_closed_order_stops_tracking_and_notifies(client, conn, ctx, store, tw_site, now):
    v = client.get(API + "/config", headers=tw_site).json()["version"]
    eid = alarm(client, tw_site, conn, ctx, store, now)
    assert tw.poll(conn, ctx, store) == {"projects": 1, "closed": 0, "overdue": 0}
    assert order(conn, eid)["tw_status"] == "未分派"
    ctx.tianwen.orders[0]["workOrderState"] = "已完成"
    assert tw.poll(conn, ctx, store)["closed"] == 1
    ev = event(conn, eid)
    assert (ev["status"], ev["close_reason"], ev["is_misjudge"]) == ("closed", "tianwen_closed", 0)
    assert order(conn, eid)["is_closed"] == 1
    body = client.get(API + "/config", params={"version": v}, headers=tw_site).json()
    assert [c["event_id"] for c in body["config"]["closed_events"]] == [eid]
    run_all(conn, ctx, store, now)
    assert len(cards(ctx, "已结单")) == 1
    # 结单后问题还在：现场新建事件，也就开新单
    again = alarm(client, tw_site, conn, ctx, store, now)
    assert order(conn, again)["tw_order_id"] == "W0002"


def test_voided_order_counts_as_misjudge_without_notice(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    ctx.tianwen.orders[0]["workOrderState"] = "已作废"
    tw.poll(conn, ctx, store)
    ev = event(conn, eid)
    assert (ev["close_reason"], ev["is_misjudge"]) == ("tianwen_void", 1)
    run_all(conn, ctx, store, now)
    assert cards(ctx, "已结单") == []


def test_overdue_notice_sent_once(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    now.tick(minutes=121)
    assert tw.poll(conn, ctx, store)["overdue"] == 1
    assert tw.poll(conn, ctx, store)["overdue"] == 0
    run_all(conn, ctx, store, now)
    card, = cards(ctx, "超时未处理")
    assert "<at id=ou_director></at>" in str(card["card"]) and order(conn, eid)["overdue_notified"] == 1


def test_ai_recovery_does_not_close_order_but_reminds(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    send(client, tw_site, eid, 2, "close")
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["is_closed"] == 0 and len(cards(ctx, "现场已恢复")) == 1
    ctx.tianwen.orders[0]["workOrderState"] = "已完成"                 # 之后天问结单：工单照常关
    tw.poll(conn, ctx, store)
    assert order(conn, eid)["is_closed"] == 1


def test_poll_failure_for_one_project_changes_nothing(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    ctx.tianwen.query = lambda *a, **k: (_ for _ in ()).throw(tw.TianwenUncertain("timeout"))
    assert tw.poll(conn, ctx, store)["closed"] == 0 and event(conn, eid)["status"] == "open"


def test_notice_retry_does_not_send_twice(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    uuids = {c["uuid"] for c in cards(ctx, "AI 巡检发现问题")}
    db.execute(conn, "UPDATE ai_inspection_outbox SET state='pending' WHERE kind='notify'")
    run_all(conn, ctx, store, now)
    assert {c["uuid"] for c in cards(ctx, "AI 巡检发现问题")} == uuids   # 同一个 uuid，飞书侧去重
    assert ctx.feishu.count("upload_image") == 1                        # 图片只传一次


def test_mirror_switch_also_writes_feishu_table(client, conn, ctx, store, tw_site, now):
    client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "mirror_feishu": True})
    alarm(client, tw_site, conn, ctx, store, now)
    assert len(ctx.feishu.table(BIZ_APP, BIZ_TABLE)) == 1 and len(ctx.tianwen.created) == 1


def test_switching_channel_keeps_existing_events_on_old_channel(client, conn, ctx, store, machine, now):
    eid = alarm(client, machine, conn, ctx, store, now)                 # 飞书渠道下建的事件
    client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "O", "tw_room_id": "R", "tw_cust_id": "C"})
    send(client, machine, eid, 2, "bump")
    run_all(conn, ctx, store, now)
    assert order(conn, eid) is None and ctx.tianwen.created == []
    assert list(ctx.feishu.table(BIZ_APP, BIZ_TABLE).values())[0]["持续报警次数"] == 2
    assert event(conn, new_event(client, machine))["channel"] == "tianwen"


# ── 审查后补的用例 ──

def test_event_closed_while_waiting_never_creates_order(client, conn, ctx, store, tw_site, now):
    eid = new_event(client, tw_site)                 # 没传图：工单在等首图
    worker.run_jobs(conn, ctx, store)
    send(client, tw_site, eid, 2, "close")           # 等图期间现场恢复了
    now.tick(minutes=6)
    run_all(conn, ctx, store, now)
    o = order(conn, eid)
    assert ctx.tianwen.created == [] and (o["state"], o["is_closed"]) == ("cancelled", 1)


def test_filling_mapping_later_skips_events_already_closed(client, conn, ctx, store, machine, now):
    client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "channel": "tianwen"})
    old = alarm(client, machine, conn, ctx, store, now)
    still_open = alarm(client, machine, conn, ctx, store, now)
    send(client, machine, old, 2, "close")           # 几周前就恢复了
    client.patch(API + "/admin/rules/" + RULE, headers=ADMIN, json={"tw_type_value": "100000092"})
    r = client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "tw_owner_id": "OWNER-1", "tw_room_id": "ROOM-1", "tw_cust_id": "CUST-1"})
    assert r.json()["requeued"] == 1
    run_all(conn, ctx, store, now)
    assert len(ctx.tianwen.created) == 1 and order(conn, still_open)["state"] == "created"
    assert order(conn, old)["state"] == "pending_config"


def test_unknown_outcome_is_capped_then_goes_manual(client, conn, ctx, store, tw_site, now):
    ctx.cfg.tianwen.max_attempts = 2
    eid = new_event(client, tw_site)
    put_image(client, tw_site, eid)
    for _ in range(12):                              # 每次都超时，天问也确实没收到
        ctx.tianwen.next_error = tw.TianwenUncertain("HTTP 502")
        now.tick(minutes=11)
        worker.run_jobs(conn, ctx, store)
    assert order(conn, eid)["state"] == "manual" and len(ctx.tianwen.created) == 2
    assert len(cards(ctx, "建单失败")) == 1


def test_malformed_tianwen_response_is_treated_as_unknown(monkeypatch, now):
    c = tw.TianwenClient(TianwenConfig(token="t"))
    kw = dict(owner_id="O", room_id="R", cust_id="C", content="x", rec_time=now.now(), type_value="1",
              reserve=now.now(), image_urls=[])

    def respond(payload, status=200):
        r = type("R", (), {"status_code": status, "raise_for_status": lambda self: None,
                           "json": lambda self: payload})()
        monkeypatch.setattr(c._sess, "get", lambda url, timeout: r)

    for payload in ([1, 2], None, {"code": 0, "data": ["oops"]}, {"code": 0, "data": "W1"}):
        respond(payload)
        with pytest.raises(tw.TianwenUncertain):
            c.create_order(**kw)
    respond({"code": "0", "data": [{"workOrderID": 198513}]})        # code 是字符串也算成功
    assert c.create_order(**kw) == "198513"
    respond({}, status=414)                                          # 明确被拒：不是「结果不明」
    with pytest.raises(tw.TianwenError):
        c.create_order(**kw)


def test_order_left_without_a_job_is_picked_up_again(client, conn, ctx, store, tw_site, now):
    ctx.tianwen.next_error = tw.TianwenUncertain("timeout")
    ctx.tianwen.accept_on_error = True
    eid = new_event(client, tw_site)
    put_image(client, tw_site, eid)
    worker.run_jobs(conn, ctx, store)
    assert order(conn, eid)["state"] == "verifying"
    db.execute(conn, "DELETE FROM ai_inspection_outbox WHERE kind='tw_verify'")   # 模拟排任务前进程被杀
    assert tw.recover_orphans(conn) == 1 and tw.recover_orphans(conn) == 0
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["tw_order_id"] == "W0001" and len(ctx.tianwen.created) == 1


def test_project_with_too_many_orders_falls_back_to_per_order_lookup(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    ctx.tianwen.orders[0]["workOrderState"] = "已完成"
    ctx.tianwen.too_many_pages = True
    assert tw.poll(conn, ctx, store)["closed"] == 1
    assert ctx.tianwen.queries[-1]["content_like"] == "AIX-" + eid


def test_images_kept_while_tianwen_order_still_open(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    send(client, tw_site, eid, 2, "close")           # 现场恢复了，但天问还没结单
    now.tick(days=100)
    assert store.purge_expired(conn) == 0            # 天问工单里引用着这张图
    ctx.tianwen.orders[0]["workOrderState"] = "已完成"
    tw.poll(conn, ctx, store)
    assert store.purge_expired(conn) == 1


def test_event_tag_leads_the_order_content(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    assert ctx.tianwen.created[0]["content"].startswith("【AI巡检 AIX-%s】" % eid)
