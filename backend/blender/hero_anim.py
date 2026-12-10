"""Hero loop render (home page video). Runs INSIDE Blender:

    blender -b --factory-startup -P hero_anim.py -- scene.json page.png hero.json out_dir

Builds the scene with the build script's parts (same scene checks), lays the page image on the stage
as a sheet and animates one seamless loop: the sheet drops into a glowing frame, a scan line lights
the symbols, items rise from their drawing spot to their 3D spot while pipes grow, the camera swings,
the model fades and the frame is empty again.

hero.json = {"page_size": [w, h], "anchors": {item id: [u0, v0, u1, v1]}, "stills": [frame, ...] | null,
             "mode": "loop" | "orbit", "samples": int | null, "formats": ["webm", "mp4"]}
(anchors = drawing bbox, page-normalised 0-1, v down). `stills` = render only those frames (look
check) as out_dir/still_NNNN.png; null = every frame to out_dir/frames, then hero.webm (VP9) and/or
hero.mp4 (H.264), as `formats` lists, encoded from those frames by the sequencer (no second 3D render).
`mode` "orbit" = no drawing story: the finished model with a tag label over every tagged item, the
camera makes one full turn (the animation download). `samples` = EEVEE samples (speed).
Inputs are data, never code. Exit 0 = done, 2 = bad arguments / input, 1 = other error.
Last stdout line on success: `HERO_OK {"frames": n, ...}`.
"""
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bpy  # noqa: E402
from mathutils import Vector  # noqa: E402

import build_scene  # noqa: E402
from hero_check import HeroError, check_hero, check_page  # noqa: E402
from parts import materials  # noqa: E402
from parts.core import Part  # noqa: E402
from scene_check import SceneError, check_scene  # noqa: E402

MAX_JSON_BYTES = 50 * 1024 * 1024

FPS, END = 30, 240  # 8 s loop; frame END+1 would equal frame 1
ORBIT_END = 240  # 8 s orbit: one full camera turn around the finished model
LAST_FRAMES = {"loop": END, "orbit": ORBIT_END}
RES = (1280, 720)
SAMPLES = 24
VIDEO_KBPS = {"webm": 1400, "mp4": 1600}

NAVY, PAPER, GROUND = "#060a18", "#0a1530", "#070c1c"
CYAN, VIOLET = "#4fd8ff", "#9b7bff"


def F(seconds: float) -> int:
    """Seconds into the loop -> 1-based frame."""
    return int(round(seconds * FPS)) + 1


# storyboard (frames)
DROP_LAND, BOUNCE_TOP, SETTLE = F(1.0), F(1.2), F(1.45)
SCAN = (F(1.5), F(2.9))
RISE = (F(3.0), F(5.0))
PIPES_DONE = F(5.5)
DIM = (F(3.3), F(5.4))
ORBIT = (F(5.5), F(7.0))
SHEET_FADE = (F(6.3), F(7.4))
FADE = (F(7.0), F(7.8))
EQUIPMENT_RISE_FRAMES, SMALL_RISE_FRAMES = 30, 18


# --- inputs -------------------------------------------------------------------------------------

def _args() -> tuple[Path, Path, Path, Path]:
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if len(argv) != 4:
        raise HeroError("usage: -- scene.json page.png hero.json out_dir")
    return tuple(Path(a) for a in argv)


def _read_json(path: Path, what: str):
    if not path.is_file() or path.stat().st_size > MAX_JSON_BYTES:
        raise HeroError(f"{what} missing or too large")
    return json.loads(path.read_text(encoding="utf-8"))


# --- small helpers ------------------------------------------------------------------------------

def _rgb(hex_: str) -> tuple[float, float, float, float]:
    return materials._rgba(hex_)


def _key(target, path: str, frame: int, value, interpolation: str | None = None) -> None:
    """Keyframe `target.path = value` at `frame`; `interpolation` applies to the segment after it."""
    setattr(target, path, value)
    target.keyframe_insert(path, frame=frame)
    if interpolation:
        _set_interpolation(target, path, frame, interpolation)


def _key_socket(socket, frame: int, value) -> None:
    socket.default_value = value
    socket.keyframe_insert("default_value", frame=frame)


