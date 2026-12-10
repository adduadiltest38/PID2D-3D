"""Vector data from a PDF page (PyMuPDF): text spans, line segments, rects, curves."""
from dataclasses import dataclass, field

import pymupdf

from app.schemas.ingest import Box, Point, TextSpan


@dataclass
class VectorPage:
    width: float
    height: float
    word_count: int
    drawing_items: int
    spans: list[TextSpan] = field(default_factory=list)
    segments: list[Box] = field(default_factory=list)
    rects: list[Box] = field(default_factory=list)
    curves: list[tuple[Point, Point, Point, Point]] = field(default_factory=list)


def _r(v: float) -> float:
    return round(v, 2)


def _pt(p: pymupdf.Point) -> Point:
    return (_r(p.x), _r(p.y))


def _seg(a: pymupdf.Point, b: pymupdf.Point) -> Box:
    return (_r(a.x), _r(a.y), _r(b.x), _r(b.y))


def _box(r: pymupdf.Rect) -> Box:
    return (_r(r.x0), _r(r.y0), _r(r.x1), _r(r.y1))


def extract_page(page: pymupdf.Page) -> VectorPage:
    """Coordinates in PDF points, origin top-left, as the page is displayed."""
    if page.rotation:
        # Bake rotation into the content so text, drawings and the render share one frame.
        page.remove_rotation()

    out = VectorPage(
        width=_r(page.rect.width),
        height=_r(page.rect.height),
        word_count=len(page.get_text("words")),
        drawing_items=0,
    )
    for block in page.get_text("dict")["blocks"]:
        if block["type"] != 0:  # 0 = text, 1 = image
            continue
        for line in block["lines"]:
            for span in line["spans"]:
                text = span["text"].strip()
                if text:
                    out.spans.append(TextSpan(
                        text=text,
                        bbox=_box(pymupdf.Rect(span["bbox"])),
                        size=_r(span["size"]),
                        font=span["font"],
                    ))

    for path in page.get_drawings():
        for item in path["items"]:
            out.drawing_items += 1
            op = item[0]
            if op == "l":
                out.segments.append(_seg(item[1], item[2]))
            elif op == "re":
                rect = item[1]
                out.rects.append(_box(rect))
                corners = (rect.tl, rect.tr, rect.br, rect.bl)
                out.segments.extend(_seg(corners[i], corners[(i + 1) % 4]) for i in range(4))
            elif op == "qu":
                quad = item[1]
                corners = (quad.ul, quad.ur, quad.lr, quad.ll)
                out.segments.extend(_seg(corners[i], corners[(i + 1) % 4]) for i in range(4))
            elif op == "c":
                out.curves.append(tuple(_pt(p) for p in item[1:5]))
    return out


def is_vector(vp: VectorPage, min_words: int, min_items: int) -> bool:
    """A scanned page has (almost) no text layer and few drawing ops; it gets the raster path."""
    return vp.word_count >= min_words and vp.drawing_items >= min_items
