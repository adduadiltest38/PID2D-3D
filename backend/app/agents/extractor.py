"""Extractor agent: ingest output -> PIDGraph.

Vector PDF page: one call with the page's text spans + the downscaled page image.
Raster page: one overview call (downscaled page) + one call per tile. Boxes are mapped to page
pixels and partial graphs merged: same tag, or same kind with overlapping boxes = one node.

The reply is parsed into the loose `XGraph` (strict-mode friendly: no constraints, no free-form
dicts); this module turns it into a validated `PIDGraph`. Nothing from the reply is executed.
"""
import io
import re
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image
from pydantic import BaseModel

from app.agents.base import Agent
from app.agents.llm_client import LLMClient, LLMResult
from app.core.config import Settings
from app.schemas.graph import NodeKind, PIDGraph
from app.schemas.ingest import IngestResult, PageIngest

ProgressFn = Callable[[int, int, int, int], None]  # page_index, page_count, calls_done, page_calls

Box = tuple[float, float, float, float]  # x0, y0, x1, y1 in page-image pixels
Frame = tuple[float, float, float, float]  # x0, y0, width, height of the image the model saw, in page pixels

MERGE_OVERLAP = 0.5  # intersection / smaller box area at which two same-kind symbols are one node
EQUIPMENT_MERGE_OVERLAP = 0.2  # big equipment cut by tile edges comes back as touching fragments
_TAG_KEY_RE = re.compile(r"[^A-Z0-9]")


class XNode(BaseModel):
    id: str
    tag: str | None
    kind: NodeKind
    subtype: str | None
    box_2d: list[int]  # [ymin, xmin, ymax, xmax], 0-1000 normalized to the image sent


class XEdge(BaseModel):
    source: str
    target: str
    service: str | None
    line_tag: str | None
    size: str | None


class XGraph(BaseModel):
    sheet_title: str | None
    drawing_no: str | None
    nodes: list[XNode]
    edges: list[XEdge]


class ExtractorAgent(Agent[XGraph]):
    name = "extractor"
    version = 1
    schema = XGraph
    model_kind = "vision"

    def __init__(self, client: LLMClient, settings: Settings):
        super().__init__(client, settings)
        self.version = settings.extractor_prompt_version  # prompts/extractor.v<N>.md
        if settings.extractor_reasoning_effort:
            self.reasoning = {"effort": settings.extractor_reasoning_effort}


def tag_key(tag: str | None) -> str:
    """Tag compare key: "PT-101A", "pt 101a" and "PT101A" are the same tag."""
    return _TAG_KEY_RE.sub("", tag.upper()) if tag else ""


def _clean(text: str | None, limit: int = 200) -> str | None:
    text = " ".join(text.split())[:limit] if text else ""
    return text or None


def to_page_box(box_2d: list[int], frame: Frame) -> Box | None:
    """Model box ([ymin, xmin, ymax, xmax] 0-1000 on the sent image) -> page pixels; None if unusable."""
    if len(box_2d) != 4:
        return None
    ymin, xmin, ymax, xmax = (min(max(v, 0), 1000) / 1000 for v in box_2d)
    if xmax <= xmin or ymax <= ymin:
        return None
    x0, y0, w, h = frame
    return (x0 + xmin * w, y0 + ymin * h, x0 + xmax * w, y0 + ymax * h)


def overlap_ratio(a: Box | None, b: Box | None) -> float:
    if a is None or b is None:
        return 0.0
    iw = min(a[2], b[2]) - max(a[0], b[0])
    ih = min(a[3], b[3]) - max(a[1], b[1])
    if iw <= 0 or ih <= 0:
        return 0.0
    smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return iw * ih / smaller


@dataclass
class _Node:
    kind: NodeKind
    tag: str | None
    subtype: str | None
    box: Box | None


