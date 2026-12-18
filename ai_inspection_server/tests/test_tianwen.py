"""天问渠道：建单、防重复、查证、状态同步、提醒"""
from __future__ import annotations

import base64
import datetime as dt
import json

import pytest

from app import clock, db, events, worker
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


CLEAN, GREEN, ORDER = ("bea0164c-f247-488c-81ce-89800c31e1c2", "3c3a7927-0438-4853-a7b6-9e74f77d01dd",
                       "76b4bbea-0b15-4261-b8db-94e5da1065df")


@pytest.fixture
def tw_site(client, machine):
    """观云海切到天问渠道，配好天问项目 ID"""
    assert client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "OWNER-1"}).status_code == 200
    assert client.patch(API + "/admin/rules/" + RULE, headers=ADMIN, json={"sla_minutes": 120}).status_code == 200
    return machine


@pytest.fixture
def with_query(ctx):
    """以后天问给了查询（预计查数据库）：结果不明先查证、定时同步状态"""
    ctx.cfg.tianwen.query_enabled = True


def alarm(client, machine, conn, ctx, store, now):
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    run_all(conn, ctx, store, now)
    return eid


# ── 登录与请求格式 ──

def jwt(exp: dt.datetime) -> str:
    part = base64.urlsafe_b64encode(json.dumps({"UserId": "u", "exp": clock.to_ms(exp) // 1000}).encode()).decode()
    return "h." + part.rstrip("=") + ".s"


class Resp:
    def __init__(self, payload=None, status=200, content=None):
        self.status_code = status
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        self.content = content if content is not None else text.encode("utf-8")

    def raise_for_status(self):
        if self.status_code >= 500:
            import requests
            raise requests.HTTPError(str(self.status_code))


class FakeSession:
    """天问那边：验证码、登录、建单接口"""

    def __init__(self, now):
        self.now, self.logins, self.calls = now, [], []
        self.login_msgs: list = []           # 依次返回的登录失败消息，空了就成功
        self.answers: list = []              # 依次返回给建单/查分类的响应

    def get(self, url, params=None, timeout=None):
        assert url.endswith("/RoadFlowWeb/Files/ValidCode") and params["guid"]
        return Resp(content=b"captcha")

    def post(self, url, json=None, timeout=None):
        assert url.endswith("/RoadFlowApi/Home/ValidLogin")
        self.logins.append(json)
        if self.login_msgs:
            return Resp({"code": 0, "data": {"success": False, "msg": self.login_msgs.pop(0)}})
        token = jwt(self.now.now() + dt.timedelta(days=30)) + str(len(self.logins))
        # 响应有时是包了一层的 JSON 字符串
        return Resp(json_dumps({"code": 0, "data": {"success": True, "data": {"token": token}}}))

    def request(self, method, url, timeout=None, headers=None, **kw):
        self.calls.append({"method": method, "url": url, "token": headers["roadflow-token"], **kw})
        ans = self.answers.pop(0)
        if isinstance(ans, Exception):
            raise ans
        return ans


def json_dumps(obj):
    return json.dumps(json.dumps(obj, ensure_ascii=False))


@pytest.fixture
def client_tw(now):
    c = tw.TianwenClient(TianwenConfig(password="pw"), ocr=lambda png: "AB12")
    c._sess = FakeSession(now)
    return c


def test_login_retries_wrong_captcha_and_keeps_token_until_near_expiry(client_tw, now):
    s = client_tw._sess
    s.login_msgs = ["验证码错误", "验证码错误"]
    s.answers = [Resp({"code": 200, "msg": "操作成功", "data": [{"id": "x"}]})] * 3
    assert client_tw.type_tree() == [{"id": "x"}]
    assert len(s.logins) == 3 and s.logins[-1]["validcode"] == "AB12" and s.logins[-1]["account"] == "AI视频巡检"
    first = s.calls[0]["token"]
    assert tw.token_expiry(first) == now.now() + dt.timedelta(days=30)
    now.tick(days=26)
    client_tw.type_tree()
    assert len(s.logins) == 3 and s.calls[-1]["token"] == first        # 还剩 4 天：不重新登录
    now.tick(days=2)
    client_tw.type_tree()
    assert len(s.logins) == 4 and s.calls[-1]["token"] != first        # 只剩 2 天：提前续期


def test_wrong_password_stops_at_once(client_tw):
    client_tw._sess.login_msgs = ["用户名或密码错误"]
    with pytest.raises(tw.LoginError):
        client_tw.login()
    assert len(client_tw._sess.logins) == 1


def test_unreadable_captcha_never_posts_a_guess(now):
    c = tw.TianwenClient(TianwenConfig(password="pw", login_attempts=3), ocr=lambda png: "A?")
    c._sess = FakeSession(now)
    with pytest.raises(tw.LoginError, match="3 次"):
        c.login()
    assert c._sess.logins == []


@pytest.mark.parametrize("expired", [Resp(status=401), Resp({"code": 401, "msg": "token已失效", "data": None})])
def test_401_logs_in_again_and_retries_once(client_tw, expired):
    s = client_tw._sess
    s.answers = [expired, Resp({"code": 200, "msg": "提交成功", "data": "f0cd83ad-uuid"})]
    assert client_tw.create_order(comm_id="C", type_id="T", place_name="P", content="x",
                                  reserve=dt.datetime(2026, 11, 13, 10), image_urls=["https://twhr.wy-jf.com/crm/common/download?fileName=/a.jpg&delete=false"]) == "f0cd83ad-uuid"
    assert len(s.logins) == 2 and s.calls[0]["token"] != s.calls[1]["token"]


def test_failed_login_cools_down_instead_of_retrying_every_order(client_tw):
    s = client_tw._sess
    s.login_msgs = ["账号已停用"]
    with pytest.raises(tw.LoginError):
        client_tw.token()
    with pytest.raises(tw.LoginError, match="不再试"):
        client_tw.token()                                             # 冷却中：不再去登录
    assert len(s.logins) == 1


def test_token_store_error_is_a_login_error_not_a_crash(client_tw):
    class Broken:
        def load(self):
            raise RuntimeError("MySQL server has gone away")
    client_tw.tokens = Broken()
    with pytest.raises(tw.LoginError):
        client_tw.create_order(comm_id="C", type_id="T", place_name="P", content="x",
                               reserve=dt.datetime(2026, 11, 13, 10), image_urls=["https://twhr.wy-jf.com/crm/common/download?fileName=/a.jpg&delete=false"])


def test_create_body_and_failure_classes(client_tw, now):
    import requests
    s = client_tw._sess
    kw = dict(comm_id="00C24387", type_id=CLEAN, place_name="G1-3栋1楼大堂", content="【AI巡检 AIX-1】内容",
              reserve=dt.datetime(2026, 11, 13, 10), image_urls=["https://twhr.wy-jf.com/crm/common/download?fileName=/a.jpg&delete=false"])
    s.answers = [Resp({"code": 200, "msg": "提交成功", "data": "f0cd83ad-bedb"})]
    assert client_tw.create_order(**kw) == "f0cd83ad-bedb"
    call = s.calls[-1]
    assert call["method"] == "POST" and call["url"] == (
        "https://twhr.wy-jf.com/crm/IncidentRecordController/thirdparty/incident/add")
    body = call["json"]
    assert body == {"commId": "00C24387", "bigtypeId": CLEAN, "incidentPlace": 1, "regionPlaceName": "G1-3栋1楼大堂",
                    "incidentContent": "【AI巡检 AIX-1】内容", "incidentman": "AI视频巡检", "linktel": "10000000001",
                    "incidentMethod": "8", "reservedate": "2026-11-13 10:00:00",
                    "file": json.dumps(["https://twhr.wy-jf.com/crm/common/download?fileName=/a.jpg&delete=false"])}
    assert json.loads(body["file"]) == kw["image_urls"]              # 图片是 JSON 数组再写成字符串
    for rejected in (Resp({"code": 500, "msg": "报事大类不存在", "data": None}),
                     Resp({"code": 500, "msg": "项目ID、报事内容和工单类别ID不能为空", "data": None}),
                     Resp(status=414), requests.ConnectTimeout(),
                     requests.ConnectionError("NewConnectionError: [Errno 111] Connection refused")):
        s.answers = [rejected]                                        # 天问肯定没收下：可以放心重发
        with pytest.raises(tw.TianwenError) as e:
            client_tw.create_order(**kw)
        assert not isinstance(e.value, tw.TianwenUncertain)
    for bad in (Resp("not json"), Resp({"code": 200, "data": None}), Resp({"code": 200, "data": ["x"]}),
                Resp(status=502), requests.ReadTimeout(), requests.ConnectionError("RemoteDisconnected"),
                Resp({"code": 500, "msg": "系统异常，请联系管理员", "data": None}),
                Resp({"code": 500, "msg": "获取登录用户失败", "data": None}),     # 带「登录」二字不等于 token 失效
                requests.exceptions.SSLError("SSLEOFError: EOF occurred in violation of protocol")):
        s.answers = [bad]                                             # 可能已经落单：结果不明
        with pytest.raises(tw.TianwenUncertain):
            client_tw.create_order(**kw)


def test_login_failure_before_sending_counts_as_explicit_failure(now):
    c = tw.TianwenClient(TianwenConfig(password=""))
    with pytest.raises(tw.TianwenError):                              # 没发出建单请求：可以放心重试
        c.create_order(comm_id="C", type_id="T", place_name="P", content="x", reserve=now.now(), image_urls=["https://twhr.wy-jf.com/crm/common/download?fileName=/a.jpg&delete=false"])


# ── 建单 ──

def test_first_alarm_creates_one_order_with_expected_fields(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    o = order(conn, eid)
    assert (o["state"], o["tw_order_id"], o["attempts"]) == ("created", "W0001", 1)
    assert o["dispatch_category"] == tw.category_of(db.one(conn, "SELECT category,scene FROM ai_inspection_event WHERE event_id=%s", (eid,)))
    sent, = ctx.tianwen.created
    # 现场没给类别：点位是环境类，按保洁建；公区名称统一，摄像头名称保留在报事内容
    assert (sent["comm_id"], sent["type_id"], sent["place_name"]) == ("OWNER-1", CLEAN, "AI巡检摄像头")
    ev = event(conn, eid)
    assert sent["reserve"] == ev["first_alarm_at"] + dt.timedelta(minutes=120) == o["due_at"]
    assert "AIX-" + eid in sent["content"] and PLOT_A in sent["content"] and "垃圾桶满溢" in sent["content"]
    assert "·保洁：" in sent["content"] and "1 栋垃圾房" in sent["content"]
    assert sent["image_urls"] == ["https://twhr.wy-jf.com/crm/common/download?fileName=/" + eid + ".jpg&delete=false"]
    assert ctx.tianwen.uploaded == [(store.read(store.ready(conn, eid)["first"], marked=True), eid + ".jpg")]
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
    assert cards(ctx, "持续未处理") == []                                 # 次数累加不再发升级提醒
    assert len(cards(ctx, "AI 巡检发现问题")) == 1
    assert "<at" not in str([c["card"] for c in ctx.feishu.sent if "card" in c])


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
    assert o["state"] == "pending_config" and "天问项目" in o["last_error"]
    assert ctx.tianwen.created == []                                  # 不发不完整的请求
    assert any("待配置" in s.get("text", "") for s in ctx.feishu.sent)
    r = client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "tw_owner_id": "OWNER-1"})
    assert r.json()["requeued"] == 1
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "created"


def test_order_never_creates_without_image_even_after_five_minutes(client, conn, ctx, store, tw_site, now):
    eid = new_event(client, tw_site)
    run_all(conn, ctx, store, now)
    assert ctx.tianwen.created == [] and order(conn, eid)["state"] == "pending"
    now.tick(minutes=5)
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "pending" and ctx.tianwen.created == []
    assert order(conn, eid)["attempts"] == 0
    put_image(client, tw_site, eid)
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "created" and ctx.tianwen.created[0]["image_urls"]


def test_explicit_failure_retries_then_goes_manual(client, conn, ctx, store, tw_site, now):
    ctx.cfg.tianwen.max_attempts = 2
    ctx.tianwen.next_error = tw.TianwenError(500, "房屋不存在")
    eid = new_event(client, tw_site)
    put_image(client, tw_site, eid)
    worker.run_jobs(conn, ctx, store)
    assert order(conn, eid)["state"] == "failed"                      # 天问明确说失败：可以放心重发
    job = db.one(conn, "SELECT * FROM ai_inspection_outbox WHERE kind='tw_create'")
    assert job["state"] == "pending" and job["next_run_at"] > now.now()
    ctx.tianwen.next_error = tw.TianwenError(500, "房屋不存在")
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

def test_timeout_but_tianwen_got_it_links_instead_of_resending(client, conn, ctx, store, tw_site, now, with_query):
    ctx.tianwen.next_error = tw.TianwenUncertain("Read timed out")
    ctx.tianwen.accept_on_error = True
    eid = alarm(client, tw_site, conn, ctx, store, now)
    o = order(conn, eid)
    assert (o["state"], o["tw_order_id"]) == ("created", "W0001")
    assert len(ctx.tianwen.created) == 1 and len(ctx.tianwen.orders) == 1


def test_timeout_and_tianwen_never_got_it_resends_after_second_check(client, conn, ctx, store, tw_site, now, with_query):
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


def test_multiple_matches_go_to_manual(client, conn, ctx, store, tw_site, now, with_query):
    ctx.tianwen.next_error = tw.TianwenUncertain("断连")
    ctx.tianwen.accept_on_error = True
    eid = new_event(client, tw_site)
    ctx.tianwen.orders.append({"workOrderID": "W9999", "workOrderContent": "x 事件号 AIX-" + eid,
                               "workOrderState": "未分派", "ownerID": "OWNER-1"})
    put_image(client, tw_site, eid)
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "manual" and len(ctx.tianwen.created) == 1


def test_restart_while_sending_goes_to_verify(client, conn, ctx, store, tw_site, now, with_query):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    db.update(conn, "ai_inspection_order", {"state": "sending", "tw_order_id": ""}, "event_id=%s", (eid,))
    assert tw.recover_sending(conn) == 1
    run_all(conn, ctx, store, now)
    assert (order(conn, eid)["state"], order(conn, eid)["tw_order_id"]) == ("created", "W0001")
    assert len(ctx.tianwen.created) == 1


# ── 状态同步与提醒 ──

def test_closed_order_stops_tracking_and_notifies(client, conn, ctx, store, tw_site, now, with_query):
    v = client.get(API + "/config", headers=tw_site).json()["version"]
    eid = alarm(client, tw_site, conn, ctx, store, now)
    assert tw.poll(conn, ctx, store) == {"projects": 1, "closed": 0}
    assert order(conn, eid)["tw_status"] == "未分派"
    ctx.tianwen.orders[0]["workOrderState"] = "已完成"
    assert tw.poll(conn, ctx, store)["closed"] == 1
    ev = event(conn, eid)
    assert (ev["status"], ev["close_reason"], ev["is_misjudge"]) == ("closed", "tianwen_closed", 0)
    assert order(conn, eid)["is_closed"] == 1
    body = client.get(API + "/config", params={"version": v}, headers=tw_site).json()
    assert [c["event_id"] for c in body["config"]["closed_events"]] == [eid]
    run_all(conn, ctx, store, now)
    assert cards(ctx, "已结单") == []                                     # 结单只关事件，不再发群
    # 结单后问题还在：现场新建事件，也就开新单
    again = alarm(client, tw_site, conn, ctx, store, now)
    assert order(conn, again)["tw_order_id"] == "W0002"


def test_voided_order_counts_as_misjudge_without_notice(client, conn, ctx, store, tw_site, now, with_query):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    ctx.tianwen.orders[0]["workOrderState"] = "已作废"
    tw.poll(conn, ctx, store)
    ev = event(conn, eid)
    assert (ev["close_reason"], ev["is_misjudge"]) == ("tianwen_void", 1)
    run_all(conn, ctx, store, now)
    assert cards(ctx, "已结单") == []


def test_group_gets_only_first_and_recovered_without_mentions(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    for seq in (2, 3, 4, 5, 6):
        send(client, tw_site, eid, seq, "bump")
    now.tick(minutes=121)                                              # 过了处理时限也不提醒
    for _ in range(3):
        run_all(conn, ctx, store, now)
        now.tick(minutes=5)
    send(client, tw_site, eid, 7, "close")
    run_all(conn, ctx, store, now)
    group = [c for c in ctx.feishu.sent if c.get("chat") == "oc_groupA"]
    assert [c["card"]["header"]["title"]["content"] for c in group] == ["AI 巡检发现问题", "现场已恢复，请到天问结单"]
    assert "<at" not in str([c["card"] for c in group])


def test_previously_queued_escalate_and_overdue_notices_are_dropped(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    sent = len(ctx.feishu.sent)
    tw.notify(conn, events.get(conn, eid), "escalate", "2")
    tw.notify(conn, events.get(conn, eid), "overdue")
    tw.notify(conn, events.get(conn, eid), "order_closed")
    run_all(conn, ctx, store, now)
    assert len(ctx.feishu.sent) == sent
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE kind='notify' AND state<>'done'") == 0


def test_ai_recovery_does_not_close_order_but_reminds(client, conn, ctx, store, tw_site, now, with_query):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    send(client, tw_site, eid, 2, "close")
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["is_closed"] == 0 and len(cards(ctx, "现场已恢复")) == 1
    ctx.tianwen.orders[0]["workOrderState"] = "已完成"                 # 之后天问结单：工单照常关
    tw.poll(conn, ctx, store)
    assert order(conn, eid)["is_closed"] == 1


def test_poll_failure_for_one_project_changes_nothing(client, conn, ctx, store, tw_site, now, with_query):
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
    client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "channel": "feishu"})
    eid = alarm(client, machine, conn, ctx, store, now)                 # 飞书渠道下建的事件
    client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "O"})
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
    r = client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "tw_owner_id": "OWNER-1"})
    assert r.json()["requeued"] == 1
    run_all(conn, ctx, store, now)
    assert len(ctx.tianwen.created) == 1 and order(conn, still_open)["state"] == "created"
    assert order(conn, old)["state"] == "pending_config"


