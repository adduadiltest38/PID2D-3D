"""Scene builder: approved graph -> SceneSpec -> scene.json; job `approved -> laid_out`.

1. Nodes with pipe edges are placed (layout.py); signal-only / unconnected ones are skipped.
2. An instrument tapped on a pipe (two of its neighbours piped together) sits on that pipe
   (`on_pipe`); its tap edges are covered by the mounting. Other instruments are point nodes.
3. Collapsed tees: in every pipe triangle the longest edge is dropped and recorded on a remaining
   pipe (`edge_ids`), so each non-signal edge is either routed or covered.
4. Point nodes snap to the grid; pipes are routed in edge order (routing.py).
Pure code, no LLM. Same graph in -> same scene out.
"""
import logging
import math
import time
from collections import defaultdict
from itertools import combinations, pairwise

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import Artifact, Job
from app.pipeline.defaults import DEFAULT_LINE_SIZE_IN, parse_line_size, valve_length_m
from app.pipeline.layout import GRID_M, Layout, centre_of, pipe_edges, pipe_neighbours, place
from app.pipeline.routing import End, Grid, Nozzles, manhattan, polyline
from app.pipeline.validate import GRAPH_REVIEWED, GRAPH_VALIDATED
from app.schemas.graph import Edge, NodeKind, PIDGraph
from app.schemas.job import JobState
from app.schemas.scene import (
    Axis,
    SceneEquipment,
    SceneInstrument,
    SceneMarker,
    SceneMeta,
    ScenePipe,
    SceneSpec,
    SceneValve,
    Skipped,
    Vec3,
)
from app.services import storage

log = logging.getLogger(__name__)

SCENE, SCENE_FILE = "scene", "scene.json"
MODEL, MODEL_FILE = "model", "model.glb"  # written by the build step (build.py); dropped when the scene is rebuilt
BUILD_LOG, BUILD_LOG_FILE = "build_log", "blender.log"
ANIMATION, ANIMATION_FILE = "animation", "animation.mp4"  # clip render (animation.py); dropped with the model
LAYOUT_FAILED_MSG = "Layout failed."
IMPULSE_SIZE_IN = 0.5
TAP_MARGIN_M = 0.2  # an on-pipe instrument keeps this far from the pipe ends
SIZE_RANGE_IN = (0.125, 120.0)  # line / valve sizes clamped (human-edited attrs; Blender's scene checks)
VALVE_LENGTH_RANGE_M = (0.05, 5.0)
_AXES = (Axis.x, Axis.y, Axis.z)


class LayoutStateError(Exception):
    """Job is not approved (or laid out / failed in layout), or has no graph."""


# --- graph -> scene ---------------------------------------------------------------

def _dist_to_segment(p: Vec3, a: Vec3, b: Vec3) -> float:
    ab = [b[i] - a[i] for i in range(3)]
    den = sum(v * v for v in ab)
    t = 0.0 if den == 0 else min(max(sum((p[i] - a[i]) * ab[i] for i in range(3)) / den, 0.0), 1.0)
    return math.dist(p, [a[i] + t * ab[i] for i in range(3)])


def reduce_triangles(
    edges: list[Edge], length, protected: set[str], node_index: dict[str, int],
) -> tuple[list[Edge], dict[str, str]]:
    """(kept edges in input order, dropped edge id -> kept edge id that stands for it).

    Duplicates of a node pair go to the first edge. Then, longest first, an edge whose two ends
    share a neighbour is dropped (a -> c -> b already joins them), unless it is `protected`.
    """
    edge_order = {e.id: i for i, e in enumerate(edges)}
    first: dict[frozenset, str] = {}
    cover: dict[str, str] = {}
    for e in edges:
        key = frozenset((e.from_, e.to))
        if key in first:
            cover[e.id] = first[key]
        else:
            first[key] = e.id
    by_id = {e.id: e for e in edges}
    nbrs: dict[str, set[str]] = defaultdict(set)
    for e in (by_id[i] for i in first.values()):
        nbrs[e.from_].add(e.to)
        nbrs[e.to].add(e.from_)
    for e in sorted((by_id[i] for i in first.values()), key=lambda e: (-length(e), edge_order[e.id])):
        a, b = e.from_, e.to
        common = sorted(nbrs[a] & nbrs[b], key=node_index.__getitem__)
        if e.id in protected or not common:
            continue
        nbrs[a].discard(b)
        nbrs[b].discard(a)
        del first[frozenset((a, b))]
        cover[e.id] = first[frozenset((a, common[0]))]
    kept = set(first.values())
    for dropped, target in cover.items():
        while target not in kept:  # its stand-in was dropped later: follow to a kept edge
            target = cover[target]
        cover[dropped] = target
    return [e for e in edges if e.id in kept], cover


