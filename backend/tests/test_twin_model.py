import math

import pytest

from app.core.config import PROJECT_DIR
from app.pipeline.scene_builder import build_scene
from app.schemas.graph import NodeKind, PIDGraph
from app.twin import scenarios
from app.twin.engine import TwinEngine
from app.twin.model import build_model, isa_letters, liquid_volume, parse_function, surface_area
from tests.twin_fixture import fixture_graph, fixture_scene

GT = PROJECT_DIR / "pids" / "ground_truth"


@pytest.fixture(scope="module")
def model():
    return build_model(fixture_scene(), fixture_graph())


def by_key(items, key="id"):
    return {getattr(x, key): x for x in items}


def test_stations_elements_and_start_values(model):
    (v,) = model.vessels
    assert (v.id, v.shape, v.level_pct, v.pressure_barg) == ("v", "horizontal", 50.0, 20.0)
    assert math.isclose(v.volume_m3, math.pi * 1.0 ** 2 * 6.0)
    assert not v.gas_held and not v.level_held
    roles = {b.tag: b.role for b in model.boundaries}
    assert roles == {"FROM WELLS": "feed", "TO GAS": "sink", "TO FLARE": "sink", "TO STORAGE": "sink"}
    feed = next(b for b in model.boundaries if b.role == "feed")
    assert feed.pressure_barg > 1.4 * v.pressure_barg  # feed can push past the relief set pressure
    pumps = by_key(model.pumps, "tag")
    assert pumps["P-100A"].duty and not pumps["P-100B"].duty
    valves = by_key(model.valves, "tag")
    assert {t: (x.role, x.normal_open) for t, x in valves.items()} == {
        "SDV-100": ("shutdown", 1.0), "PCV-100": ("control", 0.5), "PSV-100": ("relief", 0.0),
        "LV-100": ("control", 0.5),
    }
    psv = valves["PSV-100"]
    assert psv.protects == "v" and psv.set_pressure_barg == pytest.approx(28.0)


def test_paths_phases_and_order(model):
    got = {(p.from_id, p.to_id, tuple(p.element_ids)): (p.phase, p.relief) for p in model.paths}
    assert got == {
        ("feed", "v", ("sdv",)): ("mixed", False),
        ("v", "gas", ("pcv",)): ("gas", False),
        ("v", "flare", ("psv",)): ("gas", True),
        ("v", "liq", ("pump", "lv")): ("liquid", False),
        ("v", "liq", ("pumpb", "lv")): ("liquid", False),
    }
    liquid = next(p for p in model.paths if p.element_ids == ["pump", "lv"])
    assert liquid.element_pos == [0, 1] and len(liquid.pipe_ids) == 3
    assert all(p.open_ref == 0.5 for p in model.paths if "pcv" in p.element_ids or "lv" in p.element_ids)


def test_nominal_flows_balance_every_vessel(model):
    for v in model.vessels:
        flowing = [p for p in model.paths if not p.relief and "pumpb" not in p.element_ids]
        gas_in = sum(p.nominal_gas for p in flowing if p.to_id == v.id)
        gas_out = sum(p.nominal_gas for p in flowing if p.from_id == v.id)
        liq_in = sum(p.nominal_liquid for p in flowing if p.to_id == v.id)
        liq_out = sum(p.nominal_liquid for p in flowing if p.from_id == v.id)
        assert gas_in > 0 and liq_in > 0
        assert gas_in == pytest.approx(gas_out) and liq_in == pytest.approx(liq_out)
    standby = next(p for p in model.paths if "pumpb" in p.element_ids)
    duty = next(p for p in model.paths if "pump" in p.element_ids)
    assert standby.nominal_liquid == duty.nominal_liquid  # would carry the same once started
    relief = next(p for p in model.paths if p.relief)
    feed_gas = sum(p.nominal_gas for p in model.paths if p.to_id == "v")
    assert relief.nominal_gas == pytest.approx(1.5 * feed_gas)


