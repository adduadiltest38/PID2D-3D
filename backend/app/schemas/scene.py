"""SceneSpec: the conceptual 3D layout of an approved graph, read by the fixed Blender script.

Units are metres. Z is up, X runs along the process flow (drawing left -> right), -Y is the front
(operating side, where valves and pipes sit). Positions are centres unless a field says otherwise.
Pure data: no code, no file paths.
"""
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.graph import Id, ShortText

Vec3 = tuple[float, float, float]
Text = Annotated[str, StringConstraints(max_length=500)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PartType(StrEnum):
    """Equipment body shape the Blender parts library draws."""

    vessel_h = "vessel_h"  # horizontal cylinder, axis along X, on saddles
    vessel_v = "vessel_v"  # vertical cylinder, on a skirt
    pump = "pump"
    compressor = "compressor"
    box = "box"  # anything else: a plain block


class Axis(StrEnum):
    x = "x"
    y = "y"
    z = "z"


class SceneEquipment(_Strict):
    id: Id  # graph node id
    tag: ShortText | None = None
    subtype: ShortText | None = None
    part: PartType
    position: Vec3  # body centre
    rotation_deg: float = 0.0  # about Z; 0 = vessel axis along X
    size: Vec3  # body extents (x, y, z) before rotation
    diameter_m: float | None = None  # cylinders only
    length_m: float | None = None  # cylinder tangent-to-tangent, or skid length
    elevation_m: float = Field(ge=0)  # body bottom above grade (saddle / skirt / plinth height)
    dims_source: ShortText | None = None  # "datasheet" | "llm" | "default"


class SceneValve(_Strict):
    id: Id
    tag: ShortText | None = None
    subtype: ShortText | None = None
    position: Vec3
    axis: Axis  # flow direction through the body; its pipes arrive along this axis
    size_in: float = Field(gt=0)
    length_m: float = Field(gt=0)  # face to face
    pipe_ids: list[Id] = Field(default_factory=list)


class SceneInstrument(_Strict):
    """`on_pipe`: sits on `pipe_ids[0]` at `offset_m` along it (a tap). `node`: its own pipes end at it."""

    id: Id
    tag: ShortText | None = None
    subtype: ShortText | None = None
    position: Vec3
    mount: Literal["on_pipe", "node"]
    pipe_ids: list[Id] = Field(default_factory=list)
    offset_m: float | None = Field(None, ge=0)
    edge_ids: list[Id] = Field(default_factory=list)  # graph tap edges this mounting stands for (on_pipe)


class SceneMarker(_Strict):
    """Off-sheet connector (battery-limit marker at the plot edge) or an `other` node."""

    id: Id
    tag: ShortText | None = None
    kind: Literal["connector", "other"]
    position: Vec3
    axis: Axis
    pipe_ids: list[Id] = Field(default_factory=list)


class ScenePipe(_Strict):
    id: Id
    edge_ids: list[Id] = Field(min_length=1)  # first = its own edge, rest = collapsed-tee edges it stands for
    from_id: Id
    to_id: Id
    line_tag: ShortText | None = None
    service: ShortText | None = None
    kind: Literal["process", "impulse"]
    size_in: float = Field(gt=0)
    diameter_m: float = Field(gt=0)  # nominal size in metres
    points: list[Vec3] = Field(min_length=2)  # orthogonal polyline: nozzle / node centre -> bends -> end
    routed: bool = True  # False = no grid path found; straight fallback (see meta.warnings)


class Skipped(_Strict):
    id: Id
    reason: Text


class SceneMeta(_Strict):
    units: Literal["m"] = "m"
    up: Literal["z"] = "z"
    grid_m: float = Field(gt=0)
    sheet_title: ShortText | None = None
    drawing_no: ShortText | None = None
    source: ShortText | None = None
    skipped: list[Skipped] = Field(default_factory=list)  # graph nodes not drawn in 3D
    warnings: list[Text] = Field(default_factory=list)


class SceneSpec(_Strict):
    equipment: list[SceneEquipment] = Field(default_factory=list)
    valves: list[SceneValve] = Field(default_factory=list)
    instruments: list[SceneInstrument] = Field(default_factory=list)
    markers: list[SceneMarker] = Field(default_factory=list)
    pipes: list[ScenePipe] = Field(default_factory=list)
    meta: SceneMeta

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        items = [*self.equipment, *self.valves, *self.instruments, *self.markers]
        ids = [i.id for i in items]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate scene item id")
        pipe_ids = [p.id for p in self.pipes]
        if len(set(pipe_ids)) != len(pipe_ids):
            raise ValueError("duplicate pipe id")
        known, pipes = set(ids), set(pipe_ids)
        for p in self.pipes:
            if p.from_id not in known or p.to_id not in known:
                raise ValueError(f"pipe {p.id} references an unknown item")
        for item in (*self.valves, *self.instruments, *self.markers):
            if not set(item.pipe_ids) <= pipes:
                raise ValueError(f"{item.id} references an unknown pipe")
        return self