def _fcurves(id_data):
    """F-curves of an ID's action (legacy `action.fcurves`, or the 4.4+ layered action's channelbags)."""
    anim = id_data.animation_data
    action = anim.action if anim else None
    if action is None:
        return []
    if hasattr(action, "fcurves"):
        return list(action.fcurves)
    curves = []
    for layer in action.layers:
        for strip in layer.strips:
            for bag in strip.channelbags:
                curves.extend(bag.fcurves)
    return curves


def _set_interpolation(target, path: str, frame: int, interpolation: str) -> None:
    owner = target.id_data
    full = target.path_from_id(path) if target != owner else path
    for fc in _fcurves(owner):
        if fc.data_path == full:
            for kp in fc.keyframe_points:
                if abs(kp.co.x - frame) < 0.5:
                    kp.interpolation = interpolation


def _emission_mat(name: str, hex_: str, strength: float, see_through: bool = False):
    """Pure glow. `see_through` = transparent + emission (additive), for overlays on the sheet."""
    mat = bpy.data.materials.new(name)
    if mat.node_tree is None:
        mat.use_nodes = True
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    for n in list(nodes):
        nodes.remove(n)
    out = nodes.new("ShaderNodeOutputMaterial")
    emit = nodes.new("ShaderNodeEmission")
    emit.inputs["Color"].default_value = _rgb(hex_)
    emit.inputs["Strength"].default_value = strength
    if see_through:
        add = nodes.new("ShaderNodeAddShader")
        links.new(nodes.new("ShaderNodeBsdfTransparent").outputs[0], add.inputs[0])
        links.new(emit.outputs[0], add.inputs[1])
        links.new(add.outputs[0], out.inputs["Surface"])
        mat.surface_render_method = "BLENDED"
    else:
        links.new(emit.outputs[0], out.inputs["Surface"])
    return mat, emit.inputs["Strength"]


def _no_shadow(obj) -> None:
    for attr in ("visible_shadow",):
        if hasattr(obj, attr):
            setattr(obj, attr, False)


def _box(name: str, centre, size, mat, collection):
    part = Part()
    part.box(centre, size, mat)
    return part.to_object(name, collection, {}, centre)


def _mix_float(nodes, links, fac, a, b):
    """ShaderNodeMix (float): sockets picked by identifier, never by (localised) name."""
    mix = nodes.new("ShaderNodeMix")
    mix.data_type = "FLOAT"
    sock = {s.identifier: s for s in mix.inputs}
    for target, src in ((sock["Factor_Float"], fac), (sock["A_Float"], a), (sock["B_Float"], b)):
        if isinstance(src, (int, float)):
            target.default_value = src
        else:
            links.new(src, target)
    return next(s for s in mix.outputs if s.identifier == "Result_Float")


def _math(nodes, links, op: str, a, b=None):
    node = nodes.new("ShaderNodeMath")
    node.operation = op
    for i, src in enumerate((a, b)):
        if src is None:
            continue
        if isinstance(src, (int, float)):
            node.inputs[i].default_value = src
        else:
            links.new(src, node.inputs[i])
    return node.outputs[0]


# --- stage ----------------------------------------------------------------------------------------