@dataclass
class PageGraph:
    """Nodes and edges of one page, merged from one or more model replies."""

    page: int
    nodes: list[_Node] = field(default_factory=list)
    edges: dict[frozenset[int], dict] = field(default_factory=dict)
    dropped_edges: int = 0

    def add(self, reply: XGraph, frame: Frame) -> None:
        local: dict[str, int] = {}
        for xn in reply.nodes:
            node = _Node(xn.kind, _clean(xn.tag), _clean(xn.subtype), to_page_box(xn.box_2d, frame))
            idx, by_tag = self._match(node)
            if idx is None:
                self.nodes.append(node)
                idx = len(self.nodes) - 1
            else:
                self._absorb(self.nodes[idx], node, union=not by_tag)
            local.setdefault(xn.id, idx)  # a repeated local id keeps its first node

        for xe in reply.edges:
            a, b = local.get(xe.source), local.get(xe.target)
            if a is None or b is None or a == b:
                self.dropped_edges += 1
                continue
            service = _clean(xe.service)
            if service and service.lower() == "signal":
                service = "signal"
            edge = self.edges.setdefault(
                frozenset((a, b)), {"from": a, "to": b, "service": None, "line_tag": None, "size": None}
            )
            for k, v in (("service", service), ("line_tag", _clean(xe.line_tag)), ("size", _clean(xe.size))):
                edge[k] = edge[k] or v

    def _match(self, node: _Node) -> tuple[int | None, bool]:
        """(index of the node this one duplicates or None, matched by tag?)."""
        # Equipment / valve / instrument tags name one item; connector labels ("OBL") repeat.
        key = tag_key(node.tag) if node.kind != NodeKind.connector else ""
        if key:
            for i, other in enumerate(self.nodes):
                if other.kind != NodeKind.connector and tag_key(other.tag) == key:
                    return i, True
        equipment = node.kind == NodeKind.equipment
        best, best_ratio = None, EQUIPMENT_MERGE_OVERLAP if equipment else MERGE_OVERLAP
        for i, other in enumerate(self.nodes):
            if other.kind != node.kind:
                continue
            a, b = tag_key(node.tag), tag_key(other.tag)
            if a and b and a not in b and b not in a:  # "LT" / "101" = tag cut by a tile edge
                continue
            ratio = overlap_ratio(node.box, other.box)
            if ratio >= best_ratio:
                best, best_ratio = i, ratio
        return best, False

    @staticmethod
    def _absorb(into: _Node, node: _Node, union: bool) -> None:
        if len(tag_key(node.tag)) > len(tag_key(into.tag)):
            into.tag = node.tag
        into.subtype = into.subtype or node.subtype
        # Overlapping equipment fragments -> whole outline. Not on tag matches: a repeated label
        # (e.g. the tag in a title note) must not stretch the box.
        if union and into.kind == NodeKind.equipment and into.box and node.box:
            a, b = into.box, node.box
            into.box = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
        else:
            into.box = into.box or node.box


@dataclass
class ExtractStats:
    calls: int = 0
    cached: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, result: LLMResult) -> None:
        self.calls += 1
        self.cached += result.cached
        self.prompt_tokens += result.prompt_tokens
        self.completion_tokens += result.completion_tokens
        self.cost_usd += result.cost_usd or 0.0


