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
        gate.pipeline = group
    group.pending = 17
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
    from app.fleet_control import ModelPipeline
    now = [0]
    group = ModelPipeline(12, 12, clock=lambda: now[0])
    for i in range(12):
        assert group.capacity == 12
        group.release(group.acquire(lambda: 1), timeout=i < 3, success=i >= 3)
    assert group.capacity == 9 and group.extra == 5
    for target in (10, 11, 12, 12):
        now[0] += 30
        for _ in range(12):
            group.release(group.acquire(lambda: 1), success=True)
        assert group.capacity == target


def test_review_priority_without_starvation():
    group = VllmPipeline(1, 1)
    holder = group.acquire(lambda: 5)
    order = []

    def worker(i):
        token = group.acquire(lambda: 5, review=i > 0)
        order.append(i)
        group.release(token)

    with ThreadPoolExecutor(4) as pool:
        try:
            for i in range(4):
                pool.submit(worker, i)
                end = time.monotonic()+2
                while group.waiting < i+1 and time.monotonic() < end:
                    time.sleep(.005)
                assert group.waiting == i+1
        finally:
            group.release(holder)
    assert order == [1, 2, 0, 3]


def image(change=False):
    im = Image.new("RGB", (1280, 720), "gray")
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, 500, 600), fill="white")
    if change:
        draw.rectangle((710, 120, 742, 155), fill="black")
    buf = BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


def test_frame_comparison_consumes_baseline_until_replaced():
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
    assert policy.prepare("a", raw, codes)[2]


@pytest.mark.parametrize("extra", ["20260624002-FIRE", "20260624002-FLOOD", "custom", "20260624002"])
def test_non_routine_keeps_original_even_in_mixed_task(extra):
    raw = image()
    policy = FramePolicy("skip", 960)
    codes = ["20260624003", extra]
    original, sample, match = policy.prepare("a", raw, codes)
    assert original == raw and sample and not match
    policy.normal("a", sample)
    assert policy.prepare("a", raw, codes)[2]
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


def test_all_codes_and_switch_off():
    policy = FramePolicy("skip")
    raw = image()
    codes = ["fire"]
    _, sample, match = policy.prepare("a", raw, codes)
    assert not match and sample
    policy.normal("a", sample)
    assert not policy.prepare("a", raw, ["water"])[2]
    policy.normal("a", sample)
    assert policy.prepare("a", raw, codes)[2]
    policy.normal("a", sample)
    policy.mode = "off"
    assert policy.prepare("a", raw, codes) == (raw, None, False)


def test_blank_invalid_and_changed_colour_must_go_to_ai():
    policy = FramePolicy("skip")
    buf = BytesIO()
    Image.new("RGB", (320,192), "gray").save(buf, "JPEG")
    for raw in (buf.getvalue(), b"bad"):
        _, sample, _ = policy.prepare("id", raw, ["custom"])
        policy.normal("id", sample)
        assert not policy.prepare("id", raw, ["custom"])[2]

    for colour in ((255, 0, 0), (0, 130, 0)):
        im = Image.open(BytesIO(image()))
        ImageDraw.Draw(im).rectangle((300, 300, 600, 600), fill=colour)
        buf = BytesIO()
        im.save(buf, "PNG")
        _, sample, matched = policy.prepare("id", buf.getvalue(), ["custom"])
        assert sample and not matched
        policy.normal("id", sample)
    policy.discard("id")
    assert not policy.prepare("id", buf.getvalue(), ["custom"])[2]


def test_consecutive_skips_compare_previous_and_detect_cumulative_drift():
    policy = FramePolicy("skip")
    def sample(offset):
        im = Image.new("RGB", (320,192), (60+offset,)*3)
        ImageDraw.Draw(im).rectangle((0,0,159,191), fill=(180+offset,)*3)
        buf = BytesIO()
        im.save(buf, "PNG")
        return policy.prepare("p", buf.getvalue(), ["water"])[1:]
    first, match = sample(0)
    assert not match
    policy.normal("p", first)
    prev, match = sample(10)
    assert match
    policy.remember("p", prev)
    current, match = sample(20)
    assert not match and current.decision == "累积变化"


@pytest.mark.parametrize("color", [(255, 60, 60), (25, 25, 25)])
def test_small_object_after_unlimited_skips(color):
    now = [0]
    policy = FramePolicy("skip", clock=lambda: now[0])
    def frame(obj):
        im = Image.new("RGB", (1280,720), (120,)*3)
        draw = ImageDraw.Draw(im)
        draw.rectangle((0,0,400,600), fill="white")
        if obj:
            draw.rectangle((653,513,662,522), fill=color)
        buf = BytesIO()
        im.save(buf, "JPEG", quality=90)
        return policy.prepare("p", buf.getvalue(), ["fire","flood"])[1:]
    sample, match = frame(False)
    policy.normal("p",sample)
    for i in range(5):
        now[0] += 86400
        sample, match = frame(False)
        assert match and len(sample.past) <= 2
        policy.remember("p",sample)
    sample, match = frame(True)
    assert not match and sample.decision.startswith("细小")


def test_comparison_exception_analyzes_and_consumes_old_baseline(monkeypatch):
    policy = FramePolicy("skip")
    raw = image()
    policy.normal("p",policy.prepare("p",raw,["x"])[1])
    monkeypatch.setattr("app.frame_change.compare",lambda *a: 1/0)
    data, sample, match = policy.prepare("p",raw,["x"])
    assert data == raw and not match and sample.decision == "比对异常"
    assert policy.prepare("p",raw,["x"])[1].decision == "无基准"
