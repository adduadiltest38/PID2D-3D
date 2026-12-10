"""Layout: equipment placement + positions of the small items. Pure, no LLM.

Equipment stands in one row along X in process-flow order (topological sort of the
equipment-to-equipment flow; drawing x breaks ties and cycles), each slot as wide as the body and
its satellites plus a maintenance clearance, set on saddles / skirts / plinths.

Every other placed node is anchored to the nearest equipment on its drawing page (no bbox: the
nearest equipment along pipes, its `home`). Its drawing offset from that equipment, times one sheet scale (m per drawing px: median of real size / drawn size over the
equipment, clamped), gives X and elevation (drawing up = higher, clamped above grade) on a plane
in front of the equipment. Off-sheet connectors move
to the plot edge (battery limit). `snap` then puts point nodes on routing-grid cells, nudging
collisions to the nearest free cell.
"""
import math
from collections import defaultdict, deque
from dataclasses import dataclass, field

from app.pipeline.defaults import equipment_defaults
from app.schemas.graph import Edge, Node, NodeKind, PIDGraph
from app.schemas.scene import PartType, Vec3

GRID_M = 0.25  # routing grid cell
CLEARANCE_M = 3.0  # maintenance gap between equipment slots
FRONT_GAP_M = 1.0  # valve / pipe plane this far in front of the equipment body
CONNECTOR_GAP_M = 2.0  # battery-limit markers beyond the outermost item
MIN_ELEVATION_M = 0.5  # lowest centre of a valve / instrument / pipe
DEFAULT_SCALE = 0.005  # m per drawing px when no equipment gives one
# Symbols are not drawn to scale: a tank drawn 40 px wide would spread its valves over tens of metres.
SCALE_RANGE = (0.002, 0.01)
DIM_RANGE_M = (0.1, 30.0)  # body sizes are clamped: attrs are human-editable (huge dims = huge grid)
MAX_OFFSET_M = 8.0  # a satellite drawn far from its anchor stays within this of it
NUDGE_MAX_CELLS = 40

# Body bottom above grade (m). Subtype keywords first (first match wins), then by part type.
_SUPPORT_BY_SUBTYPE = ((("wellhead", "well_head"), 0.0), (("tank",), 0.3))
_SUPPORT_BY_PART = {PartType.vessel_h: 1.0, PartType.vessel_v: 1.5, PartType.pump: 0.3,
                    PartType.compressor: 0.3, PartType.box: 0.3}

Cell = tuple[int, int, int]


class LayoutError(Exception):
    """Graph cannot be laid out (no equipment, or no free cell left)."""


def cell_of(p: Vec3) -> Cell:
    return (round(p[0] / GRID_M), round(p[1] / GRID_M), round(p[2] / GRID_M))


def centre_of(c: Cell) -> Vec3:
    return (c[0] * GRID_M, c[1] * GRID_M, c[2] * GRID_M)


MIN_K = math.ceil(MIN_ELEVATION_M / GRID_M - 1e-9)


@dataclass
class PlacedEquipment:
    node: Node
    part: PartType
    size: Vec3
    elevation: float
    diameter: float | None
    length: float | None
    scale: float | None  # real size / drawn size, m per px (None: no usable bbox)
    position: Vec3 = (0.0, 0.0, 0.0)

    @property
    def lo(self) -> Vec3:
        return tuple(c - s / 2 for c, s in zip(self.position, self.size))

    @property
    def hi(self) -> Vec3:
        return tuple(c + s / 2 for c, s in zip(self.position, self.size))

    @property
    def front_y(self) -> float:
        return self.position[1] - self.size[1] / 2 - FRONT_GAP_M


def cell_ranges(eq: PlacedEquipment, margin: float = GRID_M) -> tuple[tuple[int, int], ...]:
    """Per axis (first, last) index of the cells whose centre lies within the body box grown by `margin`."""
    return tuple((math.ceil((lo - margin) / GRID_M - 1e-9), math.floor((hi + margin) / GRID_M + 1e-9))
                 for lo, hi in zip(eq.lo, eq.hi))


