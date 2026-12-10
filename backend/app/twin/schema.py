"""Twin data model: what the simulation is built from, and what a snapshot of it looks like.

Units: pressure barg, temperature degC, liquid flow m3/s inside the model (m3/h on tags), gas flow
Sm3/s inside the model (Sm3/h on tags), level % of the vessel's liquid height, valve opening 0-1
(% on tags). Every number here is simulated (physics-lite), never measured plant data.
"""
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.graph import Id, ShortText

Variable = Literal["P", "L", "T", "F", "Z"]
Phase = Literal["gas", "liquid", "mixed"]
Limit = Literal["HH", "H", "L", "LL"]
AlarmCondition = Literal["HH", "H", "L", "LL", "BAD", "TRIP", "LIFT"]
AlarmStatus = Literal["normal", "active_unack", "active_ack", "rtn_unack"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Vessel(_Strict):
    """Holds inventory: liquid level (m above the bottom) and gas pressure."""

    id: Id
    tag: ShortText | None = None
    shape: Literal["horizontal", "vertical", "box"]
    diameter_m: float = Field(gt=0)  # box: footprint side (sqrt of the area)
    height_m: float = Field(gt=0)  # liquid height span: D for horizontal, body height otherwise
    length_m: float = Field(gt=0)  # horizontal: tangent length; vertical / box: = height_m
    volume_m3: float = Field(gt=0)
    pressure_barg: float  # nominal (start) values
    level_pct: float = 50.0
    temp_c: float
    gas_held: bool = False  # no gas outlet on the drawing: pressure not simulated
    level_held: bool = False  # no liquid outlet on the drawing: level not simulated
    notes: list[str] = Field(default_factory=list)


class Boundary(_Strict):
    """Off-sheet connector or wellhead: fixed pressure / temperature (feed or sink)."""

    id: Id
    tag: ShortText | None = None
    role: Literal["feed", "sink", "both", "none"]
    pressure_barg: float
    temp_c: float


class Pump(_Strict):
    id: Id
    tag: ShortText | None = None
    kind: Literal["pump", "compressor"]
    duty: bool = True  # False = standby (stopped at start)
    head_bar: float = Field(ge=0)
    delta_t_c: float = 0.0  # temperature rise across it (compressors)


class Inline(_Strict):
    """Flow-through equipment without inventory (heater, cooler, filter, unknown box)."""

    id: Id
    tag: ShortText | None = None
    kind: Literal["heater", "cooler", "other"]
    delta_t_c: float = 0.0


class Valve(_Strict):
    id: Id
    tag: ShortText | None = None
    role: Literal["manual", "check", "control", "shutdown", "relief"]
    normal_open: float = Field(ge=0, le=1)
    stroke_s: float = Field(gt=0)  # first-order lag time constant of the stem
    set_pressure_barg: float | None = None  # relief only
    protects: Id | None = None  # relief only: the vessel it relieves
    note: str | None = None


class Path(_Strict):
    """Directed run of pipes from one station (vessel / boundary) to the next, through valves,
    pumps and inline equipment. `to_id` None = atmosphere (relief valve without outlet pipe)."""

    id: Id
    from_id: Id
    to_id: Id | None
    phase: Phase
    pipe_ids: list[Id] = Field(default_factory=list)  # in flow order
    element_ids: list[Id] = Field(default_factory=list)  # valves / pumps / inline, in flow order
    element_pos: list[int] = Field(default_factory=list)  # element i sits right after pipe_ids[k]
    nominal_gas: float = Field(0.0, ge=0)  # Sm3/s at start (relief: capacity)
    nominal_liquid: float = Field(0.0, ge=0)  # m3/s at start
    dp_nom_bar: float | None = None  # None = flow not driven by pressure difference
    open_ref: float = Field(1.0, gt=0)  # min valve opening at start (flow ratio 1 there)
    relief: bool = False


class Binding(_Strict):
    """An instrument tied to a simulated variable. `key` is unique (tag, or tag[id] / id)."""

    id: Id  # graph node id of the instrument
    key: ShortText
    tag: ShortText | None = None
    variable: Variable
    unit: ShortText
    lo: float
    hi: float
    target_id: Id
    target_kind: Literal["vessel", "pipe", "valve"]
    kind: Literal["measure", "controller", "switch"]
    limit: Limit | None = None  # switch only
    alarms: list[Limit] = Field(default_factory=list)  # analog alarm limits enabled
    note: str | None = None

    @model_validator(mode="after")
    def _range(self) -> Self:
        if self.hi <= self.lo:
            raise ValueError("binding range needs hi > lo")
        return self


class Controller(_Strict):
    """PI loop: measured `binding_key` -> control valve `valve_id`. action +1 = value up -> open."""

    id: Id
    binding_key: ShortText
    valve_id: Id
    action: Literal[1, -1]
    kc: float = Field(gt=0)  # valve fraction per span fraction
    ti_s: float = Field(gt=0)
    setpoint: float
    mode: Literal["auto", "manual"] = "auto"


class Trip(_Strict):
    """Switch `binding_key` past its limit -> close `close_valves`, stop `stop_pumps` (latched)."""

    id: Id
    binding_key: ShortText
    close_valves: list[Id] = Field(default_factory=list)
    stop_pumps: list[Id] = Field(default_factory=list)


class Unbound(_Strict):
    id: Id
    tag: ShortText | None = None
    reason: str


class TwinMeta(_Strict):
    sheet_title: ShortText | None = None
    source: ShortText | None = None
    disclaimer: str = "Simulated data (physics-lite demo), not plant measurements."
    notes: list[str] = Field(default_factory=list)


class TwinModel(_Strict):
    vessels: list[Vessel] = Field(default_factory=list)
    boundaries: list[Boundary] = Field(default_factory=list)
    pumps: list[Pump] = Field(default_factory=list)
    inlines: list[Inline] = Field(default_factory=list)
    valves: list[Valve] = Field(default_factory=list)
    paths: list[Path] = Field(default_factory=list)
    bindings: list[Binding] = Field(default_factory=list)
    controllers: list[Controller] = Field(default_factory=list)
    trips: list[Trip] = Field(default_factory=list)
    unbound: list[Unbound] = Field(default_factory=list)
    meta: TwinMeta = Field(default_factory=TwinMeta)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        stations = {x.id for x in (*self.vessels, *self.boundaries)}
        elements = {x.id for x in (*self.pumps, *self.inlines, *self.valves)}
        for p in self.paths:
            if p.from_id not in stations or (p.to_id is not None and p.to_id not in stations):
                raise ValueError(f"path {p.id} ends at an unknown station")
            if not set(p.element_ids) <= elements:
                raise ValueError(f"path {p.id} uses an unknown element")
            if len(p.element_pos) != len(p.element_ids):
                raise ValueError(f"path {p.id} needs one position per element")
        keys = [b.key for b in self.bindings]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate binding key")
        known = set(keys)
        for c in self.controllers:
            if c.binding_key not in known:
                raise ValueError(f"controller {c.id} uses an unknown binding")
        for t in self.trips:
            if t.binding_key not in known:
                raise ValueError(f"trip {t.id} uses an unknown binding")
        return self


# --- runtime views -------------------------------------------------------------------

class ItemState(_Strict):
    """Live state of one scene item (vessel / valve / pump) or pipe, for the 3D view."""

    level_pct: float | None = None
    pressure_barg: float | None = None
    temp_c: float | None = None
    opening_pct: float | None = None
    running: bool | None = None
    flow_pct: float | None = None  # pipes: flow as % of its start flow (0 = still)


class TagValue(_Strict):
    value: float | None  # None when quality is bad
    quality: Literal["good", "bad"]
    unit: ShortText


class AlarmState(_Strict):
    id: ShortText  # "<key>.<condition>"
    key: ShortText
    condition: AlarmCondition
    priority: Literal[1, 2, 3]  # 1 = high
    status: AlarmStatus
    since_s: float  # sim time of the last status change
    message: str
    first_out: bool = False


class Snapshot(_Strict):
    t_s: float
    items: dict[str, ItemState] = Field(default_factory=dict)
    tags: dict[str, TagValue] = Field(default_factory=dict)
    alarms: list[AlarmState] = Field(default_factory=list)  # every alarm not in `normal`


class ScenarioTarget(_Strict):
    id: Id
    label: ShortText


class ScenarioInfo(_Strict):
    id: ShortText
    title: ShortText
    description: str
    targets: list[ScenarioTarget] = Field(default_factory=list)


# --- API views ----------------------------------------------------------------------

class TwinStartOut(_Strict):
    """What a twin page needs once: model parts it draws, tag bindings (units, ranges, alarm
    limits), what could not be bound, applicable scenarios and the stream cadence."""

    job_id: str
    seed: int
    tick_s: float  # one snapshot per tick
    history_s: float
    meta: TwinMeta
    vessels: list[Vessel] = Field(default_factory=list)
    valves: list[Valve] = Field(default_factory=list)
    pumps: list[Pump] = Field(default_factory=list)
    pipe_ids: list[Id] = Field(default_factory=list)  # pipes with flow_pct in every snapshot
    bindings: list[Binding] = Field(default_factory=list)
    unbound: list[Unbound] = Field(default_factory=list)
    scenarios: list[ScenarioInfo] = Field(default_factory=list)
    limits_pct: dict[str, float] = Field(default_factory=dict)  # analog alarm limits, % of range


class TwinHistoryOut(_Strict):
    """Trend data: sim time axis plus one value list per tag (None = bad quality)."""

    t_s: list[float] = Field(default_factory=list)
    series: dict[str, list[float | None]] = Field(default_factory=dict)
    units: dict[str, str] = Field(default_factory=dict)
