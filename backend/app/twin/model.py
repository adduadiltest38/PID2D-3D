"""`build_model(scene, graph) -> TwinModel`: the process network the twin simulates.

Stations hold inventory or fix a boundary condition: vessels (separators, drums, tanks ...) and
boundaries (off-sheet connectors, wellheads). Flow paths are directed runs of process pipes from
one station to the next, chained through valves, pumps and inline equipment (pipe from_id -> to_id
as drawn). Start values are chosen so the plant is steady: level 50 %, a nominal pressure per
vessel stage, and every vessel's in- and outflows balanced per phase.

Instruments are bound to what they measure from their ISA letters (first letter = variable) and
the graph around them (BFS, at most 3 hops; a tap measures its pipe). Anything that cannot be bound
honestly is listed in `unbound` with the reason; nothing is invented to fill the gap.
"""
import math
import re
from collections import defaultdict, deque
from collections.abc import Callable

from app.schemas.graph import NodeKind, PIDGraph
from app.schemas.scene import PartType, SceneEquipment, ScenePipe, SceneSpec
from app.twin.alarms import DEADBAND_PCT, LIMITS_PCT
from app.twin.schema import (
    Binding,
    Boundary,
    Controller,
    Inline,
    Path,
    Pump,
    Trip,
    TwinMeta,
    TwinModel,
    Unbound,
    Valve,
    Vessel,
)

HOPS = 3
LIQUID_RESIDENCE_S = 300.0  # liquid held at 50 % level / nominal liquid throughput
GAS_TURNOVER_S = 60.0  # gas inventory at start / nominal gas throughput
FIRST_STAGE_BARG = 20.0  # vessels fed from a battery limit
STAGE_DROP_X = 0.4  # next vessel downstream (no machine between): 0.4 x the pressure upstream
MIN_STAGE_BARG = 0.5
PUMP_LIFT_BAR = 10.0  # vessel behind a pump: upstream pressure + this
COMPRESSION_RATIO = 3.0  # vessel behind a compressor: 3 x the upstream absolute pressure
COMPRESSOR_RISE_C = 40.0
FEED_P_X, FEED_DP_BAR = 2.5, 5.0  # feed boundary = 2.5 x the vessel it feeds + 5 bar (above relief set)
FEED_TEMP_C = 40.0
MIN_DP_BAR = 0.5  # below this a path's flow is not pressure-driven
PUMP_HEAD_MIN_BAR = 5.0
P_RANGE_X = 1.5  # pressure range = 0 .. 1.5 x start value (alarm H at 1.2 x, HH at 1.35 x)
T_RANGE_X = 2.0  # temperature range = 0 .. 2 x start value
F_RANGE_X = 1.5  # flow range = 0 .. 1.5 x start value
PSV_SET_X = 1.4  # relief set pressure = 1.4 x start pressure (93 % of the transmitter range)
PSV_MIN_MARGIN_BAR = 1.0  # set pressure at least this above the start pressure
RELIEF_CAPACITY_X = 1.5  # relief capacity vs the vessel's nominal gas throughput
BOUNDARY_LIQUID_VELOCITY = 1.5  # m/s, boundary -> boundary lines (no vessel to size from)
MAX_PATH_PIPES = 60
MAX_PATHS_PER_STATION = 400
MAX_PATHS = 3000
MAX_EXPANSIONS_PER_STATION = 20000  # dead-end branches count too
STROKE_S = {"control": 3.0, "shutdown": 1.5, "manual": 1.0, "check": 0.5, "relief": 0.25}
LOOP_TUNING = {"L": (2.0, 300.0), "P": (1.0, 60.0), "F": (0.4, 5.0)}  # (kc, ti_s)
INLINE_DELTA_T = {"heater": 25.0, "cooler": -20.0, "other": 0.0}

GAS_WORDS = ("gas", "vapor", "vapour", "flare", "vent", "fuel", "steam", "air")
LIQUID_WORDS = ("liquid", "condensate", "water", "oil", "drain", "crude", "glycol")
VESSEL_WORDS = ("separator", "scrubber", "drum", "tank", "vessel", "receiver", "column", "tower",
                "knock", "accumulator", "slug", "flash", "treater", "settler")
FEED_WORDS = ("wellhead", "well_head", "well head", "christmas")
HEATER_WORDS = ("heater", "furnace", "reboiler")
COOLER_WORDS = ("cooler", "exchanger", "condenser", "chiller")
RELIEF_PREFIXES = {"PSV", "PRV", "RV", "PSE", "TSV", "PVSV"}  # not SV: often a solenoid valve
CONTROL_PREFIXES = {"LV", "PV", "FV", "TV", "LCV", "PCV", "FCV", "TCV"}  # not HV: often a hand valve
SHUTDOWN_PREFIXES = {"SDV", "ESDV", "XV", "USV", "SSV", "BSDV", "ESV"}
STATION_KINDS = {"vessel", "boundary"}


# --- vessel geometry (also used by the engine) ----------------------------------------

def liquid_volume(v: Vessel, h: float) -> float:
    """Liquid volume (m3) at height h (m) above the vessel bottom."""
    h = min(max(h, 0.0), v.height_m)
    if v.shape == "horizontal":
        r = v.diameter_m / 2
        seg = r * r * math.acos((r - h) / r) - (r - h) * math.sqrt(max(0.0, 2 * r * h - h * h))
        return seg * v.length_m
    return v.volume_m3 * h / v.height_m


