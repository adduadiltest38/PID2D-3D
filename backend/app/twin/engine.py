"""Physics-lite simulation of a `TwinModel` (simulated demo data, not a plant simulator).

Fixed step `DT` of sim time. Each step:
  1. sensors: first-order lag + seeded Gaussian noise (and any injected sensor fault)
  2. controllers (PI, auto / manual) move control valve commands; switches latch their trips
  3. valve stems follow their commands (first-order lag); relief valves pop at set pressure and
     reseat at 93 % of it
  4. path flow = nominal x opening / start opening x pump factor x sqrt(dP / dP at start)
  5. vessel balances: liquid volume -> level, isothermal gas balance -> pressure, mixing -> temperature
Faults (scenarios.py) only change engine inputs (`faults`); the engine never knows which scenario
is running.
"""
import math
import random
from dataclasses import dataclass, field

from app.twin.alarms import DEADBAND_PCT, LIMITS_PCT, AlarmManager
from app.twin.model import element_rise, liquid_volume, pipe_pressure, surface_area
from app.twin.schema import ItemState, Snapshot, TagValue, TwinModel

DT = 0.25  # s of sim time per step
P_STD = 1.01325  # bar
SENSOR_LAG_S = 1.0
NOISE_PCT = 0.1  # 1 sigma, % of range
TEMP_LAG_S = 120.0
RESEAT_X = 0.93  # relief valve reseats below this x set pressure
LOW_LEVEL_CUTOFF = 0.02  # liquid outflow fades to zero below 2 % level
MIN_GAS_FRACTION = 0.02  # gas space never below 2 % of the volume
LIQUID_HEAT_WEIGHT = 100.0  # m3 liquid vs Sm3 gas when mixing inflow temperatures
MAX_ADVANCE_STEPS = 2400  # 10 min of sim time per advance() call
VARIABLE_WORDS = {"L": "level", "P": "pressure", "T": "temperature", "F": "flow", "Z": "position"}


@dataclass
class Faults:
    """Engine inputs a scenario may change. Keys are model ids / binding keys."""

    valve_stuck: dict[str, float] = field(default_factory=dict)  # stem fixed at this opening
    valve_command: dict[str, float] = field(default_factory=dict)  # command forced (stem still lags)
    pump_factor: dict[str, float] = field(default_factory=dict)  # 0-1 capacity of a running pump
    pump_noise: dict[str, float] = field(default_factory=dict)  # relative flow noise (cavitation)
    feed_factor: dict[str, float] = field(default_factory=dict)  # boundary id -> flow multiplier
    feed_temp_rise: dict[str, float] = field(default_factory=dict)  # boundary id -> target rise degC
    leak: dict[str, float] = field(default_factory=dict)  # pipe id -> lost share of path start flow
    blocked: set[str] = field(default_factory=set)  # path ids with no flow (a closed valve off the drawing)
    sensor: dict[str, tuple] = field(default_factory=dict)  # key -> ("frozen", v) | ("drift", pct/s, t0) | ("bad",)


