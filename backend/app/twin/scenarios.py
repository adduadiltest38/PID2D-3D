"""Scenario catalogue: upsets and instrument faults a twin can be put through.

Each scenario lists the model items it can act on (`applies(model) -> targets`); a scenario with no
targets on a drawing is not offered. `apply` / `clear` only change the engine's inputs (faults,
pump state, controller mode), so the simulation and the alarms respond on their own. `reset` puts
the whole twin back to its steady start.
"""
from collections.abc import Callable
from dataclasses import dataclass

from app.twin.engine import TwinEngine
from app.twin.schema import ScenarioInfo, ScenarioTarget, TwinModel

SURGE_X = 1.6
CAVITATION_FACTOR = 0.25
CAVITATION_NOISE = 0.1
LEAK_SHARE = 0.75
HOT_FEED_RISE_C = 30.0
DRIFT_PCT_PER_MIN = 5.0
MANUAL_OFFSET = -0.1  # output left 10 % low


class ScenarioError(ValueError):
    pass


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    description: str
    applies: Callable[[TwinModel], list[ScenarioTarget]]
    apply: Callable[[TwinEngine, str], None]
    clear: Callable[[TwinEngine, str], None]


# --- targets ---------------------------------------------------------------------------

def _label(item) -> str:
    return item.tag or item.id


def _station_label(m: TwinModel, sid: str | None) -> str:
    if sid is None:
        return "atmosphere"
    return next((_label(x) for x in (*m.vessels, *m.boundaries) if x.id == sid), sid)


def _flow_paths(m: TwinModel):
    return [p for p in m.paths if not p.relief]


def _valves(m: TwinModel, role: str, outflow_only: bool = False) -> list[ScenarioTarget]:
    vessels = {v.id for v in m.vessels}
    on = {e for p in _flow_paths(m) if not outflow_only or p.from_id in vessels for e in p.element_ids}
    return [ScenarioTarget(id=v.id, label=_label(v)) for v in m.valves if v.role == role and v.id in on]


def _outlet_cvs(m: TwinModel) -> list[ScenarioTarget]:
    return _valves(m, "control", outflow_only=True)


def _cvs(m: TwinModel) -> list[ScenarioTarget]:
    return _valves(m, "control")


def _sdvs(m: TwinModel) -> list[ScenarioTarget]:
    return _valves(m, "shutdown")


def _duty_pumps(m: TwinModel) -> list[ScenarioTarget]:
    on = {e for p in _flow_paths(m) for e in p.element_ids}
    return [ScenarioTarget(id=p.id, label=_label(p)) for p in m.pumps if p.duty and p.id in on]


def _feeds(m: TwinModel) -> list[ScenarioTarget]:
    vessels = {v.id for v in m.vessels}
    fed = {p.from_id for p in _flow_paths(m) if p.to_id in vessels}
    return [ScenarioTarget(id=b.id, label=_label(b)) for b in m.boundaries if b.id in fed]


def _hot_feeds(m: TwinModel) -> list[ScenarioTarget]:
    return _feeds(m) if any(b.variable == "T" for b in m.bindings) else []


def _gas_vessels(m: TwinModel) -> list[ScenarioTarget]:
    gas = {p.from_id for p in _flow_paths(m) if p.phase == "gas"}
    return [ScenarioTarget(id=v.id, label=_label(v)) for v in m.vessels if v.id in gas and not v.gas_held]


def _controllers(m: TwinModel) -> list[ScenarioTarget]:
    return [ScenarioTarget(id=c.id, label=c.binding_key) for c in m.controllers]


def _leak_pipes(m: TwinModel) -> list[ScenarioTarget]:
    seen, out = set(), []
    for p in _flow_paths(m):
        if p.nominal_gas + p.nominal_liquid <= 0:
            continue
        for pid in p.pipe_ids:
            if pid not in seen:
                seen.add(pid)
                out.append(ScenarioTarget(id=pid, label=f"pipe {pid}: {_station_label(m, p.from_id)} -> "
                                                         f"{_station_label(m, p.to_id)}"))
    return out


def _sensors(m: TwinModel) -> list[ScenarioTarget]:
    return [ScenarioTarget(id=b.key, label=b.key) for b in m.bindings
            if b.kind in ("measure", "controller") and b.variable in ("L", "P", "T", "F")]


# --- actions ---------------------------------------------------------------------------

def _set(attr: str, value) -> Callable[[TwinEngine, str], None]:
    def apply(engine: TwinEngine, target: str) -> None:
        getattr(engine.faults, attr)[target] = value
    return apply


def _pop(*attrs: str) -> Callable[[TwinEngine, str], None]:
    def clear(engine: TwinEngine, target: str) -> None:
        for attr in attrs:
            getattr(engine.faults, attr).pop(target, None)
    return clear


def _cavitate(engine: TwinEngine, pump: str) -> None:
    engine.faults.pump_factor[pump] = CAVITATION_FACTOR
    engine.faults.pump_noise[pump] = CAVITATION_NOISE


def _gas_paths(engine: TwinEngine, vessel: str) -> list[str]:
    return [p.id for p in engine.paths if p.from_id == vessel and p.phase == "gas" and not p.relief]


