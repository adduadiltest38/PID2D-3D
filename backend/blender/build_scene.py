"""Fixed build script. Runs INSIDE Blender:

    blender -b --factory-startup -P build_scene.py -- scene.json out.glb

Reads scene JSON only (checked by scene_check, never executed), builds one mesh object per scene
item from the parts library, exports glTF binary. Exit code 0 = built, 2 = bad arguments / bad
scene, 1 = any other error (Blender `--python-exit-code 1`).
Last stdout line on success: `BUILD_OK {"equipment": n, ...}`.
"""
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bpy  # noqa: E402

import geom  # noqa: E402
from parts import EQUIPMENT, instrument, marker, materials, pipe, valve  # noqa: E402
from scene_check import SceneError, check_scene  # noqa: E402

MAX_SCENE_BYTES = 50 * 1024 * 1024
NAME_BYTES = 63  # Blender's object name limit
NOZZLE_STUB_M = 0.05  # pipe end pushed this far into a flat / shell face (hides the seam)


def _args() -> tuple[Path, Path]:
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if len(argv) != 2:
        raise SceneError("usage: -- scene.json out.glb")
    return Path(argv[0]), Path(argv[1])


def _name(label: str | None, item_id: str) -> str:
    """'<tag> [<id>]' (or the id), cut to Blender's name limit; duplicates get Blender's .001 suffix."""
    if not label:
        return item_id.encode()[:NAME_BYTES].decode(errors="ignore")
    room = NAME_BYTES - len(f" [{item_id}]".encode())
    if room < 1:
        return item_id.encode()[:NAME_BYTES].decode(errors="ignore")
    return f"{label.encode()[:room].decode(errors='ignore')} [{item_id}]"


def _reset() -> None:
    """Empty the factory scene (default cube, camera, light) and its data."""
    for data in (bpy.data.objects, bpy.data.meshes, bpy.data.materials, bpy.data.cameras, bpy.data.lights):
        for block in list(data):
            data.remove(block)


def _equipment_end(eq: dict, end: tuple, inner: tuple) -> float:
    """How far a pipe end on this equipment's face goes into the body (to reach a curved head)."""
    direction = geom.unit(geom.sub(end, inner))  # outward face normal
    part = eq["part"]
    if part in ("vessel_h", "vessel_v"):
        a =math.radians(eq.get("rotation_deg", 0.0))
        axis = (math.cos(a), math.sin(a), 0.0) if part == "vessel_h" else (0.0, 0.0, 1.0)
        if abs(geom.dot(direction, axis)) > 0.9:  # end face: the elliptical head is set back
            dia = eq["size"][1] if part == "vessel_h" else eq["size"][0]
            return dia / 4 + 0.02
    return NOZZLE_STUB_M


def _pipe_part(p: dict, equipment: dict, valves: dict):
    """Pipe ends: into equipment bodies (with a nozzle flange), cut back to valve flange faces."""
    points = geom.clean([tuple(pt) for pt in p["points"]])
    if len(points) < 2:
        return None
    flanges, grow, cut = [], [0.0, 0.0], [0.0, 0.0]
    for i, item_id in enumerate((p["from_id"], p["to_id"])):
        end, inner = (points[0], points[1]) if i == 0 else (points[-1], points[-2])
        if item_id in equipment:
            grow[i] = _equipment_end(equipment[item_id], end, inner)
            flanges.append((end, geom.sub(end, inner)))
        elif item_id in valves:
            cut[i] = valves[item_id]["length_m"] / 2
    points = geom.extend(geom.trim(points, cut[0], cut[1]), grow[0], grow[1])
    return pipe(points, p["diameter_m"], materials.pipe(p.get("service"), p["kind"]), flanges), points[0]


def build(scene: dict) -> dict:
    collection = bpy.context.scene.collection
    equipment = {e["id"]: e for e in scene.get("equipment", [])}
    valves = {v["id"]: v for v in scene.get("valves", [])}
    pipes = {p["id"]: p for p in scene.get("pipes", [])}
    # "skipped" = zero-length pipes (no object); the API checks the sum against the scene item count
    counts = dict.fromkeys(("equipment", "valves", "instruments", "markers", "pipes", "skipped"), 0)

    for e in equipment.values():
        EQUIPMENT[e["part"]](e).to_object(_name(e.get("tag"), e["id"]), collection, {
            "id": e["id"], "kind": "equipment", "tag": e.get("tag"), "subtype": e.get("subtype"), "part": e["part"],
        }, e["position"])
        counts["equipment"] += 1
    for v in valves.values():
        valve(v).to_object(_name(v.get("tag"), v["id"]), collection, {
            "id": v["id"], "kind": "valve", "tag": v.get("tag"), "subtype": v.get("subtype"),
        }, v["position"])
        counts["valves"] += 1
    for x in scene.get("instruments", []):
        stem = (0, 0, 1)
        if x["mount"] == "on_pipe":
            _, direction = geom.point_at([tuple(pt) for pt in pipes[x["pipe_ids"][0]]["points"]], x.get("offset_m") or 0)
            stem = (0, -1, 0) if abs(direction[2]) > 0.7 else (0, 0, 1)  # vertical pipe: stem to the front
        instrument(x, stem).to_object(_name(x.get("tag"), x["id"]), collection, {
            "id": x["id"], "kind": "instrument", "tag": x.get("tag"), "subtype": x.get("subtype"), "mount": x["mount"],
        }, x["position"])
        counts["instruments"] += 1
    for m in scene.get("markers", []):
        marker(m).to_object(_name(m.get("tag"), m["id"]), collection, {
            "id": m["id"], "kind": m["kind"], "tag": m.get("tag"),
        }, m["position"])
        counts["markers"] += 1
    for p in pipes.values():
        built = _pipe_part(p, equipment, valves)
        if built is None:
            counts["skipped"] += 1
            continue
        part, origin = built
        part.to_object(_name(p.get("line_tag"), p["id"]), collection, {
            "id": p["id"], "kind": "pipe", "line_tag": p.get("line_tag"), "service": p.get("service"),
            "pipe_kind": p["kind"], "size_in": p.get("size_in"),
        }, origin)
        counts["pipes"] += 1
    return counts


def main() -> int:
    started = time.perf_counter()
    try:
        scene_path, out = _args()
        if out.suffix.lower() != ".glb":
            raise SceneError("output must be a .glb file")
        if not scene_path.is_file() or scene_path.stat().st_size > MAX_SCENE_BYTES:
            raise SceneError("scene file missing or too large")
        scene = json.loads(scene_path.read_text(encoding="utf-8"))
        check_scene(scene)
    except (SceneError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
        print(f"SCENE_INVALID {exc}", flush=True)
        return 2
    _reset()
    counts = build(scene)
    bpy.ops.export_scene.gltf(
        filepath=str(out), export_format="GLB", export_extras=True, export_yup=True, use_selection=False,
        export_cameras=False, export_lights=False, export_animations=False, export_apply=False,
    )
    counts["seconds"] = round(time.perf_counter() - started, 2)
    print("BUILD_OK " + json.dumps(counts), flush=True)
    return 0


if __name__ == "__main__":
    code = main()
    if code:
        sys.exit(code)