def _mount(points: list[Vec3], p: Vec3) -> tuple[float, Vec3]:
    """(offset along the polyline, point there) of the polyline point nearest `p`, kept off the ends."""
    lengths = [math.dist(a, b) for a, b in pairwise(points)]
    best, run = (math.inf, 0.0), 0.0
    for (a, b), seg in zip(pairwise(points), lengths):
        d = _dist_to_segment(p, a, b)
        if d < best[0] - 1e-9:
            t = 0.0 if seg == 0 else sum((p[i] - a[i]) * (b[i] - a[i]) for i in range(3)) / seg ** 2
            best = (d, run + min(max(t, 0.0), 1.0) * seg)
        run += seg
    margin = min(TAP_MARGIN_M, run / 2)
    offset = min(max(best[1], margin), run - margin)
    left = offset
    for i, ((a, b), seg) in enumerate(zip(pairwise(points), lengths)):
        if left <= seg or i == len(lengths) - 1:
            t = 0.0 if seg == 0 else min(left / seg, 1.0)
            return round(offset, 3), tuple(round(a[k] + t * (b[k] - a[k]), 3) for k in range(3))
        left -= seg
    return round(offset, 3), points[-1]


def _clamp(v: float, bounds: tuple[float, float]) -> float:
    return min(max(v, bounds[0]), bounds[1])


def _pipe_size(edge: Edge, graph_nodes: dict, impulse: bool) -> float:
    """Size written on the pipe, else the biggest valve size at its ends, else 1/2" impulse / 2" process."""
    return _clamp(_raw_pipe_size(edge, graph_nodes, impulse), SIZE_RANGE_IN)


def _raw_pipe_size(edge: Edge, graph_nodes: dict, impulse: bool) -> float:
    if (size := parse_line_size(edge.size) or parse_line_size(edge.line_tag)) is not None:
        return size
    ends = [graph_nodes[i].attrs.get("line_size_in") for i in (edge.from_, edge.to)]
    ends = [float(v) for v in ends if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0]
    return max(ends) if ends else IMPULSE_SIZE_IN if impulse else DEFAULT_LINE_SIZE_IN


