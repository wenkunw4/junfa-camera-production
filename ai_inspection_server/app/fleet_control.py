"""Fleet-only scheduling. Queue ownership stays on the dispatcher thread."""
from collections import deque
from heapq import heapify, heappop, heappush
from threading import Lock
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


class SiteLimit:
    """Preserve the shared model semaphore; slow future dispatch only on provider limits."""
    def __init__(self, semaphore, maximum, limit_error, clock=time.time):
        self.semaphore = semaphore
        self.maximum = self.capacity = maximum
        self.limit_error = limit_error
        self.clock = clock
        self.lock = Lock()
        self.until = self.penalty = self.successes = 0
        self.hits = deque()

    def __enter__(self):
        self.semaphore.acquire()
        return self

    def __exit__(self, kind, error, trace):
        self.semaphore.release()
        with self.lock:
            now = self.clock()
            if isinstance(error, self.limit_error):
                self.hits.append(now)
                self.successes = 0
                # Concurrent responses from one burst count as a single reduction.
                if now >= self.until:
                    self.capacity = max(1, self.capacity // 2)
                    self.penalty = min(30, self.penalty * 2 or 2)
                    self.until = now + self.penalty
            elif error is None and now >= self.until:
                self.penalty = 0
                if self.capacity < self.maximum:
                    self.successes += 1
                    if self.successes >= 8:
                        self.capacity += 1
                        self.successes = 0

    def resize(self, maximum):
        with self.lock:
            self.capacity = maximum if self.capacity == self.maximum else min(self.capacity, maximum)
            self.maximum = maximum

    def available(self, now, active):
        with self.lock:
            return now >= self.until and active < self.capacity

    def snapshot(self, now):
        with self.lock:
            while self.hits and self.hits[0] <= now - 3600:
                self.hits.popleft()
            return dict(limits=len(self.hits), capacity=self.capacity,
                        maximum=self.maximum, cooldown=max(0, round(self.until-now)))