def surface_area(v: Vessel, h: float) -> float:
    """Liquid surface area (m2) at height h; horizontal vessels floored at 10 % of the widest."""
    if v.shape == "horizontal":
        d = v.diameter_m
        h = min(max(h, 0.0), d)
        return max(2 * math.sqrt(h * (d - h)), 0.1 * d) * v.length_m
    return v.volume_m3 / v.height_m


def _vessel_shape(eq: SceneEquipment) -> tuple[str, float, float, float, float]:
    """(shape, diameter, liquid height span, length, volume) from the scene body."""
    sx, sy, sz = eq.size
    if eq.part == PartType.vessel_h:
        d, length = eq.diameter_m or sy, eq.length_m or sx
        return "horizontal", d, d, length, math.pi * d * d / 4 * length
    if eq.part == PartType.vessel_v:
        d, height = eq.diameter_m or sx, eq.length_m or sz
        return "vertical", d, height, height, math.pi * d * d / 4 * height
    return "box", math.sqrt(sx * sy), sz, sz, sx * sy * sz


# --- classification --------------------------------------------------------------------

def _prefix(tag: str | None) -> str:
    m = re.match(r"\s*([A-Za-z]+)", tag or "")
    return m.group(1).upper() if m else ""


def equipment_role(eq: SceneEquipment) -> str:
    """vessel | pump | compressor | feed | heater | cooler | other."""
    sub = (eq.subtype or "").lower()
    if "compressor" in sub or eq.part == PartType.compressor:
        return "compressor"
    if "pump" in sub or eq.part == PartType.pump:
        return "pump"
    if any(w in sub for w in FEED_WORDS):
        return "feed"
    if any(w in sub for w in HEATER_WORDS):
        return "heater"
    if any(w in sub for w in COOLER_WORDS):
        return "cooler"
    if eq.part in (PartType.vessel_h, PartType.vessel_v) or any(w in sub for w in VESSEL_WORDS):
        return "vessel"
    return "other"


def valve_role(subtype: str | None, tag: str | None) -> str:
    sub, pre = (subtype or "").lower(), _prefix(tag)
    if any(w in sub for w in ("relief", "safety", "psv", "prv", "rupture")) or pre in RELIEF_PREFIXES:
        return "relief"
    if "check" in sub or "non_return" in sub or "non-return" in sub:
        return "check"
    if "control" in sub or pre in CONTROL_PREFIXES:
        return "control"
    if any(w in sub for w in ("shutdown", "esd", "sdv")) or pre in SHUTDOWN_PREFIXES:
        return "shutdown"
    return "manual"


def _service_phase(pipes: list[ScenePipe]) -> str | None:
    for p in pipes:
        text = (p.service or "").lower()
        if any(w in text for w in GAS_WORDS):
            return "gas"
        if any(w in text for w in LIQUID_WORDS):
            return "liquid"
    return None


def _nice(x: float) -> float:
    """Round up to 2 significant digits (transmitter ranges)."""
    if x <= 0:
        return 1.0
    mag = 10 ** math.floor(math.log10(x) - 1)
    return round(math.ceil(x / mag - 1e-9) * mag, 6)


# --- builder ---------------------------------------------------------------------------

