"""One bounded scheduler per hub. All sites share the same scheduling policy."""
import concurrent.futures as futures
import hashlib
import logging
import os
import signal
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from app.central_frames import FleetFrameQueue, FrameWaitError, fleet_root, site_token
from app.capture_status import QUEUE_ERROR, diagnosis
from src.rtsp_capture import CaptureResult
from main import _resolve_point_frequency
from src.ai_provider import get_ai_provider
from src.central_capture import CentralCapture
from src.config import AppConfig
from src.feishu_api import FeishuAPI
from src.hub_client import HubClient
from src.hub_runtime import HubRuntime
from src.inspector import Inspector, InspectionReport
from src.feishu_constants import FIELDS
from app.execution import Window, publish
from app.fleet_control import DueQueue, LocalRecovery, SiteLimit, site_capacity, Stages, observation
from src.utils import ZhipuRateLimitError, parse_work_start, parse_work_duration_hours, is_in_work_hours
from src.utils import ConfigError, ZhipuTimeoutError
from functools import partial, lru_cache

log = logging.getLogger("fleet")
ROOT = fleet_root()
CONFIG = Path(__file__).with_name("a15-worker.yaml")
STOP = threading.Event()


def limit(name, default, maximum):
    return max(1, min(maximum, int(os.getenv("JUNFA_"+name, default))))


CAPACITY = limit("INFLIGHT", 96, 512)
SITE_CAP = limit("SITE_INFLIGHT", 6, 16)
DECODERS = threading.BoundedSemaphore(limit("DECODERS", 4, 32))
MODEL_SLOTS = limit("MODEL_INFLIGHT", 48, 256)
MODEL = threading.BoundedSemaphore(MODEL_SLOTS)
LOCAL_MODELS = {}


def next_slot(owner, point, interval, now):
    phase = int.from_bytes(hashlib.sha256(f"{owner}/{point}".encode()).digest()[:8],"big") / 2**64
    return now + ((phase * interval - now) % interval)


@lru_cache(maxsize=256)
def work_filter(start_text, duration_text):
    try:
        start = parse_work_start(start_text or "00:00")
        duration = parse_work_duration_hours(duration_text or "24")
    except (ValueError, TypeError, AttributeError, ConfigError):
        return False
    return partial(is_in_work_hours, start, duration) if duration < 24 else None


class FleetCapture(CentralCapture):
    def _capture_frame(self, point_id, rtsp_url, detect_regions):
        start = time.monotonic()
        try:
            result = super()._capture_frame(point_id, rtsp_url, detect_regions)
        except (FrameWaitError, sqlite3.Error) as exc:
            reason = str(exc) if isinstance(exc, FrameWaitError) else QUEUE_ERROR
            result = CaptureResult(False, None, reason, int((time.monotonic()-start)*1000))
        report = getattr(observation, "report", None)
        if report is not None:
            report.frame_ms = round((time.monotonic()-start)*1000)
        if report is not None and not result.success:
            report.capture_cause = diagnosis(result.error)
        return result


class FleetInspector(Inspector):
    def inspect(self, point, rules, report):
        return self._inspect_point_phased([point], rules, report=report, staged=True)

