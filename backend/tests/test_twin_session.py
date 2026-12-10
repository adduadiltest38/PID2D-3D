"""Live twin sessions (manager, leases, idle stop, eviction, history) and the SSE event stream.
No threads unless a test starts one: the manager is ticked by hand with a fake clock."""
import asyncio
import json
import threading
import time
from functools import cache

import pytest

from app.twin.model import build_model
from app.twin.schema import Snapshot
from app.twin.session import (
    MAX_CATCHUP_S, STALE_LEASE_S, TooManyStreams, TwinCapacityError, TwinManager, UnknownTag, source_key,
)
from app.twin.sse import event_stream
from tests.twin_fixture import fixture_graph, fixture_scene


class FakeClock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


@cache
def model():
    return build_model(fixture_scene(), fixture_graph())


def manager(clock=None, **kw) -> TwinManager:
    kw.setdefault("tick_s", 0.5)
    return TwinManager(clock=clock or FakeClock(), **kw)


def start(m: TwinManager, job: str = "job-1", key: str = "k1"):
    return m.get_or_start(job, key, model)


def run_ticks(m: TwinManager, clock: FakeClock, n: int, dt: float = 0.5) -> None:
    for _ in range(n):
        clock.advance(dt)
        m.tick()


# --- sessions -------------------------------------------------------------------------

def test_new_session_starts_at_zero_with_a_frame_and_summary():
    s = start(manager())
    assert s.frame.seq == 0 and s.frame.t_s == 0.0
    snap = Snapshot.model_validate_json(s.frame.json)
    assert snap.t_s == 0.0 and snap.tags
    summary = s.summary
    assert summary.job_id == "job-1" and summary.seed == 0 and summary.tick_s == 0.5
    assert summary.vessels and summary.bindings and summary.scenarios
    assert set(summary.pipe_ids) == {k for k, v in snap.items.items() if v.flow_pct is not None}
    assert "Simulated" in summary.meta.disclaimer
    assert summary.limits_pct == {"HH": 90.0, "H": 80.0, "L": 20.0, "LL": 10.0}


def test_same_key_joins_the_session_and_a_new_key_replaces_it():
    m = manager()
    built = []

    def build():
        built.append(1)
        return model()

    a = m.get_or_start("job-1", "k1", build)
    assert m.get_or_start("job-1", "k1", build) is a and len(built) == 1
    b = m.get_or_start("job-1", "k2", build)
    assert b is not a and a.closed and a.close_reason == "replaced" and m.get("job-1") is b


def test_source_key_changes_with_either_input():
    assert source_key("s", "g") == source_key("s", "g")
    assert len({source_key("s", "g"), source_key("s2", "g"), source_key("s", "g2"), source_key("sg", "")}) == 4


def test_tick_advances_by_wall_time_and_publishes():
    clock = FakeClock()
    m = manager(clock)
    s = start(m)
    run_ticks(m, clock, 4)
    assert s.frame.seq == 4 and s.frame.t_s == pytest.approx(2.0)
    m.tick()  # no wall time passed: no step, no new frame
    assert s.frame.seq == 4
    lease = m.subscribe(s)
    clock.advance(25)  # a stalled ticker never replays the whole gap at once
    lease.touch()
    m.tick()
    assert s.frame.t_s == pytest.approx(2.0 + MAX_CATCHUP_S)


def test_history_is_a_capped_ring_and_series_are_sliced_and_strided():
    clock = FakeClock()
    m = manager(clock, history_s=30)
    s = start(m)
    run_ticks(m, clock, 200)
    assert len(s.history) == 60  # 30 s / 0.5 s
    key = s.keys[0]
    out = s.history_series([key], seconds=10)
    assert len(out.t_s) == len(out.series[key]) == 21 and out.t_s[-1] == s.history[-1][0]
    assert out.t_s[-1] - out.t_s[0] == pytest.approx(10.0)
    assert out.units[key] == s.summary.bindings[0].unit
    thin = s.history_series([key], seconds=30, max_points=7)
    assert len(thin.t_s) <= 7 and thin.t_s[-1] == s.history[-1][0]
    with pytest.raises(UnknownTag):
        s.history_series(["NOPE-1"], seconds=10)


# --- idle stop, eviction, leases ------------------------------------------------------

def test_idle_session_stops_after_the_timeout_and_a_viewer_keeps_it(caplog):
    clock = FakeClock()
    m = manager(clock, idle_stop_s=120)
    s = start(m)
    lease = m.subscribe(s)
    for _ in range(30):  # 300 s watched: the stream touches its lease
        clock.advance(10)
        lease.touch()
        m.tick()
    assert not s.closed
    lease.close()
    clock.advance(119)
    m.tick()
    assert not s.closed
    caplog.set_level("INFO", logger="app.twin.session")
    clock.advance(1)
    m.tick()
    assert s.closed and s.close_reason == "idle" and m.get("job-1") is None
    assert any(r.getMessage() == "twin session stopped" and r.reason == "idle" for r in caplog.records)


def test_stale_lease_is_reaped_so_a_lost_stream_never_pins_a_session():
    clock = FakeClock()
    m = manager(clock, idle_stop_s=120)
    s = start(m)
    m.subscribe(s)  # never touched again, never closed
    clock.advance(STALE_LEASE_S + 1)
    m.tick()
    assert not s.leases and s.idle_since == clock()
    clock.advance(120)
    m.tick()
    assert s.closed and s.close_reason == "idle"


