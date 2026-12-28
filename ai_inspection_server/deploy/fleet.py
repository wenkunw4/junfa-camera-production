"""One bounded scheduler per hub. All sites share the same scheduling policy."""
import concurrent.futures as futures
from collections import Counter
import hashlib
import json
import weakref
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
from src.config import AppConfig, AIProviderConfig
from src.feishu_api import FeishuAPI
from src.hub_client import HubClient
from src.hub_runtime import HubRuntime
from src.inspector import Inspector, InspectionReport, UnchangedFrame, AI_NORMAL
from app.vision_policy import FramePolicy, Spillover, routine
from src.feishu_constants import FIELDS
from app.execution import Window, publish
from app.fleet_control import DueQueue, VllmPipeline, ModelPipeline, SiteLimit, site_capacity, Stages, observation
from src.utils import ZhipuRateLimitError, parse_work_start, parse_work_duration_hours, is_in_work_hours
from src.utils import ConfigError, ZhipuTimeoutError
from functools import partial, lru_cache

log = logging.getLogger("fleet")
ROOT = fleet_root()
CONFIG = Path(__file__).with_name("a15-worker.yaml")
STOP = threading.Event()
COMPARE_COUNTS = Counter()
COMPARE_LOCK = threading.Lock()


def limit(name, default, maximum):
    return max(1, min(maximum, int(os.getenv("JUNFA_"+name, default))))


CAPACITY = limit("INFLIGHT", 96, 512)
SITE_CAP = limit("SITE_INFLIGHT", 6, 16)
DECODERS = threading.BoundedSemaphore(limit("DECODERS", 4, 32))
MODEL_SLOTS = limit("MODEL_INFLIGHT", 48, 256)
MODEL = threading.BoundedSemaphore(MODEL_SLOTS)
MODEL_GROUPS = weakref.WeakValueDictionary()
VLLM_SLOTS = min(MODEL_SLOTS, limit("VLLM_INFLIGHT", 12, 12))
VLLM = VllmPipeline(VLLM_SLOTS, limit("VLLM_PREFETCH", 12, 32))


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


def pipeline_for(model):
    # Dispatcher-owned registry. No plaintext credentials in group keys or metrics.
    keys = sorted(model.get_all_keys())
    digest = hashlib.sha256(json.dumps(keys).encode()).digest()
    ceiling = min(MODEL_SLOTS, max(1, model.max_concurrency * len(set(keys))))
    key = (model.base_url.rstrip("/"), model.model, digest, ceiling)
    group = MODEL_GROUPS.get(key)
    if group is None:
        group = MODEL_GROUPS[key] = ModelPipeline(ceiling, 8)
    return group


def make_spillover():
    owners = os.getenv("JUNFA_SPILL_OWNERS", "").strip()
    if not owners:
        return None
    from urllib.parse import urlsplit
    url = os.environ["JUNFA_SPILL_BASE"]
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not os.environ["JUNFA_SPILL_KEY"].strip()
            or not os.environ["JUNFA_SPILL_MODEL"].strip()):
        raise ValueError("云端分流需要独立的 HTTPS 接口")
    qpm = limit("SPILL_QPM", 4, 60)
    cfg = AIProviderConfig(type="openai", api_key=os.environ["JUNFA_SPILL_KEY"], base_url=url,
                           model=os.environ["JUNFA_SPILL_MODEL"], max_concurrency=2,
                           qpm_limit=qpm, max_retries=0, request_timeout_sec=20)
    provider = get_ai_provider(cfg)
    provider.fleet_limit = SiteLimit(MODEL, 2, ZhipuRateLimitError, expired_error=ZhipuTimeoutError)
    provider.fleet_limit.pipeline = ModelPipeline(2, 1)
    return Spillover(provider, {int(i) for i in owners.split(",")}, qpm)


SPILL = None
COMPACT = os.getenv("JUNFA_VLLM_COMPACT", "1") == "1"


