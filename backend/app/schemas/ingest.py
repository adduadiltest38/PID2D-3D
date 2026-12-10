"""ingest.json: what the ingest step found on each page (vector data and/or page image + tiles).

Coordinates: `spans`, `segments`, `rects`, `curves` use the page's own unit (PDF points, origin
top-left, like PyMuPDF). Multiply by `image.scale` to get pixels on the rendered page image.
`tiles` are already in image pixels.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict

Box = tuple[float, float, float, float]  # x0, y0, x1, y1
Point = tuple[float, float]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextSpan(_Strict):
    text: str
    bbox: Box
    size: float
    font: str


class PageImage(_Strict):
    width: int
    height: int
    dpi: float | None  # None for an uploaded image (no physical size)
    scale: float  # image pixels per page unit


class Tile(_Strict):
    index: int
    box: tuple[int, int, int, int]  # x0, y0, x1, y1 in image pixels (x1/y1 exclusive)


class PageIngest(_Strict):
    number: int  # 1-based
    width: float
    height: float
    unit: Literal["pt", "px"]
    is_vector: bool
    word_count: int
    drawing_items: int
    spans: list[TextSpan]
    segments: list[Box]  # straight lines, incl. rect / quad edges
    rects: list[Box]
    curves: list[tuple[Point, Point, Point, Point]]  # cubic bezier control points
    image: PageImage
    tiles: list[Tile]


class IngestResult(_Strict):
    source_kind: Literal["pdf", "png", "jpg"]
    pages: list[PageIngest]
