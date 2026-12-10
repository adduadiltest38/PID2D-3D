"""Page images and tiles: render PDF pages, load uploaded images, cut overlapping tiles."""
import math
from pathlib import Path

import pymupdf
from PIL import Image, ImageOps

Box = tuple[int, int, int, int]  # x0, y0, x1, y1 in image pixels, x1/y1 exclusive


def fit_dpi(width_pt: float, height_pt: float, dpi: int, max_pixels: int) -> int:
    """Requested DPI, lowered (if needed) so the rendered page stays within max_pixels.
    Integer, as PyMuPDF stores the pixmap resolution as int."""
    scale = dpi / 72
    # +1 per side: PyMuPDF rounds the pixmap size up.
    if (width_pt * scale + 1) * (height_pt * scale + 1) <= max_pixels:
        return dpi
    fit = math.sqrt(max_pixels / (width_pt * height_pt)) * 72
    return max(1, math.floor(fit * 0.99))  # margin for the size rounding


def render_page(page: pymupdf.Page, dpi: int, max_pixels: int) -> tuple[Image.Image, int]:
    """Render one PDF page to RGB. Returns (image, dpi actually used)."""
    used = fit_dpi(page.rect.width, page.rect.height, dpi, max_pixels)
    pix = page.get_pixmap(dpi=used, alpha=False)
    if pix.width * pix.height > max_pixels:  # never expected; fit_dpi leaves a margin
        raise ValueError("rendered page exceeds pixel cap")
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples), used


def load_image(path: Path, max_input_pixels: int, max_pixels: int) -> tuple[Image.Image, int, int, float]:
    """Open an uploaded PNG/JPG as RGB, downscaled to max_pixels if larger.
    Returns (image, original width, original height, scale = output px per original px)."""
    with Image.open(path) as im:  # header only; pixels are decoded below, after the cap check
        if im.width * im.height > max_input_pixels:
            raise ValueError("image exceeds pixel cap")
        im = ImageOps.exif_transpose(im).convert("RGB")
    width, height = im.size
    scale = 1.0
    if width * height > max_pixels:
        scale = math.sqrt(max_pixels / (width * height))
        im = im.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.Resampling.LANCZOS)
    return im, width, height, scale


def _starts(length: int, size: int, stride: int) -> list[int]:
    if length <= size:
        return [0]
    starts = list(range(0, length - size + 1, stride))
    if starts[-1] != length - size:
        starts.append(length - size)  # last tile snaps to the edge instead of hanging over
    return starts


def tile_grid(width: int, height: int, size: int, overlap: int) -> list[Box]:
    """Row-major tiles of at most size x size that cover the whole image, overlapping by `overlap`."""
    if size < 1 or not 0 <= overlap < size:
        raise ValueError("need tile size >= 1 and 0 <= overlap < size")
    stride = size - overlap
    return [
        (x, y, min(x + size, width), min(y + size, height))
        for y in _starts(height, size, stride)
        for x in _starts(width, size, stride)
    ]


def tile_to_page(tile: Box, x: float, y: float) -> tuple[float, float]:
    """Point in tile pixels -> point in page-image pixels."""
    return x + tile[0], y + tile[1]


def page_to_tile(tile: Box, x: float, y: float) -> tuple[float, float]:
    """Point in page-image pixels -> point in tile pixels (may fall outside the tile)."""
    return x - tile[0], y - tile[1]


def save_tiles(image: Image.Image, tiles: list[Box], out_dir: Path, page_no: int) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, box in enumerate(tiles):
        path = out_dir / f"p{page_no}_{i}.png"
        image.crop(box).save(path, "PNG")
        paths.append(path)
    return paths