def test_unknown_outcome_is_capped_then_goes_manual(client, conn, ctx, store, tw_site, now, with_query):
    ctx.cfg.tianwen.max_attempts = 2
    eid = new_event(client, tw_site)
    put_image(client, tw_site, eid)
    for _ in range(12):                              # 每次都超时，天问也确实没收到
        ctx.tianwen.next_error = tw.TianwenUncertain("HTTP 502")
        now.tick(minutes=11)
        worker.run_jobs(conn, ctx, store)
    assert order(conn, eid)["state"] == "manual" and len(ctx.tianwen.created) == 2
    assert len(cards(ctx, "建单失败")) == 1


def test_order_left_without_a_job_is_picked_up_again(client, conn, ctx, store, tw_site, now, with_query):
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


def test_project_with_too_many_orders_falls_back_to_per_order_lookup(client, conn, ctx, store, tw_site, now, with_query):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    ctx.tianwen.orders[0]["workOrderState"] = "已完成"
    ctx.tianwen.too_many_pages = True
    assert tw.poll(conn, ctx, store)["closed"] == 1
    assert ctx.tianwen.queries[-1]["content_like"] == "AIX-" + eid


def test_images_kept_while_tianwen_order_still_open(client, conn, ctx, store, tw_site, now, with_query):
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