def test_instrument_bindings(model):
    b = by_key(model.bindings, "key")
    assert set(b) == {"TT-100", "FT-100", "PT-100", "PIC-100", "LT-100", "LIC-100", "LSLL-100", "LG-100", "FT-101"}
    assert (b["TT-100"].target_kind, b["TT-100"].unit, b["TT-100"].hi) == ("pipe", "degC", 80.0)
    assert (b["FT-100"].target_kind, b["FT-100"].unit) == ("pipe", "m3/h")
    assert (b["PIC-100"].kind, b["PIC-100"].target_id, b["PIC-100"].hi) == ("controller", "v", 30.0)
    assert (b["LIC-100"].kind, b["LIC-100"].lo, b["LIC-100"].hi) == ("controller", 0.0, 100.0)
    assert (b["LSLL-100"].kind, b["LSLL-100"].limit, b["LSLL-100"].alarms) == ("switch", "LL", [])
    # alarms sit on the controller a transmitter feeds; gauge glasses never alarm
    assert b["LT-100"].alarms == [] and "controller it feeds" in b["LT-100"].note
    assert b["LG-100"].alarms == []
    assert b["LIC-100"].alarms == ["HH", "H", "L", "LL"]
    ctl = by_key(model.controllers)
    assert (ctl["lic"].valve_id, ctl["lic"].action, ctl["lic"].setpoint) == ("lv", 1, 50.0)
    assert (ctl["pic"].valve_id, ctl["pic"].action, ctl["pic"].setpoint) == ("pcv", 1, 20.0)
    (trip,) = model.trips
    assert (trip.binding_key, trip.stop_pumps, trip.close_valves) == ("LSLL-100", ["pump", "pumpb"], [])
    assert [(u.tag, u.reason) for u in model.unbound] == [("AT-100", "measured variable 'A' not simulated")]


def test_every_instrument_is_bound_or_listed_with_a_reason(model):
    instruments = {n.id for n in fixture_graph().nodes if n.kind == NodeKind.instrument}
    bound, unbound = {b.id for b in model.bindings}, {u.id for u in model.unbound}
    assert bound | unbound == instruments and not bound & unbound
    assert all(u.reason for u in model.unbound)


@pytest.mark.parametrize("letters, expected", [
    ("PT", ("measure", None)), ("LIC", ("controller", None)), ("LSLL", ("switch", "LL")),
    ("PSHH", ("switch", "HH")), ("ZSC", ("measure", None)), ("TI", ("measure", None)), ("LG", ("measure", None)),
    ("AT", "measured variable 'A' not simulated"), ("PDT", "modifier 'D' (PDT) not simulated"),
    ("FQI", "modifier 'Q' (FQI) not simulated"), ("LS", "switch LS has no H / L limit"),
    ("LCV", "final control element drawn as an instrument"), ("PY", "function 'Y' not simulated"),
])
def test_isa_function_letters(letters, expected):
    assert parse_function(letters) == expected


def test_isa_letters_from_subtype_or_tag():
    assert isa_letters("pt", "PT-1") == "PT"
    assert isa_letters("pressure transmitter", "PIT-101A") == "PIT"
    assert isa_letters(None, None) == ""
    assert isa_letters("gauge", "PI-101") == "PI"  # a word, not letters: the tag wins
    assert isa_letters("level", None) == "LEVEL"  # nothing better: left for parse_function to refuse
    assert isa_letters("TT", "PT-1") == "PT"  # subtype disagrees with the tag's variable


