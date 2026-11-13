"""中台模式：配置缓存、发件箱、断线重试。不连真中台。"""
from __future__ import annotations

import urllib.request
from pathlib import Path
from types import SimpleNamespace

from src.event_tracker import Box, EventAction, Kind
from src.hub_client import HubClient, HubError
from src.hub_runtime import HubRuntime, flatten_value
from src.hub_store import HubStore


class FakeHub:
    def __init__(self):
        self.events = []
        self.images = []
        self.points = []
        self.heartbeats = []
        self.fail_events = 0
        self.config_version = "2-abc"
        self.package = {
            "plot": "观云海", "sub_plot": "",
            "points": [{
                "record_id": "recP", "name": "垃圾房", "auto_no": "P0001", "rule_code": "R1",
                "scene": "环境类", "link": "rtsp://cam/1", "status": "有效",
                "fields": {"link": {"type": 1, "value": [{"text": "rtsp://cam/1"}]},
                           "巡检规则": {"type": 1005, "value": ["R1"]}, "频率": 300},
            }],
            "rules": {"R1": {"record_id": "recR", "fields": {"场景": "垃圾满溢"}}},
            "model": {"record_id": "recM", "fields": {}},
            "release": None,
            "closed_events": [],
        }

    def health(self):
        return {"ok": True}

    def config(self, version):
        if version == self.config_version:
            return {"changed": False, "version": version}
        return {"changed": True, "version": self.config_version, "config": self.package}

    def heartbeat(self, payload):
        self.heartbeats.append(payload)
        return {"ok": True}

    def points_status(self, items):
        self.points.append(items)
        return {"ok": True}

    def post_event(self, payload):
        if self.fail_events:
            self.fail_events -= 1
            raise HubError(503, "retry", "稍后")
        self.events.append(payload)
        return {"event_id": payload["event_id"], "status": "open", "duplicate": False}

    def put_image(self, event_id, kind, raw, *, taken_at, boxes):
        self.images.append((event_id, kind, raw, boxes))
        return {"ok": True}

    def open_events(self):
        return []

    def get_image(self, event_id, kind):
        return b""


def _runtime(tmp_path: Path) -> tuple[HubRuntime, FakeHub]:
    client = FakeHub()
    cfg = SimpleNamespace(
        site_name="观云海", sub_plot="",
        hub=SimpleNamespace(cache_hours=24),
        ai_provider=SimpleNamespace(get_all_keys=lambda: ["local-key"]),
    )
    runtime = HubRuntime(cfg, HubStore(str(tmp_path)), client)
    return runtime, client


def test_config_flattens_search_cells_and_survives_outage(tmp_path: Path):
    runtime, client = _runtime(tmp_path)
    assert runtime.refresh(force=True) is True
    point = runtime.points()[0]
    assert point["fields"]["link"] == "rtsp://cam/1"
    assert point["fields"]["巡检规则"] == "R1"
    assert runtime.rules()["R1"]["fields"]["场景"] == "垃圾满溢"
    assert flatten_value({"type": 1, "value": [{"text": "abc"}]}) == "abc"

    client.config = lambda version: (_ for _ in ()).throw(HubError(0, "network", "down"))
    assert runtime.refresh(force=True) is False
    assert runtime.points()[0]["record_id"] == "recP"
    assert runtime.config_stale is False


def test_create_is_queued_then_image_and_retries(tmp_path: Path):
    runtime, client = _runtime(tmp_path)
    runtime.refresh(force=True)
    image = tmp_path / "shot.jpg"
    image.write_bytes(b"jpeg-bytes")
    writer = SimpleNamespace(remembered=None, forgotten=None)
    writer._remember = lambda *args: setattr(writer, "remembered", args)
    writer._forget = lambda *args: setattr(writer, "forgotten", args)
    ctx = SimpleNamespace(
        point={"record_id": "recP"}, point_auto="P0001", point_name="垃圾房",
        unit_name="观云海", rule_auto="R1", scene="环境类", duration_ms=12,
        cap=SimpleNamespace(file_path=str(image)),
        ai_result=SimpleNamespace(status="违规", reason="满溢", category="保洁"), _writer=writer,
    )
    client.fail_events = 1
    runtime.apply(EventAction(Kind.CREATE, boxes=[Box(1, 2, 30, 40, "垃圾")]), None, ctx)
    assert writer.remembered is not None
    runtime.flush()
    assert client.events == []          # 第一次失败；图片要等事件先成功
    assert client.images == []
    runtime.store._db.execute("UPDATE outbox SET next_at=0")
    runtime.store._db.commit()
    runtime.flush()
    assert len(client.events) == 1 and client.events[0]["action"] == "create"
    assert client.events[0]["category"] == "保洁"
    assert client.events[0]["seq"] == 1
    assert client.images[0][1] == "first"
    assert client.images[0][2] == b"jpeg-bytes"
    assert runtime.list_open("P0001")[0]["record_id"] == client.events[0]["event_id"]

    event_id = client.events[0]["event_id"]
    runtime.apply(EventAction(Kind.BUMP, record_id=event_id, boxes=[Box(400, 400, 500, 600, "垃圾")], count=2),
                  SimpleNamespace(fresh=False), ctx)
    runtime.flush()
    assert [item["action"] for item in client.events] == ["create", "bump"]
    assert client.images[-1][1] == "latest"
    assert len(client.images[-1][3]) == 1
    from src.event_tracker import boxes_from_name
    located = boxes_from_name(runtime.list_open("P0001")[0]["fields"]["照片"][0]["name"])
    assert {(b.x1, b.y1) for b in located} == {(1, 2), (400, 400)}
    assert len(client.events[-1]["boxes"]) == 2

    runtime.closed_ids.add(event_id)
    runtime.store.mark_closed({event_id})
    assert runtime.still_tracking(event_id) is False
    assert runtime.list_open("P0001") == []