# ── 天问新接口（2026-11）──

def test_ai_category_picks_tianwen_type(client, conn, ctx, store, tw_site, now):
    for cat, type_id in (("绿化", GREEN), ("秩序", ORDER), ("保洁", CLEAN), ("乱写", CLEAN)):
        eid = new_event(client, tw_site, category=cat)
        put_image(client, tw_site, eid)
        run_all(conn, ctx, store, now)
        assert ctx.tianwen.created[-1]["type_id"] == type_id, cat
        assert event(conn, eid)["category"] == ("" if cat == "乱写" else cat)


def test_order_scene_falls_back_to_order_category(client, conn, ctx, store, tw_site, now):
    db.execute(conn, "UPDATE ai_inspection_point SET rule_code=%s, fs_status='有效' WHERE record_id='recP2'", (RULE,))
    eid = new_event(client, tw_site, point_record_id="recP2")          # 门岗类，没给类别
    put_image(client, tw_site, eid)
    run_all(conn, ctx, store, now)
    assert ctx.tianwen.created[-1]["type_id"] == ORDER and ctx.tianwen.created[-1]["place_name"] == "AI巡检摄像头"


def test_category_from_a_later_report_fills_a_blank(client, conn, ctx, store, tw_site, now):
    eid = new_event(client, tw_site)
    send(client, tw_site, eid, 2, "bump", category="绿化")
    send(client, tw_site, eid, 3, "bump", category="秩序")             # 已经有了：不改
    assert event(conn, eid)["category"] == "绿化"


