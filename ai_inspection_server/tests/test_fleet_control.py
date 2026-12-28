from threading import BoundedSemaphore
import pytest
from app.fleet_control import DueQueue, SiteLimit


class RateError(Exception):
    pass


def test_queue_refresh_and_removal():
    schedule = {"late": [12], "first": [2], "busy": [1]}
    q = DueQueue(schedule, {"busy"})
    assert q.pop(1) is None
    assert q.pop(2) == "first"
    assert q.pop(11) is None
    schedule = {"first": [30], "new": [15]}
    q = DueQueue(schedule, {"first", "busy"})
    q.complete("busy", schedule)
    q.complete("first", schedule)
    assert q.pop(20) == "new"
    assert q.pop(29) is None
    assert q.pop(30) == "first"
    assert q.pop(40) is None


def test_limit_does_not_block_following_requests():
    now = 100
    shared = BoundedSemaphore(1)
    a = SiteLimit(shared, 6, RateError, lambda: now)
    for _ in range(3):
        with pytest.raises(RateError), a:
            raise RateError()
        assert a.available(now, 5)
        assert not a.available(now, 6)
        assert shared.acquire(blocking=False)
        shared.release()
    with pytest.raises(TimeoutError), a:
        raise TimeoutError()
    assert a.snapshot(now)["limits"] == 3
    assert a.snapshot(now+3600)["limits"] == 0


def test_mixed_cadences_and_priority():
    from app.fleet_control import site_capacity
    schedule = {i:[0,600] for i in range(200)}
    assert site_capacity(schedule, 6) == 5
    assert site_capacity(schedule, 4) == 4
    q = DueQueue(schedule, set(), set(range(100,200)))
    assert [q.pop(0) for _ in range(4)] == [100,0,101,1]
    assert len({q.pop(0) for _ in range(196)}) == 196
    assert q.pop(0) is None


