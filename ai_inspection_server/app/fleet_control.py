"""Fleet-only scheduling. Queue ownership stays on the dispatcher thread."""
from collections import deque
from heapq import heapify, heappop, heappush
from threading import Condition, Lock, local
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
import time
from math import ceil


def site_capacity(schedule, maximum):
    # Budget 15 seconds per inspection including headroom, bounded by operator limits.
    return min(maximum, max(2, ceil(round(sum(15 / v[1] for v in schedule.values()), 8))))


class DueQueue:
    """Alternate overdue recovery and regular work, oldest first in each lane."""
    def __init__(self, schedule, busy, priority=()):
        self.lanes = ([], [])
        self.turn = 1
        for key, value in schedule.items():
            if key not in busy:
                self.lanes[int(key in priority)].append((value[0], key))
        for lane in self.lanes:
            heapify(lane)

    def pop(self, now):
        regular, recovery = self.lanes
        # Under sustained overload, serve the oldest deadline across both lanes.
        if regular and recovery and min(regular[0][0], recovery[0][0]) <= now - 30:
            self.turn = int(recovery[0][0] < regular[0][0])
        for index in (self.turn, 1-self.turn):
            lane = self.lanes[index]
            if lane and lane[0][0] <= now:
                self.turn = 1-index
                return heappop(lane)[1]
        return None

    def complete(self, key, schedule, priority=False):
        if key in schedule:
            heappush(self.lanes[int(priority)], (schedule[key][0], key))


observation = local()


class Stages(ExitStack):
    """A single admission token follows each camera until its last stage finishes."""
    def __init__(self, capacity, model_slots, local_slots=12):
        super().__init__()
        # ExitStack drains upstream workers before closing downstream pools.
        self.writer = self.enter_context(ThreadPoolExecutor(min(8, capacity)))
        self.analysis = self.enter_context(ThreadPoolExecutor(min(capacity, model_slots + 8)))
        self.local_analysis = self.enter_context(ThreadPoolExecutor(min(capacity, local_slots + 4)))
        self.capture = self.enter_context(ThreadPoolExecutor(min(capacity, 64)))

    def submit(self, inspector, point, rules, stats):
        done = Future()
        stats.wait_ms = stats.response_ms = stats.requests = 0
        stats.expired = False

        def run(fn, queued, stage):
            observation.report = stats
            try:
                setattr(stats, stage, round((time.monotonic()-queued)*1000))
                following = fn()
                if callable(following):
                    pool, name = ((self.analysis, "analysis_queue") if stage == "capture_queue"
                                  else (self.writer, "write_queue"))
                    if stage == "capture_queue" and getattr(getattr(stats, "pipeline", None), "vllm", False):
                        pool = self.local_analysis
                    pool.submit(run, following, time.monotonic(), name)
                else:
                    stats.finished = time.time()
                    done.set_result(None)
            except BaseException as exc:
                done.set_exception(exc)
            finally:
                del observation.report

        self.capture.submit(run, lambda: inspector.inspect(point, rules, stats),
                            time.monotonic(), "capture_queue")
        return done


