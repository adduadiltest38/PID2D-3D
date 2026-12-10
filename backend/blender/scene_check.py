"""Plain checks on scene.json inside Blender (no pydantic there). Plain Python, no bpy.

The API already validates the scene with `SceneSpec` before Blender runs; this is the second gate,
so the build script never trusts its input file. Every value is checked for type and range only;
text values (tags, subtypes) are used as object names / custom properties, never as code.
"""
import math

MAX_ITEMS = 20000  # scene items (equipment + valves + instruments + markers)
MAX_PIPES = 20000
MAX_POINTS = 5000  # per pipe
MAX_COORD_M = 10000.0
MAX_SIZE_M = 100.0
MAX_TEXT = 200
MAX_ID = 64

PARTS = {"vessel_h", "vessel_v", "pump", "compressor", "box"}
AXES = {"x", "y", "z"}
LISTS = ("equipment", "valves", "instruments", "markers", "pipes")


class SceneError(ValueError):
    pass


def _num(v, where: str, lo: float = -MAX_COORD_M, hi: float = MAX_COORD_M) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise SceneError(f"{where}: bad number")
    return float(v)


def _vec(v, where: str, lo: float = -MAX_COORD_M, hi: float = MAX_COORD_M) -> None:
    if not isinstance(v, list) or len(v) != 3:
        raise SceneError(f"{where}: expected 3 numbers")
    for i, x in enumerate(v):
        _num(x, f"{where}[{i}]", lo, hi)


def _text(v, where: str, optional: bool = True, max_len: int = MAX_TEXT) -> None:
    if v is None and optional:
        return
    if not isinstance(v, str) or not v.strip() and not optional or len(v) > max_len:
        raise SceneError(f"{where}: bad text")


def _choice(v, where: str, allowed: set[str]) -> None:
    if not isinstance(v, str) or v not in allowed:
        raise SceneError(f"{where}: not one of {sorted(allowed)}")


def _ids(v, where: str) -> list[str]:
    if not isinstance(v, list):
        raise SceneError(f"{where}: expected a list")
    for i, x in enumerate(v):
        _text(x, f"{where}[{i}]", optional=False, max_len=MAX_ID)
    return v


def check_scene(scene) -> None:
    """Raise SceneError on the first problem. Unknown keys are ignored (never read)."""
    if not isinstance(scene, dict):
        raise SceneError("scene: expected an object")
    for key in LISTS:
        if not isinstance(scene.get(key, []), list):
            raise SceneError(f"{key}: expected a list")
    if not isinstance(scene.get("meta"), dict):
        raise SceneError("meta: expected an object")
    eq, valves, instruments, markers, pipes = (scene.get(k, []) for k in LISTS)
    if len(eq) + len(valves) + len(instruments) + len(markers) > MAX_ITEMS or len(pipes) > MAX_PIPES:
        raise SceneError("scene too large")

    item_ids: set[str] = set()
    for key in ("equipment", "valves", "instruments", "markers"):
        for i, item in enumerate(scene.get(key, [])):
            where = f"{key}[{i}]"
            if not isinstance(item, dict):
                raise SceneError(f"{where}: expected an object")
            _text(item.get("id"), f"{where}.id", optional=False, max_len=MAX_ID)
            if item["id"] in item_ids:
                raise SceneError(f"{where}.id: duplicate")
            item_ids.add(item["id"])
            _text(item.get("tag"), f"{where}.tag")
            _text(item.get("subtype"), f"{where}.subtype")
            _vec(item.get("position"), f"{where}.position")

    for i, e in enumerate(eq):
        where = f"equipment[{i}]"
        _choice(e.get("part"), f"{where}.part", PARTS)
        _vec(e.get("size"), f"{where}.size", 0.01, MAX_SIZE_M)
        _num(e.get("rotation_deg", 0.0), f"{where}.rotation_deg", -360, 360)
        _num(e.get("elevation_m"), f"{where}.elevation_m", 0, MAX_SIZE_M)
        for k in ("diameter_m", "length_m"):
            if e.get(k) is not None:
                _num(e[k], f"{where}.{k}", 0.01, MAX_SIZE_M)
    for i, v in enumerate(valves):
        where = f"valves[{i}]"
        _choice(v.get("axis"), f"{where}.axis", AXES)
        _num(v.get("size_in"), f"{where}.size_in", 0.01, 200)
        _num(v.get("length_m"), f"{where}.length_m", 0.01, MAX_SIZE_M)
    for i, x in enumerate(instruments):
        where = f"instruments[{i}]"
        _choice(x.get("mount"), f"{where}.mount", {"on_pipe", "node"})
        if x.get("offset_m") is not None:
            _num(x["offset_m"], f"{where}.offset_m", 0, MAX_COORD_M * 10)
    for i, m in enumerate(markers):
        where = f"markers[{i}]"
        _choice(m.get("kind"), f"{where}.kind", {"connector", "other"})
        _choice(m.get("axis"), f"{where}.axis", AXES)

    pipe_ids: set[str] = set()
    for i, p in enumerate(pipes):
        where = f"pipes[{i}]"
        if not isinstance(p, dict):
            raise SceneError(f"{where}: expected an object")
        _text(p.get("id"), f"{where}.id", optional=False, max_len=MAX_ID)
        if p["id"] in pipe_ids:
            raise SceneError(f"{where}.id: duplicate")
        pipe_ids.add(p["id"])
        for k in ("from_id", "to_id"):
            _text(p.get(k), f"{where}.{k}", optional=False, max_len=MAX_ID)
            if p[k] not in item_ids:
                raise SceneError(f"{where}.{k}: unknown item")
        _text(p.get("line_tag"), f"{where}.line_tag")
        _text(p.get("service"), f"{where}.service")
        _choice(p.get("kind"), f"{where}.kind", {"process", "impulse"})
        _num(p.get("size_in"), f"{where}.size_in", 0.01, 200)
        _num(p.get("diameter_m"), f"{where}.diameter_m", 0.001, 10)
        points = p.get("points")
        if not isinstance(points, list) or not 2 <= len(points) <= MAX_POINTS:
            raise SceneError(f"{where}.points: expected 2-{MAX_POINTS} points")
        for j, pt in enumerate(points):
            _vec(pt, f"{where}.points[{j}]")

    for key in ("valves", "instruments", "markers"):
        for i, item in enumerate(scene.get(key, [])):
            if not set(_ids(item.get("pipe_ids", []), f"{key}[{i}].pipe_ids")) <= pipe_ids:
                raise SceneError(f"{key}[{i}].pipe_ids: unknown pipe")
    for i, x in enumerate(instruments):
        if x["mount"] == "on_pipe" and not x.get("pipe_ids"):
            raise SceneError(f"instruments[{i}]: on_pipe without a pipe")