def test_point_status_and_heartbeat_carry_upgrade_once(tmp_path: Path):
    runtime, client = _runtime(tmp_path)
    runtime.refresh(force=True)
    assert runtime.report_point("recP", "无效", "超时", 3) is True
    assert runtime.report_point("recP", "无效", "超时", 4) is True
    runtime.flush()
    assert client.points[-1][0]["status"] == "无效"
    runtime.note_upgrade("recRel", "成功", "")
    assert runtime.maybe_heartbeat("3.0.0", force=True) is True
    assert client.heartbeats[-1]["upgrade"]["result"] == "成功"
    assert runtime.maybe_heartbeat("3.0.0", force=True) is True
    assert "upgrade" not in client.heartbeats[-1]
    assert "outbox_pending" in client.heartbeats[-1]["stats"]


def test_heartbeat_reports_start_and_tick_times(tmp_path: Path):
    runtime, client = _runtime(tmp_path)
    assert runtime.maybe_heartbeat("3.0.3", force=True) is True
    stats = client.heartbeats[-1]["stats"]
    assert stats["started_at"] > 0
    assert stats["last_tick_at"] == 0          # 第一轮巡检还没跑完，全局兜底任务没转过
    runtime.note_tick()
    assert runtime.maybe_heartbeat("3.0.3", force=True) is True
    assert client.heartbeats[-1]["stats"]["last_tick_at"] >= stats["started_at"]


def test_failed_heartbeat_backs_off_but_force_still_sends(tmp_path: Path, monkeypatch):
    import time as real_time

    import src.hub_runtime as hr

    runtime, client = _runtime(tmp_path)
    clock = [1000.0]
    monkeypatch.setattr(hr, "time", SimpleNamespace(
        monotonic=lambda: clock[0], time=real_time.time, sleep=real_time.sleep,
        strftime=real_time.strftime, localtime=real_time.localtime))
    calls = []

    def down(payload):
        calls.append(payload)
        raise HubError(503, "retry", "中台维护")

    client.heartbeat = down
    assert runtime.maybe_heartbeat("3.0.3") is False
    clock[0] += 15
    assert runtime.maybe_heartbeat("3.0.3") is False      # 后台线程下一圈：还在退避，不发
    assert len(calls) == 1
    clock[0] += 50
    assert runtime.maybe_heartbeat("3.0.3") is False      # 过了 60 秒：再试一次
    assert len(calls) == 2
    assert runtime.maybe_heartbeat("3.0.3", force=True) is False   # 启动 / 升级回写照样立刻发
    assert len(calls) == 3


def test_background_thread_beats_without_global_tick(tmp_path: Path, monkeypatch):
    """v3.0.3：重启后第一轮巡检期间全局兜底任务不转，心跳也要照常发"""
    import time

    import src.hub_runtime as hr

    monkeypatch.setattr(hr, "_HEARTBEAT_LOOP_SEC", 0.05)
    runtime, client = _runtime(tmp_path)
    runtime.start_pusher()
    try:
        time.sleep(0.3)
        assert client.heartbeats == []             # 还没给版本号，不发
        runtime.app_version = "3.0.3"
        deadline = time.time() + 5
        while not client.heartbeats and time.time() < deadline:
            time.sleep(0.1)
        assert client.heartbeats and client.heartbeats[0]["version"] == "3.0.3"
        time.sleep(0.3)
        assert len(client.heartbeats) == 1         # 发成功后 5 分钟内不再发
    finally:
        runtime.stop_threads()
    assert not runtime._beater.is_alive() and not runtime._pusher.is_alive()


