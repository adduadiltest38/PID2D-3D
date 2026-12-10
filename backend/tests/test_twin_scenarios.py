"""Every scenario on the fixture separator raises the alarm a plant operator would expect."""
import pytest

from app.twin import scenarios
from app.twin.engine import TwinEngine
from app.twin.model import build_model
from tests.twin_fixture import fixture_graph, fixture_scene

WARMUP_S = 30


@pytest.fixture(scope="module")
def model():
    return build_model(fixture_scene(), fixture_graph())


def run(model, scenario: str, target: str, seconds: float) -> TwinEngine:
    e = TwinEngine(model, seed=11)
    e.run(WARMUP_S)
    assert scenarios.apply(e, scenario, target) == target
    e.run(seconds)
    return e


def came_in(e: TwinEngine) -> list[str]:
    """Alarm ids in the order they first came in."""
    seen = []
    for _, aid, status, _ in e.alarms.timeline:
        if status == "active_unack" and aid not in seen:
            seen.append(aid)
    return seen


def first_out(e: TwinEngine) -> str:
    return came_in(e)[0]


def before(order: list[str], *ids: str) -> bool:
    return all(i in order for i in ids) and [order.index(i) for i in ids] == sorted(order.index(i) for i in ids)


def test_catalogue_applies_to_the_fixture(model):
    assert [s.id for s in scenarios.available(model)] == [s.id for s in scenarios.CATALOGUE]
    assert len(scenarios.CATALOGUE) == 14


# (scenario, target, sim seconds, expected first-out, alarms that must follow in this order)
EXPECTED = [
    ("outlet_cv_stuck_closed", "lv", 400, "FT-101.L", ("LIC-100.H", "LIC-100.HH")),
    ("outlet_cv_stuck_closed", "pcv", 120, "PIC-100.H", ("PIC-100.H", "PIC-100.HH", "PSV-100.LIFT")),
    ("gas_outlet_blocked", "v", 120, "PIC-100.H", ("PIC-100.H", "PSV-100.LIFT")),
    ("cv_fails_open", "lv", 400, "FT-101.H", ("LIC-100.L", "LIC-100.LL", "LSLL-100.TRIP")),
    ("pump_trip", "pump", 400, "FT-101.L", ("LIC-100.H", "LIC-100.HH")),
    ("pump_cavitation", "pump", 700, "FT-101.L", ("LIC-100.H",)),
    ("inlet_surge", "feed", 60, "FT-100.H", ("FT-100.H", "FT-100.HH")),
    ("feed_loss", "feed", 300, "FT-100.L", ("FT-100.LL", "FT-101.L")),
    ("spurious_esd", "sdv", 300, "FT-100.L", ("FT-100.LL", "FT-101.L")),
    ("controller_manual", "lic", 1500, "LIC-100.H", ("LIC-100.H", "LIC-100.HH")),
    ("line_leak", "e6", 500, "FT-101.L", ("FT-101.L", "FT-101.LL")),
    ("hot_feed", "feed", 120, "TT-100.H", ("TT-100.H",)),
    ("sensor_drift", "FT-100", 240, "FT-100.H", ("FT-100.H",)),
    ("sensor_bad", "FT-100", 5, "FT-100.BAD", ("FT-100.BAD",)),
]


@pytest.mark.parametrize("scenario, target, seconds, first, then", EXPECTED, ids=[f"{s}-{t}" for s, t, *_ in EXPECTED])
def test_scenario_raises_its_expected_alarms(model, scenario, target, seconds, first, then):
    e = run(model, scenario, target, seconds)
    order = came_in(e)
    assert first_out(e) == first, order
    assert before(order, *then), order


def test_stuck_valve_ignores_its_controller(model):
    e = run(model, "outlet_cv_stuck_closed", "lv", 200)
    assert e.ctl_out["lic"] == 1.0  # LIC asks for full open
    assert e.snapshot().items["lv"].opening_pct == 0


