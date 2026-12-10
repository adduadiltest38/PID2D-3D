"""Spec step: equipment datasheet text -> dimensions, regex first.

Vector page: datasheet lines are the text spans in a window under each occurrence of the tag.
Raster page: one vision call (`SpecReadAgent`) copies the datasheet lines per tag verbatim; code
parses them. Only text that names a size but defeats the regex goes to the text model (`SpecAgent`),
in one batched call. Model numbers are range-checked; nothing from a reply is executed.
"""
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from app.agents.base import Agent
from app.agents.extractor import tag_key
from app.agents.llm_client import LLMClient
from app.core.config import Settings
from app.schemas.ingest import PageIngest

M_PER_IN = 0.0254
M_PER_FT = 0.3048
MIN_M, MAX_M = 0.05, 100.0
WINDOW_LINES = 5  # datasheet lines read below a tag occurrence (in tag-text heights)
WINDOW_HALF_WIDTH = 12  # half width of that window, in tag-text heights

Orientation = Literal["horizontal", "vertical"]

# A size keyword in a datasheet line: worth a regex (and, if that fails, an LLM look).
SIZE_HINT_RE = re.compile(r"\bSIZE\b|\bI\.?\s?D\b|\bO\.?\s?D\b|\bDIA|S/S|T/T|\bLENGTH\b|\bHEIGHT\b", re.IGNORECASE)
_DIAMETER_RE = re.compile(r"\bI\.?\s?D\b|\bO\.?\s?D\b|\bDIA", re.IGNORECASE)
_LENGTH_RE = re.compile(r"S/S|T/T|S-S|T-T|\bLG\b|\bLONG\b|\bLENGTH\b|\bHIGH\b|\bHEIGHT\b|\bH\b", re.IGNORECASE)
_SPLIT_RE = re.compile(r"\s[xX×]\s")
_METRIC_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(MM|CM|M)\b", re.IGNORECASE)
_FRACTION = r"(?:[\s-]+(\d+)/(\d+))?"  # optional " 1/2" after a whole number
_FT_IN_RE = re.compile(r"(\d+)\s*'\s*-?\s*(\d+(?:\.\d+)?)" + _FRACTION + r"\s*\"")
_IN_RE = re.compile(r"(?<![\d/.])(\d+(?:\.\d+)?)" + _FRACTION + r"\s*\"")  # not the "2" of 1/2"
_FT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*'")
_METRIC_SCALE = {"mm": 0.001, "cm": 0.01, "m": 1.0}


@dataclass(frozen=True)
class Dims:
    diameter_m: float
    length_m: float
    orientation: Orientation | None = None


def _inches(whole: str, num: str | None, den: str | None) -> float:
    return float(whole) + (int(num) / int(den) if num and int(den) else 0.0)


def _length_m(part: str) -> float | None:
    """One dimension -> metres. Metric (as drawn, often in brackets) wins over feet / inches."""
    if m := _METRIC_RE.search(part):
        return float(m.group(1).replace(",", ".")) * _METRIC_SCALE[m.group(2).lower()]
    if m := _FT_IN_RE.search(part):
        return int(m.group(1)) * M_PER_FT + _inches(*m.group(2, 3, 4)) * M_PER_IN
    if m := _IN_RE.search(part):
        return _inches(*m.group(1, 2, 3)) * M_PER_IN
    if m := _FT_RE.search(part):
        return float(m.group(1)) * M_PER_FT
    return None


def in_range(value: float | None) -> bool:
    return value is not None and MIN_M <= value <= MAX_M


def parse_size(text: str) -> Dims | None:
    """'SIZE: 60" I.D. (1.52 M) X 18'-6" S/S (5.64 M)' -> Dims(1.52, 5.64). None if not two sane sizes."""
    upper = text.upper()
    body = text[upper.rindex("SIZE:") + 5:] if "SIZE:" in upper else text
    parts = _SPLIT_RE.split(body)
    if len(parts) != 2:
        return None
    a, b = parts
    if _DIAMETER_RE.search(b) or (_LENGTH_RE.search(a) and not _DIAMETER_RE.search(a)):
        a, b = b, a  # diameter written second
    diameter, length = _length_m(a), _length_m(b)
    if not (in_range(diameter) and in_range(length)):
        return None
    vertical = re.search(r"\bHIGH\b|\bHEIGHT\b|\bH\b", b, re.IGNORECASE)
    return Dims(round(diameter, 3), round(length, 3), "vertical" if vertical else None)


def datasheet_lines(page: PageIngest, tag: str) -> list[str]:
    """Text lines under each occurrence of `tag` on a vector page (window in tag-text heights)."""
    key = tag_key(tag)
    if not key:
        return []
    lines: list[str] = []
    for anchor in (s for s in page.spans if tag_key(s.text) == key):
        x0, y0, x1, y1 = anchor.bbox
        h = max(y1 - y0, 1.0)
        cx = (x0 + x1) / 2
        lo, hi = cx - WINDOW_HALF_WIDTH * h, cx + WINDOW_HALF_WIDTH * h
        below = [s for s in page.spans if s is not anchor and y0 <= s.bbox[1] <= y1 + WINDOW_LINES * h
                 and s.bbox[2] >= lo and s.bbox[0] <= hi]
        lines += [" ".join(s.text.split()) for s in sorted(below, key=lambda s: (s.bbox[1], s.bbox[0]))]
    return lines


# --- LLM agents -----------------------------------------------------------------

class XReadItem(BaseModel):
    tag: str
    lines: list[str]


class XRead(BaseModel):
    items: list[XReadItem]


class SpecReadAgent(Agent[XRead]):
    """Vision: copies the datasheet text lines of the given equipment tags from a page image."""

    name = "spec_read"
    version = 1
    schema = XRead
    model_kind = "vision"

    def __init__(self, client: LLMClient, settings: Settings):
        super().__init__(client, settings)
        if settings.spec_read_reasoning_effort:
            self.reasoning = {"effort": settings.spec_read_reasoning_effort}


class XSpecItem(BaseModel):
    tag: str
    diameter_m: float | None
    length_m: float | None
    orientation: Orientation | None


class XSpec(BaseModel):
    items: list[XSpecItem]


class SpecAgent(Agent[XSpec]):
    """Text: datasheet lines that defeat the regex -> dimensions in metres."""

    name = "spec"
    version = 1
    schema = XSpec


def read_request(tags: list[str]) -> str:
    return "Equipment tags on this page:\n" + "\n".join(tags)


def spec_request(texts: dict[str, list[str]]) -> str:
    blocks = [f"Tag: {tag}\n" + "\n".join(lines) for tag, lines in texts.items()]
    return "\n\n".join(blocks)


def from_spec_reply(item: XSpecItem) -> Dims | None:
    if not (in_range(item.diameter_m) and in_range(item.length_m)):
        return None
    return Dims(round(item.diameter_m, 3), round(item.length_m, 3), item.orientation)


def size_lines(lines: list[str]) -> list[str]:
    """Only the lines that name a size (keeps the LLM request small)."""
    return [line for line in lines if SIZE_HINT_RE.search(line)]


def parse_lines(lines: list[str]) -> Dims | None:
    return next((d for line in size_lines(lines) if (d := parse_size(line)) is not None), None)
