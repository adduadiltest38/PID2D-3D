import time

import pytest

from app.twin.alarms import AlarmManager
from app.twin.engine import DT, MAX_ADVANCE_STEPS, TwinEngine
from app.twin.model import build_model
from tests.twin_fixture import fixture_graph, fixture_scene


@pytest.fixture(scope="module")
def model():
    return build_model(fixture_scene(), fixture_graph())


def state(engine: TwinEngine) -> dict[str, float]:
    """Every simulated level / pressure / flow (true values, no sensor noise)."""
    out = {f"L {v}": engine.h[v] for v in engine.h}
    out |= {f"P {v}": engine.p[v] for v in engine.p}
    out |= {f"F {k}": engine.true_value(k) for k, b in engine.bindings.items() if b.variable == "F"}
    return out


def running(engine: TwinEngine) -> dict[str, bool]:
    return dict(zip(engine.pump_ids, engine.running))


def test_steady_run_30_min_stays_within_1_percent(model):
    engine = TwinEngine(model, seed=7)
    start = state(engine)
    engine.run(30 * 60)
    end = state(engine)
    assert engine.t == pytest.approx(1800)
    for k, v0 in start.items():
        assert v0 > 0, k
        assert abs(end[k] - v0) <= 0.01 * v0, (k, v0, end[k])
    assert engine.snapshot().alarms == []


def test_same_seed_same_result_other_seed_differs(model):
    runs = []
    for seed in (5, 5, 6):
        e = TwinEngine(model, seed=seed)
        e.run(300)
        runs.append(e.snapshot().model_dump_json())
    assert runs[0] == runs[1]
    assert runs[0] != runs[2]


def test_sensor_noise_is_small_and_centred(model):
    e = TwinEngine(model, seed=1)
    readings = []
    for _ in range(400):
        e.step()
        readings.append(e.value("FT-100"))
    span = e.bindings["FT-100"].hi
    mean = sum(readings) / len(readings)
    assert abs(mean - e.true_value("FT-100")) < 0.001 * span
    assert 0 < max(readings) - min(readings) < 0.01 * span


def test_snapshot_shape(model):
    e = TwinEngine(model)
    e.run(10)
    snap = e.snapshot()
    assert snap.t_s == 10.0
    assert snap.items["v"].level_pct == pytest.approx(50, abs=0.2)
    assert snap.items["v"].pressure_barg == pytest.approx(20, abs=0.1)
    assert snap.items["lv"].opening_pct == pytest.approx(50, abs=1)
    assert snap.items["psv"].opening_pct == 0
    assert snap.items["pump"].running is True and snap.items["pumpb"].running is False
    pipes = [p for p in fixture_scene().pipes if p.kind == "process"]
    assert {p.id for p in pipes} <= set(snap.items)
    feed_pipe = next(p.id for p in pipes if p.from_id == "feed")
    assert snap.items[feed_pipe].flow_pct == pytest.approx(100, abs=1)
    standby_pipe = next(p.id for p in pipes if p.from_id == "v" and p.to_id == "pumpb")
    assert snap.items[standby_pipe].flow_pct == 0
    tag = snap.tags["LIC-100"]
    assert (tag.quality, tag.unit) == ("good", "%") and tag.value == pytest.approx(50, abs=0.5)


def test_reset_returns_to_the_steady_start(model):
    fresh = TwinEngine(model, seed=2)
    fresh_snap = fresh.snapshot().model_dump_json()
    e = TwinEngine(model, seed=2)
    e.faults.feed_factor["feed"] = 0.0
    e.set_mode("lic", "manual", 0.9)
    e.run(400)
    assert e.snapshot().alarms
    e.reset()
    assert e.snapshot().model_dump_json() == fresh_snap
    assert e.ctl_mode["lic"] == "auto"


def test_manual_then_auto_is_bumpless(model):
    e = TwinEngine(model)
    e.run(60)
    e.set_mode("lic", "manual", 0.62)
    e.run(5)
    assert e.ctl_out["lic"] == 0.62
    e.set_mode("lic", "auto")
    e.step()
    assert e.ctl_out["lic"] == pytest.approx(0.62, abs=0.01)