def test_duplicate_relief_tags_get_separate_alarms():
    g = fixture_graph()
    nodes = [n.model_dump(by_alias=True) for n in g.nodes]
    nodes.append({**next(n for n in nodes if n["id"] == "psv"), "id": "psv2"})
    edges = [e.model_dump(by_alias=True) for e in g.edges]
    edges.append({"id": "e99", "from": "v", "to": "psv2"})
    g2 = PIDGraph.model_validate({"nodes": nodes, "edges": edges})
    e = TwinEngine(build_model(build_scene(g2), g2))
    lifts = [i for i in e.alarms.ids() if i.endswith(".LIFT")]
    assert sorted(lifts) == ["PSV-100 [psv2].LIFT", "PSV-100 [psv].LIFT"]


def test_vessel_geometry():
    m = build_model(fixture_scene(), fixture_graph())
    v = m.vessels[0]
    assert liquid_volume(v, v.height_m / 2) == pytest.approx(v.volume_m3 / 2)
    assert liquid_volume(v, v.height_m) == pytest.approx(v.volume_m3)
    assert surface_area(v, v.height_m / 2) == pytest.approx(v.diameter_m * v.length_m)
    assert surface_area(v, 0.0) == pytest.approx(0.1 * v.diameter_m * v.length_m)  # floored


def _graph(nodes, edges) -> PIDGraph:
    def node(id, kind, box, subtype=None, tag=None, **attrs):
        x0, y0, x1, y1 = box
        return {"id": id, "kind": kind, "tag": tag, "subtype": subtype, "attrs": attrs,
                "bbox": {"page": 1, "x0": x0, "y0": y0, "x1": x1, "y1": y1}}
    return PIDGraph.model_validate({
        "nodes": [node(*n) for n in nodes],
        "edges": [{"id": f"e{i}", "from": a, "to": b, "service": s} for i, (a, b, s) in enumerate(edges, 1)],
    })


def test_bypass_valve_is_normally_closed_and_tank_is_atmospheric():
    g = _graph(
        [("t", "equipment", (100, 100, 300, 400), "tank", "T-1"),
         ("in", "connector", (0, 200, 40, 220), None, "FROM PLANT"),
         ("cv", "valve", (500, 500, 520, 520), "control", "LV-1"),
         ("byp", "valve", (500, 600, 520, 620), "globe"),
         ("out", "connector", (800, 500, 840, 520), None, "TO SALES OIL")],
        [("in", "t", None), ("t", "cv", None), ("cv", "out", None), ("t", "byp", None), ("byp", "out", None)],
    )
    m = build_model(build_scene(g), g)
    valves = by_key(m.valves)
    assert valves["byp"].normal_open == 0.0 and "bypass" in valves["byp"].note
    assert valves["cv"].normal_open == 0.5
    (t,) = m.vessels
    assert t.pressure_barg == 0.0 and t.gas_held and "atmospheric" in t.notes[0]
    bypass = next(p for p in m.paths if "byp" in p.element_ids)
    assert bypass.open_ref == 1.0 and bypass.nominal_liquid > 0  # flows its share once opened


@pytest.mark.parametrize("sheet", ["01_HP_Separator.json", "06_Wellhead_Line_Heater.json"])
def test_real_sheets_bind_and_run_every_scenario(sheet):
    g = PIDGraph.model_validate_json((GT / sheet).read_text(encoding="utf-8"))
    m = build_model(build_scene(g), g)
    assert m.paths and m.bindings
    instruments = {n.id for n in g.nodes if n.kind == NodeKind.instrument}
    assert {b.id for b in m.bindings} | {u.id for u in m.unbound} == instruments
    engine = TwinEngine(m, seed=3)
    engine.run(30)
    for info in scenarios.available(m):
        for target in info.targets[:2]:
            scenarios.apply(engine, info.id, target.id)
            engine.run(20)
            scenarios.clear(engine, info.id, target.id)
    snap = engine.snapshot()
    values = [x for s in snap.items.values() for x in (s.level_pct, s.pressure_barg, s.temp_c, s.flow_pct)
              if x is not None]
    values += [t.value for t in snap.tags.values() if t.value is not None]
    assert values and all(math.isfinite(x) for x in values)