def test_unknown_outcome_without_query_goes_to_people_not_resent(client, conn, ctx, store, tw_site, now):
    ctx.tianwen.next_error = tw.TianwenUncertain("Read timed out")
    ctx.tianwen.accept_on_error = True
    eid = alarm(client, tw_site, conn, ctx, store, now)
    o = order(conn, eid)
    assert o["state"] == "manual" and "确认有没有这张单" in o["last_error"]
    run_all(conn, ctx, store, now)
    now.tick(hours=1)
    run_all(conn, ctx, store, now)
    assert len(ctx.tianwen.created) == 1                               # 不自动重发，免得重复建单
    failed, = cards(ctx, "结果不明")
    assert failed["chat"] == "oc_ops" and "tw-link" in str(failed["card"])


def test_restart_while_sending_without_query_goes_to_people(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    db.update(conn, "ai_inspection_order", {"state": "sending", "tw_order_id": ""}, "event_id=%s", (eid,))
    tw.recover_sending(conn)
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "manual" and len(ctx.tianwen.created) == 1


def test_worker_refreshes_token_and_alerts_when_login_fails(conn, ctx, now):
    calls = []

    def refresh():
        calls.append(1)
        raise tw.LoginError("验证码一直认不出")
    ctx.tianwen.refresh_if_due = refresh
    assert worker.refresh_tianwen(conn, ctx) == "失败"
    assert worker.refresh_tianwen(conn, ctx) == "失败"
    alerts = db.query(conn, "SELECT * FROM ai_inspection_outbox WHERE kind='ops_alert'")
    assert len(alerts) == 1 and "tw-login" in alerts[0]["dedup_key"]  # 一天只提醒一次


def test_login_failure_holds_orders_without_using_attempts(client, conn, ctx, store, tw_site, now):
    ctx.tianwen.login_error = tw.LoginError("验证码一直认不出")
    eid = alarm(client, tw_site, conn, ctx, store, now)
    o = order(conn, eid)
    assert (o["state"], o["attempts"]) == ("pending", 0) and ctx.tianwen.created == []
    job = db.one(conn, "SELECT * FROM ai_inspection_outbox WHERE kind='tw_create'")
    assert job["state"] == "pending" and job["next_run_at"] >= now.now() + dt.timedelta(minutes=8)
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE kind='ops_alert'") == 1
    ctx.tianwen.login_error = None
    now.tick(minutes=10)
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "created" and order(conn, eid)["attempts"] == 1


def test_without_query_closed_events_release_their_orders_and_images(client, conn, ctx, store, tw_site, now):
    eid = alarm(client, tw_site, conn, ctx, store, now)
    assert tw.untrack_closed(conn) == 0                               # 事件还开着：继续跟踪
    send(client, tw_site, eid, 2, "close")
    run_all(conn, ctx, store, now)
    assert len(cards(ctx, "现场已恢复")) == 1
    assert tw.untrack_closed(conn) == 1 and order(conn, eid)["is_closed"] == 1
    now.tick(days=100)
    assert store.purge_expired(conn) >= 1


def test_ops_can_link_or_resend_an_unknown_order(client, conn, ctx, store, tw_site, now):
    ctx.tianwen.next_error = tw.TianwenUncertain("Read timed out")
    a = alarm(client, tw_site, conn, ctx, store, now)
    assert tw.link_manual(conn, a, "f0cd83ad-bedb") is True
    assert (order(conn, a)["state"], order(conn, a)["tw_order_id"]) == ("created", "f0cd83ad-bedb")
    ctx.tianwen.next_error = tw.TianwenUncertain("Read timed out")
    b = alarm(client, tw_site, conn, ctx, store, now)
    assert tw.resend_manual(conn, b) is True
    run_all(conn, ctx, store, now)
    assert order(conn, b)["state"] == "created" and len(ctx.tianwen.created) == 3
    assert tw.resend_manual(conn, b) is False                          # 已建好的不能再重发


def test_still_rejected_after_relogin_is_explicit(client_tw):
    client_tw._sess.answers = [Resp({"code": 401, "msg": "token失效"}), Resp({"code": 401, "msg": "token失效"})]
    with pytest.raises(tw.TianwenError) as e:
        client_tw.create_order(comm_id="C", type_id="T", place_name="P", content="x",
                               reserve=dt.datetime(2026, 11, 13, 10), image_urls=["https://twhr.wy-jf.com/crm/common/download?fileName=/a.jpg&delete=false"])
    assert not isinstance(e.value, tw.TianwenUncertain)


def test_link_only_for_orders_waiting_on_people(client, conn, ctx, store, tw_site, now):
    ctx.tianwen.login_error = tw.LoginError("x")
    eid = alarm(client, tw_site, conn, ctx, store, now)                # 还在 pending：worker 可能正要发
    assert tw.link_manual(conn, eid, "W-x") is False


def test_closed_event_cancels_its_pending_config_order(client, conn, ctx, store, machine, now):
    client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "channel": "tianwen", "tw_owner_id": ""})
    eid = alarm(client, machine, conn, ctx, store, now)
    assert order(conn, eid)["state"] == "pending_config"
    send(client, machine, eid, 2, "close")
    tw.untrack_closed(conn)
    o = order(conn, eid)
    assert (o["state"], o["is_closed"]) == ("cancelled", 1)