def build_scene(graph: PIDGraph) -> SceneSpec:
    nodes = {n.id: n for n in graph.nodes}
    node_index = {n.id: i for i, n in enumerate(graph.nodes)}
    nbrs = pipe_neighbours(graph)
    any_edge = {nid for e in graph.edges for nid in (e.from_, e.to)}
    warnings = [f"edge {e.id} skipped: connects a node to itself"
                for e in graph.edges if e.service != "signal" and e.from_ == e.to]

    placed, skipped = [], []
    for n in graph.nodes:
        if n.kind != NodeKind.equipment and not nbrs[n.id]:
            skipped.append(Skipped(id=n.id, reason="signal lines only" if n.id in any_edge else "no connections"))
        elif n.kind != NodeKind.equipment:
            placed.append(n.id)
    layout = place(graph, placed)
    equipment = layout.equipment_by_id()

    edges = pipe_edges(graph)
    pair_edge: dict[frozenset, Edge] = {}
    for e in edges:
        pair_edge.setdefault(frozenset((e.from_, e.to)), e)
    inline: dict[str, Edge] = {}  # tapped instrument -> host pipe edge
    for nid in placed:
        nb = nbrs[nid]
        if nodes[nid].kind != NodeKind.instrument or len(nb) < 2:
            continue
        if any(nodes[m].kind == NodeKind.instrument for m in nb):
            continue
        hosts = [pair_edge[k] for a, b in combinations(nb, 2) if (k := frozenset((a, b))) in pair_edge]
        if hosts:
            p = layout.mapped[nid]
            inline[nid] = min(hosts, key=lambda e: _dist_to_segment(p, layout.position(e.from_), layout.position(e.to)))

    route = [e for e in edges if e.from_ not in inline and e.to not in inline]
    kept, cover = reduce_triangles(
        route, lambda e: math.dist(layout.position(e.from_), layout.position(e.to)),
        {e.id for e in inline.values()}, node_index,
    )
    cover = {e.id: cover[e.id] for e in route if e.id in cover}  # graph edge order
    cells = layout.snap([nid for nid in placed if nid not in inline])
    axes = _valve_axes(kept, nodes, layout, cells)
    pipes = _route_pipes(kept, cover, nodes, layout, cells, axes, warnings)

    touching: dict[str, list[str]] = defaultdict(list)
    for p in pipes:
        touching[p.from_id].append(p.id)
        if p.to_id != p.from_id:
            touching[p.to_id].append(p.id)
    pipe_by_edge = {p.id: p for p in pipes}

    scene_eq = [
        SceneEquipment(
            id=e.node.id, tag=e.node.tag, subtype=e.node.subtype, part=e.part, position=_r(e.position),
            size=_r(e.size), diameter_m=e.diameter, length_m=e.length, elevation_m=e.elevation,
            dims_source=_text(e.node.attrs.get("dims_source")),
        )
        for e in layout.equipment
    ]
    valves, instruments, markers = [], [], []
    for nid in placed:
        n = nodes[nid]
        if nid in inline:
            host = pipe_by_edge[inline[nid].id]
            offset, at = _mount(host.points, layout.mapped[nid])
            tap_ids = [e.id for e in edges if nid in (e.from_, e.to)]
            instruments.append(SceneInstrument(
                id=nid, tag=n.tag, subtype=n.subtype, position=at, mount="on_pipe",
                pipe_ids=[host.id], offset_m=offset, edge_ids=tap_ids,
            ))
            continue
        pos = _r(centre_of(cells[nid]))
        if n.kind == NodeKind.valve:
            size = _clamp(_positive(n.attrs.get("line_size_in")) or DEFAULT_LINE_SIZE_IN, SIZE_RANGE_IN)
            valves.append(SceneValve(
                id=nid, tag=n.tag, subtype=n.subtype, position=pos, axis=_AXES[axes.get(nid, 0)], size_in=size,
                length_m=_clamp(_positive(n.attrs.get("length_m")) or valve_length_m(size), VALVE_LENGTH_RANGE_M), pipe_ids=touching[nid],
            ))
        elif n.kind == NodeKind.instrument:
            instruments.append(SceneInstrument(
                id=nid, tag=n.tag, subtype=n.subtype, position=pos, mount="node", pipe_ids=touching[nid],
            ))
        else:
            markers.append(SceneMarker(
                id=nid, tag=n.tag, kind="connector" if n.kind == NodeKind.connector else "other",
                position=pos, axis=Axis.x, pipe_ids=touching[nid],
            ))
    meta = SceneMeta(
        grid_m=GRID_M, sheet_title=graph.meta.sheet_title, drawing_no=graph.meta.drawing_no,
        source=graph.meta.source, skipped=skipped, warnings=warnings,
    )
    return SceneSpec(equipment=scene_eq, valves=valves, instruments=instruments, markers=markers,
                     pipes=pipes, meta=meta)


def _valve_axes(kept: list[Edge], nodes: dict, layout: Layout, cells: dict) -> dict[str, int]:
    """Valve -> axis index (0 = x, 2 = z): the main direction between its two first pipe neighbours."""
    nbrs: dict[str, list[str]] = defaultdict(list)
    for e in kept:
        nbrs[e.from_].append(e.to)
        nbrs[e.to].append(e.from_)

    def pos(nid: str) -> Vec3:
        return centre_of(cells[nid]) if nid in cells else layout.position(nid)

    axes = {}
    for nid, nb in nbrs.items():
        if nodes[nid].kind != NodeKind.valve:
            continue
        a, b = (pos(nb[0]), pos(nb[1])) if len(nb) >= 2 else (pos(nb[0]), pos(nid))
        axes[nid] = 0 if abs(a[0] - b[0]) >= abs(a[2] - b[2]) else 2
    return axes