class _Builder:
    def __init__(self, scene: SceneSpec, graph: PIDGraph):
        self.scene, self.graph = scene, graph
        self.nodes = {n.id: n for n in graph.nodes}
        self.adj: dict[str, set[str]] = defaultdict(set)
        for e in graph.edges:
            self.adj[e.from_].add(e.to)
            self.adj[e.to].add(e.from_)
        self.notes: list[str] = []
        self.unbound: list[Unbound] = []
        self.kind: dict[str, str] = {}  # item id -> vessel | boundary | valve | pump | inline | pass
        self.eq = {e.id: e for e in scene.equipment}
        self.vessels: dict[str, Vessel] = {}
        self.boundaries: dict[str, Boundary] = {}
        self.pumps: dict[str, Pump] = {}
        self.inlines: dict[str, Inline] = {}
        self.valves: dict[str, Valve] = {}
        self.paths: list[Path] = []

    # stations and elements
    def classify(self) -> None:
        for eq in self.scene.equipment:
            role = equipment_role(eq)
            if role == "vessel":
                shape, d, h, length, vol = _vessel_shape(eq)
                v = self.vessels[eq.id] = Vessel(id=eq.id, tag=eq.tag, shape=shape, diameter_m=d, height_m=h,
                                                 length_m=length, volume_m3=vol, pressure_barg=0.0,
                                                 temp_c=FEED_TEMP_C)
                if "tank" in (eq.subtype or "").lower():
                    v.gas_held = True
                    v.notes.append("atmospheric tank: vented, pressure held at 0 barg")
                self.kind[eq.id] = "vessel"
            elif role == "feed":
                self.boundaries[eq.id] = Boundary(id=eq.id, tag=eq.tag, role="none", pressure_barg=0.0,
                                                  temp_c=FEED_TEMP_C)
                self.kind[eq.id] = "boundary"
            elif role in ("pump", "compressor"):
                self.pumps[eq.id] = Pump(id=eq.id, tag=eq.tag, kind=role, head_bar=PUMP_HEAD_MIN_BAR,
                                         delta_t_c=COMPRESSOR_RISE_C if role == "compressor" else 0.0)
                self.kind[eq.id] = "pump"
            else:
                kind = role if role in ("heater", "cooler") else "other"
                self.inlines[eq.id] = Inline(id=eq.id, tag=eq.tag, kind=kind, delta_t_c=INLINE_DELTA_T[kind])
                self.kind[eq.id] = "inline"
        for m in self.scene.markers:
            if m.kind == "connector":
                self.boundaries[m.id] = Boundary(id=m.id, tag=m.tag, role="none", pressure_barg=0.0,
                                                 temp_c=FEED_TEMP_C)
                self.kind[m.id] = "boundary"
            else:
                self.kind[m.id] = "pass"
        for v in self.scene.valves:
            role = valve_role(v.subtype, v.tag)
            self.valves[v.id] = Valve(id=v.id, tag=v.tag, role=role, stroke_s=STROKE_S[role],
                                      normal_open=0.0 if role == "relief" else (0.5 if role == "control" else 1.0))
            self.kind[v.id] = "valve"
        for i in self.scene.instruments:
            self.kind.setdefault(i.id, "pass")
        self._standby_pumps()

    def _standby_pumps(self) -> None:
        """Pumps sharing a tag stem (P-201A / P-201B): the first is duty, the rest standby."""
        groups: dict[str, list[Pump]] = defaultdict(list)
        for p in self.pumps.values():
            if p.tag and (m := re.match(r"(.*\d)[A-Za-z]$", p.tag.strip())):
                groups[m.group(1)].append(p)
        for stem, group in groups.items():
            if len(group) > 1:
                for p in sorted(group, key=lambda p: p.tag)[1:]:
                    p.duty = False
                self.notes.append(f"{stem}: {sorted(group, key=lambda p: p.tag)[0].tag} duty, others standby")

    # paths
    def find_paths(self) -> None:
        out: dict[str, list[ScenePipe]] = defaultdict(list)
        for p in self.scene.pipes:
            if p.kind == "process" and p.from_id != p.to_id:
                out[p.from_id].append(p)
        raw: list[tuple[str, str, list[ScenePipe], list[str], list[int]]] = []
        capped = False
        for start in sorted(i for i, k in self.kind.items() if k in STATION_KINDS):
            found: list = []
            stack = [(start, [], [], [], {start})]
            budget = MAX_EXPANSIONS_PER_STATION
            while stack and len(found) < MAX_PATHS_PER_STATION and budget > 0:
                budget -= 1
                node, pipes, elems, pos, seen = stack.pop()
                for pipe in reversed(out[node]):
                    nxt, k = pipe.to_id, self.kind.get(pipe.to_id)
                    if nxt in seen or k is None:
                        continue
                    if k in STATION_KINDS:
                        found.append((start, nxt, [*pipes, pipe], elems, pos))
                    elif len(pipes) < MAX_PATH_PIPES:
                        here = len(pipes)
                        e2, p2 = (([*elems, nxt], [*pos, here]) if k in ("valve", "pump", "inline")
                                  else (elems, pos))
                        stack.append((nxt, [*pipes, pipe], e2, p2, seen | {nxt}))
            capped |= bool(stack)
            raw.extend(found)
            if len(raw) >= MAX_PATHS:
                capped = True
                raw = raw[:MAX_PATHS]
                break
        if capped:
            self.notes.append("flow path search capped; some parallel routes left out")
        for i, (a, b, pipes, elems, pos) in enumerate(raw, 1):
            relief = any(self.valves[e].role == "relief" for e in elems if e in self.valves)
            self.paths.append(Path(id=f"p{i}", from_id=a, to_id=b, phase=self._phase(a, b, pipes, elems, relief),
                                   pipe_ids=[p.id for p in pipes], element_ids=elems, element_pos=pos,
                                   relief=relief))
        self._lone_relief_valves()

    def _phase(self, a: str, b: str, pipes: list[ScenePipe], elems: list[str], relief: bool) -> str:
        """Strongest evidence first: relief / compressor / pump on the path, the line's service, the
        control valve's letters (PCV vs LV), the destination's name, then where the outlet leaves
        the vessel (3D nozzle height, else the drawing)."""
        if relief:
            return "gas"
        if a not in self.vessels and b in self.vessels:
            return "mixed"  # a feed: carries what the vessel separates
        machines = {self.pumps[e].kind for e in elems if e in self.pumps}
        if "compressor" in machines:
            return "gas"
        if "pump" in machines:
            return "liquid"
        if svc := _service_phase(pipes):
            return svc
        letters = {_prefix(self.valves[e].tag)[:1] for e in elems
                   if e in self.valves and self.valves[e].role == "control"}
        if letters == {"P"}:
            return "gas"
        if letters == {"L"}:
            return "liquid"
        dest = (self.boundaries[b].tag or "").lower() if b in self.boundaries else ""
        if any(w in dest for w in GAS_WORDS) or "compressor" in dest:
            return "gas"
        if any(w in dest for w in LIQUID_WORDS):
            return "liquid"
        if a not in self.vessels:
            return "liquid"
        eq = self.eq[a]
        dz = pipes[0].points[0][2] - eq.position[2]
        if abs(dz) > 0.1 * eq.size[2]:
            return "gas" if dz > 0 else "liquid"
        here, there = self.nodes.get(a), self.nodes.get(pipes[0].to_id)
        if here and there and here.bbox and there.bbox:  # page y grows downward
            return "gas" if (there.bbox.y0 + there.bbox.y1) < (here.bbox.y0 + here.bbox.y1) else "liquid"
        return "liquid"

    def _lone_relief_valves(self) -> None:
        """Relief valves on no path relieve the nearest vessel to atmosphere."""
        on_path = {e for p in self.paths for e in p.element_ids}
        n = len(self.paths)
        for v in self.valves.values():
            if v.role != "relief" or v.id in on_path:
                continue
            vessel = self.nearest(v.id, lambda x: x in self.vessels)
            if vessel is None:
                v.note = "no vessel within 3 hops to protect"
                continue
            n += 1
            self.paths.append(Path(id=f"p{n}", from_id=vessel, to_id=None, phase="gas", element_ids=[v.id],
                                   element_pos=[0], relief=True))
            v.note = "no outlet pipe drawn: relieves to atmosphere"

    # normal positions, pressures, nominal flows
    def _active(self, p: Path) -> bool:
        if p.relief:
            return False
        valves_ok = all(self.valves[e].normal_open > 0 for e in p.element_ids if e in self.valves)
        pumps_ok = all(self.pumps[e].duty for e in p.element_ids if e in self.pumps)
        return valves_ok and pumps_ok

    def bypasses(self) -> None:
        """Same station pair as a control-valve path, but no control valve: its own manual valves are
        a bypass, normally closed."""
        groups: dict[tuple, list[Path]] = defaultdict(list)
        for p in self.paths:
            if not p.relief:
                groups[(p.from_id, p.to_id)].append(p)
        for group in groups.values():
            cv_paths = [p for p in group if any(self.valves.get(e) and self.valves[e].role == "control"
                                                for e in p.element_ids)]
            if not cv_paths:
                continue
            on_cv = {e for p in cv_paths for e in p.element_ids}
            for p in group:
                if p in cv_paths:
                    continue
                for e in p.element_ids:
                    v = self.valves.get(e)
                    if v and v.role == "manual" and e not in on_cv:
                        v.normal_open, v.note = 0.0, "bypass around a control valve: normally closed"

    def stage_pressures(self) -> list[str]:
        """Vessels in flow order (Kahn over vessel -> vessel paths) with their start pressure: first
        stage 20 barg, then 0.4 x upstream, + 10 bar behind a pump, 3 x absolute behind a
        compressor (highest feed wins); tanks stay atmospheric."""
        succ: dict[str, set[str]] = defaultdict(set)
        indeg = dict.fromkeys(self.vessels, 0)
        links = [p for p in self.paths if not p.relief and p.from_id in self.vessels and p.to_id in self.vessels]
        for p in links:
            if p.to_id not in succ[p.from_id]:
                succ[p.from_id].add(p.to_id)
                indeg[p.to_id] += 1
        queue = deque(sorted(v for v, d in indeg.items() if d == 0))
        order = []
        while queue:
            v = queue.popleft()
            order.append(v)
            for w in sorted(succ[v]):
                indeg[w] -= 1
                if indeg[w] == 0:
                    queue.append(w)
        rest = sorted(set(self.vessels) - set(order))
        if rest:
            self.notes.append("recycle loop between vessels: " + ", ".join(self._label(v) for v in rest))
        order += rest
        done: set[str] = set()
        for vid in order:
            v = self.vessels[vid]
            feeds = [self._stage_after(p) for p in links if p.to_id == vid and p.from_id in done]
            v.pressure_barg = 0.0 if v.gas_held else round(max(feeds, default=FIRST_STAGE_BARG), 3)
            done.add(vid)
        return order

    def _stage_after(self, p: Path) -> float:
        up = self.vessels[p.from_id].pressure_barg
        machines = {self.pumps[e].kind for e in p.element_ids if e in self.pumps}
        if "compressor" in machines:
            return (up + 1.01325) * COMPRESSION_RATIO - 1.01325
        if "pump" in machines:
            return up + PUMP_LIFT_BAR
        return max(up * STAGE_DROP_X, MIN_STAGE_BARG)

    def boundary_conditions(self) -> None:
        starts = defaultdict(list)
        ends = defaultdict(list)
        for p in self.paths:
            starts[p.from_id].append(p)
            if p.to_id:
                ends[p.to_id].append(p)
        for b in self.boundaries.values():
            feeds, sinks = starts[b.id], ends[b.id]
            b.role = "both" if feeds and sinks else "feed" if feeds else "sink" if sinks else "none"
            if feeds:
                down = [self.vessels[p.to_id].pressure_barg for p in feeds if p.to_id in self.vessels]
                b.pressure_barg = FEED_P_X * (max(down) if down else 2.0) + FEED_DP_BAR
            elif sinks:
                up = [self.vessels[p.from_id].pressure_barg for p in sinks if p.from_id in self.vessels]
                b.pressure_barg = round(min(up) * 0.5, 3) if up else 1.0
        for pump in self.pumps.values():
            need = [self._p(p.to_id) - self._p(p.from_id) + PUMP_HEAD_MIN_BAR
                    for p in self.paths if pump.id in p.element_ids]
            pump.head_bar = round(max([PUMP_HEAD_MIN_BAR, *need]), 3)
        for v in self.valves.values():
            if v.role == "relief":
                rel = next((p for p in self.paths if v.id in p.element_ids and p.from_id in self.vessels), None)
                if rel:
                    v.protects = rel.from_id
                    p0 = self.vessels[rel.from_id].pressure_barg
                    v.set_pressure_barg = round(max(PSV_SET_X * p0, p0 + PSV_MIN_MARGIN_BAR), 3)

    def _p(self, station: str | None) -> float:
        if station is None:
            return 0.0
        return (self.vessels.get(station) or self.boundaries[station]).pressure_barg

    def _head(self, p: Path) -> float:
        return sum(self.pumps[e].head_bar for e in p.element_ids if e in self.pumps)

    def nominal_flows(self, order: list[str]) -> None:
        for p in self.paths:
            opens = [self.valves[e].normal_open for e in p.element_ids if e in self.valves and not p.relief]
            p.open_ref = min(opens) if opens and min(opens) > 0 else 1.0
            if p.relief:
                p.dp_nom_bar = None
                continue
            dp = self._p(p.from_id) + self._head(p) - self._p(p.to_id)
            p.dp_nom_bar = round(dp, 6) if dp >= MIN_DP_BAR else None
        for p in self.paths:  # boundary -> boundary lines: sized from the pipe
            if p.from_id in self.boundaries and p.to_id in self.boundaries:
                d = next(x.diameter_m for x in self.scene.pipes if x.id == p.pipe_ids[0])
                q = math.pi * d * d / 4 * BOUNDARY_LIQUID_VELOCITY
                p.nominal_gas, p.nominal_liquid = (q * 50, 0.0) if p.phase == "gas" else (0.0, q)
        for vid in order:
            self._balance(self.vessels[vid])
        for p in self.paths:
            if p.relief and p.from_id in self.vessels:
                v = self.vessels[p.from_id]
                through = sum(x.nominal_gas for x in self.paths if x.to_id == v.id and not x.relief)
                p.nominal_gas = RELIEF_CAPACITY_X * max(through, self._gas_base(v))
                setp = next((self.valves[e].set_pressure_barg for e in p.element_ids
                             if e in self.valves and self.valves[e].set_pressure_barg), None)
                dp = (setp or 2 * v.pressure_barg) - self._p(p.to_id)
                p.dp_nom_bar = round(dp, 6) if dp >= MIN_DP_BAR else None

    def _gas_base(self, v: Vessel) -> float:
        p_abs = v.pressure_barg + 1.01325
        gas_volume = v.volume_m3 - liquid_volume(v, v.height_m * v.level_pct / 100)
        return p_abs * gas_volume / (1.01325 * GAS_TURNOVER_S)

    def _balance(self, v: Vessel) -> None:
        inflow = [p for p in self.paths if p.to_id == v.id and not p.relief]
        outflow = [p for p in self.paths if p.from_id == v.id and not p.relief]
        all_feeds = [p for p in inflow if p.from_id in self.boundaries]
        feeds = [p for p in all_feeds if self._active(p)]
        upstream = [p for p in inflow if p.from_id in self.vessels and self._active(p)]
        outs = {ph: [p for p in outflow if p.phase == ph] for ph in ("gas", "liquid")}
        active_outs = {ph: [p for p in ps if self._active(p)] for ph, ps in outs.items()}
        base_g = self._gas_base(v) if active_outs["gas"] else 0.0
        base_l = (liquid_volume(v, v.height_m * v.level_pct / 100) / LIQUID_RESIDENCE_S
                  if active_outs["liquid"] else 0.0)
        for p in all_feeds if feeds else []:  # inactive feeds (bypass) get the share they would carry
            p.nominal_gas, p.nominal_liquid = base_g / len(feeds), base_l / len(feeds)
        total_g = sum(p.nominal_gas for p in feeds + upstream)
        total_l = sum(p.nominal_liquid for p in feeds + upstream)
        for ph, total in (("gas", total_g), ("liquid", total_l)):
            if active_outs[ph]:
                share = total / len(active_outs[ph])
                for p in outs[ph]:
                    if ph == "gas":
                        p.nominal_gas = share
                    else:
                        p.nominal_liquid = share
        if not active_outs["gas"] and not v.gas_held:
            v.gas_held = True
            v.notes.append("no gas outlet on the drawing: pressure held at its start value")
        if not active_outs["liquid"]:
            v.level_held = True
            v.notes.append("no liquid outlet on the drawing: level held at its start value")
        if total_g == 0 and total_l == 0:
            v.notes.append("no inflow on the drawing")
        weights = [(p.nominal_gas + p.nominal_liquid * 100, self.path_temp(p)) for p in feeds + upstream]
        if sum(w for w, _ in weights) > 0:
            v.temp_c = round(sum(w * t for w, t in weights) / sum(w for w, _ in weights), 3)

    def path_temp(self, p: Path, upto_pipe: int | None = None) -> float:
        """Stream temperature at the path end (or right after pipe index `upto_pipe`)."""
        src = self.vessels.get(p.from_id) or self.boundaries[p.from_id]
        t = src.temp_c
        for e, pos in zip(p.element_ids, p.element_pos):
            if upto_pipe is None or pos < upto_pipe:
                t += element_rise(e, self.inlines, self.pumps)
        return t

    # graph helpers
    def nearest(self, start: str, pred: Callable[[str], bool], hops: int = HOPS) -> str | None:
        frontier, seen = [start], {start}
        for _ in range(hops):
            nxt = sorted({n for f in frontier for n in self.adj[f]} - seen)
            hits = [n for n in nxt if pred(n)]
            if hits:
                return hits[0]
            seen.update(nxt)
            frontier = nxt
        return None

    def _label(self, item_id: str) -> str:
        n = self.nodes.get(item_id)
        return f"{n.tag} [{item_id}]" if n and n.tag else item_id