def _block(engine: TwinEngine, vessel: str) -> None:
    engine.faults.blocked.update(_gas_paths(engine, vessel))


def _unblock(engine: TwinEngine, vessel: str) -> None:
    engine.faults.blocked.difference_update(_gas_paths(engine, vessel))


def _manual(engine: TwinEngine, ctl: str) -> None:
    engine.set_mode(ctl, "manual", engine.ctl_out[ctl] + MANUAL_OFFSET)


def _freeze(engine: TwinEngine, key: str) -> None:
    engine.faults.sensor[key] = ("frozen", engine.value(key) if engine.value(key) is not None else engine.lagged[key])


def _drift(engine: TwinEngine, key: str) -> None:
    engine.faults.sensor[key] = ("drift", DRIFT_PCT_PER_MIN / 60, engine.t)


def _bad(engine: TwinEngine, key: str) -> None:
    engine.faults.sensor[key] = ("bad",)


CATALOGUE: tuple[Scenario, ...] = (
    Scenario("outlet_cv_stuck_closed", "Outlet control valve stuck closed",
             "A control valve on a vessel outlet sticks shut; its controller can no longer move it.",
             _outlet_cvs, _set("valve_stuck", 0.0), _pop("valve_stuck")),
    Scenario("cv_fails_open", "Control valve fails open",
             "A control valve loses its signal and goes fully open.",
             _cvs, _set("valve_stuck", 1.0), _pop("valve_stuck")),
    Scenario("pump_trip", "Pump trip", "A running pump or compressor stops.",
             _duty_pumps, lambda e, t: e.set_pump(t, False), lambda e, t: e.set_pump(t, True)),
    Scenario("pump_cavitation", "Pump cavitation",
             "A running pump cavitates: capacity falls to a quarter and its flow turns unsteady.",
             _duty_pumps, _cavitate, _pop("pump_factor", "pump_noise")),
    Scenario("inlet_surge", "Inlet surge (+60 %)", "Feed flow from a battery limit rises by 60 %.",
             _feeds, _set("feed_factor", SURGE_X), _pop("feed_factor")),
    Scenario("feed_loss", "Feed loss", "Feed from a battery limit stops.",
             _feeds, _set("feed_factor", 0.0), _pop("feed_factor")),
    Scenario("gas_outlet_blocked", "Gas outlet blocked",
             "Every gas outlet of a vessel is blocked downstream; only its relief valve can vent it.",
             _gas_vessels, _block, _unblock),
    Scenario("spurious_esd", "Spurious ESD closure", "A shutdown valve closes without a real trip.",
             _sdvs, _set("valve_command", 0.0), _pop("valve_command")),
    Scenario("controller_manual", "Controller left in manual",
             "A controller was left in manual after maintenance, its output 10 % below what the loop needs.",
             _controllers, _manual, lambda e, t: e.set_mode(t, "auto")),
    Scenario("line_leak", "Line leak", "A pipe loses three quarters of its normal flow to a leak.",
             _leak_pipes, _set("leak", LEAK_SHARE), _pop("leak")),
    Scenario("hot_feed", "Hot feed (+30 degC)", "Feed temperature from a battery limit rises by 30 degC.",
             _hot_feeds, _set("feed_temp_rise", HOT_FEED_RISE_C), _pop("feed_temp_rise")),
    Scenario("sensor_frozen", "Sensor frozen", "A transmitter output freezes at its last value.",
             _sensors, _freeze, _pop("sensor")),
    Scenario("sensor_drift", "Sensor drift", "A transmitter drifts upward by 5 % of its range per minute.",
             _sensors, _drift, _pop("sensor")),
    Scenario("sensor_bad", "Sensor bad value", "A transmitter signal goes bad (out of range).",
             _sensors, _bad, _pop("sensor")),
)
BY_ID = {s.id: s for s in CATALOGUE}


def available(model: TwinModel) -> list[ScenarioInfo]:
    """Scenarios that apply to this model, each with its targets."""
    out = []
    for s in CATALOGUE:
        targets = s.applies(model)
        if targets:
            out.append(ScenarioInfo(id=s.id, title=s.title, description=s.description, targets=targets))
    return out


def _resolve(engine: TwinEngine, scenario_id: str, target: str | None) -> tuple[Scenario, str]:
    s = BY_ID.get(scenario_id)
    if s is None:
        raise ScenarioError(f"unknown scenario {scenario_id!r}")
    targets = [t.id for t in s.applies(engine.model)]
    if not targets:
        raise ScenarioError(f"scenario {scenario_id!r} does not apply to this drawing")
    if target is None:
        return s, targets[0]
    if target not in targets:
        raise ScenarioError(f"{target!r} is not a target of {scenario_id!r}")
    return s, target


def apply(engine: TwinEngine, scenario_id: str, target: str | None = None) -> str:
    """Start a scenario on `target` (default: its first target); returns the target used."""
    s, t = _resolve(engine, scenario_id, target)
    s.apply(engine, t)
    return t


def clear(engine: TwinEngine, scenario_id: str, target: str | None = None) -> str:
    s, t = _resolve(engine, scenario_id, target)
    s.clear(engine, t)
    return t


def reset(engine: TwinEngine) -> None:
    engine.reset()