def blocked_cells(eq: PlacedEquipment) -> set[Cell]:
    """The outer layer of `cell_ranges`: paths move one cell at a time, so the shell walls off the inside."""
    (i0, i1), (j0, j1), (k0, k1) = cell_ranges(eq)
    out: set[Cell] = set()
    for i in range(i0, i1 + 1):
        for j in range(j0, j1 + 1):
            if i in (i0, i1) or j in (j0, j1):
                out.update((i, j, k) for k in range(k0, k1 + 1))
            else:
                out.update(((i, j, k0), (i, j, k1)))
    return out


def _inside(c: Cell, ranges: tuple[tuple[int, int], ...]) -> bool:
    return all(lo <= c[a] <= hi for a, (lo, hi) in enumerate(ranges))


def _num(attrs: dict, key: str) -> float | None:
    v = attrs.get(key)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def equipment_body(node: Node) -> PlacedEquipment:
    """Part type, body size and support height from the node's dims attrs, else defaults."""
    sub = (node.subtype or "").lower()
    default = equipment_defaults(node.subtype)

    def dim(key: str) -> float | None:
        return _num(node.attrs, key) or default.get(key)

    if "compressor" in sub or "pump" in sub:
        part = PartType.compressor if "compressor" in sub else PartType.pump
        fallback = equipment_defaults("compressor" if part == PartType.compressor else "pump")
        length, width, height = (_num(node.attrs, k) or fallback[k] for k in ("length_m", "width_m", "height_m"))
        size, diameter = (length, width, height), None
    elif (diameter := dim("diameter_m")) is not None:
        length = dim("length_m") or 3 * diameter
        way = node.attrs.get("orientation") or default.get("orientation") or "horizontal"
        part = PartType.vessel_v if way == "vertical" else PartType.vessel_h
        size = (diameter, diameter, length) if part == PartType.vessel_v else (length, diameter, diameter)
    else:
        part, diameter = PartType.box, None
        length, width, height = (dim(k) or 1.0 for k in ("length_m", "width_m", "height_m"))
        size = (length, width, height)
    size = tuple(min(max(v, DIM_RANGE_M[0]), DIM_RANGE_M[1]) for v in size)
    diameter = size[0] if part == PartType.vessel_v else size[1] if part == PartType.vessel_h else None
    length = size[2] if part == PartType.vessel_v else size[0]
    elevation = next((h for keys, h in _SUPPORT_BY_SUBTYPE if any(k in sub for k in keys)), _SUPPORT_BY_PART[part])
    scale = None
    if (b := node.bbox) is not None and b.x1 > b.x0 and b.y1 > b.y0:
        scale = max(size[0], size[2]) / max(b.x1 - b.x0, b.y1 - b.y0)  # front view: X and Z extents
    return PlacedEquipment(node, part, size, elevation, diameter, length, scale)