def build_model(scene: SceneSpec, graph: PIDGraph) -> TwinModel:
    b = _Builder(scene, graph)
    b.classify()
    b.find_paths()
    b.bypasses()
    order = b.stage_pressures()
    b.boundary_conditions()
    b.nominal_flows(order)
    bindings, controllers, trips = _Binder(b).bind()
    b.notes.insert(0, f"{len(b.paths)} flow paths, {len(b.vessels)} vessels, {len(b.boundaries)} boundaries")
    return TwinModel(
        vessels=list(b.vessels.values()), boundaries=list(b.boundaries.values()), pumps=list(b.pumps.values()),
        inlines=list(b.inlines.values()), valves=list(b.valves.values()), paths=b.paths, bindings=bindings,
        controllers=controllers, trips=trips, unbound=b.unbound,
        meta=TwinMeta(sheet_title=scene.meta.sheet_title, source=scene.meta.source, notes=b.notes),
    )


# --- instrument bindings ---------------------------------------------------------------

def isa_letters(subtype: str | None, tag: str | None) -> str:
    """ISA letters from the subtype when they read as a function and agree with the tag's first
    letter (subtypes like "gauge" or "level" are words, not letters), else the tag prefix."""
    sub, pre = (subtype or "").strip().upper(), _prefix(tag)[:6]
    if re.fullmatch(r"[A-Z]{1,6}", sub) and not isinstance(parse_function(sub), str) and (not pre or pre[0] == sub[0]):
        return sub
    return pre or (sub if re.fullmatch(r"[A-Z]{1,6}", sub) else "")