class ModelPipeline:
    """Shared only within one route. Pending frames are owned by the dispatcher."""
    def __init__(self, ceiling, prefetch, *, vllm=False, clock=time.monotonic):
        self.ceiling = self.capacity = ceiling
        self.prefetch = prefetch
        self.vllm = vllm
        self.clock = clock
        self.pending = self.running = self.waiting = self.peak = self.queue_expired = 0
        self.condition = Condition()
        self.queues = (deque(), deque())
        self.review_streak = 0
        self.samples = deque(maxlen=256)
        self.next_adjust = self.retry_at = 0
        self.generation = 0
        self.timeouts = self.rate_limits = self.sent = 0
        self.reviews = self.review_timeouts = self.review_expired = 0
        self.cloud = self.unchanged = self.would_skip = self.shadow_hits = 0

    @property
    def extra(self):
        return min(self.prefetch, ceil(self.capacity / 2))

    def available(self, now):
        with self.condition:
            return (self.clock() >= self.retry_at and self.pending < self.capacity + self.extra
                    and self.waiting < self.extra)

    def saturated(self):
        with self.condition:
            return self.running >= self.capacity

    def expired(self, review):
        with self.condition:
            self.queue_expired += 1
            self.review_expired += int(review)

    def acquire(self, budget, review=False):
        with self.condition:
            queue = self.queues[int(review)]
            token = object()
            queue.append(token)
            self.waiting += 1
            try:
                while True:
                    left = budget()
                    if left <= 0:
                        self.expired(review)
                        return None
                    pause = self.retry_at - self.clock()
                    normal, checks = self.queues
                    priority = checks if checks and (not normal or self.review_streak < 2) else normal
                    if pause <= 0 and self.running < self.capacity and priority[0] is token:
                        self.review_streak = self.review_streak + 1 if review else 0
                        self.running += 1
                        self.peak = max(self.peak, self.running)
                        return self.generation
                    self.condition.wait(min(left, pause) if pause > 0 else left)
            finally:
                queue.remove(token)
                self.waiting -= 1
                self.condition.notify_all()

    def release(self, generation, timeout=False, success=False, limited=False, review=False):
        with self.condition:
            self.running -= 1
            self.timeouts += int(timeout)
            self.rate_limits += int(limited)
            self.review_timeouts += int(timeout and review)
            if generation == self.generation and (timeout or limited or success):
                now = self.clock()
                self.samples.append((now, timeout or limited, limited))
                while self.samples and self.samples[0][0] <= now - 60:
                    self.samples.popleft()
                n = len(self.samples)
                failed = sum(row[1] for row in self.samples)
                throttled = sum(row[2] for row in self.samples)
                # Stop repeated 429s quickly. One slow image must not pause other sites.
                if throttled >= 3 and throttled * 2 >= n:
                    self.retry_at = now + 10
                    self.adjust(max(1, self.capacity // 2), now)
                elif now >= self.next_adjust:
                    if n >= 12 and failed / n >= .20:
                        if self.capacity == 1:
                            self.retry_at = now + 10
                        self.adjust(max(1, self.capacity - ceil(self.capacity / 4)), now)
                    elif n >= 12 and failed / n <= .05 and self.capacity < self.ceiling:
                        self.adjust(self.capacity + 1, now)
            self.condition.notify_all()

    def adjust(self, capacity, now):
        self.capacity = capacity
        self.next_adjust = now + 30
        self.generation += 1
        self.samples.clear()

    def snapshot(self):
        with self.condition:
            return dict(pending=self.pending, running=self.running, waiting=self.waiting,
                        peak=self.peak, queue_expired=self.queue_expired, prefetch=self.extra,
                        capacity=self.capacity, ceiling=self.ceiling, timeouts=self.timeouts,
                        rate_limits=self.rate_limits, sent=self.sent, reviews=self.reviews,
                        review_timeouts=self.review_timeouts, review_expired=self.review_expired,
                        cloud=self.cloud, unchanged=self.unchanged, would_skip=self.would_skip,
                        shadow_hits=self.shadow_hits)


class VllmPipeline(ModelPipeline):
    def __init__(self, ceiling, prefetch):
        super().__init__(ceiling, prefetch, vllm=True)


class SiteLimit:
    """Count provider rejections without suspending unrelated camera work."""
    def __init__(self, semaphore, maximum, limit_error, clock=time.time, expired_error=TimeoutError):
        self.semaphore = semaphore
        self.maximum = maximum
        self.limit_error = limit_error
        self.expired_error = expired_error
        self.clock = clock
        self.lock = Lock()
        self.hits = deque()
        self.samples = deque()
        self.pipeline = None
        self.route = "cloud"
        self.queue_seconds = 30

    def budget(self, seconds, review=False):
        report = getattr(observation, "report", None)
        if report is not None:
            report.review = review
            # A review gets a fresh queue window, never a new patrol deadline.
            origin = time.monotonic() if review else getattr(report, "model_ready", time.monotonic())
            report.model_until = origin + min(self.queue_seconds, seconds)
            report.request_seconds = seconds

    def remaining(self, seconds):
        report = getattr(observation, "report", None)
        if report is None:
            return seconds
        return max(0, min(seconds, report.deadline - self.clock(),
                          getattr(report, "model_until", float("inf")) - time.monotonic()))

    def expire(self, counted=False):
        report = observation.report
        report.expired = True
        if self.pipeline and not counted:
            self.pipeline.expired(getattr(report, "review", False))
        exc = self.expired_error("推理排队已过期，未发起请求")
        exc.queue_expired = True
        raise exc

    def __enter__(self):
        report = getattr(observation, "report", None)
        if report is None:
            self.semaphore.acquire()
            return self
        review = getattr(report, "review", False)
        if self.pipeline:
            ticket = self.pipeline.acquire(lambda: self.remaining(float("inf")), review)
            if ticket is None:
                self.expire(counted=True)
            report.ticket = ticket
        remaining = self.remaining(float("inf"))
        acquired = remaining > 0 and self.semaphore.acquire(timeout=remaining)
        if not acquired or self.remaining(1) <= 0:
            if acquired:
                self.semaphore.release()
            if self.pipeline:
                self.pipeline.release(ticket)
            self.expire()
        now = time.monotonic()
        report.model_until = now + getattr(report, "request_seconds", float("inf"))
        report.wait_ms += round((now-report.model_ready)*1000) if not report.requests else 0
        report.sent = now
        report.requests += 1
        if self.pipeline:
            with self.pipeline.condition:
                self.pipeline.sent += 1
                self.pipeline.reviews += int(review)
        return self

    def __exit__(self, kind, error, trace):
        self.semaphore.release()
        report = getattr(observation, "report", None)
        if report is not None:
            if self.pipeline:
                self.pipeline.release(report.ticket, timeout=isinstance(error, self.expired_error),
                                      success=error is None, limited=isinstance(error, self.limit_error),
                                      review=getattr(report, "review", False))
            report.response_ms += round((time.monotonic()-report.sent)*1000)
        if isinstance(error, self.limit_error):
            with self.lock:
                self.hits.append(self.clock())

    def resize(self, maximum):
        self.maximum = maximum

    def available(self, now, active):
        return active < self.maximum

    def record(self, stats):
        if stats.normal_skipped:
            return
        end = getattr(stats, "finished", self.clock())
        self.samples.append((end, stats.dispatch_ms, stats.capture_queue, getattr(stats, "frame_ms", None),
                             stats.wait_ms if stats.requests else None,
                             stats.response_ms if stats.requests else None,
                             getattr(stats, "write_queue", None),
                             max(0, round((end-stats.planned)*1000)), stats.expired))

    def snapshot(self, now):
        with self.lock:
            while self.hits and self.hits[0] <= now - 3600:
                self.hits.popleft()
            limits = len(self.hits)
        while self.samples and self.samples[0][0] <= now - 3600:
            self.samples.popleft()
        timing = {}
        for i, key in enumerate(("dispatch","capture","frame","model","response","write","total"), 1):
            values = sorted(row[i] for row in self.samples if row[i] is not None)
            if values:
                timing[key] = values[ceil(.95*len(values))-1]
        return dict(limits=limits, capacity=self.maximum, maximum=self.maximum,
                    local_vllm=bool(self.pipeline and self.pipeline.vllm), route=self.route,
                    model_stats=self.pipeline.snapshot() if self.pipeline else {},
                    expired=sum(row[-1] for row in self.samples), timing=timing)
