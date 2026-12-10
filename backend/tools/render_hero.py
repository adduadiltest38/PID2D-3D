"""Renders the home page hero loop from a built job's files (no LLM calls, no DB).

Run from backend/ (reads DATA_DIR / BLENDER_PATH from backend/.env; safe while the server runs):
  .venv/Scripts/python.exe -m tools.render_hero --job <job id>                     # -> frontend/media
  .venv/Scripts/python.exe -m tools.render_hero --job <job id> --stills 1,40,120 --out ../data/demo/S14

Inputs are the job's scene.json, page_1.png and its latest graph (reviewed > validated > raw, for
the drawing bbox each item rises from). Blender runs the fixed script blender/hero_anim.py with
the runner's rules (argument list, timeout, stripped env, tree kill) into a temp dir; only finished
files are moved to --out: hero.webm (VP9), hero.mp4 (H.264), hero-poster.jpg. The loop seam (last
frame -> first frame) is measured against the normal frame-to-frame change and reported.
"""
import argparse
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

from app.core.config import BACKEND_DIR, PROJECT_DIR, get_settings
from app.pipeline.extract import GRAPH_RAW_FILE
from app.pipeline.scene_builder import SCENE_FILE
from app.pipeline.validate import GRAPH_REVIEWED_FILE, GRAPH_VALIDATED_FILE
from app.services import blender_runner, storage

HERO_SCRIPT = BACKEND_DIR / "blender" / "hero_anim.py"
OK_PREFIX = "HERO_OK "
PAGE_FILE = "page_1.png"
MEDIA_DIR = PROJECT_DIR / "frontend" / "media"
MEDIA_FILES = ("hero.webm", "hero.mp4")
POSTER_FILE = "hero-poster.jpg"
POSTER_QUALITY = 85
DEFAULT_TIMEOUT_S = 1800
MAX_STILLS = 60
LAST_FRAME = 240  # hero_anim.py END


def latest_graph(work: Path) -> Path:
    for name in (GRAPH_REVIEWED_FILE, GRAPH_VALIDATED_FILE, GRAPH_RAW_FILE):
        if (work / name).is_file():
            return work / name
    raise FileNotFoundError("no graph file")


def anchors(graph: dict, page_size: tuple[int, int]) -> dict[str, list[float]]:
    """Graph node bbox on page 1 (page pixels) -> {node id: [u0, v0, u1, v1]} page-normalised, clamped."""
    w, h = page_size
    out = {}
    for node in graph.get("nodes", []):
        box = node.get("bbox")
        if not box or box.get("page", 1) != 1:
            continue
        u0, u1 = sorted((box["x0"] / w, box["x1"] / w))
        v0, v1 = sorted((box["y0"] / h, box["y1"] / h))
        out[node["id"]] = [round(min(max(x, 0.0), 1.0), 5) for x in (u0, v0, u1, v1)]
    return out


def frame_diff(a: Path, b: Path) -> float:
    """Mean absolute pixel difference (0-255) of two frames."""
    with Image.open(a) as ia, Image.open(b) as ib:
        return round(sum(ImageStat.Stat(ImageChops.difference(ia.convert("RGB"), ib.convert("RGB"))).mean) / 3, 3)


def loop_seam(frames: Path, last: int) -> dict:
    """Seam diff (last -> first) vs the largest normal step among the closing / opening frames
    (a seamless loop has a seam no bigger than the motion right around it)."""
    f = lambda i: frames / f"f_{i:04d}.png"  # noqa: E731
    steps = [frame_diff(f(i), f(i + 1)) for i in (*range(last - 5, last), *range(1, 6))]
    return {"seam": frame_diff(f(last), f(1)), "max_step": max(steps)}


def _parse_stills(text: str) -> list[int]:
    try:
        frames = [int(x) for x in text.split(",") if x.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError("comma-separated frame numbers") from None
    if not 1 <= len(frames) <= MAX_STILLS or not all(1 <= x <= LAST_FRAME for x in frames):
        raise argparse.ArgumentTypeError(f"1-{MAX_STILLS} frames, each 1-{LAST_FRAME}")
    return frames


def _timeout(text: str) -> float:
    value = float(text)
    if not 1 <= value <= 7200:
        raise argparse.ArgumentTypeError("1-7200 seconds")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--job", type=uuid.UUID, required=True, help="id of a built job")
    parser.add_argument("--out", type=Path, default=MEDIA_DIR, help="output folder (default frontend/media)")
    parser.add_argument("--stills", type=_parse_stills, help="only render these frames as PNG (look check)")
    parser.add_argument("--frames-dir", type=Path, help="full render: also copy the storyboard frames here")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT_S, help="Blender timeout, seconds")
    args = parser.parse_args(argv)

    settings = get_settings()
    work = storage.job_work_dir(settings.data_dir, args.job)
    scene, page = work / SCENE_FILE, work / PAGE_FILE
    try:
        graph_path = latest_graph(work)
        if not scene.is_file() or not page.is_file():
            raise FileNotFoundError("scene or page image missing")
        graph = json.loads(graph_path.read_text(encoding="utf-8"))
        with Image.open(page) as img:
            page_size = img.size
    except (OSError, ValueError) as exc:
        print(f"job {args.job}: {type(exc).__name__}: {exc} (needs a built job)", file=sys.stderr)
        return 2
    hero = {"page_size": list(page_size), "anchors": anchors(graph, page_size), "stills": args.stills}

    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hero_") as tmp:
        tmp = Path(tmp)
        out = tmp / "out"
        out.mkdir()
        hero_path = tmp / "hero.json"
        hero_path.write_text(json.dumps(hero), encoding="utf-8")
        if args.stills:
            expect = [out / f"still_{f:04d}.png" for f in args.stills]
        else:
            expect = [out / name for name in MEDIA_FILES] + [out / "frames" / f"f_{LAST_FRAME:04d}.png"]
        print(f"rendering {graph_path.name} + {SCENE_FILE} of job {args.job} (timeout {args.timeout:.0f} s) ...",
              flush=True)
        try:
            result = blender_runner.run_script(settings, HERO_SCRIPT, [scene, page, hero_path, out], expect=expect,
                                               ok_prefix=OK_PREFIX, cwd=tmp, timeout_s=args.timeout)
        except blender_runner.BlenderUnavailable as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except blender_runner.BlenderError as exc:
            print(f"render failed: {exc}\n{exc.log[-3000:]}", file=sys.stderr)
            return 1
        report = dict(result.counts, blender_seconds=round(result.seconds, 1))
        if args.stills:
            for f in expect:
                shutil.copy2(f, args.out / f.name)
        else:
            frames = out / "frames"
            with Image.open(frames / f"f_{report['poster_frame']:04d}.png") as img:
                img.convert("RGB").save(out / POSTER_FILE, "JPEG", quality=POSTER_QUALITY, optimize=True)
            report["loop"] = loop_seam(frames, report["last_frame"])
            if args.frames_dir:
                args.frames_dir.mkdir(parents=True, exist_ok=True)
                for i in report["storyboard"]:
                    shutil.copy2(frames / f"f_{i:04d}.png", args.frames_dir / f"frame_{i:04d}.png")
            for name in (*MEDIA_FILES, POSTER_FILE):
                shutil.move(out / name, args.out / name)
            report["bytes"] = {name: (args.out / name).stat().st_size for name in (*MEDIA_FILES, POSTER_FILE)}
            report["total_mb"] = round(sum(report["bytes"].values()) / 1024 / 1024, 2)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
