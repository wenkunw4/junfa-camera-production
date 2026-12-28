from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import BoundedSemaphore, Barrier, Event
from types import SimpleNamespace
import time

import pytest
from PIL import Image, ImageDraw

from app.fleet_control import SiteLimit, VllmPipeline, observation
from app.vision_policy import FramePolicy, Spillover


def test_twelve_actual_requests_shared_across_sites():
    group = VllmPipeline(12, 12)
    sem = BoundedSemaphore(48)
    gates = [SiteLimit(sem, 6, ValueError) for _ in range(4)]
    for gate in gates:
        gate.pipeline = gate.recovery = group
    group.pending = 23
    assert group.available(time.time())
    group.pending += 1
    assert not group.available(time.time()) and group.running == 0
    ready = Barrier(13, timeout=5)
    finish = Event()

    def run(i):
        gate = gates[i % 4]
        observation.report = SimpleNamespace(deadline=time.time()+10, requests=0,
                                             model_ready=time.monotonic(), wait_ms=0, response_ms=0)
        try:
            gate.budget(0.05 if i == 12 else 10)
            with gate:
                assert i != 12
                ready.wait()
                assert finish.wait(5)
        finally:
            del observation.report

    with ThreadPoolExecutor(13) as pool:
        jobs = [pool.submit(run, i) for i in range(12)]
        ready.wait()
        try:
            assert group.running == 12 and group.saturated()
            with pytest.raises(TimeoutError):
                pool.submit(run, 12).result(2)
            assert group.waiting == group.timeouts == 0
            assert group.peak == 12 and group.queue_expired == 1
        finally:
            finish.set()
        for job in jobs:
            job.result()
    assert group.running == 0
    assert all(sem.acquire(False) for _ in range(48))


def test_adaptive_batch_and_recovery():
    group = VllmPipeline(12, 12)
    tickets = [group.acquire(lambda: 1) for _ in range(12)]
    group.release(tickets.pop(), timeout=True)
    assert group.capacity == 12 and group.available(time.time())
    for ticket in tickets:
        group.release(ticket, timeout=True)
    assert group.capacity == 6 and group.running == 0
    for _ in range(12):
        group.release(group.acquire(lambda: 1), success=True)
    assert group.capacity == 7
    for _ in range(500):
        group.release(group.acquire(lambda: 1), success=True)
    assert group.capacity == 12


def image(change=False):
    im = Image.new("RGB", (1280, 720), "gray")
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, 500, 600), fill="white")
    if change:
        draw.rectangle((710, 120, 742, 155), fill="black")
    buf = BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


def test_normal_baseline_expires_and_cannot_skip_twice():
    policy = FramePolicy("skip", 960, lambda: now[0])
    now = [0]
    raw = image()
    codes = ["20260624003"]
    reduced, sample, match = policy.prepare("a", raw, codes)
    assert Image.open(BytesIO(reduced)).size == (960, 540)
    assert not match
    policy.normal("a", sample)
    assert not policy.prepare("b", raw, codes)[2]
    now[0] = 600
    assert policy.prepare("a", raw, codes)[2]
    assert not policy.prepare("a", raw, codes)[2]
    policy.normal("a", sample)
    assert not policy.prepare("a", image(True), codes)[2]
    policy.normal("a", sample)
    now[0] = 1200
    assert not policy.prepare("a", raw, codes)[2]


@pytest.mark.parametrize("extra", ["20260624002-FIRE", "20260624002-FLOOD", "custom", "20260624002"])
def test_non_routine_keeps_original_even_in_mixed_task(extra):
    raw = image()
    policy = FramePolicy("skip", 960)
    assert policy.prepare("a", raw, ["20260624003", extra]) == (raw, None, False)
    assert FramePolicy().prepare("a", raw, ["20260624003"]) == (raw, None, False)


def test_spill_requires_allowlist_capacity_and_rate():
    group = VllmPipeline(1, 1)
    spill = Spillover("remote", {1}, 3, lambda: 10)
    assert spill.select(1, group) is None
    ticket = group.acquire(lambda: 1)
    assert spill.select(2, group) is None
    assert spill.select(1, group) == "remote"
    assert spill.select(1, group) is None
    group.release(ticket)
