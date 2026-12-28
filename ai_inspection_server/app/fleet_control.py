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
                    if stage == "capture_queue" and hasattr(stats, "pipeline"):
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


class LocalRecovery:
    """One dispatcher-owned recovery window for sites sharing a local inference service."""
    def __init__(self, ceiling=None):
        self.active = 0
        self.retry_at = 0
        self.delay = 0
        self.ceiling = self.capacity = ceiling
        self.successes = 0

    def available(self, now):
        if self.delay:
            return not self.active and now >= self.retry_at
        return self.capacity is None or self.active < self.capacity

    def start(self, report):
        report.local_probe = bool(self.delay)
        self.active += 1

    def finish(self, report, now):
        self.active -= 1
        if getattr(report, "model_timeout", False):
            # Concurrent failures in the same batch must not multiply the delay.
            if not self.delay or report.local_probe:
                self.delay = min(120, self.delay * 2 or 10)
                self.retry_at = now + self.delay
        elif report.local_probe and report.requests:
            if getattr(report, "model_replied", False):
                self.delay = self.retry_at = 0
                self.capacity = 2
                self.successes = 0
            else:
                self.retry_at = now + self.delay
        elif self.capacity and not self.delay and getattr(report, "model_replied", False):
            # Increase only after a full batch succeeds at the current ceiling.
            if self.active + 1 >= self.capacity:
                self.successes += 1
                if self.successes >= self.capacity:
                    if not self.ceiling or self.capacity < self.ceiling:
                        self.capacity += 1
                    self.successes = 0


class VllmPipeline:
    """Bound prefetched frames separately from HTTP requests across all sites."""
    def __init__(self, ceiling, prefetch):
        self.ceiling = self.capacity = ceiling
        self.prefetch = prefetch
        self.pending = self.running = self.waiting = self.peak = self.queue_expired = 0
        self.condition = Condition()
        self.failures = self.successes = self.timeouts = 0
        self.retry_at = 0
        self.generation = 0
        self.cloud = self.unchanged = self.would_skip = self.shadow_hits = 0

    def available(self, now):
        with self.condition:
            return now >= self.retry_at and self.pending < self.capacity + self.prefetch

    def saturated(self):
        with self.condition:
            return self.running >= self.capacity

    def acquire(self, budget):
        with self.condition:
            self.waiting += 1
            try:
                while True:
                    left = budget()
                    if left <= 0 or time.time() < self.retry_at:
                        self.queue_expired += 1
                        return None
                    if self.running < self.capacity:
                        self.running += 1
                        self.peak = max(self.peak, self.running)
                        return self.generation
                    self.condition.wait(left)
            finally:
                self.waiting -= 1

    def release(self, generation, timeout=False, success=False):
        with self.condition:
            self.running -= 1
            self.timeouts += int(timeout)
            if generation == self.generation:
                if timeout:
                    self.failures += 1
                    self.successes = 0
                    if self.failures >= 3:
                        # Outstanding requests of this batch cannot cut capacity again.
                        self.generation += 1
                        self.failures = 0
                        if self.capacity == 1:
                            self.retry_at = time.time() + 10
                        self.capacity = max(1, self.capacity // 2)
                elif success:
                    self.failures = 0
                    self.successes += 1
                    if self.successes >= 2 * self.capacity:
                        self.capacity = min(self.ceiling, self.capacity + 1)
                        self.successes = 0
            self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return dict(pending=self.pending, running=self.running, waiting=self.waiting,
                        peak=self.peak, queue_expired=self.queue_expired,
                        capacity=self.capacity, ceiling=self.ceiling, timeouts=self.timeouts,
                        cloud=self.cloud, unchanged=self.unchanged, would_skip=self.would_skip,
                        shadow_hits=self.shadow_hits)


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
        self.recovery = None
        self.pipeline = None

    def budget(self, seconds):
        report = getattr(observation, "report", None)
        if self.recovery and report is not None:
            report.model_until = time.monotonic() + seconds

    def remaining(self, seconds):
        report = getattr(observation, "report", None)
        if not self.recovery or report is None:
            return seconds
        return max(0, min(seconds, report.deadline - self.clock(),
                          getattr(report, "model_until", float("inf")) - time.monotonic()))

    def __enter__(self):
        report = getattr(observation, "report", None)
        if report is not None:
            if self.pipeline:
                ticket = self.pipeline.acquire(lambda: self.remaining(report.deadline - self.clock()))
                if ticket is None:
                    report.expired = True
                    raise self.expired_error("本地推理排队已过期")
                report.ticket = ticket
            remaining = self.remaining(report.deadline - self.clock())
            if remaining <= 0 or not self.semaphore.acquire(timeout=remaining):
                if self.pipeline:
                    self.pipeline.release(ticket)
                report.expired = True
                raise self.expired_error("巡检画面已过期，跳过模型请求")
            cooling = (self.recovery and not self.pipeline and self.recovery.delay
                       and not getattr(report, "local_probe", False))
            if self.recovery and (self.remaining(1) <= 0 or cooling):
                self.semaphore.release()
                if self.pipeline:
                    self.pipeline.release(ticket)
                report.expired = True
                raise self.expired_error("本地模型冷却或本轮已过期，未发起请求")
            now = time.monotonic()
            report.wait_ms += round((now-report.model_ready)*1000) if not report.requests else 0
            report.sent = now
            report.requests += 1
        else:
            self.semaphore.acquire()
        return self

    def __exit__(self, kind, error, trace):
        self.semaphore.release()
        report = getattr(observation, "report", None)
        if report is not None:
            if self.pipeline:
                self.pipeline.release(report.ticket, isinstance(error, self.expired_error), error is None)
            elif self.recovery:
                if isinstance(error, self.expired_error):
                    report.model_timeout = True
                report.model_replied = error is None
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
                    local_vllm=self.pipeline is not None,
                    expired=sum(row[-1] for row in self.samples), timing=timing)