@pytest.mark.parametrize('change', [
    "UPDATE ai_inspection_point SET rule_code='' WHERE record_id='recP1'",
    "UPDATE ai_inspection_point SET is_deleted=1 WHERE record_id='recP1'",
    "UPDATE ai_inspection_point SET name='' WHERE record_id='recP1'",
    "UPDATE ai_inspection_point SET fs_status='无效' WHERE record_id='recP1'",
    "UPDATE ai_inspection_point SET status='无效' WHERE record_id='recP1'",
    "UPDATE ai_inspection_rule SET is_deleted=1 WHERE rule_code='20260624001'",
    "UPDATE ai_inspection_rule SET fs_status='无效' WHERE rule_code='20260624001'",
    "UPDATE ai_inspection_rule SET tw_enabled=0 WHERE rule_code='20260624001'",
])
@pytest.mark.parametrize('after_enqueue', [False, True])
def test_uncertain_point_never_calls_tianwen(client, conn, ctx, store, tw_site, now, change, after_enqueue):
    if not after_enqueue:
        db.execute(conn, change)
    eid = new_event(client, tw_site, point_name='1 栋垃圾房', rule_code=RULE)
    put_image(client, tw_site, eid)
    if after_enqueue:
        db.execute(conn, change)
    run_all(conn, ctx, store, now)
    assert ctx.tianwen.created == []
    assert order(conn, eid)['state'] == 'cancelled'
    assert order(conn, eid)['attempts'] == 0
    assert order(conn, eid)['is_closed'] == 1
    assert any('不确定点位' in str(s) for s in ctx.feishu.sent)
    assert len(cards(ctx, "AI 巡检发现问题")) == 1