class Site:
    def __init__(self, row, secret):
        self.owner = row["id"]
        self.name = (row["plot"],row["sub_plot"])
        self.cfg = cfg = AppConfig.load(str(CONFIG))
        cfg.site_name, cfg.sub_plot = self.name
        cfg.hub.token = site_token(secret,self.owner)
        state = ROOT / str(self.owner) / "state"
        legacy = ROOT.parent / "data"
        if self.name == ("伊顿庄园A15","伊顿庄园A15") and (legacy/"hub.sqlite3").exists() and not state.exists():
            state.parent.mkdir(parents=True,exist_ok=True)
            state.symlink_to(legacy,target_is_directory=True)
        cfg.hub.data_dir = str(state)
        cfg.screenshot.output_dir = str(ROOT / str(self.owner) / "screenshots")
        self.hub = HubRuntime.open(cfg, pusher=False)
        self.hub._adopted = False
        self.hub.version = ""
        self.hub.client.timeout = 10
        self.api = FeishuAPI(cfg.feishu)
        self.api.hub = self.hub
        self.camera = FleetCapture(cfg,self.api)
        self.camera.local_queue = FleetFrameQueue.fleet(self.owner)
        self.camera.owner = self.owner
        self.camera.decoders = DECODERS
        with closing(self.camera.local_queue.connect()) as conn:
            conn.execute("DELETE FROM jobs")
        self.inspector = None
        self.schedule = {}
        self.windows = {}
        self.busy = set()
        self.queue = DueQueue(self.schedule, self.busy)
        self.limit = None
        self.refreshing = None
        self.update_at = 0
        self.valid_until = 0
        self.model = None
        self.version = None

    def refresh(self):
        started = time.time()
        self.hub.refresh(force=True)
        if self.hub.fetched_at < started or not self.hub.package:
            raise RuntimeError("未取得有效的地块配置")
        if self.version == self.hub.version:
            return None
        pkg = self.hub.package
        if (pkg["plot"],pkg["sub_plot"]) != self.name or not pkg["enabled"]:
            raise RuntimeError("地块停用或登记不匹配")
        override = self.hub.model_override()
        if not override:
            raise RuntimeError("模型未配置")
        direct = pkg["model"].get("direct_ollama") is True
        if direct:
            # Keep the provider's rate limiter, never send a site credential to loopback.
            vllm = pkg["model"].get("inspection_options", {}).get("vllm") is True
            override.update(type="vllm" if vllm else "ollama", keys=["local"],
                            base_url="http://127.0.0.1:18139/v1" if vllm else "http://127.0.0.1:11434")
        model = self.cfg.local_ai_provider.with_overrides(override, local_ollama=direct)
        provider = get_ai_provider(model) if model != self.model else None
        return self.hub.version,model,provider,self.hub.points(),self.hub.rules(),pkg["model"].get("inspection_options", {})

    def apply(self, result, now):
        if result:
            version,model,provider,points,rules,options = result
            if self.inspector is None:
                self.inspector = FleetInspector(self.cfg,self.api,provider,self.camera)
                self.inspector.fleet_single = True
            if provider:
                self.limit = SiteLimit(MODEL, SITE_CAP, ZhipuRateLimitError, expired_error=ZhipuTimeoutError)
                vllm = model.base_url == "http://127.0.0.1:18139/v1"
                provider.direct_ollama = vllm or model.base_url == "http://127.0.0.1:11434"
                if provider.direct_ollama:
                    log.info("地块 %s 巡检本机直连 %s %s", self.name, "vLLM" if vllm else "Ollama", model.model)
                if provider.direct_ollama or (model.model.lower() == "qwen3.5:4b" and
                        model.base_url.rstrip("/") == "https://chat.wy-jf.com:3000/v1"):
                    self.limit.recovery = LOCAL_MODELS.setdefault("vllm-local" if vllm else model.model.lower(), LocalRecovery(4 if vllm else None))
                provider.fleet_limit = self.limit
                self.inspector._ai = provider
                self.cfg.ai_provider = self.model = model
            self.inspector._ai.inspection_options = options
            sched = self.cfg.schedule
            updated = {}
            for p in points:
                # 已明确无有效规则的点位保留预览，避免占用取流和模型队列。
                if p.get("rule_codes") == []:
                    continue
                key = p["record_id"]
                freq = _resolve_point_frequency(p,sched.default_point_freq_sec,sched.min_point_freq_sec)
                old = self.schedule.get(key)
                due = old[0] if old and old[1]==freq else next_slot(self.owner,key,freq,now)
                updated[key] = [due,freq,p]
            self.windows = {k: self.windows.get(k) or Window() for k in updated}
            for key, (due, freq, point) in updated.items():
                fields = point.get("fields", {})
                hours = (fields.get(FIELDS.F_POINTS_WORK_START), fields.get(FIELDS.F_POINTS_WORK_DUR))
                try:
                    working = work_filter(*hours)
                except TypeError:  # unhashable malformed source field; retain the inspector fallback
                    working = False
                self.windows[key].configure(due, freq, hours, working, now)
            self.limit.resize(site_capacity(updated, SITE_CAP))
            self.queue = DueQueue(updated, self.busy, {k for k,w in self.windows.items() if w.priority})
            self.schedule,self.rules,self.version = updated,rules,version
            log.info("地块 %s 加载 %d 路",self.name,len(updated))
        self.valid_until = now+100

    def poll(self, control, now):
        if self.refreshing and self.refreshing.done():
            task,self.refreshing = self.refreshing,None
            try:
                self.apply(task.result(),now)
            except Exception as exc:
                self.valid_until = 0
                log.error("地块 %s 配置不可用 %s",self.name,type(exc).__name__)
        if not self.refreshing and now>=self.update_at:
            self.refreshing = control.submit(self.refresh)
            self.update_at = now+30

    def take(self, now):
        if self.valid_until < now or not self.limit or not self.limit.available(now, len(self.busy)):
            return None
        while True:
            key = self.queue.pop(now)
            if key is None:
                return None
            due = self.schedule[key]
            at, freq, point = due
            window = self.windows[key]
            missed = int((now-at)//freq)
            if missed:
                window.add(now, "missed", missed)
            due[0] += (missed+1)*freq
            if window.working and not window.active_at(now):
                # Keep the original phase and skipped-cycle counters without a pool task.
                window.add(now, "skipped")
                window.priority = False
                self.queue.complete(key, self.schedule)
                continue
            self.busy.add(key)
            return point

    def close(self):
        self.hub.stop_threads()
        self.hub.store.close()


def main():
    import fcntl
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    lock = (ROOT/"lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    secret = os.environ["JUNFA_FLEET_KEY"]
    os.environ["AI_INSPECTION_A15_WORKER_TOKEN"]="unused"
    os.environ["JUNFA_A15_MODE"]="worker"
    os.environ["JUNFA_A15_HISTORY"]=str(ROOT.parent/"rounds.db")
    client = HubClient(AppConfig.load(str(CONFIG)).hub.base_url,secret,timeout=6)
    signal.signal(signal.SIGTERM,lambda *_:STOP.set())
    running,sites,enabled = {},{},{}
    started = time.time()
    snapshot = 0
    previous_snapshot = None
    check = last = report = turn = 0
    ready = ROOT/"ready"
    try:
        with futures.ThreadPoolExecutor(8) as control, Stages(CAPACITY, MODEL_SLOTS) as pool:
            while not STOP.is_set():
                now=time.time()
                if now>=check:
                    check = now+10
                    try:
                        enabled = {r["id"]:r for r in client._request("GET","/frames/fleet")["sites"]}
                        last=now
                        ready.touch()
                    except Exception as exc:
                        log.error("终端发现失败 %s",type(exc).__name__)
                        if now-last>45:
                            enabled={}
                for task in list(running):
                    if task.done():
                        site,key,window,stats=running.pop(task)
                        if hasattr(stats, "local_probe"):
                            stats.local_group.finish(stats, now)
                        window.finish(now, stats, task.exception() is not None)
                        site.limit.record(stats)
                        site.busy.discard(key)
                        site.queue.complete(key, site.schedule, window.priority)
                        if task.exception():
                            log.error("巡检失败 %s %s",key,type(task.exception()).__name__)
                for owner,site in list(sites.items()):
                    if owner not in enabled and not site.busy and (not site.refreshing or site.refreshing.done()):
                        site.close()
                        del sites[owner]
                active=[]
                for owner,row in enabled.items():
                    if owner not in sites:
                        try:
                            site=Site(row,secret)
                            site.hub.start_pusher()
                            sites[owner]=site
                        except Exception:
                            log.exception("无法初始化终端 %s",owner)
                            continue
                    site=sites[owner]
                    site.poll(control,now)
                    active.append(site)
                if active:
                    turn=(turn+1)%len(active)
                    active=active[turn:]+active[:turn]
                for _ in range(SITE_CAP):
                    before=len(running)
                    for site in active:
                        if len(running)>=CAPACITY:
                            break
                        if site.limit and site.limit.recovery and not site.limit.recovery.available(now):
                            continue
                        point=site.take(now)
                        if point:
                            stats = InspectionReport()
                            if site.limit.recovery:
                                stats.local_group = site.limit.recovery
                                stats.local_group.start(stats)
                            stats.deadline = site.schedule[point["record_id"]][0]
                            stats.planned = stats.deadline - site.schedule[point["record_id"]][1]
                            stats.dispatch_ms = max(0, round((time.time()-stats.planned)*1000))
                            task=pool.submit(site.inspector, point, site.rules, stats)
                            running[task]=(site,point["record_id"],site.windows[point["record_id"]],stats)
                    if before==len(running):
                        break
                if now>=report:
                    log.info("调度地块=%d 有效=%d 点位=%d 在途=%d/%d 延迟超过30秒=%d",
                             len(active),sum(s.valid_until>=now for s in active),
                             sum(len(s.schedule) for s in active),len(running),CAPACITY,
                             sum(x[0]<now-30 for s in active for x in s.schedule.values()))
                    report=now+30
                if now >= snapshot:
                    previous_snapshot = publish(ROOT, sites, enabled, started, now, FIELDS, previous_snapshot)
                    snapshot = now + 60
                STOP.wait(.2)
    finally:
        ready.unlink(missing_ok=True)
        for site in sites.values():
            site.close()


if __name__=="__main__":
    main()