def _bbox_centre(node: Node) -> tuple[float, float] | None:
    b = node.bbox
    return None if b is None else ((b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2)


def pipe_edges(graph: PIDGraph) -> list[Edge]:
    """Edges that are pipe (not signal lines, not self loops), in graph order."""
    return [e for e in graph.edges if e.service != "signal" and e.from_ != e.to]


def pipe_neighbours(graph: PIDGraph) -> dict[str, list[str]]:
    """node id -> pipe neighbours in edge order (each once)."""
    nbrs: dict[str, list[str]] = {n.id: [] for n in graph.nodes}
    for e in pipe_edges(graph):
        for a, b in ((e.from_, e.to), (e.to, e.from_)):
            if b not in nbrs[a]:
                nbrs[a].append(b)
    return nbrs


def flow_order(graph: PIDGraph, equipment: list[Node]) -> list[Node]:
    """Equipment sorted upstream -> downstream; drawing (page, x) breaks ties and cycles."""
    index = {n.id: i for i, n in enumerate(graph.nodes)}
    eq_ids = {n.id for n in equipment}
    out: dict[str, list[str]] = defaultdict(list)
    for e in pipe_edges(graph):
        out[e.from_].append(e.to)

    def drawing_key(n: Node) -> tuple:
        c = _bbox_centre(n)
        return (n.bbox.page, c[0], index[n.id]) if c else (math.inf, math.inf, index[n.id])

    succ: dict[str, list[str]] = {}
    for start in equipment:  # downstream equipment reached through non-equipment nodes
        seen, queue, found = {start.id}, deque([start.id]), []
        while queue:
            for nxt in out[queue.popleft()]:
                if nxt not in seen:
                    seen.add(nxt)
                    (found if nxt in eq_ids else queue).append(nxt)
        succ[start.id] = found
    indegree = {n.id: 0 for n in equipment}
    for targets in succ.values():
        for t in targets:
            indegree[t] += 1

    remaining, order = sorted(equipment, key=drawing_key), []
    while remaining:
        ready = [n for n in remaining if indegree[n.id] == 0] or remaining[:1]  # cycle: leftmost goes first
        pick = ready[0]
        order.append(pick)
        remaining.remove(pick)
        for t in succ[pick.id]:
            indegree[t] -= 1
        indegree[pick.id] = -1
    return order


@dataclass
class Layout:
    equipment: list[PlacedEquipment]  # flow order
    mapped: dict[str, Vec3]  # every placed non-equipment node -> wanted position (not snapped)
    home: dict[str, str]  # placed non-equipment node -> its home equipment id
    blocked: set[Cell] = field(default_factory=set)  # shells of equipment bodies + clearance

    def equipment_by_id(self) -> dict[str, PlacedEquipment]:
        return {e.node.id: e for e in self.equipment}

    def position(self, node_id: str) -> Vec3:
        eq = self.equipment_by_id().get(node_id)
        return eq.position if eq else self.mapped[node_id]

    def snap(self, node_ids: list[str]) -> dict[str, Cell]:
        """Grid cell per point node (in the given order): nearest free cell to its wanted position."""
        taken: set[Cell] = set()
        cells: dict[str, Cell] = {}
        for nid in node_ids:
            cell = _free_cell(cell_of(self.mapped[nid]), taken, self.blocked, [cell_ranges(e) for e in self.equipment])
            taken.add(cell)
            cells[nid] = cell
        return cells


def _free_cell(cell: Cell, taken: set[Cell], blocked: set[Cell], bodies: list) -> Cell:
    """`cell` if free, else the nearest free cell in the same front plane (closest, then higher, then left)."""
    cell = (cell[0], cell[1], max(cell[2], MIN_K))

    def free(c: Cell) -> bool:
        return c not in taken and c not in blocked and c[2] >= MIN_K and not any(_inside(c, r) for r in bodies)

    if free(cell):
        return cell
    for r in range(1, NUDGE_MAX_CELLS + 1):
        ring = [(cell[0] + dx, cell[1], cell[2] + dz) for dx in range(-r, r + 1) for dz in range(-r, r + 1)
                if max(abs(dx), abs(dz)) == r]
        ring.sort(key=lambda c: (abs(c[0] - cell[0]) + abs(c[2] - cell[2]), -c[2], c[0]))
        if hit := next((c for c in ring if free(c)), None):
            return hit
    raise LayoutError("no free grid cell near a node")


def _homes(graph: PIDGraph, order: list[Node], placed: list[str]) -> dict[str, str]:
    """Nearest equipment along pipes (earlier in flow order wins ties); unreachable -> nearest on drawing."""
    nbrs = pipe_neighbours(graph)
    home: dict[str, str] = {n.id: n.id for n in order}
    queue = deque(n.id for n in order)
    while queue:
        cur = queue.popleft()
        for nxt in nbrs[cur]:
            if nxt not in home:
                home[nxt] = home[cur]
                queue.append(nxt)
    nodes = {n.id: n for n in graph.nodes}
    for nid in placed:
        if nid not in home:
            home[nid] = (_nearest_on_drawing(nodes[nid], order) or order[0]).id
    return {nid: home[nid] for nid in placed}


def _nearest_on_drawing(node: Node, equipment: list[Node]) -> Node | None:
    c = _bbox_centre(node)
    if c is None:
        return None
    same_page = [e for e in equipment if e.bbox is not None and e.bbox.page == node.bbox.page]
    return min(same_page, key=lambda e: math.dist(c, _bbox_centre(e)), default=None)


def place(graph: PIDGraph, placed: list[str]) -> Layout:
    """Place all equipment and map every node in `placed` (non-equipment) to a wanted 3D position."""
    nodes = {n.id: n for n in graph.nodes}
    eq_nodes = [n for n in graph.nodes if n.kind == NodeKind.equipment]
    if not eq_nodes:
        raise LayoutError("graph has no equipment")
    order = flow_order(graph, eq_nodes)
    equipment = [equipment_body(n) for n in order]
    by_id = {e.node.id: e for e in equipment}
    known = sorted(e.scale for e in equipment if e.scale is not None)
    scale = min(max(known[len(known) // 2], SCALE_RANGE[0]), SCALE_RANGE[1]) if known else DEFAULT_SCALE

    home = _homes(graph, order, placed)
    rel: dict[str, tuple[float, float]] = {}  # node -> (dX, dZ) from its anchor equipment centre
    anchor: dict[str, PlacedEquipment] = {}
    for nid in placed:
        node = nodes[nid]
        if (near := _nearest_on_drawing(node, order)) is not None:
            c, ec = _bbox_centre(node), _bbox_centre(near)
            rel[nid] = tuple(min(max(v * scale, -MAX_OFFSET_M), MAX_OFFSET_M) for v in (c[0] - ec[0], ec[1] - c[1]))
            anchor[nid] = by_id[near.id]

    x = 0.0  # equipment slots along X, each as wide as body + satellites (connectors go to the edge)
    for e in equipment:
        offsets = [rel[n][0] for n in placed if anchor.get(n) is e and nodes[n].kind != NodeKind.connector]
        left, right = min([-e.size[0] / 2, *offsets]), max([e.size[0] / 2, *offsets])
        cx = x - left
        e.position = (cx, 0.0, e.elevation + e.size[2] / 2)
        x = cx + right + CLEARANCE_M

    mapped: dict[str, Vec3] = {}
    for nid in placed:
        if nid in rel and nodes[nid].kind != NodeKind.connector:
            eq, (dx, dz) = anchor[nid], rel[nid]
            mapped[nid] = (eq.position[0] + dx, eq.front_y, max(eq.position[2] + dz, MIN_ELEVATION_M))

    xs = [v[0] for v in mapped.values()] + [v for e in equipment for v in (e.lo[0], e.hi[0])]
    lo_x, hi_x = min(xs) - CONNECTOR_GAP_M, max(xs) + CONNECTOR_GAP_M
    for nid in placed:
        if nodes[nid].kind == NodeKind.connector:
            eq = anchor.get(nid) or by_id[home[nid]]
            dx, dz = rel.get(nid, (1.0, 0.0))
            mapped[nid] = (lo_x if dx < 0 else hi_x, eq.front_y, max(eq.position[2] + dz, MIN_ELEVATION_M))

    _place_unanchored(graph, placed, mapped, by_id, home)
    blocked = set().union(*(blocked_cells(e) for e in equipment))
    return Layout(equipment, mapped, home, blocked)


def _place_unanchored(
    graph: PIDGraph, placed: list[str], mapped: dict[str, Vec3], by_id: dict[str, PlacedEquipment],
    home: dict[str, str],
) -> None:
    """Nodes without a drawing anchor: mean of placed neighbours, else just above their home equipment."""
    nbrs: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        nbrs[e.from_].append(e.to)
        nbrs[e.to].append(e.from_)
    todo = [n for n in placed if n not in mapped]
    for _ in range(3):
        for nid in list(todo):
            known = [mapped.get(m) or by_id[m].position for m in nbrs[nid] if m in mapped or m in by_id]
            if known:
                eq = by_id[home[nid]]
                x = sum(p[0] for p in known) / len(known)
                z = sum(p[2] for p in known) / len(known)
                mapped[nid] = (x, eq.front_y, max(z, MIN_ELEVATION_M))
                todo.remove(nid)
    for nid in todo:
        eq = by_id[home[nid]]
        mapped[nid] = (eq.position[0], eq.front_y, eq.hi[2] + 1.0)