def test_uncertain_point_repair_only_allows_new_event(client, conn, ctx, store, tw_site, now):
    db.execute(conn, "UPDATE ai_inspection_point SET rule_code='' WHERE record_id='recP1'")
    eid = new_event(client, tw_site, rule_code=RULE)
    put_image(client, tw_site, eid)
    run_all(conn, ctx, store, now)
    db.execute(conn, "UPDATE ai_inspection_point SET rule_code=%s WHERE record_id='recP1'", (RULE,))
    send(client, tw_site, eid, 2, 'bump', count=2)
    tw.requeue_pending_config(conn)
    assert not tw.resend_manual(conn, eid)
    run_all(conn, ctx, store, now)
    assert ctx.tianwen.created == []
    assert order(conn, eid)['state'] == 'cancelled'
    fresh = alarm(client, tw_site, conn, ctx, store, now)
    assert order(conn, fresh)['state'] == 'created'
    assert len(ctx.tianwen.created) == 1


def test_unknown_point_cannot_bypass_guard_with_reported_fields(client, conn, ctx, store, tw_site, now):
    eid = new_event(client, tw_site, point_record_id='unknown', point_name='摄像头', rule_code=RULE)
    run_all(conn, ctx, store, now)
    assert ctx.tianwen.created == []
    assert order(conn, eid)['state'] == 'cancelled'


def test_recovered_point_pending_feishu_writeback_still_creates_order(client, conn, ctx, store, tw_site, now):
    from app.channels import feishu_biz

    # 1. 点位先前取图失败并已回写飞书为「无效」
    assert client.post(API + "/points/status", headers=tw_site, json={
        "items": [{"record_id": "recP1", "status": "无效", "err_log": "rtsp timeout", "at": clock.to_ms(now.now())}]
    }).status_code == 200
    assert feishu_biz.writeback_points(conn, ctx) == 1
    pt = db.one(conn, "SELECT fs_status, status, writeback_pending FROM ai_inspection_point WHERE record_id='recP1'")
    assert pt == {"fs_status": "无效", "status": "无效", "writeback_pending": 0}

    # 2. 现场恢复取图并上报「有效」，尚未等到 60s 飞书回写任务执行，立即产生告警事件
    now.tick(minutes=5)
    assert client.post(API + "/points/status", headers=tw_site, json={
        "items": [{"record_id": "recP1", "status": "有效", "at": clock.to_ms(now.now())}]
    }).status_code == 200
    pt2 = db.one(conn, "SELECT fs_status, status, writeback_pending FROM ai_inspection_point WHERE record_id='recP1'")
    assert pt2 == {"fs_status": "无效", "status": "有效", "writeback_pending": 1}

    now.tick(seconds=15)
    eid = alarm(client, tw_site, conn, ctx, store, now)
    assert order(conn, eid)["state"] == "created"
    assert len(ctx.tianwen.created) == 1
    assert not any("不确定点位" in str(s) for s in ctx.feishu.sent)


@pytest.mark.parametrize('scene,category,expected', [
    ('环境类', '', '保洁'), ('环境类', '不确定', '保洁'),
    ('秩序类', '', '秩序'), ('商场外围车占道', '', '秩序'), ('', '', '秩序'),
    ('环境类', '绿化', '绿化'), ('环境类', '秩序', '秩序'),
])
def test_confirmed_category_fallback(scene, category, expected):
    assert tw.category_of({'scene': scene, 'category': category}) == expected


@pytest.mark.parametrize('age', [-1000, -4 * 86400000, None, 600000, 0, 1000])
def test_cutover_time_prevents_late_old_events_from_ordering(client, conn, ctx, store, tw_site, now, age):
    from app import runtime
    site = db.one(conn, 'SELECT id FROM ai_inspection_site WHERE plot=%s', (PLOT_A,))
    cutoff = clock.to_ms(clock.now())
    runtime.kv_set(conn, 'tianwen:cutover:%s' % site['id'], str(cutoff))
    fields = {'at': None} if age is None else {'at': cutoff + age}
    eid = new_event(client, tw_site, **fields)
    put_image(client, tw_site, eid)
    run_all(conn, ctx, store, now)
    expected = 'tianwen' if age in (0, 1000) else 'feishu'
    assert event(conn, eid)['channel'] == expected
    assert len(ctx.tianwen.created) == (1 if expected == 'tianwen' else 0)
    send(client, tw_site, eid, 2, 'bump', at=clock.to_ms(clock.now()))
    run_all(conn, ctx, store, now)
    assert event(conn, eid)['channel'] == expected
    assert len(ctx.tianwen.created) == (1 if expected == 'tianwen' else 0)


@pytest.mark.parametrize('plot,sub,expected', [
    ('观云海云漫岭', '观云海云漫岭', '观云海云漫岭'),
    (' 观云海云漫岭 ', '观云海云漫岭', '观云海云漫岭'),
    ('俊发城紫薇苑', 'N5A', '俊发城紫薇苑N5A'),
    ('金俊广场', '', '金俊广场'),
    ('', '金俊广场', '金俊广场'),
])
def test_site_name_in_order_and_all_notice_cards(plot, sub, expected):
    from app import notify
    ev = dict(event_id='demo', plot=plot, sub_plot=sub, point_name='摄像头A', point_key='P1',
              category='保洁', scene='环境类', ai_reason='垃圾堆积', rule_name='环境卫生', rule_code=RULE,
              first_alarm_at=dt.datetime(2026, 11, 17, 9), alarm_count=2)
    assert expected + '·摄像头A·保洁：' in tw.content_for(ev)
    for kind in notify.TITLES:
        card = notify.build_card(kind, ev, None, extra='2')
        assert card['elements'][0]['text']['content'].splitlines()[0] == '**地块**：' + expected