def test_200_points_persistent_limit_then_recovery():
    now = 0
    limit = SiteLimit(BoundedSemaphore(1), 5, RateError, lambda: now)
    schedule = {i:[i*3,600] for i in range(200)}
    q = DueQueue(schedule, set())
    seen = set()
    snapshots = []
    for now in range(9000):
        if now % 600 == 0:
            snapshots.append(len(seen))
        if not limit.available(now, 0):
            continue
        key = q.pop(now)
        if key is None:
            continue
        seen.add(key)
        due, freq = schedule[key]
        schedule[key][0] += (1+(now-due)//freq)*freq
        if now < 7200:
            with pytest.raises(RateError), limit:
                raise RateError()
        else:
            with limit:
                pass
        q.complete(key, schedule, now < 7200)
    assert snapshots[1] == snapshots[2] == 200
    assert snapshots[12] == 200
    assert limit.maximum == 5
    assert min(v[0] for v in schedule.values()) >= 9000

def test_expired_image_does_not_consume_model_slot():
    from app.fleet_control import observation
    from types import SimpleNamespace
    gate = SiteLimit(BoundedSemaphore(1), 1, RateError, lambda: 99)
    observation.report = SimpleNamespace(deadline=98)
    try:
        with pytest.raises(TimeoutError), gate:
            pytest.fail("expired image sent")
        assert observation.report.expired
        assert gate.snapshot(100)["limits"] == 0
    finally:
        del observation.report


def test_stages_release_upstream_threads():
    from app.fleet_control import Stages
    from types import SimpleNamespace
    from threading import Event
    release, pending = Event(), Event()
    def write():
        pending.set()
        assert release.wait(3)
    def inspect(point, rules, stats):
        return (lambda: write) if point else None
    with Stages(1,1) as stages:
        worker = SimpleNamespace(inspect=inspect)
        first = stages.submit(worker, True, {}, SimpleNamespace())
        try:
            assert pending.wait(2)
            stages.submit(worker, False, {}, SimpleNamespace()).result(2)
        finally:
            release.set()
        first.result(2)


def test_rate_limit_isolation_and_reopening():
    from app.fleet_control import ModelPipeline
    now = [0]
    group = ModelPipeline(8, 4, clock=lambda: now[0])
    other = ModelPipeline(8, 4)
    old = group.acquire(lambda: 1)
    for _ in range(3):
        group.release(group.acquire(lambda: 1), limited=True)
    assert not group.available(0) and other.available(0)
    assert group.capacity == 4 and other.capacity == 8
    group.release(old, timeout=True)
    assert not group.samples
    now[0] += 10
    assert group.available(10)


def test_request_and_review_get_fresh_budgets_bounded_by_deadline():
    from types import SimpleNamespace
    from app.fleet_control import ModelPipeline, observation
    import time
    now = [10]
    sem = BoundedSemaphore(1)
    gate = SiteLimit(sem, 1, RateError, lambda: now[0])
    gate.pipeline = ModelPipeline(2, 1)
    report = observation.report = SimpleNamespace(deadline=50, wait_ms=0, requests=0,
                                                  model_ready=time.monotonic()-25, response_ms=0)
    try:
        gate.budget(30)
        assert 0 < gate.remaining(30) <= 5
        with gate:
            assert gate.remaining(30) > 29
        now[0] = 48
        report.model_until = 0
        gate.budget(30, review=True)
        with pytest.raises(TimeoutError), gate:
            assert gate.remaining(30) == 2
            raise TimeoutError()
        assert gate.pipeline.review_timeouts == 1
        now[0] = 51
        with pytest.raises(TimeoutError) as err, gate:
            pytest.fail("expired")
        assert err.value.queue_expired and gate.pipeline.review_expired == 1
        assert report.requests == 2 and sem.acquire(False)
    finally:
        del observation.report


def test_global_slot_expiry_releases_pipeline():
    import time
    from types import SimpleNamespace
    from app.fleet_control import ModelPipeline, observation
    sem = BoundedSemaphore(1)
    sem.acquire()
    gate = SiteLimit(sem, 1, RateError)
    gate.pipeline = ModelPipeline(2, 1)
    observation.report = SimpleNamespace(deadline=time.time()+10)
    try:
        gate.budget(.02)
        with pytest.raises(TimeoutError), gate:
            pytest.fail()
        assert gate.pipeline.running == gate.pipeline.sent == gate.pipeline.timeouts == 0
        assert gate.pipeline.queue_expired == 1
    finally:
        del observation.report


def test_report_separates_routes_and_excludes_moved_sites(monkeypatch, capsys):
    from pathlib import Path
    import sys
    import subprocess
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "deploy"))
    import vllm_report as report
    from app.fleet_control import VllmPipeline
    stats = VllmPipeline(12, 12).snapshot()
    before = {i: dict(route=r, points=[], model_stats=stats)
              for i, r in enumerate(("vllm", "vllm", "cloud", "ollama", "cloud"))}
    after = dict(before)
    after[4] = dict(before[4], route="vllm")
    snapshots = iter([(1, before), (1, after)])
    groups = []
    monkeypatch.setattr(sys, "argv", ["report", "--all"])
    monkeypatch.setattr(report, "snapshot", lambda all_routes: next(snapshots) if all_routes else None)
    monkeypatch.setattr(report, "business", lambda a, b, *_: groups.append((set(a), set(b))))
    monkeypatch.setattr(report.time, "sleep", lambda _: None)
    monkeypatch.setattr(report, "gpu", lambda: (99, 1000, 10, 30))
    monkeypatch.setattr(report.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, ""))
    monkeypatch.setattr(report.subprocess, "check_output", lambda *a, **k: "")
    report.main()
    assert groups == [({0, 1}, {0, 1}), ({3}, {3}), ({2}, {2})]
    assert capsys.readouterr().out.count("vLLM 快照间增量") == 1
