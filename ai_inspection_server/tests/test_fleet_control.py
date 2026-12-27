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


def test_shared_local_timeout_drains_and_probes_one_camera():
    from types import SimpleNamespace
    from app.fleet_control import LocalRecovery
    group = LocalRecovery()
    first, second = SimpleNamespace(requests=1, model_timeout=True), SimpleNamespace(requests=1)
    group.start(first)
    group.start(second)
    group.finish(first, 10)
    assert not group.available(21)  # still draining
    group.finish(second, 22)
    assert group.available(22)
    failed_capture = SimpleNamespace(requests=0)
    group.start(failed_capture)
    assert not group.available(23)
    group.finish(failed_capture, 24)
    assert group.available(24)
    group.start(first)
    group.finish(first, 25)
    assert not group.available(44)
    assert group.available(45)
    second.model_replied = True
    group.start(second)
    group.finish(second, 48)
    group.start(second)
    assert group.available(49)
    other = SimpleNamespace(requests=1, model_replied=True)
    group.start(other)
    assert not group.available(49)
    group.finish(second, 50)
    group.start(second)
    group.finish(other, 51)
    group.start(other)
    assert group.available(52)


def test_local_deadline_rechecked_after_slot_and_timeout_reported():
    from types import SimpleNamespace
    from app.fleet_control import LocalRecovery, observation
    now = [10]
    sem = BoundedSemaphore(1)
    gate = SiteLimit(sem, 1, RateError, lambda: now[0])
    gate.recovery = LocalRecovery()
    report = observation.report = SimpleNamespace(deadline=12, wait_ms=0, requests=0,
                                                  model_ready=0, response_ms=0)
    try:
        gate.budget(30)
        assert gate.remaining(30) == 2
        with pytest.raises(TimeoutError), gate:
            raise TimeoutError()
        assert report.model_timeout
        now[0] = 13
        with pytest.raises(TimeoutError), gate:
            pytest.fail("expired")
        assert report.requests == 1 and sem.acquire(False)
    finally:
        del observation.report


def test_shared_vllm_ceiling():
    from app.fleet_control import LocalRecovery
    from types import SimpleNamespace
    group = LocalRecovery(4)
    for i in range(20):
        batch = [SimpleNamespace(model_replied=True) for _ in range(4)]
        for r in batch:
            assert group.available(i)
            group.start(r)
        assert not group.available(i)
        for r in batch:
            group.finish(r, i)
    assert group.capacity == 4