@pytest.mark.parametrize("urls", [[], ["https://h/img/a.jpg"], ["https://twhr.wy-jf.com/crm/common/download?fileName=/a.jpg&delete=true"]])
def test_create_rejects_missing_or_non_tianwen_images(client_tw, urls):
    with pytest.raises(tw.TianwenError, match="禁止空附件"):
        client_tw.create_order(comm_id="C", type_id="T", place_name="P", content="x",
                               reserve=dt.datetime(2026, 11, 17), image_urls=urls)
    assert client_tw._sess.calls == []


def test_upload_image_uses_multipart_and_validates_response(client_tw):
    url = "https://twhr.wy-jf.com/crm/common/download?fileName=/2026/11/17/a.jpg&delete=false"
    s = client_tw._sess
    s.answers = [Resp({"code": 200, "data": url})]
    assert client_tw.upload_image(b"jpeg", "event.jpg") == url
    assert s.calls[-1]["url"].endswith("/crm/common/upload/domain")
    assert s.calls[-1]["files"] == {"file": ("event.jpg", b"jpeg", "image/jpeg")}
    for bad in (None, {}, "https://other.example/a.jpg", ""):
        s.answers = [Resp({"code": 200, "data": bad})]
        with pytest.raises(tw.TianwenError):
            client_tw.upload_image(b"jpeg", "event.jpg")


def test_upload_timeout_never_sends_order_and_retries_safely(client, conn, ctx, store, tw_site, now, monkeypatch):
    upload = ctx.tianwen.upload_image
    def fail(*args):
        raise tw.TianwenUncertain("upload timeout")
    monkeypatch.setattr(ctx.tianwen, "upload_image", fail)
    eid = alarm(client, tw_site, conn, ctx, store, now)
    assert ctx.tianwen.created == []
    assert order(conn, eid)["state"] == "pending" and order(conn, eid)["attempts"] == 0
    monkeypatch.setattr(ctx.tianwen, "upload_image", upload)
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "created"
    assert len(ctx.tianwen.created) == 1


def test_uploaded_image_reused_after_explicit_create_rejection(client, conn, ctx, store, tw_site, now):
    from app import runtime
    ctx.tianwen.next_error = tw.TianwenError(500, "分类不存在")
    eid = alarm(client, tw_site, conn, ctx, store, now)
    run_all(conn, ctx, store, now)
    assert order(conn, eid)["state"] == "created"
    assert len(ctx.tianwen.created) == 2
    assert len(ctx.tianwen.uploaded) == 1
    assert len(ctx.tianwen.orders) == 1
    # 建单成功后自动清理图片缓存键，避免 ai_inspection_kv 无限增长
    assert runtime.kv_get(conn, "tianwen:image:" + eid) is None


def test_cutover_kv_auto_recorded_on_channel_switch_and_not_overwritten(client, conn, machine, now):
    from app import manage, runtime
    site = db.one(conn, "SELECT id, channel FROM ai_inspection_site WHERE plot=%s", (PLOT_A,))
    assert site["channel"] == "tianwen"
    assert runtime.kv_get(conn, f"tianwen:cutover:{site['id']}") is None

    # 显式设为飞书后，再通过管理接口首次切到天问：自动写入 cutover 时间戳
    assert client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "channel": "feishu"}).status_code == 200
    assert client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "OWNER-1"}).status_code == 200
    first_cutover = runtime.kv_get(conn, f"tianwen:cutover:{site['id']}")
    assert first_cutover == str(clock.to_ms(now.now()))

    # 已是天问渠道时重复 patch 不前移切换时间
    now.tick(minutes=10)
    assert client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "OWNER-2"}).status_code == 200
    assert runtime.kv_get(conn, f"tianwen:cutover:{site['id']}") == first_cutover

    # 切回飞书后再用 CLI set-site 切回天问：写入新的切换时间
    assert client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "channel": "feishu"}).status_code == 200
    now.tick(minutes=5)
    from contextlib import contextmanager
    @contextmanager
    def _fake_session(*_a, **_kw):
        yield conn
    orig_session = db.session
    try:
        db.session = _fake_session
        assert manage.main(["set-site", PLOT_A, "--channel", "tianwen"]) == 0
    finally:
        db.session = orig_session
    assert runtime.kv_get(conn, f"tianwen:cutover:{site['id']}") == str(clock.to_ms(now.now()))