class TwinEngine:
    def __init__(self, model: TwinModel, seed: int = 0):
        self.model, self.seed = model, seed
        self.speed = 1.0  # sim seconds per real second, used by `advance`
        self._index()
        self.reset()

    # --- setup -------------------------------------------------------------------------
    def _index(self) -> None:
        m = self.model
        self.vessels = {v.id: v for v in m.vessels}
        self.boundaries = {b.id: b for b in m.boundaries}
        self.valves = {v.id: v for v in m.valves}
        self.pumps = {p.id: p for p in m.pumps}
        self.inlines = {i.id: i for i in m.inlines}
        self.bindings = {b.key: b for b in m.bindings}
        self.paths = m.paths
        self.valve_ids = list(self.valves)
        vix = self._vix = {v: i for i, v in enumerate(self.valve_ids)}
        self.pump_ids = list(self.pumps)
        pix = {p: i for i, p in enumerate(self.pump_ids)}
        # per path: valve indices, pump indices, inline delta T, leak positions by pipe
        self._pv = [tuple(vix[e] for e in p.element_ids if e in vix) for p in self.paths]
        self._pp = [tuple(pix[e] for e in p.element_ids if e in pix) for p in self.paths]
        self._dt = [sum(element_rise(e, self.inlines, self.pumps) for e in p.element_ids) for p in self.paths]
        self._pipe_paths: dict[str, list[tuple[int, int]]] = {}  # pipe -> [(path index, pipe position)]
        for i, p in enumerate(self.paths):
            for k, pid in enumerate(p.pipe_ids):
                self._pipe_paths.setdefault(pid, []).append((i, k))
        self._pipe_ref: dict[str, float] = {}
        for pid, refs in self._pipe_paths.items():
            w = [self._weight(self.paths[i]) for i, _ in refs]
            start = [x for (i, _), x in zip(refs, w) if self._starts_flowing(i)]
            self._pipe_ref[pid] = sum(start) or sum(w) or 1.0
        self._relief = {v.id: next((i for i, p in enumerate(self.paths) if p.relief and v.id in p.element_ids), None)
                        for v in m.valves if v.role == "relief"}
        tags = [v.tag for v in m.valves if v.tag]
        self._relief_key = {vid: (v.tag if v.tag and tags.count(v.tag) == 1 else f"{v.tag} [{vid}]" if v.tag else vid)
                            for vid, v in self.valves.items() if v.role == "relief"}
        self._ctl = {c.valve_id: c for c in m.controllers}
        self._trip_of = {t.binding_key: t for t in m.trips}
        self._pipe_at: dict[str, tuple[int, int]] = {}  # pipe binding key -> (path index, pipe position)
        self._pipe_temp = {}
        for b in m.bindings:
            if b.target_kind == "pipe":
                i, k = next((i, k) for i, k in self._pipe_paths[b.target_id] if not self.paths[i].relief)
                p = self.paths[i]
                self._pipe_at[b.key] = (i, k)
                self._pipe_temp[b.key] = (p.from_id, sum(element_rise(e, self.inlines, self.pumps) for e, pos
                                                         in zip(p.element_ids, p.element_pos) if pos < k))
        self._liquid_tag = {b.key: b.unit == "m3/h" for b in m.bindings if b.variable == "F"}

    @staticmethod
    def _weight(p) -> float:
        return p.nominal_gas + p.nominal_liquid * 1000.0

    def _starts_flowing(self, i: int) -> bool:
        p = self.paths[i]
        return (not p.relief and all(self.valves[e].normal_open > 0 for e in p.element_ids if e in self.valves)
                and all(self.pumps[e].duty for e in p.element_ids if e in self.pumps))

    def reset(self) -> None:
        """Back to the steady start: all faults, trips, alarms and loop states cleared."""
        m = self.model
        self.t = 0.0
        self._acc = 0.0
        self.rng = random.Random(self.seed)
        self.faults = Faults()
        self.h = {v.id: v.height_m * v.level_pct / 100 for v in m.vessels}
        self.p = {v.id: v.pressure_barg for v in m.vessels}
        self.temp = {v.id: v.temp_c for v in m.vessels}
        self.feed_rise = {b.id: 0.0 for b in m.boundaries}
        self.pos = [self.valves[v].normal_open for v in self.valve_ids]
        self.cmd = list(self.pos)
        self.running = [self.pumps[p].duty for p in self.pump_ids]
        self.relief_open = {v: False for v in self._relief}
        self.tripped: set[str] = set()  # trip binding keys latched
        self.ctl_mode = {c.id: c.mode for c in m.controllers}
        self.ctl_sp = {c.id: c.setpoint for c in m.controllers}
        self.ctl_out = {c.id: self.valves[c.valve_id].normal_open for c in m.controllers}
        self.ctl_int = {c.id: 0.0 for c in m.controllers}
        self.ratio = [1.0 if self._starts_flowing(i) else 0.0 for i in range(len(self.paths))]
        self.delivered = list(self.ratio)
        self.lagged = {k: self._true(k) for k in self.bindings}
        self.reading: dict[str, float | None] = dict(self.lagged)
        self.alarms = AlarmManager()
        for b in m.bindings:
            words = f"{b.key} {VARIABLE_WORDS[b.variable]}"
            if b.alarms:
                self.alarms.define_analog(b.key, b.alarms, words)
            if b.kind == "switch":
                trip = self._trip_of.get(b.key)
                acts = [self._tag(x) for x in (trip.close_valves + trip.stop_pumps)] if trip else []
                self.alarms.define(b.key, "TRIP", f"{b.key} trip" + (f": {', '.join(acts)}" if acts else ""))
            if b.variable != "Z":
                self.alarms.define(b.key, "BAD", f"{b.key} bad signal")
        for vid in self._relief:
            self.alarms.define(self._relief_key[vid], "LIFT", f"{self._relief_key[vid]} lifted")

    def _tag(self, item_id: str) -> str:
        for d in (self.valves, self.pumps, self.vessels):
            if item_id in d and d[item_id].tag:
                return d[item_id].tag
        return item_id

    # --- controls ----------------------------------------------------------------------
    def set_mode(self, controller_id: str, mode: str, output: float | None = None) -> None:
        self.ctl_mode[controller_id] = mode
        if output is not None:
            self.ctl_out[controller_id] = min(max(output, 0.0), 1.0)
        if mode == "auto":  # bumpless: integral picks up the current output
            c = next(c for c in self.model.controllers if c.id == controller_id)
            e = self._error(c)
            self.ctl_int[c.id] = (self.ctl_out[c.id] - self.valves[c.valve_id].normal_open) / c.kc - (e or 0.0)

    def set_setpoint(self, controller_id: str, value: float) -> None:
        self.ctl_sp[controller_id] = value

    def set_pump(self, pump_id: str, running: bool) -> None:
        self.running[self.pump_ids.index(pump_id)] = running

    def reset_trips(self) -> list[str]:
        """Unlatch trips whose switch is back to normal; returns the keys reset."""
        done = [k for k in sorted(self.tripped) if not self.alarms.is_active(f"{k}.TRIP")]
        for k in done:
            self.tripped.discard(k)
            trip = self._trip_of[k]
            for pid in trip.stop_pumps:
                self.running[self.pump_ids.index(pid)] = self.pumps[pid].duty
        return done

    def ack(self, alarm_id: str) -> bool:
        return self.alarms.ack(alarm_id, self.t)

    def ack_all(self) -> int:
        return self.alarms.ack_all(self.t)

    # --- running -----------------------------------------------------------------------
    def step(self, n: int = 1) -> None:
        for _ in range(n):
            self._step()

    def run(self, seconds: float) -> None:
        self.step(max(0, round(seconds / DT)))

    def advance(self, real_seconds: float) -> int:
        """Steps for `real_seconds` of wall time at `speed`; returns the steps taken."""
        self._acc += real_seconds * self.speed
        n = int(self._acc / DT)
        self._acc -= n * DT
        if n > MAX_ADVANCE_STEPS:  # a long pause (tab asleep) does not replay hours at once
            n = MAX_ADVANCE_STEPS
        self.step(n)
        return n

    def _step(self) -> None:
        self._sense()
        self._control()
        self._move_valves()
        self._flows()
        self._balances()
        self.t += DT
        self._alarm()

    def _sense(self) -> None:
        a = min(DT / SENSOR_LAG_S, 1.0)
        for key, b in self.bindings.items():
            true = self._true(key)
            lag = self.lagged[key] + (true - self.lagged[key]) * a
            self.lagged[key] = lag
            noise = self.rng.gauss(0.0, NOISE_PCT / 100 * (b.hi - b.lo)) if b.kind != "switch" else 0.0
            fault = self.faults.sensor.get(key)
            if fault is None:
                self.reading[key] = lag + noise
            elif fault[0] == "frozen":
                self.reading[key] = fault[1]
            elif fault[0] == "drift":
                self.reading[key] = lag + noise + fault[1] * (self.t - fault[2]) * (b.hi - b.lo) / 100
            else:
                self.reading[key] = None

    def _error(self, c) -> float | None:
        b = self.bindings[c.binding_key]
        pv = self.reading[c.binding_key]
        return None if pv is None else c.action * (pv - self.ctl_sp[c.id]) / (b.hi - b.lo)

    def _control(self) -> None:
        for c in self.model.controllers:
            if self.ctl_mode[c.id] == "auto":
                e = self._error(c)
                if e is not None:  # bad PV: output held
                    bias = self.valves[c.valve_id].normal_open
                    integral = self.ctl_int[c.id] + e * DT / c.ti_s
                    out = bias + c.kc * (e + integral)
                    if 0.0 <= out <= 1.0:  # anti-windup: integrate only while unsaturated
                        self.ctl_int[c.id] = integral
                    self.ctl_out[c.id] = min(max(out, 0.0), 1.0)
        for key, trip in self._trip_of.items():
            b = self.bindings[key]
            pct = (self.lagged[key] - b.lo) / (b.hi - b.lo) * 100
            lim = LIMITS_PCT[b.limit]
            if (pct > lim if b.limit in ("H", "HH") else pct < lim) and key not in self.tripped:
                self.tripped.add(key)
                for pid in trip.stop_pumps:
                    self.running[self.pump_ids.index(pid)] = False

    def _move_valves(self) -> None:
        closed = {v for k in self.tripped for v in self._trip_of[k].close_valves}
        for i, vid in enumerate(self.valve_ids):
            v = self.valves[vid]
            if v.role == "relief":
                path = self._relief[vid]
                prot = self.paths[path].from_id if path is not None else None
                if prot is not None and v.set_pressure_barg:
                    pv = self.p[prot]
                    if pv >= v.set_pressure_barg:
                        self.relief_open[vid] = True
                    elif pv <= RESEAT_X * v.set_pressure_barg:
                        self.relief_open[vid] = False
                self.pos[i] = 1.0 if self.relief_open[vid] else 0.0
                continue
            cmd = self.ctl_out[self._ctl[vid].id] if vid in self._ctl else v.normal_open
            if vid in closed:
                cmd = 0.0
            cmd = self.faults.valve_command.get(vid, cmd)
            self.cmd[i] = cmd
            if vid in self.faults.valve_stuck:
                self.pos[i] = self.faults.valve_stuck[vid]
            else:
                self.pos[i] += (cmd - self.pos[i]) * min(DT / v.stroke_s, 1.0)

    def _station_p(self, sid: str | None) -> float:
        if sid is None:
            return 0.0
        return self.p[sid] if sid in self.p else self.boundaries[sid].pressure_barg

    def _flows(self) -> None:
        pos, running, faults = self.pos, self.running, self.faults
        leaks = faults.leak
        for i, p in enumerate(self.paths):
            pv = self._pv[i]
            opening = min(pos[j] for j in pv) / p.open_ref if pv else 1.0
            pf, head = 1.0, 0.0
            for j in self._pp[i]:
                pid = self.pump_ids[j]
                f = (faults.pump_factor.get(pid, 1.0) if running[j] else 0.0)
                if f and pid in faults.pump_noise:
                    f *= max(0.0, 1.0 + self.rng.gauss(0.0, faults.pump_noise[pid]))
                pf *= f
                head += self.pumps[pid].head_bar * f
            if opening <= 0 or pf <= 0 or p.id in faults.blocked:
                r = 0.0
            else:
                dp = self._station_p(p.from_id) + head - self._station_p(p.to_id)
                dp_nom = p.dp_nom_bar
                drive = math.sqrt(max(dp, 0.0) / dp_nom) if dp_nom and dp_nom > 0 else (1.0 if dp > -0.5 else 0.0)
                r = opening * pf * drive
                if p.from_id in self.boundaries:
                    r *= faults.feed_factor.get(p.from_id, 1.0)
                if p.phase == "liquid" and p.from_id in self.vessels:
                    v = self.vessels[p.from_id]
                    r *= min(1.0, self.h[v.id] / v.height_m / LOW_LEVEL_CUTOFF)
            self.ratio[i] = r
            d = r
            if leaks:
                for pid in p.pipe_ids:
                    if pid in leaks:
                        d = max(0.0, d - leaks[pid])
            self.delivered[i] = d

    def _balances(self) -> None:
        gin = dict.fromkeys(self.vessels, 0.0)
        gout, lin, lout, heat = dict(gin), dict(gin), dict(gin), dict(gin)
        weight = dict(gin)
        for b, cur in self.feed_rise.items():  # ramps back to 0 once the fault is cleared
            rise = self.faults.feed_temp_rise.get(b, 0.0)
            self.feed_rise[b] = cur + max(-0.5 * DT, min(0.5 * DT, rise - cur))  # 0.5 degC/s ramp
        for i, p in enumerate(self.paths):
            r, d = self.ratio[i], self.delivered[i]
            if r == 0 and d == 0:
                continue
            if p.from_id in gout:
                gout[p.from_id] += r * p.nominal_gas
                lout[p.from_id] += r * p.nominal_liquid
            if p.to_id in gin:
                g, liq = d * p.nominal_gas, d * p.nominal_liquid
                gin[p.to_id] += g
                lin[p.to_id] += liq
                w = g + liq * LIQUID_HEAT_WEIGHT
                weight[p.to_id] += w
                heat[p.to_id] += w * (self._source_temp(p.from_id) + self._dt[i])
        for vid, v in self.vessels.items():
            dv = (lin[vid] - lout[vid]) * DT
            if not v.level_held:
                h = self.h[vid]
                self.h[vid] = min(max(h + dv / surface_area(v, h), 0.0), v.height_m)
            else:
                dv = 0.0
            if not v.gas_held:
                vg = max(v.volume_m3 - liquid_volume(v, self.h[vid]), MIN_GAS_FRACTION * v.volume_m3)
                p_abs = self.p[vid] + P_STD
                p_abs += (P_STD * (gin[vid] - gout[vid]) * DT + p_abs * dv) / vg
                self.p[vid] = max(p_abs - P_STD, -0.9)
            if weight[vid] > 0:
                self.temp[vid] += (heat[vid] / weight[vid] - self.temp[vid]) * DT / TEMP_LAG_S

    def _source_temp(self, sid: str) -> float:
        if sid in self.temp:
            return self.temp[sid]
        return self.boundaries[sid].temp_c + self.feed_rise[sid]

    # --- values --------------------------------------------------------------------------
    def _true(self, key: str) -> float:
        b = self.bindings[key]
        tid = b.target_id
        if b.variable == "Z":
            return self.pos[self._vix[tid]] * 100
        if b.variable == "L":
            v = self.vessels[tid]
            return self.h[tid] / v.height_m * 100
        if b.variable == "P":
            return self.p[tid] if b.target_kind == "vessel" else self._pipe_pressure(key)
        if b.variable == "T":
            if b.target_kind == "vessel":
                return self.temp[tid]
            src, rise = self._pipe_temp[key]
            return self._source_temp(src) + rise
        return self._pipe_flow(tid, self._liquid_tag[key]) * 3600

    def _pipe_pressure(self, key: str) -> float:
        i, k = self._pipe_at[key]
        p = self.paths[i]
        opening = {self.valve_ids[j]: self.pos[j] for j in self._pv[i]}
        head = {}
        for j in self._pp[i]:
            pid = self.pump_ids[j]
            head[pid] = self.pumps[pid].head_bar * (self.faults.pump_factor.get(pid, 1.0) if self.running[j] else 0.0)
        return pipe_pressure(p, k, self._station_p(p.from_id), self._station_p(p.to_id), opening, head, self.valves)

    def _pipe_flow(self, pipe_id: str, liquid: bool) -> float:
        total = 0.0
        for i, k in self._pipe_paths.get(pipe_id, ()):
            p = self.paths[i]
            r = self.delivered[i] if self._after_leak(p, k) else self.ratio[i]
            total += r * (p.nominal_liquid if liquid else p.nominal_gas)
        return total

    def _after_leak(self, p, k: int) -> bool:
        return any(pid in self.faults.leak for pid in p.pipe_ids[:k])

    def _alarm(self) -> None:
        t = self.t
        for key, b in self.bindings.items():
            val = self.reading[key]
            if b.variable != "Z":
                self.alarms.set(f"{key}.BAD", val is None, t)
            if b.alarms:
                self.alarms.update_analog(key, None if val is None else (val - b.lo) / (b.hi - b.lo) * 100, t)
            if b.kind == "switch":  # in past the limit, out once back inside by the deadband
                aid = f"{key}.TRIP"
                pct = (self.lagged[key] - b.lo) / (b.hi - b.lo) * 100
                lim = LIMITS_PCT[b.limit]
                if self.alarms.is_active(aid):
                    lim += -DEADBAND_PCT if b.limit in ("H", "HH") else DEADBAND_PCT
                self.alarms.set(aid, pct > lim if b.limit in ("H", "HH") else pct < lim, t)
        for vid, is_open in self.relief_open.items():
            self.alarms.set(f"{self._relief_key[vid]}.LIFT", is_open, t)

    # --- views ---------------------------------------------------------------------------
    def value(self, key: str) -> float | None:
        return self.reading[key]

    def true_value(self, key: str) -> float:
        return self._true(key)

    def pipe_flow_pct(self, pipe_id: str) -> float:
        refs = self._pipe_paths.get(pipe_id, ())
        flow = sum(self.ratio[i] * self._weight(self.paths[i]) for i, _ in refs)
        return flow / self._pipe_ref[pipe_id] * 100 if refs else 0.0

    def snapshot(self) -> Snapshot:
        items: dict[str, ItemState] = {}
        for vid, v in self.vessels.items():
            items[vid] = ItemState(level_pct=round(self.h[vid] / v.height_m * 100, 2),
                                   pressure_barg=round(self.p[vid], 3), temp_c=round(self.temp[vid], 2))
        for i, vid in enumerate(self.valve_ids):
            items[vid] = ItemState(opening_pct=round(self.pos[i] * 100, 1))
        for i, pid in enumerate(self.pump_ids):
            items[pid] = ItemState(running=self.running[i])
        for pid in self._pipe_paths:
            items[pid] = ItemState(flow_pct=round(self.pipe_flow_pct(pid), 1))
        tags = {}
        for key, b in self.bindings.items():
            val = self.reading[key]
            tags[key] = TagValue(value=None if val is None else round(val, 3),
                                 quality="bad" if val is None else "good", unit=b.unit)
        return Snapshot(t_s=round(self.t, 2), items=items, tags=tags, alarms=self.alarms.states())