def test_low_low_level_trip_stops_the_pumps(model):
    e = run(model, "cv_fails_open", "lv", 400)
    assert "LSLL-100" in e.tripped
    assert not any(e.snapshot().items[p].running for p in ("pump", "pumpb"))


def test_relief_valve_lifts_and_reseats_around_set_pressure(model):
    e = run(model, "gas_outlet_blocked", "v", 300)
    psv = next(v for v in model.valves if v.role == "relief")
    peak = 0.0
    for _ in range(400):
        e.step()
        peak = max(peak, e.p["v"])
    assert psv.set_pressure_barg <= peak < psv.set_pressure_barg * 1.05  # capped near set pressure
    assert any(aid == "PSV-100.LIFT" and st == "rtn_unack" for _, aid, st, _ in e.alarms.timeline)  # reseated


def test_spurious_esd_closes_the_shutdown_valve(model):
    e = run(model, "spurious_esd", "sdv", 30)
    assert e.snapshot().items["sdv"].opening_pct < 1


def test_sensor_frozen_flatlines_without_alarm(model):
    e = run(model, "sensor_frozen", "LIC-100", 1)
    values = set()
    for _ in range(240):
        e.step()
        values.add(e.value("LIC-100"))
    assert len(values) == 1
    assert e.snapshot().alarms == []


def test_sensor_drift_is_the_reading_not_the_process(model):
    e = run(model, "sensor_drift", "FT-100", 240)
    b = e.bindings["FT-100"]
    assert (e.value("FT-100") - e.true_value("FT-100")) / (b.hi - b.lo) == pytest.approx(0.2, abs=0.01)  # 5 %/min
    assert e.true_value("FT-100") == pytest.approx(model_start_flow(model), rel=0.01)


def model_start_flow(model) -> float:
    return TwinEngine(model).true_value("FT-100")


def test_bad_sensor_shows_bad_quality(model):
    e = run(model, "sensor_bad", "FT-100", 5)
    tag = e.snapshot().tags["FT-100"]
    assert (tag.value, tag.quality) == (None, "bad")


def test_clear_lets_the_plant_recover(model):
    e = run(model, "feed_loss", "feed", 60)
    assert e.true_value("FT-100") < 1
    scenarios.clear(e, "feed_loss", "feed")
    e.run(60)
    assert e.true_value("FT-100") == pytest.approx(model_start_flow(model), rel=0.05)


def test_hot_feed_cools_down_after_clear(model):
    e = run(model, "hot_feed", "feed", 120)
    assert e.true_value("TT-100") == pytest.approx(70, abs=0.5)
    scenarios.clear(e, "hot_feed", "feed")
    e.run(120)
    assert e.true_value("TT-100") == pytest.approx(40, abs=0.5)


def test_default_target_and_errors(model):
    e = TwinEngine(model)
    assert scenarios.apply(e, "pump_trip") == "pump"  # first (only) target
    with pytest.raises(scenarios.ScenarioError, match="unknown scenario"):
        scenarios.apply(e, "meteor_strike")
    with pytest.raises(scenarios.ScenarioError, match="not a target"):
        scenarios.apply(e, "pump_trip", "pumpb")  # standby pump is not running


def test_scenarios_only_offered_when_the_drawing_supports_them(model):
    no_temp = model.model_copy(update={"bindings": [b for b in model.bindings if b.variable != "T"]})
    ids = {s.id for s in scenarios.available(no_temp)}
    assert "hot_feed" not in ids and "pump_trip" in ids
    no_pumps = model.model_copy(update={"pumps": [], "paths": [p for p in model.paths if not
                                                              {"pump", "pumpb"} & set(p.element_ids)]})
    ids = {s.id for s in scenarios.available(no_pumps)}
    assert not {"pump_trip", "pump_cavitation"} & ids
    with pytest.raises(scenarios.ScenarioError, match="does not apply"):
        scenarios.apply(TwinEngine(no_temp), "hot_feed")


def test_reset_clears_every_scenario(model):
    e = run(model, "gas_outlet_blocked", "v", 120)
    scenarios.reset(e)
    assert e.t == 0 and not e.faults.blocked and e.snapshot().alarms == []
