"""PIDGraph: the extracted P&ID as nodes + edges. Strict, because LLM output is parsed into it."""
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Id = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
AttrValue = Annotated[str, StringConstraints(max_length=500)] | int | float | bool


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NodeKind(StrEnum):
    equipment = "equipment"
    valve = "valve"
    instrument = "instrument"
    connector = "connector"  # off-sheet / continuation
    other = "other"


class BBox(_Strict):
    """Box on a rendered page image, in pixels (origin top-left). `page` is 1-based."""

    page: int = Field(ge=1)
    x0: float = Field(ge=0)
    y0: float = Field(ge=0)
    x1: float = Field(ge=0)
    y1: float = Field(ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.x1 < self.x0 or self.y1 < self.y0:
            raise ValueError("bbox needs x0 <= x1 and y0 <= y1")
        return self


class Node(_Strict):
    id: Id
    tag: ShortText | None = None  # e.g. "V-101", "PSV-1011"
    kind: NodeKind
    subtype: ShortText | None = None  # e.g. "separator_h", "gate", "PT"
    bbox: BBox | None = None
    attrs: dict[Id, AttrValue] = Field(default_factory=dict, max_length=50)


class Edge(_Strict):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: Id
    from_: Id = Field(alias="from")
    to: Id
    line_tag: ShortText | None = None
    size: ShortText | None = None  # as drawn, e.g. '4"'
    service: ShortText | None = None


class Meta(_Strict):
    sheet_title: ShortText | None = None
    drawing_no: ShortText | None = None
    source: ShortText | None = None  # original file name / page


class PIDGraph(_Strict):
    nodes: list[Node] = Field(default_factory=list, max_length=5000)
    edges: list[Edge] = Field(default_factory=list, max_length=10000)
    meta: Meta = Field(default_factory=Meta)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        node_ids = [n.id for n in self.nodes]
        if len(set(node_ids)) != len(node_ids):
            raise ValueError("duplicate node id")
        edge_ids = [e.id for e in self.edges]
        if len(set(edge_ids)) != len(edge_ids):
            raise ValueError("duplicate edge id")
        known = set(node_ids)
        for e in self.edges:
            if e.from_ not in known or e.to not in known:
                raise ValueError(f"edge {e.id} references an unknown node")
        return self