class FleetInspector(Inspector):
    def _analyze_scenes(self, point_id, image_path, codes, rules, tagged):
        provider = self._ai
        policy = self.frame_policy
        pipeline = getattr(provider.fleet_limit, "pipeline", None)
        if not pipeline:
            return super()._analyze_scenes(point_id, image_path, codes, rules, tagged, provider=provider)
        data, sample, match = policy.prepare(point_id, self._read_image_bytes(image_path), codes)
        report = getattr(observation, "report", None)
        if report is not None:
            report.frame_sample = sample
        if match and self._hub is not None:
            key = getattr(report, "event_key", None)
            try:
                match = bool(key) and not self._hub.list_open(key)
            except Exception:
                log.warning("未能核实点位未闭环事件，继续分析 %s", point_id)
                match = False
        if policy.mode == "skip":
            reason = sample.decision if sample else "画质或解码"
            if not match and reason == "未变":
                reason = "事件未闭环或状态未知"
            with COMPARE_LOCK:
                COMPARE_COUNTS[reason] += 1
        if match:
            with pipeline.condition:
                pipeline.would_skip += 1
                if policy.mode == "skip":
                    policy.remember(point_id, sample)
                    pipeline.unchanged += 1
                    raise UnchangedFrame()
        if pipeline.vllm and SPILL and routine(codes) and observation.report.deadline > time.time() + 20:
            remote = SPILL.select(self.owner, VLLM)
            if remote:
                provider = remote
                with pipeline.condition:
                    pipeline.cloud += 1
                log.info("巡检云端分流 owner=%s point=%s", self.owner, point_id)
        result = super()._analyze_scenes(point_id, image_path, codes, rules, tagged,
                                         provider=provider, image=data, compact=COMPACT)
        if result.status == AI_NORMAL:
            policy.normal(point_id, sample)
        elif match:
            with pipeline.condition:
                pipeline.shadow_hits += 1
        return result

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
                self.inspector.owner = self.owner
            # Never compare across a configuration change.
            try:
                edge = int(os.getenv("JUNFA_FLEET_EDGE", os.getenv("JUNFA_VLLM_EDGE", "1280")))
            except ValueError:
                edge = 0
            change = "skip" if os.getenv("JUNFA_FLEET_CHANGE", "skip") == "skip" else "off"
            self.inspector.frame_policy = FramePolicy(change,
                                                      edge if 960 <= edge <= 4096 else 0)
            if provider:
                self.limit = SiteLimit(MODEL, SITE_CAP, ZhipuRateLimitError, expired_error=ZhipuTimeoutError)
                vllm = model.base_url == "http://127.0.0.1:18139/v1"
                provider.direct_ollama = vllm or model.base_url == "http://127.0.0.1:11434"
                if provider.direct_ollama:
                    log.info("地块 %s 巡检本机直连 %s %s", self.name, "vLLM" if vllm else "Ollama", model.model)
                self.limit.route = "vllm" if vllm else "ollama" if provider.direct_ollama else "cloud"
                self.limit.pipeline = VLLM if vllm else pipeline_for(model)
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
    global SPILL
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        SPILL = make_spillover()
    except Exception as exc:
        log.error("云端分流配置无效，继续本地巡检 %s", type(exc).__name__)
    import fcntl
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
    log.info("全盘画面变化检测 %s V4.1", os.getenv("JUNFA_FLEET_CHANGE", "skip"))
    snapshot = 0
    previous_snapshot = None
    check = last = report = turn = 0
    ready = ROOT/"ready"
    try:
        with futures.ThreadPoolExecutor(8) as control, Stages(CAPACITY, MODEL_SLOTS, VLLM_SLOTS) as pool:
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
                        if hasattr(stats, "pipeline"):
                            stats.pipeline.pending -= 1
                        if task.exception() or not stats.screenshot_success:
                            site.inspector.frame_policy.discard(key)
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
                        if site.limit and site.limit.pipeline and not site.limit.pipeline.available(now):
                            continue
                        point=site.take(now)
                        if point:
                            stats = InspectionReport()
                            if site.limit.pipeline:
                                stats.pipeline = site.limit.pipeline
                                stats.pipeline.pending += 1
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
                    with COMPARE_LOCK:
                        reasons = dict(COMPARE_COUNTS)
                        COMPARE_COUNTS.clear()
                    if reasons:
                        log.info("画面比对本周期 %s V4.1", reasons)
                    log.info("vLLM 巡检调度 %s", VLLM.snapshot())
                    previous_snapshot = publish(ROOT, sites, enabled, started, now, FIELDS, previous_snapshot)
                    snapshot = now + 60
                STOP.wait(.2)
    finally:
        ready.unlink(missing_ok=True)
        for site in sites.values():
            site.close()


if __name__=="__main__":
    main()