def png_bytes(image: Image.Image, max_px: int) -> bytes:
    """Grayscale PNG, long side at most max_px (line art keeps its detail; fewer bytes)."""
    image = image.convert("L")
    scale = max_px / max(image.size)
    if scale < 1:
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        image = image.resize(size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def span_lines(page: PageIngest, limit: int) -> str:
    """Vector text as `[x0,y0,x1,y1] text`, coordinates 0-1000 normalized to the page image."""
    sx = page.image.scale * 1000 / page.image.width
    sy = page.image.scale * 1000 / page.image.height
    lines = []
    for span in page.spans[:limit]:
        text = _clean(span.text, 80)
        if text:
            x0, y0, x1, y1 = span.bbox
            lines.append(f"[{round(x0 * sx)},{round(y0 * sy)},{round(x1 * sx)},{round(y1 * sy)}] {text}")
    return "\n".join(lines)


@dataclass(frozen=True)
class _Call:
    data: str
    png: bytes
    frame: Frame


def _page_calls(page: PageIngest, work: Path, settings: Settings) -> list[_Call]:
    with Image.open(work / f"page_{page.number}.png") as image:
        page_png = png_bytes(image, settings.extractor_image_max_px)
    full: Frame = (0, 0, page.image.width, page.image.height)
    if page.is_vector:
        text = span_lines(page, settings.extractor_max_spans)
        return [_Call(f"Whole page (downscaled) and its text.\nText on this page:\n{text}", page_png, full)]

    calls = [_Call("Whole page, downscaled. No text list.", page_png, full)]
    if len(page.tiles) > 1:
        for tile in page.tiles:
            x0, y0, x1, y1 = tile.box
            with Image.open(work / "tiles" / f"p{page.number}_{tile.index}.png") as image:
                tile_png = png_bytes(image, settings.tile_size)
            data = f"Tile {tile.index + 1} of {len(page.tiles)} of the page, full resolution. No text list."
            calls.append(_Call(data, tile_png, (x0, y0, x1 - x0, y1 - y0)))
    return calls


def extract_graph(
    agent: ExtractorAgent,
    ingest: IngestResult,
    work: Path,
    settings: Settings,
    *,
    job_id: uuid.UUID | None = None,
    source: str | None = None,
    on_progress: ProgressFn | None = None,
) -> tuple[PIDGraph, ExtractStats]:
    """Run the agent over every page of an ingest result; returns the merged graph + token stats.

    Calls of one page run in parallel (`extractor_concurrency`); merging is in a fixed order
    (overview first, then tiles row by row), so the result does not depend on timing.
    `on_progress(page_index, page_count, calls_done, page_calls)` runs in the calling thread.
    """
    stats = ExtractStats()
    meta: dict[str, str | None] = {"sheet_title": None, "drawing_no": None, "source": _clean(source)}
    pages: list[PageGraph] = []

    def run(call: _Call) -> LLMResult[XGraph]:
        return agent.run(call.data, images=[call.png], job_id=job_id, max_tokens=settings.extractor_max_tokens)

    with ThreadPoolExecutor(max_workers=settings.extractor_concurrency) as pool:
        for index, page in enumerate(ingest.pages):
            calls = _page_calls(page, work, settings)
            futures = [pool.submit(run, call) for call in calls]
            graph = PageGraph(page.number)
            for done, (call, future) in enumerate(zip(calls, futures, strict=True), start=1):
                try:
                    result = future.result()
                except BaseException:
                    pool.shutdown(wait=True, cancel_futures=True)  # first failure: start no more calls
                    raise
                stats.add(result)
                graph.add(result.data, call.frame)
                meta["sheet_title"] = meta["sheet_title"] or _clean(result.data.sheet_title)
                meta["drawing_no"] = meta["drawing_no"] or _clean(result.data.drawing_no)
                if on_progress is not None:
                    on_progress(index, len(ingest.pages), done, len(calls))
            pages.append(graph)
    return build_graph(pages, meta), stats


def build_graph(pages: list[PageGraph], meta: dict) -> PIDGraph:
    """Merged pages -> PIDGraph with ids n1.. / e1.. (bbox page = 1-based page number)."""
    nodes: list[dict] = []
    edges: list[dict] = []
    for pg in pages:
        base = len(nodes)
        for n in pg.nodes:
            bbox = None
            if n.box is not None:
                x0, y0, x1, y1 = (round(v, 1) for v in n.box)
                bbox = {"page": pg.page, "x0": x0, "y0": y0, "x1": x1, "y1": y1}
            nodes.append({"id": f"n{len(nodes) + 1}", "tag": n.tag, "kind": n.kind, "subtype": n.subtype, "bbox": bbox})
        for e in pg.edges.values():
            edges.append({
                "id": f"e{len(edges) + 1}",
                "from": f"n{base + e['from'] + 1}",
                "to": f"n{base + e['to'] + 1}",
                "service": e["service"],
                "line_tag": e["line_tag"],
                "size": e["size"],
            })
    return PIDGraph.model_validate({"nodes": nodes, "edges": edges, "meta": meta})