class Stage:
    """Sheet rectangle on the ground under the model; maps page coords to world XY."""

    def __init__(self, scene: dict, page_size: list[int]):
        pts = [x["position"] for k in ("equipment", "valves", "instruments", "markers") for x in scene.get(k, [])]
        pts += [pt for p in scene.get("pipes", []) for pt in p["points"]]
        if not pts:
            raise HeroError("scene has no items")
        lo = [min(p[i] for p in pts) for i in range(3)]
        hi = [max(p[i] for p in pts) for i in range(3)]
        self.centre = Vector(((lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, 0.0))
        self.height_m = hi[2]
        self.w = max((hi[0] - lo[0]) * 1.25, 6.0)
        self.h = self.w * page_size[1] / page_size[0]

    def at(self, u: float, v: float, z: float = 0.0) -> Vector:
        return Vector((self.centre.x + (u - 0.5) * self.w, self.centre.y + (0.5 - v) * self.h, z))


def _world(scene) -> None:
    world = bpy.data.worlds.new("hero")
    if world.node_tree is None:
        world.use_nodes = True
    bg = next(n for n in world.node_tree.nodes if n.type == "BACKGROUND")
    bg.inputs["Color"].default_value = _rgb(NAVY)
    bg.inputs["Strength"].default_value = 1.0
    scene.world = world


def _ground(collection) -> None:
    mat = bpy.data.materials.new("hero_ground")
    if mat.node_tree is None:
        mat.use_nodes = True
    bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    bsdf.inputs["Base Color"].default_value = _rgb(GROUND)
    bsdf.inputs["Roughness"].default_value = 0.8
    _box("hero_ground", (0, 0, -0.05), (400, 400, 0.1), mat, collection)


def _sheet(stage: Stage, page: Path, collection):
    """Blueprint-style sheet: drawing lines glow cyan on navy paper, then dim into a faint grid."""
    mesh = bpy.data.meshes.new("hero_sheet")
    hw, hh = stage.w / 2, stage.h / 2
    mesh.from_pydata([(-hw, -hh, 0), (hw, -hh, 0), (hw, hh, 0), (-hw, hh, 0)], [], [(0, 1, 2, 3)])
    uv = mesh.uv_layers.new(name="UVMap")
    for loop, co in zip(uv.data, ((0, 0), (1, 0), (1, 1), (0, 1))):
        loop.uv = co
    obj = bpy.data.objects.new("hero_sheet", mesh)
    collection.objects.link(obj)

    mat = bpy.data.materials.new("hero_sheet")
    if mat.node_tree is None:
        mat.use_nodes = True
    mat.surface_render_method = "BLENDED"
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    bsdf = next(n for n in nodes if n.type == "BSDF_PRINCIPLED")
    tex = nodes.new("ShaderNodeTexImage")
    tex.image = bpy.data.images.load(str(page), check_existing=False)
    tex.interpolation = "Cubic"
    coord = nodes.new("ShaderNodeTexCoord")
    links.new(coord.outputs["UV"], tex.inputs["Vector"])
    bw = nodes.new("ShaderNodeRGBToBW")
    links.new(tex.outputs["Color"], bw.inputs[0])
    ink = _math(nodes, links, "SUBTRACT", 1.0, bw.outputs[0])  # 1 = drawn line
    sep = nodes.new("ShaderNodeSeparateXYZ")
    links.new(coord.outputs["UV"], sep.inputs[0])
    grid = None
    for axis, cells in ((0, stage.w), (1, stage.h)):  # 1 m grid
        frac = _math(nodes, links, "FRACT", _math(nodes, links, "MULTIPLY", sep.outputs[axis], cells))
        line = _math(nodes, links, "LESS_THAN", frac, 0.03)
        grid = line if grid is None else _math(nodes, links, "MAXIMUM", grid, line)
    dim = nodes.new("ShaderNodeValue")
    dim.label = "dim"
    alpha = nodes.new("ShaderNodeValue")
    alpha.label = "alpha"
    glow = _mix_float(nodes, links, dim.outputs[0], ink, _math(nodes, links, "MULTIPLY", grid, 0.3))

    tint = nodes.new("ShaderNodeMix")
    tint.data_type = "RGBA"
    tsock = {s.identifier: s for s in tint.inputs}
    links.new(glow, tsock["Factor_Float"])
    tsock["A_Color"].default_value = _rgb(PAPER)
    tsock["B_Color"].default_value = _rgb(CYAN)
    links.new(next(s for s in tint.outputs if s.identifier == "Result_Color"), bsdf.inputs["Base Color"])
    bsdf.inputs["Roughness"].default_value = 0.6
    bsdf.inputs["Emission Color"].default_value = _rgb(CYAN)
    links.new(_math(nodes, links, "MULTIPLY", glow, 2.2), bsdf.inputs["Emission Strength"])
    links.new(alpha.outputs[0], bsdf.inputs["Alpha"])
    mesh.materials.append(mat)
    _no_shadow(obj)

    rest = stage.at(0.5, 0.5, 0.02)
    _key(obj, "location", 1, rest + Vector((0, -stage.h * 0.15, stage.w * 0.4)), "QUAD")
    _set_easing(obj, "location", 1, "EASE_IN")  # falls faster and faster
    _key(obj, "rotation_euler", 1, (math.radians(-35), math.radians(8), math.radians(-10)))
    _key(obj, "location", DROP_LAND, rest)
    _key(obj, "rotation_euler", DROP_LAND, (0, 0, 0))
    _key(obj, "location", BOUNCE_TOP, rest + Vector((0, 0, 0.25)))
    _key(obj, "location", SETTLE, rest)
    for frame, value in ((1, 0.0), (DIM[0], 0.0), (DIM[1], 1.0)):
        _key_socket(dim.outputs[0], frame, value)
    for frame, value in ((1, 0.0), (F(0.3), 1.0), (SHEET_FADE[0], 1.0), (SHEET_FADE[1], 0.0)):
        _key_socket(alpha.outputs[0], frame, value)
    return obj


def _set_easing(target, path: str, frame: int, easing: str) -> None:
    for fc in _fcurves(target.id_data):
        if fc.data_path == path:
            for kp in fc.keyframe_points:
                if abs(kp.co.x - frame) < 0.5:
                    kp.easing = easing


def _drop_frame(stage: Stage, collection) -> None:
    """Glowing rectangle the sheet lands in: slow pulse (same value at frame 1 and END) + landing flash."""
    mat, strength = _emission_mat("hero_frame", CYAN, 3.0)
    m, t = 0.35, 0.06
    w, h = stage.w + 2 * m, stage.h + 2 * m
    c = stage.at(0.5, 0.5, 0.015)
    for name, off, size in (("n", (0, h / 2), (w + t, t)), ("s", (0, -h / 2), (w + t, t)),
                            ("e", (w / 2, 0), (t, h + t)), ("w", (-w / 2, 0), (t, h + t))):
        _no_shadow(_box(f"hero_frame_{name}", c + Vector((*off, 0)), (*size, 0.03), mat, collection))
    for frame, value in ((1, 3.0), (DROP_LAND - 1, 3.0), (DROP_LAND + 2, 12.0), (SETTLE + 12, 4.0),
                         (F(4.0), 5.0), (END, 3.0)):
        _key_socket(strength, frame, value)


def _scan(stage: Stage, collection) -> None:
    mat, _ = _emission_mat("hero_scan", CYAN, 14.0)
    bar = _box("hero_scan", stage.at(0.0, 0.5, 0.05), (0.1, stage.h, 0.02), mat, collection)
    _no_shadow(bar)
    _key(bar, "scale", 1, (0, 0, 0), "CONSTANT")
    _key(bar, "scale", SCAN[0], (1, 1, 1), "CONSTANT")
    _key(bar, "scale", SCAN[1], (0, 0, 0), "CONSTANT")
    _key(bar, "location", SCAN[0], stage.at(0.0, 0.5, 0.05), "LINEAR")
    _key(bar, "location", SCAN[1], stage.at(1.0, 0.5, 0.05))


def _highlight(stage: Stage, item_id: str, box, kind: str, lift_frame: int, collection) -> None:
    """Symbol glow on the sheet: lights when the scan line passes, fades as the item lifts off."""
    u0, v0, u1, v1 = box
    hue = VIOLET if kind == "equipment" else CYAN
    mat, strength = _emission_mat(f"hero_hit_{item_id}", hue, 0.0, see_through=True)
    centre = stage.at((u0 + u1) / 2, (v0 + v1) / 2, 0.04)
    size = (max((u1 - u0) * stage.w, 0.12), max((v1 - v0) * stage.h, 0.12), 0.005)
    _no_shadow(_box(f"hero_hit_{item_id}", centre, size, mat, collection))
    hit = SCAN[0] + round((u0 + u1) / 2 * (SCAN[1] - SCAN[0]))
    for frame, value in ((1, 0.0), (hit - 1, 0.0), (hit + 2, 6.0), (hit + 10, 1.2),
                         (max(lift_frame, hit + 11), 1.2), (max(lift_frame, hit + 11) + 6, 0.0)):
        _key_socket(strength, frame, value)


def _rim_glow(mat) -> None:
    """Cyan facing-ratio emission on a part material: glowing edges on the dark stage."""
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    bsdf = next(n for n in nodes if n.type == "BSDF_PRINCIPLED")
    weight = nodes.new("ShaderNodeLayerWeight")
    weight.inputs["Blend"].default_value = 0.35
    edge = _math(nodes, links, "POWER", weight.outputs["Facing"], 3.0)
    links.new(_math(nodes, links, "MULTIPLY", edge, 2.0), bsdf.inputs["Emission Strength"])
    bsdf.inputs["Emission Color"].default_value = _rgb(CYAN)


def _fade(mat) -> None:
    bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    for frame, value in ((1, 1.0), (FADE[0], 1.0), (FADE[1], 0.0)):
        _key_socket(bsdf.inputs["Alpha"], frame, value)


def _animate_items(scene: dict, stage: Stage, anchors: dict, collection) -> int:
    objects = {o["id"]: o for o in collection.objects if "id" in o and "kind" in o}
    kinds = {x["id"]: k for k in ("equipment", "valves", "instruments", "markers") for x in scene.get(k, [])}
    small = sorted((i for i in kinds if kinds[i] != "equipment" and i in objects),
                   key=lambda i: objects[i].location.x)
    span = max(RISE[1] - SMALL_RISE_FRAMES - (RISE[0] + 12), 1)
    start = {i: RISE[0] for i in kinds if kinds[i] == "equipment"}
    for n, i in enumerate(small):
        start[i] = RISE[0] + 12 + round(n * span / max(len(small) - 1, 1))
    landed = {}
    for item_id, s in start.items():
        obj = objects.get(item_id)
        if obj is None:
            continue
        final = obj.location.copy()
        box = anchors.get(item_id)
        spot = stage.at((box[0] + box[2]) / 2, (box[1] + box[3]) / 2, 0.05) if box else Vector((final.x, final.y, 0.05))
        dur = EQUIPMENT_RISE_FRAMES if kinds[item_id] == "equipment" else SMALL_RISE_FRAMES
        _key(obj, "location", 1, spot)
        _key(obj, "scale", 1, (0.001,) * 3)
        _key(obj, "location", s, spot)
        _key(obj, "scale", s, (0.001,) * 3)
        _key(obj, "location", s + dur, final)
        _key(obj, "scale", s + dur, (1, 1, 1))
        landed[item_id] = s + dur
        if box:
            _highlight(stage, item_id, box, kinds[item_id], s, collection)

    for p in scene.get("pipes", []):
        obj = objects.get(p["id"])
        if obj is None:
            continue
        pts = p["points"]
        length = sum((Vector(b) - Vector(a)).length for a, b in zip(pts, pts[1:]))
        dur = max(8, min(20, round(length * 3)))
        begin = max(landed.get(p["from_id"], RISE[0]), landed.get(p["to_id"], RISE[0])) - 3
        begin = min(begin, PIPES_DONE - dur)
        grow = obj.modifiers.new("grow", "BUILD")
        grow.frame_start, grow.frame_duration = begin, dur

    mats = {m for o in objects.values() for m in o.data.materials if m is not None}
    for mat in mats:
        _rim_glow(mat)
        _fade(mat)
    return len(objects)


def _lights_camera(stage: Stage, collection, scene, lights_follow: bool = False):
    """Lights + camera on a rig (an empty at the target the camera turns around). Returns (rig, camera).
    `lights_follow` = lights turn with the rig, so a full orbit keeps the same lighting."""
    target = bpy.data.objects.new("hero_target", None)
    target.location = stage.centre + Vector((0, 0, min(stage.height_m * 0.35, 2.0)))
    collection.objects.link(target)

    rig = bpy.data.objects.new("hero_rig", None)
    rig.location = target.location
    collection.objects.link(rig)

    def area(name, colour, energy, offset, size):
        light = bpy.data.lights.new(name, "AREA")
        light.color, light.energy, light.size = _rgb(colour)[:3], energy, size
        obj = bpy.data.objects.new(name, light)
        if lights_follow:
            obj.parent = rig
            obj.location = stage.centre + Vector(offset) - rig.location
        else:
            obj.location = stage.centre + Vector(offset)
        track = obj.constraints.new("TRACK_TO")
        track.target, track.track_axis, track.up_axis = target, "TRACK_NEGATIVE_Z", "UP_Y"
        collection.objects.link(obj)

    s = stage.w
    area("hero_key", "#ffffff", 120 * s, (-0.25 * s, -0.8 * s, 0.7 * s), 0.4 * s)
    area("hero_rim_cyan", CYAN, 150 * s, (-0.6 * s, 0.7 * s, 0.55 * s), 0.3 * s)
    area("hero_rim_violet", VIOLET, 150 * s, (0.65 * s, 0.65 * s, 0.5 * s), 0.3 * s)
    cam_data = bpy.data.cameras.new("hero_cam")
    cam_data.lens = 35
    cam = bpy.data.objects.new("hero_cam", cam_data)
    elev, dist = math.radians(32), s * 1.18
    cam.location = (0, -dist * math.cos(elev), dist * math.sin(elev))
    cam.parent = rig
    track = cam.constraints.new("TRACK_TO")
    track.target, track.track_axis, track.up_axis = target, "TRACK_NEGATIVE_Z", "UP_Y"
    collection.objects.link(cam)
    scene.camera = cam
    return rig, cam


AZ0 = math.radians(-14)  # camera start: front-left of the plant


def _swing(rig) -> None:
    """Loop: the camera swings 20 deg at ORBIT and back to its start by END."""
    for frame, az in ((1, AZ0), (ORBIT[0], AZ0), (ORBIT[1], AZ0 + math.radians(20)), (END, AZ0)):
        _key(rig, "rotation_euler", frame, (0, 0, az))


def _turntable(rig, end: int) -> None:
    """Orbit: one full turn at constant speed; frame end+1 would equal frame 1 (seamless)."""
    _key(rig, "rotation_euler", 1, (0, 0, AZ0), "LINEAR")
    _key(rig, "rotation_euler", end + 1, (0, 0, AZ0 + 2 * math.pi), "LINEAR")


def _labels(collection, camera, stage: Stage) -> int:
    """Tag label over every tagged item (not pipes), turned to face the camera. Tags are text, never code."""
    size = min(max(stage.w * 0.02, 0.15), 0.8)
    mats = {"equipment": _emission_mat("hero_label_eq", VIOLET, 6.0)[0]}
    mats["other"] = _emission_mat("hero_label", CYAN, 3.0)[0]
    bpy.context.view_layer.update()  # world matrices of the freshly built parts
    count = 0
    for obj in list(collection.objects):
        tag, kind = obj.get("tag"), obj.get("kind")
        if not tag or kind is None or kind == "pipe":
            continue
        top = max((obj.matrix_world @ Vector(c)).z for c in obj.bound_box)
        x, y, _ = obj.matrix_world.translation
        curve = bpy.data.curves.new(f"hero_label_{obj['id']}", "FONT")
        curve.body = str(tag)[:40]
        curve.align_x, curve.align_y = "CENTER", "BOTTOM"
        big = kind == "equipment"
        curve.size = size * (1.6 if big else 1.0)
        curve.materials.append(mats["equipment" if big else "other"])
        label = bpy.data.objects.new(f"hero_label_{obj['id']}", curve)
        label.location = (x, y, top + size * (1.0 if big else 0.4))
        track = label.constraints.new("TRACK_TO")
        track.target, track.track_axis, track.up_axis = camera, "TRACK_Z", "UP_Y"
        _no_shadow(label)
        collection.objects.link(label)
        count += 1
    return count


def _bloom(scene) -> None:
    """Compositor glare (bloom) on bright emission; skipped if this Blender's compositor API differs."""
    try:
        tree = bpy.data.node_groups.new("hero_comp", "CompositorNodeTree")
        tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
        layers = tree.nodes.new("CompositorNodeRLayers")
        glare = tree.nodes.new("CompositorNodeGlare")
        out = tree.nodes.new("NodeGroupOutput")
        glare.inputs["Type"].default_value = "Bloom"
        glare.inputs["Threshold"].default_value = 0.9
        glare.inputs["Strength"].default_value = 0.6
        glare.inputs["Size"].default_value = 0.6
        tree.links.new(layers.outputs["Image"], glare.inputs["Image"])
        tree.links.new(glare.outputs["Image"], out.inputs[0])
        scene.compositing_node_group = tree
        print("HERO_BLOOM on", flush=True)
    except (AttributeError, KeyError, TypeError, RuntimeError) as exc:
        print(f"HERO_BLOOM off ({type(exc).__name__}: {exc})", flush=True)


def _render_settings(scene, end: int, samples: int) -> None:
    r = scene.render
    try:
        r.engine = "BLENDER_EEVEE"
    except TypeError:
        r.engine = "BLENDER_WORKBENCH"
    if r.engine == "BLENDER_EEVEE":
        scene.eevee.taa_render_samples = samples
    r.resolution_x, r.resolution_y, r.resolution_percentage = *RES, 100
    r.fps, r.fps_base = FPS, 1.0
    scene.frame_start, scene.frame_end = 1, end
    r.image_settings.file_format = "PNG"
    r.image_settings.color_mode = "RGB"
    scene.view_settings.view_transform = "AgX"


# --- output ---------------------------------------------------------------------------------------

def _render_stills(scene, out_dir: Path, frames: list[int]) -> None:
    for frame in frames:
        scene.frame_set(frame)
        scene.render.filepath = str(out_dir / f"still_{frame:04d}.png")
        bpy.ops.render.render(write_still=True)


ENCODERS = {"webm": ("WEBM", "WEBM"), "mp4": ("MPEG4", "H264")}  # format -> (container, codec)


def _encode(frames_dir: Path, out: Path, fmt: str, end: int) -> None:
    """PNG frames -> one video by the sequencer (display-referred frames: Standard view, no re-grade)."""
    container, codec = ENCODERS[fmt]
    enc = bpy.data.scenes.new(f"encode_{container}")
    se = enc.sequence_editor_create()
    strip = se.strips.new_image(name="frames", filepath=str(frames_dir / "f_0001.png"), channel=1, frame_start=1)
    for i in range(2, end + 1):
        strip.elements.append(f"f_{i:04d}.png")
    enc.frame_start, enc.frame_end = 1, end
    r = enc.render
    r.resolution_x, r.resolution_y, r.resolution_percentage = *RES, 100
    r.fps, r.fps_base = FPS, 1.0
    r.use_sequencer = True
    enc.view_settings.view_transform = "Standard"
    enc.view_settings.look = "None"
    r.image_settings.media_type = "VIDEO"
    r.image_settings.file_format = "FFMPEG"
    ff = r.ffmpeg
    ff.format, ff.codec = container, codec
    ff.constant_rate_factor = "NONE"
    ff.video_bitrate = VIDEO_KBPS[fmt]
    ff.gopsize = FPS
    ff.ffmpeg_preset = "BEST"
    ff.audio_codec = "NONE"
    r.filepath = str(out)
    with bpy.context.temp_override(scene=enc):
        bpy.ops.render.render(animation=True, scene=enc.name)
    bpy.data.scenes.remove(enc)


def main() -> int:
    started = time.perf_counter()
    try:
        scene_path, page, hero_path, out_dir = _args()
        if not out_dir.is_dir():
            raise HeroError("out_dir must be an existing directory")
        scene = _read_json(scene_path, "scene file")
        check_scene(scene)
        item_ids = {x["id"] for k in ("equipment", "valves", "instruments", "markers") for x in scene.get(k, [])}
        hero = check_hero(_read_json(hero_path, "hero file"), item_ids, LAST_FRAMES)
        check_page(page)
        stage = Stage(scene, hero["page_size"])
    except (SceneError, HeroError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
        print(f"HERO_INVALID {exc}", flush=True)
        return 2

    end = LAST_FRAMES[hero["mode"]]
    build_scene._reset()
    bscene = bpy.context.scene
    collection = bscene.collection
    counts = build_scene.build(scene)
    _world(bscene)
    _ground(collection)
    result = {"mode": hero["mode"], "skipped": counts["skipped"], "last_frame": end}
    if hero["mode"] == "loop":
        result["objects"] = _animate_items(scene, stage, hero["anchors"], collection)
        result["anchors"] = len(hero["anchors"])
        _sheet(stage, page, collection)
        _drop_frame(stage, collection)
        _scan(stage, collection)
        rig, _ = _lights_camera(stage, collection, bscene)
        _swing(rig)
        result["poster_frame"] = ORBIT[0]
        result["storyboard"] = [F(0.6), SETTLE, F(2.2), F(4.0), ORBIT[0], F(6.3), F(7.4), END]
    else:
        for mat in {m for o in collection.objects if o.get("kind") for m in o.data.materials if m is not None}:
            _rim_glow(mat)
        rig, cam = _lights_camera(stage, collection, bscene, lights_follow=True)
        _turntable(rig, end)
        result["labels"] = _labels(collection, cam, stage)
    _render_settings(bscene, end, hero["samples"] or SAMPLES)
    _bloom(bscene)
    result["engine"] = bscene.render.engine

    if hero["stills"]:
        _render_stills(bscene, out_dir, hero["stills"])
        result["stills"] = len(hero["stills"])
    else:
        frames = out_dir / "frames"
        frames.mkdir(exist_ok=True)
        bscene.render.filepath = str(frames / "f_")
        bpy.ops.render.render(animation=True)
        result["frames"] = end
        for fmt in hero["formats"]:
            _encode(frames, out_dir / f"hero.{fmt}", fmt, end)
    result["seconds"] = round(time.perf_counter() - started, 1)
    print("HERO_OK " + json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    code = main()
    if code:
        sys.exit(code)