def test_site_channel_changes_sync_dash_hub_cutover(client, conn, machine, now):
    from contextlib import contextmanager
    from app import configpkg, manage

    conn.raw.executescript("""
        CREATE TABLE dash_site (id INTEGER PRIMARY KEY, std_site TEXT, sub_site TEXT);
        CREATE TABLE dash_hub_cutover (
            id INTEGER PRIMARY KEY AUTOINCREMENT, plot TEXT, sub_plot TEXT, site_id INTEGER,
            channel TEXT, cutover_at DATETIME, created_at DATETIME, UNIQUE (plot, sub_plot));
        CREATE TABLE dash_hub_state (k TEXT PRIMARY KEY, v TEXT);
    """)
    conn.raw.execute("INSERT INTO dash_site VALUES (11, ?, '')", (PLOT_A,))
    conn.raw.execute("INSERT INTO dash_site VALUES (22, '新建天问地块', '一期')")
    old_at = dt.datetime(2026, 11, 1, 8, 0, 0)
    conn.raw.execute(
        "INSERT INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at) "
        "VALUES (?, '', 11, 'feishu', ?, ?)",
        (PLOT_A, old_at, old_at),
    )
    conn.raw.execute("INSERT INTO dash_hub_state (k, v) VALUES ('projected_at', '2026-11-10 09:55:00')")

    # 新建地块默认 tianwen 且自动写入 dash_hub_cutover，并登记单地块补投影标记而不清空全局水位
    new_site = configpkg.ensure_site(conn, "新建天问地块", "一期")
    assert new_site["channel"] == "tianwen"
    new_cut = db.one(conn, "SELECT * FROM dash_hub_cutover WHERE plot='新建天问地块' AND sub_plot='一期'")
    assert new_cut is not None and new_cut["channel"] == "tianwen" and new_cut["site_id"] == 22
    assert db.scalar(conn, "SELECT v FROM dash_hub_state WHERE k='projected_at'") == "2026-11-10 09:55:00"
    assert db.scalar(conn, "SELECT v FROM dash_hub_state WHERE k=%s", (f"cutover_sync:{new_site['id']}",)) == "1"

    # 通过管理接口切换渠道：dash_hub_cutover 立即同步，且保留原 cutover_at，登记单地块补投影标记
    plot_a_id = db.scalar(conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=''", (PLOT_A,))
    assert client.patch(API + "/admin/sites", headers=ADMIN, json={
        "plot": PLOT_A, "channel": "tianwen", "tw_owner_id": "OWNER-1"}).status_code == 200
    cut = db.one(conn, "SELECT * FROM dash_hub_cutover WHERE plot=%s AND sub_plot=''", (PLOT_A,))
    assert cut["channel"] == "tianwen" and cut["site_id"] == 11 and cut["cutover_at"] == old_at
    assert db.scalar(conn, "SELECT v FROM dash_hub_state WHERE k='projected_at'") == "2026-11-10 09:55:00"
    assert db.scalar(conn, "SELECT v FROM dash_hub_state WHERE k=%s", (f"cutover_sync:{plot_a_id}",)) == "1"

    # 切到 feishu / none：dash_hub_cutover 同步回 feishu
    assert client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "channel": "feishu"}).status_code == 200
    assert db.scalar(conn, "SELECT channel FROM dash_hub_cutover WHERE plot=%s AND sub_plot=''", (PLOT_A,)) == "feishu"
    assert client.patch(API + "/admin/sites", headers=ADMIN, json={"plot": PLOT_A, "channel": "none"}).status_code == 200
    assert db.scalar(conn, "SELECT channel FROM dash_hub_cutover WHERE plot=%s AND sub_plot=''", (PLOT_A,)) == "feishu"

    # CLI set-site 切回天问：同样实时同步 dash_hub_cutover
    @contextmanager
    def _fake_session(*_a, **_kw):
        yield conn
    orig_session = db.session
    try:
        db.session = _fake_session
        assert manage.main(["set-site", PLOT_A, "--channel", "tianwen"]) == 0
    finally:
        db.session = orig_session
    assert db.scalar(conn, "SELECT channel FROM dash_hub_cutover WHERE plot=%s AND sub_plot=''", (PLOT_A,)) == "tianwen"


def test_new_subplot_inherits_unique_tw_owner_id_within_plot(conn, synced):
    from app import configpkg, sync

    # 同标准地块已有唯一 tw_owner_id：新建子地块通过 ensure_site / _ensure_site 自动继承
    db.update(conn, "ai_inspection_site", {"tw_owner_id": "OWNER-A"}, "plot=%s", (PLOT_A,))
    sub1 = configpkg.ensure_site(conn, PLOT_A, "一期")
    assert sub1["channel"] == "tianwen" and sub1["tw_owner_id"] == "OWNER-A"
    assert sync._ensure_site(conn, PLOT_A, "二期", {}) is True
    assert db.scalar(conn, "SELECT tw_owner_id FROM ai_inspection_site WHERE plot=%s AND sub_plot='二期'", (PLOT_A,)) == "OWNER-A"

    # 若同标准地块下存在多个不同 tw_owner_id（有歧义），新建子地块保持为空，不盲猜
    db.update(conn, "ai_inspection_site", {"tw_owner_id": "OWNER-B"}, "plot=%s AND sub_plot='二期'", (PLOT_A,))
    sub3 = configpkg.ensure_site(conn, PLOT_A, "三期")
    assert sub3["tw_owner_id"] == ""


def test_purge_logs_cleans_stale_tianwen_image_kv_only(conn, ctx, now):
    from app import runtime
    runtime.kv_set(conn, "tianwen:image:old-evt", "https://twhr.wy-jf.com/crm/common/download?fileName=/old.jpg&delete=false")
    runtime.kv_set(conn, "tianwen:cutover:1", "1794300000000")
    now.tick(days=ctx.cfg.api.log_keep_days + 1)
    runtime.kv_set(conn, "tianwen:image:fresh-evt", "https://twhr.wy-jf.com/crm/common/download?fileName=/new.jpg&delete=false")
    assert worker.purge_logs(conn, ctx) >= 1
    assert runtime.kv_get(conn, "tianwen:image:old-evt") is None
    assert runtime.kv_get(conn, "tianwen:image:fresh-evt") is not None
    assert runtime.kv_get(conn, "tianwen:cutover:1") == "1794300000000"


def test_ops_alerts_do_not_duplicate_same_plot_and_sub_plot(conn, ctx, now):
    from app import crypto
    db.insert(conn, "ai_inspection_machine", {
        "machine_id": "dup-01", "plot": "观云海云漫岭", "sub_plot": "观云海云漫岭",
        "token_hash": crypto.token_hash("dup-tok"), "is_enabled": 1,
        "last_heartbeat_at": now.now() - dt.timedelta(minutes=30), "created_at": now.now(),
    })
    assert worker.check_offline(conn, ctx) == 1
    alert = db.one(conn, "SELECT payload_json FROM ai_inspection_outbox WHERE kind='ops_alert' ORDER BY id DESC LIMIT 1")
    assert "观云海云漫岭（dup-01）" in alert["payload_json"]
    assert "观云海云漫岭观云海云漫岭" not in alert["payload_json"]