def test_trip_latches_until_reset(model):
    e = TwinEngine(model)
    e.faults.valve_stuck["lv"] = 1.0  # level falls to LSLL
    while "LSLL-100" not in e.tripped and e.t < 600:
        e.step()
    assert "LSLL-100" in e.tripped and running(e) == {"pump": False, "pumpb": False}
    assert e.reset_trips() == []  # switch still low
    e.faults.valve_stuck.clear()
    e.faults.valve_command["lv"] = 0.0
    e.run(600)  # inflow refills the vessel above LSLL + deadband
    assert e.true_value("LSLL-100") > 12
    assert running(e) == {"pump": False, "pumpb": False}  # still latched
    assert e.reset_trips() == ["LSLL-100"]
    assert running(e) == {"pump": True, "pumpb": False}  # duty pump back, standby stays off


def test_speed_factor_advance(model):
    e = TwinEngine(model)
    e.speed = 10.0
    assert e.advance(1.0) == round(10 / DT)
    assert e.advance(0.01) == 0  # fraction of a step is carried over
    assert e.advance(0.015) == 1
    assert e.t == pytest.approx(10.25)
    assert e.advance(3600) == MAX_ADVANCE_STEPS  # a long pause is not replayed in one call
    assert e.advance(0) == 0


def test_runs_far_faster_than_real_time(model):
    e = TwinEngine(model)
    started = time.perf_counter()
    e.run(600)
    assert 600 / (time.perf_counter() - started) >= 50


# --- alarm manager ---------------------------------------------------------------------

def test_alarm_states_ack_and_return_to_normal():
    am = AlarmManager()
    am.define_analog("LT-1", ["HH", "H", "L", "LL"], "LT-1 L")
    am.update_analog("LT-1", 79.5, 1)
    assert am.states() == []
    am.update_analog("LT-1", 80.5, 2)
    (s,) = am.states()
    assert (s.id, s.status, s.priority, s.first_out, s.since_s) == ("LT-1.H", "active_unack", 2, True, 2)
    am.update_analog("LT-1", 79.5, 3)  # inside the deadband: still active
    assert am.states()[0].status == "active_unack"
    assert am.ack("LT-1.H", 4) and am.states()[0].status == "active_ack"
    assert not am.ack("LT-1.H", 4)  # already acknowledged
    am.update_analog("LT-1", 78.9, 5)  # back inside by more than 1 %
    assert am.states() == []  # acked + cleared = normal
    am.update_analog("LT-1", 9.0, 6)  # L and LL in one step
    assert [x.id for x in am.states()] == ["LT-1.LL", "LT-1.L"]  # priority order
    am.update_analog("LT-1", 50.0, 7)
    assert {x.status for x in am.states()} == {"rtn_unack"}
    assert am.ack_all(8) == 2 and am.states() == []
    statuses = [(t, aid, st) for t, aid, st, _ in am.timeline]
    assert statuses[:3] == [(2, "LT-1.H", "active_unack"), (4, "LT-1.H", "active_ack"), (5, "LT-1.H", "normal")]


def test_first_out_marks_the_start_of_each_upset():
    am = AlarmManager()
    am.define_analog("A", ["H"], "A")
    am.define_analog("B", ["H"], "B")
    am.update_analog("B", 90, 1)
    am.update_analog("A", 90, 2)
    assert {s.id: s.first_out for s in am.states()} == {"A.H": False, "B.H": True}
    am.update_analog("A", 10, 3)
    am.update_analog("B", 10, 3)
    am.ack_all(4)
    assert am.first_out is None
    am.update_analog("A", 90, 5)  # a new upset
    assert am.first_out == "A.H"


def test_bad_signal_holds_limit_alarms():
    am = AlarmManager()
    am.define_analog("F", ["L"], "F")
    am.update_analog("F", 5, 1)
    am.update_analog("F", None, 2)
    assert am.states()[0].status == "active_unack"