def test_upgrade_noted_while_heartbeat_in_flight_is_not_lost(tmp_path: Path):
    runtime, client = _runtime(tmp_path)
    runtime.note_upgrade("recOld", "旧结果", "")
    sent = []
    noted = []

    def beat(payload):
        sent.append(payload.get("upgrade"))
        if not noted:                              # 发送途中另一条线程记下新的升级结果
            import threading
            t = threading.Thread(target=lambda: runtime.note_upgrade("recNew", "新结果", ""))
            t.start()
            noted.append(t)
            t.join(0.2)                            # 锁被心跳占着，记不进去，只能等心跳发完
        return {"ok": True}

    client.heartbeat = beat
    assert runtime.maybe_heartbeat("3.0.3", force=True) is True
    noted[0].join(5)
    assert not noted[0].is_alive(), "记升级结果的线程没在 5 秒内拿到锁"
    assert sent[0]["result"] == "旧结果"
    assert runtime.maybe_heartbeat("3.0.3", force=True) is True
    assert sent[1] and sent[1]["result"] == "新结果"


def test_self_check_runtime_starts_no_threads(tmp_path: Path, monkeypatch):
    import src.hub_runtime as hr

    cfg = SimpleNamespace(hub=SimpleNamespace(data_dir=str(tmp_path), base_url="https://hub", token="t",
                                              cache_hours=24))
    monkeypatch.setattr(hr, "HubClient", lambda *_a, **_k: FakeHub())
    runtime = hr.HubRuntime.open(cfg, pusher=False)
    assert runtime._pusher is None and runtime._beater is None


def test_global_tick_marks_hub_tick(monkeypatch):
    import main

    for name in ("_maybe_swap_ai_provider", "_maybe_self_upgrade", "_maybe_report_heartbeat",
                 "_report_pending_upgrade"):
        monkeypatch.setattr(main, name, lambda *_a, **_k: None)
    monkeypatch.setattr(main, "_maybe_enroll_hub", lambda *_a, **_k: False)
    hub = SimpleNamespace(ticks=0)
    hub.note_tick = lambda: setattr(hub, "ticks", hub.ticks + 1)
    inspector = SimpleNamespace(_hub=hub, _check_and_reload=lambda: None, _points_cache=[])
    main._safe_global_tick(inspector, scheduler=None)
    assert hub.ticks == 1


def test_timeout_and_rejected_token_do_not_drop_events(tmp_path: Path, monkeypatch):
    def boom(*_a, **_k):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    client = HubClient("https://chat.wy-jf.com:13121/ai_inspection/v1", "t", timeout=1)
    try:
        client.health()
    except HubError as e:
        assert e.retryable and e.outage
    else:
        raise AssertionError("读超时应该是可重试的 HubError")

    runtime, fake = _runtime(tmp_path)

    calls = []

    def reject(payload):
        calls.append(payload["event_id"])
        raise HubError(401, "unauthorized", "令牌无效")

    fake.post_event = reject
    runtime.store.enqueue("event", "a", {"event_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "action": "create"})
    runtime.store.enqueue("event", "b", {"event_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "action": "create"})
    runtime.flush()
    assert calls == ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]
    assert runtime.store.counts() == {"outbox_pending": 2, "outbox_dead": 0}


def test_purge_drops_finished_jobs_and_closed_images_only(tmp_path: Path):
    import time
    from src.hub_store import HubStore

    store = HubStore(str(tmp_path))
    old = time.time() - 3 * 86400
    fresh = time.time()

    def plant(event_id: str, status: str, closed_at: float) -> Path:
        path = store.images / event_id / "first.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"jpeg")
        store.upsert_event({
            "event_id": event_id, "status": status, "point_key": "P",
            "first_path": str(path), "closed_at": closed_at,
        })
        return path

    open_file = plant("open-event", "open", 0)
    old_file = plant("old-closed", "closed", old)
    fresh_file = plant("fresh-closed", "closed", fresh)
    held_file = plant("held-closed", "closed", old)
    store.enqueue("image", "held", {"event_id": "held-closed"}, str(held_file))
    store._db.execute(
        "INSERT INTO outbox (kind, dedup_key, payload_json, state, done_at, next_at) VALUES (?,?,?,?,?,0)",
        ("event", "old-done", "{}", "done", old))
    store._db.execute(
        "INSERT INTO outbox (kind, dedup_key, payload_json, state, done_at, next_at) VALUES (?,?,?,?,?,0)",
        ("event", "fresh-done", "{}", "done", fresh))
    store._db.commit()

    stats = store.purge(done_keep_sec=2 * 86400, image_keep_sec=2 * 86400)
    assert stats["files"] == 1
    assert not old_file.exists()
    assert open_file.exists() and fresh_file.exists() and held_file.exists()
    left = {row[0] for row in store._db.execute("SELECT dedup_key FROM outbox WHERE state='done'")}
    assert left == {"fresh-done"}


def test_service_start_reads_hub_cache_not_feishu(tmp_path: Path):
    from main import _startup_points_and_rules

    runtime, _client = _runtime(tmp_path)
    runtime.refresh(force=True)

    class Feishu:
        def list_records(self, *_a, **_k):
            raise AssertionError("中台模式启动不应读飞书")

    inspector = SimpleNamespace(_hub=runtime, _feishu=Feishu(), _cfg=SimpleNamespace())
    points, rules = _startup_points_and_rules(inspector)
    assert points[0]["record_id"] == "recP"
    assert "R1" in rules
