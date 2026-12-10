"""Plain checks on the hero render's extra input (hero.json + page image). Plain Python, no bpy.

hero.json = {"page_size": [w, h], "anchors": {item id: [u0, v0, u1, v1]}, "stills": [frame, ...] | null,
             "mode": "loop" | "orbit", "samples": int | null, "formats": ["webm", "mp4"]}
(mode, samples, formats optional: loop, the script's default samples, both formats).
Every value is checked for type and range only; ids are only looked up, never used as code.
"""
import math
from pathlib import Path

MAX_ITEMS = 20000  # anchors; same caps as scene_check
MAX_ID = 64
MAX_PAGE_BYTES = 60 * 1024 * 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_STILLS = 60
MAX_SAMPLES = 64
FORMATS = ("webm", "mp4")


class HeroError(ValueError):
    pass


def _unit(v, where: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1:
        raise HeroError(f"{where}: expected a number 0-1")
    return float(v)


def _int(v, lo: int, hi: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def check_hero(data, item_ids: set[str], last_frames: dict[str, int]) -> dict:
    """Raise HeroError on the first problem; returns {page_size, anchors (known ids only), stills,
    mode, samples, formats}. `last_frames` = last frame per mode (stills must fall inside it)."""
    if not isinstance(data, dict):
        raise HeroError("hero: expected an object")
    mode = data.get("mode", "loop")
    if not isinstance(mode, str) or mode not in last_frames:
        raise HeroError(f"mode: expected one of {', '.join(sorted(last_frames))}")
    last_frame = last_frames[mode]
    samples = data.get("samples")
    if samples is not None and not _int(samples, 1, MAX_SAMPLES):
        raise HeroError(f"samples: expected null or 1-{MAX_SAMPLES}")
    formats = data.get("formats", list(FORMATS))
    if not isinstance(formats, list) or not formats or not all(f in FORMATS for f in formats) \
            or len(set(formats)) != len(formats):
        raise HeroError(f"formats: expected a list of {', '.join(FORMATS)}")
    size = data.get("page_size")
    if not isinstance(size, list) or len(size) != 2 or not all(_int(s, 1, 100_000) for s in size):
        raise HeroError("page_size: expected 2 integers")
    anchors = data.get("anchors")
    if not isinstance(anchors, dict) or len(anchors) > MAX_ITEMS:
        raise HeroError("anchors: expected an object")
    known = {}
    for key, box in anchors.items():
        if len(key) > MAX_ID:
            raise HeroError("anchors: id too long")
        if not isinstance(box, list) or len(box) != 4:
            raise HeroError("anchors: expected [u0, v0, u1, v1]")
        u0, v0, u1, v1 = (_unit(x, f"anchors[{key}]") for x in box)
        if u0 > u1 or v0 > v1:
            raise HeroError(f"anchors[{key}]: box corners out of order")
        if key in item_ids:  # unknown ids are ignored, never read further
            known[key] = (u0, v0, u1, v1)
    stills = data.get("stills")
    if stills is not None and (not isinstance(stills, list) or not 1 <= len(stills) <= MAX_STILLS
                               or not all(_int(f, 1, last_frame) for f in stills)):
        raise HeroError(f"stills: expected null or 1-{MAX_STILLS} frames 1-{last_frame}")
    return {"page_size": size, "anchors": known, "stills": stills, "mode": mode, "samples": samples,
            "formats": formats}


def check_page(path: Path) -> None:
    if not path.is_file() or path.stat().st_size > MAX_PAGE_BYTES:
        raise HeroError("page image missing or too large")
    with path.open("rb") as f:
        if f.read(8) != PNG_MAGIC:
            raise HeroError("page image is not a PNG")