def parse_function(letters: str) -> tuple[str, str | None] | str:
    """ISA letters -> (kind, limit) or an unbound reason. kind = measure | controller | switch."""
    first, rest = letters[0], letters[1:]
    if first not in "PLTFZ":
        return f"measured variable '{first}' not simulated"
    if len(rest) > 1 and rest[0] in "DFQK":
        return f"modifier '{rest[0]}' ({letters}) not simulated"
    if first == "Z":
        return ("measure", None)
    if rest.endswith("V"):
        return "final control element drawn as an instrument"
    if "S" in rest:
        m = re.search(r"S(HH|LL|H|L)", rest)
        return ("switch", m.group(1)) if m else f"switch {letters} has no H / L limit"
    if "C" in rest:
        return ("controller", None)
    if set(rest) <= set("TIGERAHL"):
        return ("measure", None)
    return f"function '{rest}' not simulated"


class _Binder:
    def __init__(self, b: _Builder):
        self.b = b
        self.scene_inst = {i.id: i for i in b.scene.instruments}
        self.pipe_paths: dict[str, list[Path]] = defaultdict(list)
        for p in b.paths:
            if not p.relief:
                for pid in p.pipe_ids:
                    self.pipe_paths[pid].append(p)
        self.pipes = {p.id: p for p in b.scene.pipes}
        self.controlled: dict[str, str] = {}  # control valve -> controller key
        self.assumed: set[str] = set()  # controllers whose action could not be derived

    def bind(self) -> tuple[list[Binding], list[Controller], list[Trip]]:
        b = self.b
        insts = sorted((n for n in b.graph.nodes if n.kind == NodeKind.instrument), key=lambda n: n.id)
        tag_count = defaultdict(int)
        for n in insts:
            tag_count[n.tag] += 1
        letters_of = {n.id: isa_letters(n.subtype, n.tag) for n in insts}
        to_controller = {e.from_ for e in b.graph.edges if e.service == "signal" and e.from_ in letters_of
                         and "C" in letters_of.get(e.to, "")[1:]
                         and letters_of[e.to][:1] == letters_of[e.from_][:1]}  # same variable
        bindings, controllers, trips = [], [], []
        for n in insts:
            key = n.tag if n.tag and tag_count[n.tag] == 1 else (f"{n.tag[:120]} [{n.id}]" if n.tag else n.id)
            letters = letters_of[n.id]
            if not letters:
                b.unbound.append(Unbound(id=n.id, tag=n.tag, reason="no ISA letters in subtype or tag"))
                continue
            fn = parse_function(letters)
            if isinstance(fn, str):
                b.unbound.append(Unbound(id=n.id, tag=n.tag, reason=fn))
                continue
            kind, limit = fn
            variable = letters[0]
            target = self.target(n.id, variable)
            if isinstance(target, str):
                b.unbound.append(Unbound(id=n.id, tag=n.tag, reason=target))
                continue
            target_kind, target_id = target
            start, lo, hi, unit = self.range(variable, target_kind, target_id)
            note = None
            if kind == "controller":
                ctl = self.controller(n.id, key, variable, target_kind, target_id, start)
                if isinstance(ctl, str):
                    kind, note = "measure", ctl
                else:
                    controllers.append(ctl)
                    note = "control action assumed direct" if ctl.id in self.assumed else None
            alarms: list = []
            if kind == "switch":
                trip = self.trip(n.id, key, variable, limit, target_kind, target_id)
                if trip:
                    trips.append(trip)
                else:
                    note = "alarm only: no shutdown valve or pump found to trip"
            elif variable == "Z" or "G" in letters[1:]:
                pass  # position indication / local gauge glass: no alarms
            elif n.id in to_controller:
                note = "alarms on the controller it feeds"
            else:
                pct = (start - lo) / (hi - lo) * 100
                alarms = [lim for lim in ("HH", "H") if pct < LIMITS_PCT[lim] - DEADBAND_PCT]
                alarms += [lim for lim in ("L", "LL") if pct > LIMITS_PCT[lim] + DEADBAND_PCT]
            bindings.append(Binding(id=n.id, key=key, tag=n.tag, variable=variable, unit=unit, lo=lo, hi=hi,
                                    target_id=target_id, target_kind=target_kind, kind=kind, limit=limit,
                                    alarms=alarms, note=note))
        controllers += self.implied_loops(bindings, to_controller)
        return bindings, controllers, trips

    def implied_loops(self, bindings: list[Binding], to_controller: set[str]) -> list[Controller]:
        """A transmitter wired by a signal line straight to a free control valve is a loop whose
        controller symbol is not drawn (e.g. LT-401 -> LV-401)."""
        b = self.b
        wired: dict[str, list[str]] = defaultdict(list)
        for e in b.graph.edges:
            if e.service == "signal":
                wired[e.from_].append(e.to)
        out = []
        for bd in bindings:
            if bd.kind != "measure" or bd.variable not in LOOP_TUNING or bd.id in to_controller:
                continue
            for cv in sorted(x for x in wired[bd.id] if x in b.valves and b.valves[x].role == "control"):
                start = self.range(bd.variable, bd.target_kind, bd.target_id)[0]
                ctl = self.controller(bd.id, bd.key, bd.variable, bd.target_kind, bd.target_id, start, cv=cv)
                if isinstance(ctl, Controller):
                    out.append(ctl)
                    bd.kind = "controller"
                    bd.note = f"loop implied by the signal line to {b._label(cv)}"
                    if bd.id in self.assumed:
                        bd.note += "; control action assumed direct"
                    break
        return out

    # targets
    def target(self, nid: str, variable: str) -> tuple[str, str] | str:
        b = self.b
        if variable == "Z":
            v = (b.nearest(nid, lambda x: x in b.valves and b.valves[x].role in ("shutdown", "control"))
                 or b.nearest(nid, lambda x: x in b.valves))
            return ("valve", v) if v else "no valve within 3 hops"
        tap = self.scene_inst.get(nid)
        tapped = tap.pipe_ids[0] if tap and tap.mount == "on_pipe" and tap.pipe_ids else None
        if variable in ("P", "T", "F") and tapped in self.pipe_paths:
            return ("pipe", tapped)
        if variable in ("L", "P", "T"):
            if v := b.nearest(nid, lambda x: x in b.vessels):
                return ("vessel", v)
            if variable == "L":
                return "no vessel within 3 hops"
        pipe = self.nearby_pipe(nid)
        if pipe:
            return ("pipe", pipe)
        return "no vessel or flowing pipe within 3 hops"

    def nearby_pipe(self, nid: str) -> str | None:
        """A flowing pipe between two neighbours of the instrument, else one touching the nearest
        node that has a flowing pipe."""
        adj = self.b.adj
        near = adj[nid]
        both = sorted(pid for pid in self.pipe_paths
                      if self.pipes[pid].from_id in near and self.pipes[pid].to_id in near)
        if both:
            return both[0]
        ends: dict[str, list[str]] = defaultdict(list)
        for pid in sorted(self.pipe_paths):
            ends[self.pipes[pid].from_id].append(pid)
            ends[self.pipes[pid].to_id].append(pid)
        node = self.b.nearest(nid, lambda x: x in ends and x not in self.b.vessels)
        return ends[node][0] if node else None

    def range(self, variable: str, target_kind: str, target_id: str) -> tuple[float, float, float, str]:
        """(start value, lo, hi, unit)."""
        b = self.b
        if variable in ("L", "Z"):
            start = b.vessels[target_id].level_pct if variable == "L" else b.valves[target_id].normal_open * 100
            return start, 0.0, 100.0, "%"
        if variable == "F":
            paths = self.pipe_paths[target_id]
            active = [p for p in paths if b._active(p)]
            liquid = any(p.nominal_liquid > 0 for p in paths)
            flow = sum((p.nominal_liquid if liquid else p.nominal_gas) for p in active) * 3600
            ref = flow or sum((p.nominal_liquid if liquid else p.nominal_gas) for p in paths) * 3600
            return flow, 0.0, _nice(F_RANGE_X * ref) if ref else 1.0, "m3/h" if liquid else "Sm3/h"
        if target_kind == "vessel":
            v = b.vessels[target_id]
            start = v.pressure_barg if variable == "P" else v.temp_c
        else:
            path = self.pipe_paths[target_id][0]
            if variable == "P":
                start = pipe_pressure(path, path.pipe_ids.index(target_id), b._p(path.from_id), b._p(path.to_id),
                                      {v.id: v.normal_open for v in b.valves.values()},
                                      {p.id: p.head_bar if p.duty else 0.0 for p in b.pumps.values()}, b.valves)
            else:
                start = b.path_temp(path, path.pipe_ids.index(target_id))
        unit = "barg" if variable == "P" else "degC"
        return start, 0.0, _nice((P_RANGE_X if variable == "P" else T_RANGE_X) * max(start, 1.0)), unit

    # loops and trips
    def controller(self, nid: str, key: str, variable: str, target_kind: str, target_id: str,
                   start: float, cv: str | None = None) -> Controller | str:
        b = self.b
        if variable not in LOOP_TUNING:
            return "temperature / position loops not simulated: indicator only"
        cv = cv or b.nearest(nid, lambda x: x in b.valves and b.valves[x].role == "control")
        if cv is None:
            return "no control valve within 3 hops: indicator only"
        if cv in self.controlled:
            return f"valve {b._label(cv)} already controlled by {self.controlled[cv]}: indicator only"
        cv_paths = [p for p in b.paths if cv in p.element_ids and not p.relief]
        if not cv_paths:
            return f"control valve {b._label(cv)} not on a flow path: indicator only"
        action, assumed = 1, False
        if target_kind == "vessel":
            if any(p.from_id == target_id for p in cv_paths):
                action = 1
            elif any(p.to_id == target_id for p in cv_paths):
                action = -1
            else:
                assumed = True
        else:
            shared = [p for p in cv_paths if target_id in p.pipe_ids]
            if variable == "F":
                action = -1
            elif shared:
                p = shared[0]
                upstream = p.pipe_ids.index(target_id) <= p.element_pos[p.element_ids.index(cv)]
                action = 1 if upstream else -1
            else:
                assumed = True
        kc, ti = LOOP_TUNING[variable]
        self.controlled[cv] = key
        if assumed:
            self.assumed.add(nid)
        return Controller(id=nid, binding_key=key, valve_id=cv, action=action, kc=kc, ti_s=ti, setpoint=start)

    def trip(self, nid: str, key: str, variable: str, limit: str, target_kind: str, target_id: str) -> Trip | None:
        b = self.b
        high = limit in ("H", "HH")
        sdv, pumps = self._shutdown_valves, self._pumps
        close, stop = [], []
        if target_kind == "vessel":
            inflow = [p for p in b.paths if p.to_id == target_id and not p.relief]
            liq_out = [p for p in b.paths if p.from_id == target_id and p.phase == "liquid" and not p.relief]
            if high:
                close = sdv(inflow)
                stop = [] if close else pumps(inflow)
            elif variable == "L":
                stop, close = pumps(liq_out), sdv(liq_out)
            else:
                close = sdv(inflow)
        elif target_kind == "pipe":
            paths = self.pipe_paths[target_id]
            if variable == "F" and not high:
                stop = pumps(paths)
            close = [] if stop else sdv(paths)
        if not close and not stop:
            near = b.nearest(nid, lambda x: (x in b.valves and b.valves[x].role == "shutdown") or x in b.pumps)
            if near in b.pumps:
                stop = [near]
            elif near:
                close = [near]
        if not close and not stop:
            return None
        return Trip(id=nid, binding_key=key, close_valves=close, stop_pumps=stop)

    def _shutdown_valves(self, paths: list[Path]) -> list[str]:
        valves = self.b.valves
        return sorted({e for p in paths for e in p.element_ids if e in valves and valves[e].role == "shutdown"})

    def _pumps(self, paths: list[Path]) -> list[str]:
        return sorted({e for p in paths for e in p.element_ids if e in self.b.pumps})


def element_rise(item_id: str, inlines: dict[str, Inline], pumps: dict[str, Pump]) -> float:
    """Temperature change across an inline item (heater / cooler) or machine (compressor)."""
    if item_id in inlines:
        return inlines[item_id].delta_t_c
    if item_id in pumps:
        return pumps[item_id].delta_t_c
    return 0.0


def pipe_pressure(path: Path, k: int, p_from: float, p_to: float, opening: dict[str, float],
                  head: dict[str, float], valves: dict[str, Valve]) -> float:
    """Pressure seen at pipe index k of a path: walking from the from-station, a pump / compressor
    adds its (effective) head; a control valve, or any valve nearly shut, drops it to the
    to-station's pressure (physics-lite: no line losses)."""
    p = p_from
    for e, pos in zip(path.element_ids, path.element_pos):
        if pos >= k:
            break
        if e in head:
            p += head[e]
        elif e in valves and (valves[e].role == "control" or opening.get(e, 1.0) < 0.05):
            p = p_to
    return p