def test_fourth_job_evicts_the_longest_idle_and_fails_when_all_are_watched():
    clock = FakeClock()
    m = manager(clock, max_sessions=3)
    a = start(m, "a")
    clock.advance(1)
    b = start(m, "b")
    clock.advance(1)
    c = start(m, "c")
    leases = [m.subscribe(b)]
    d = start(m, "d")  # a is idle the longest (b is watched)
    assert a.closed and a.close_reason == "evicted" and {s.job_id for s in m.sessions()} == {"b", "c", "d"}
    leases += [m.subscribe(c), m.subscribe(d)]
    with pytest.raises(TwinCapacityError):
        start(m, "e")
    leases[1].close()
    assert start(m, "e").job_id == "e" and c.closed and c.close_reason == "evicted"


def test_stream_cap_counts_open_leases_and_frees_on_close():
    m = manager(max_streams=2)
    s = start(m)
    first, _second = m.subscribe(s), m.subscribe(s)
    with pytest.raises(TooManyStreams):
        m.subscribe(s)
    first.close()
    first.close()  # idempotent
    assert m.subscribe(s) is not None


def test_reopen_after_stop_is_a_fresh_identical_run():
    clock = FakeClock()
    m = manager(clock, idle_stop_s=5)
    s = start(m)
    run_ticks(m, clock, 4)
    first = [Snapshot.model_validate_json(s.frame.json)]
    run_ticks(m, clock, 20)  # idle for 10 s -> stopped
    assert s.closed
    again = start(m)
    assert again is not s and again.frame.t_s == 0.0
    run_ticks(m, clock, 4)
    assert Snapshot.model_validate_json(again.frame.json) == first[0]


def test_failing_session_is_closed_with_an_error_id_and_others_keep_running(caplog):
    clock = FakeClock()
    m = manager(clock)
    bad, good = start(m, "bad"), start(m, "good")

    def boom(_dt):
        raise RuntimeError("engine exploded")

    bad.engine.advance = boom
    run_ticks(m, clock, 2)
    assert bad.closed and bad.close_reason == "error" and len(bad.error_id) == 32
    assert good.frame.seq == 2 and not good.closed
    assert any(getattr(r, "error_id", None) == bad.error_id for r in caplog.records)


def test_concurrent_starts_of_one_job_build_once():
    m = manager()
    built, barrier = [], threading.Barrier(4)

    def build():
        built.append(1)
        time.sleep(0.05)
        return model()

    out = []

    def worker():
        barrier.wait()
        out.append(m.get_or_start("job-1", "k1", build))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(built) == 1 and len({id(s) for s in out}) == 1


def test_ticker_thread_runs_and_stop_closes_every_session():
    m = TwinManager(tick_s=0.05)
    s = start(m)
    m.start()
    deadline = time.monotonic() + 5
    while s.frame.seq < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    m.stop()
    assert s.frame.seq >= 3 and s.closed and s.close_reason == "shutdown" and not m.sessions()


# --- SSE event stream -----------------------------------------------------------------

def collect(gen, limit: int = 50) -> list[str]:
    async def run():
        out = []
        async for chunk in gen:
            out.append(chunk)
            if len(out) >= limit:
                break
        await gen.aclose()
        return out
    return asyncio.run(run())


async def never() -> bool:
    return False


def parse(chunk: str) -> tuple[str | None, str | None]:
    fields = dict(line.split(": ", 1) for line in chunk.strip().splitlines() if not line.startswith(":"))
    return fields.get("event"), fields.get("data")


def test_stream_once_sends_retry_then_one_snapshot_and_releases_the_lease():
    m = manager()
    s = start(m)
    lease = m.subscribe(s)
    chunks = collect(event_stream(s, lease, once=True, is_disconnected=never, poll_s=0))
    assert chunks[0] == "retry: 3000\n\n" and len(chunks) == 2
    name, data = parse(chunks[1])
    assert name == "snapshot" and "id: 0\n" in chunks[1]
    assert Snapshot.model_validate_json(data).t_s == 0.0
    assert not s.leases


def test_stream_keepalive_refresh_and_end_events():
    clock = FakeClock()
    m = manager(clock)
    s = start(m)
    times = iter(range(0, 1000, 4))  # each clock read moves 4 s

    def stream_clock():
        return float(next(times))

    chunks = collect(event_stream(s, m.subscribe(s), is_disconnected=never, clock=stream_clock, poll_s=0,
                                  keepalive_s=10, max_s=60))
    events = [parse(c)[0] for c in chunks[1:]]
    assert events[0] == "snapshot" and ": keep-alive\n\n" in chunks
    assert events[-1] == "end" and json.loads(parse(chunks[-1])[1]) == {"reason": "refresh"}

    lease = m.subscribe(s)
    with m._lock:
        m._close(s, "idle")
    chunks = collect(event_stream(s, lease, is_disconnected=never, poll_s=0))
    assert parse(chunks[-1]) == ("end", '{"reason": "idle"}')


def test_stream_end_on_error_carries_only_the_error_id():
    m = manager()
    s = start(m)
    lease = m.subscribe(s)
    s.error_id = "e" * 32
    with m._lock:
        m._close(s, "error")
    body = json.loads(parse(collect(event_stream(s, lease, is_disconnected=never, poll_s=0))[-1])[1])
    assert body == {"reason": "error", "detail": "Twin simulation stopped.", "error_id": "e" * 32}


def test_stream_stops_on_disconnect_and_releases_the_lease():
    m = manager()
    s = start(m)
    lease = m.subscribe(s)

    async def gone() -> bool:
        return True

    chunks = collect(event_stream(s, lease, is_disconnected=gone, poll_s=0))
    assert [parse(c)[0] for c in chunks[1:]] == ["snapshot"] and not s.leases