def _route_pipes(
    kept: list[Edge], cover: dict[str, str], nodes: dict, layout: Layout, cells: dict, axes: dict[str, int],
    warnings: list[str],
) -> list[ScenePipe]:
    equipment = layout.equipment_by_id()
    grid = Grid(layout.blocked | set(cells.values()), list(cells.values()))
    nozzles = Nozzles(grid)
    stands_for: dict[str, list[str]] = defaultdict(list)
    for dropped, target in cover.items():
        stands_for[target].append(dropped)

    def toward(nid: str) -> Vec3:
        return equipment[nid].position if nid in equipment else centre_of(cells[nid])

    def end(nid: str, other: str) -> End:
        if nid in equipment:
            return nozzles.end(equipment[nid], toward(other))
        kind = nodes[nid].kind
        axis = axes.get(nid, 0) if kind == NodeKind.valve else 0 if kind == NodeKind.connector else None
        return End(cells[nid], axes=None if axis is None else frozenset({axis}))

    pipes = []
    for e in kept:
        start, goal = end(e.from_, e.to), end(e.to, e.from_)
        path = grid.astar(start, goal)
        if path is None:  # valve / connector axis could not be met: any direction
            start, goal = (End(x.cell, x.point, x.out_dir) for x in (start, goal))
            path = grid.astar(start, goal)
        routed = path is not None
        if not routed:
            path = manhattan(start.cell, goal.cell)
            warnings.append(f"pipe {e.id}: no clear route found, drawn straight")
        grid.mark(path)
        impulse = NodeKind.instrument in (nodes[e.from_].kind, nodes[e.to].kind)
        size = _pipe_size(e, nodes, impulse)
        pipes.append(ScenePipe(
            id=e.id, edge_ids=[e.id, *stands_for[e.id]], from_id=e.from_, to_id=e.to,
            line_tag=e.line_tag, service=e.service, kind="impulse" if impulse else "process",
            size_in=size, diameter_m=round(size * 0.0254, 4), points=polyline(path, start, goal), routed=routed,
        ))
    return pipes


def _r(v: Vec3) -> Vec3:
    return tuple(round(x, 3) for x in v)


def _positive(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def _text(v) -> str | None:
    return v if isinstance(v, str) else None


# --- job step ---------------------------------------------------------------------

def _layoutable(job: Job) -> bool:
    return job.state in (JobState.approved, JobState.laid_out, JobState.built) or (
        job.state == JobState.failed and job.error == LAYOUT_FAILED_MSG
    )


def lay_out(db: Session, settings: Settings, job: Job) -> tuple[Artifact, SceneSpec]:
    """Build (or rebuild) scene.json from the approved graph. Job ends in `laid_out`; on error -> failed."""
    graph_artifact = next((a for a in job.artifacts if a.kind == GRAPH_REVIEWED), None) or next(
        (a for a in job.artifacts if a.kind == GRAPH_VALIDATED), None
    )
    if not _layoutable(job) or graph_artifact is None:
        raise LayoutStateError(job.state)
    try:
        for old in [a for a in job.artifacts if a.kind in (SCENE, MODEL, BUILD_LOG, ANIMATION)]:
            storage.delete_file(settings.data_dir, old.path)
            db.delete(old)
        db.commit()

        graph = PIDGraph.model_validate_json(
            storage.safe_join(settings.data_dir, graph_artifact.path).read_text(encoding="utf-8")
        )
        started = time.perf_counter()
        scene = build_scene(graph)
        seconds = time.perf_counter() - started

        path = storage.job_work_dir(settings.data_dir, job.id) / SCENE_FILE
        storage.write_atomic(path, scene.model_dump_json())
        artifact = Artifact(job_id=job.id, kind=SCENE, path=storage.rel_path(settings.data_dir, path))
        db.add(artifact)
        job.state, job.error = JobState.laid_out, None
        db.commit()
        log.info("layout done", extra={
            "job_id": str(job.id), "graph": graph_artifact.kind, "equipment": len(scene.equipment),
            "valves": len(scene.valves), "instruments": len(scene.instruments), "pipes": len(scene.pipes),
            "unrouted": sum(not p.routed for p in scene.pipes), "skipped": len(scene.meta.skipped),
            "seconds": round(seconds, 3),
        })
        return artifact, scene
    except Exception as exc:
        db.rollback()
        log.warning("layout failed", extra={"job_id": str(job.id), "error": type(exc).__name__})
        job.state, job.error = JobState.failed, LAYOUT_FAILED_MSG
        db.commit()
        raise
