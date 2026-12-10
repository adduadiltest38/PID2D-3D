"""Simple PBR materials by type (Principled BSDF -> glTF metallic/roughness).

Shader nodes are found by type, never by (localised) name.
"""
import bpy

# name: (sRGB hex, metallic, roughness)
PALETTE = {
    "steel": ("#a7adb3", 0.6, 0.45),  # equipment shells
    "steel_dark": ("#5b6168", 0.6, 0.55),  # saddles, skirts, skids
    "concrete": ("#9b968c", 0.0, 0.9),  # plinths
    "machine": ("#3f6e8c", 0.3, 0.5),  # pump / compressor casings
    "motor": ("#4a5a3c", 0.3, 0.5),
    "flange": ("#80868c", 0.7, 0.4),
    "valve": ("#c0392b", 0.2, 0.45),
    "handwheel": ("#7a1f17", 0.2, 0.5),
    "actuator": ("#d9dde0", 0.1, 0.4),
    "instrument": ("#f1c40f", 0.1, 0.45),
    "instrument_face": ("#fbfbf5", 0.0, 0.6),
    "marker": ("#2e86de", 0.0, 0.5),
    "pipe_process": ("#8e9ba5", 0.5, 0.45),
    "pipe_impulse": ("#4d5560", 0.5, 0.45),
    "pipe_gas": ("#d4a017", 0.3, 0.5),
    "pipe_oil": ("#6e4b2a", 0.3, 0.5),
    "pipe_water": ("#2f80b5", 0.3, 0.5),
    "pipe_steam": ("#c8ccd0", 0.3, 0.5),
    "pipe_flare": ("#e67e22", 0.3, 0.5),
    "pipe_drain": ("#3b3b3b", 0.3, 0.6),
    "pipe_chemical": ("#8e44ad", 0.3, 0.5),
}
SERVICE_WORDS = {  # first keyword found in the pipe's service text picks its colour
    "flare": "pipe_flare", "vent": "pipe_flare", "steam": "pipe_steam", "water": "pipe_water",
    "drain": "pipe_drain", "chem": "pipe_chemical", "inhib": "pipe_chemical", "gas": "pipe_gas",
    "oil": "pipe_oil", "crude": "pipe_oil", "condensate": "pipe_oil",
}

_cache: dict[str, bpy.types.Material] = {}


def _linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _rgba(hex_: str) -> tuple[float, float, float, float]:
    return (*(_linear(int(hex_[i:i + 2], 16) / 255) for i in (1, 3, 5)), 1.0)


def get(name: str) -> bpy.types.Material:
    if name in _cache:
        return _cache[name]
    hex_, metallic, roughness = PALETTE[name]
    mat = bpy.data.materials.new(name)
    if mat.node_tree is None:  # older builds: nodes off by default
        mat.use_nodes = True
    bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    bsdf.inputs["Base Color"].default_value = _rgba(hex_)
    bsdf.inputs["Metallic"].default_value = metallic
    bsdf.inputs["Roughness"].default_value = roughness
    mat.diffuse_color = _rgba(hex_)  # viewport solid colour
    _cache[name] = mat
    return mat


def pipe(service: str | None, kind: str) -> bpy.types.Material:
    text = (service or "").lower()
    word = next((w for w in SERVICE_WORDS if w in text), None)
    return get(SERVICE_WORDS[word] if word else "pipe_impulse" if kind == "impulse" else "pipe_process")
