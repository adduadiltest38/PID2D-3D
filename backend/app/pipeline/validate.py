"""Validate step: graph.raw.json -> graph.validated.json + issues.json.

Rules -> validator LLM fixes for flagged items -> equipment dimensions (datasheet regex, LLM only
when needed) -> defaults -> rules again. LLM trouble never fails the job: the step degrades to
rules + regex + defaults and says so in issues.json (a human reviews the graph next).
"""
import logging
import uuid
from pathlib import Path

import openai
from PIL import Image
from sqlalchemy.orm import Session

from app.agents.extractor import png_bytes, tag_key
from app.agents.llm_client import BudgetExceeded, LLMClient, LLMConfigError, LLMError, LLMResponseInvalid, LLMUnavailable
from app.agents.spec import (
    Dims,
    SpecAgent,
    SpecReadAgent,
    datasheet_lines,
    from_spec_reply,
    parse_lines,
    read_request,
    size_lines,
    spec_request,
)
from app.agents.validator import ValidatorAgent, review
from app.core.config import Settings
from app.db.models import Artifact, Job
from app.pipeline import rules
from app.pipeline.defaults import equipment_defaults, valve_defaults
from app.pipeline.extract import GRAPH_RAW
from app.schemas.graph import Node, NodeKind, PIDGraph
from app.schemas.ingest import IngestResult, PageIngest
from app.schemas.job import JobState
from app.schemas.validation import FixRecord, StepStatus, ValidationReport
from app.services import storage

log = logging.getLogger(__name__)

# `validated` too: a crash between the validated and review commits must not lock the job.
VALIDATABLE = {JobState.extracted, JobState.validated, JobState.review, JobState.failed}
LLM_ERRORS = (LLMError, openai.OpenAIError)  # SDK errors the client does not map: degrade as well
GRAPH_VALIDATED, GRAPH_VALIDATED_FILE = "graph_validated", "graph.validated.json"
GRAPH_REVIEWED, GRAPH_REVIEWED_FILE = "graph_reviewed", "graph.reviewed.json"  # written by the review step
ISSUES, ISSUES_FILE = "issues", "issues.json"
FAILED_MSG = "Validation failed."
DIM_KEYS = ("diameter_m", "length_m", "width_m", "height_m", "orientation", "line_size_in", "dims_source")

# Safe, short reasons for a degraded LLM step (details stay in the server log).
_DEGRADED = {
    BudgetExceeded: "token budget used up",
    LLMConfigError: "LLM not configured",
    LLMUnavailable: "LLM unavailable",
    LLMResponseInvalid: "invalid model reply",
}


class ValidateStateError(Exception):
    """Job has no raw graph, or its state does not allow validation."""


def degraded(exc: Exception) -> str:
    return "degraded: " + next((m for cls, m in _DEGRADED.items() if isinstance(exc, cls)), "LLM error")


def validate(db: Session, settings: Settings, client: LLMClient, job: Job) -> tuple[Artifact, ValidationReport]:
    """Run (or re-run) validation. Job ends in `review`; on a non-LLM error -> failed, re-raised."""
    raw_artifact = next((a for a in job.artifacts if a.kind == GRAPH_RAW), None)
    if job.state not in VALIDATABLE or raw_artifact is None:
        raise ValidateStateError(job.state)

    try:
        for old in [a for a in job.artifacts if a.kind in (GRAPH_VALIDATED, GRAPH_REVIEWED, ISSUES)]:
            storage.delete_file(settings.data_dir, old.path)
            db.delete(old)
        db.commit()

        raw = PIDGraph.model_validate_json(
            storage.safe_join(settings.data_dir, raw_artifact.path).read_text(encoding="utf-8")
        )
        ingest_artifact = next((a for a in job.artifacts if a.kind == "ingest"), None)
        ingest = None
        if ingest_artifact is not None:
            ingest_path = storage.safe_join(settings.data_dir, ingest_artifact.path)
            ingest = IngestResult.model_validate_json(ingest_path.read_text(encoding="utf-8"))
        work = storage.job_work_dir(settings.data_dir, job.id)
        graph, report = run_validation(raw, ingest, work, settings, client, job_id=job.id)

        graph_path, issues_path = work / GRAPH_VALIDATED_FILE, work / ISSUES_FILE
        graph_path.write_text(graph.model_dump_json(by_alias=True), encoding="utf-8")
        issues_path.write_text(report.model_dump_json(), encoding="utf-8")
        artifact = Artifact(job_id=job.id, kind=GRAPH_VALIDATED, path=storage.rel_path(settings.data_dir, graph_path))
        db.add(artifact)
        db.add(Artifact(job_id=job.id, kind=ISSUES, path=storage.rel_path(settings.data_dir, issues_path)))
        job.state, job.error = JobState.validated, None
        db.commit()
        job.state = JobState.review  # waits for the human review
        db.commit()
        log.info("validate done", extra={
            "job_id": str(job.id), "raw_issues": len(report.raw_issues), "issues": len(report.issues),
            "fixes_applied": sum(f.status == "applied" for f in report.fixes),
            "validator": report.llm.validator, "spec": report.llm.spec, "calls": report.llm.calls,
            "cost_usd": round(report.llm.cost_usd, 6),
        })
        return artifact, report
    except Exception as exc:
        db.rollback()
        log.warning("validate failed", extra={"job_id": str(job.id), "error": type(exc).__name__})
        job.state, job.error = JobState.failed, FAILED_MSG
        db.commit()
        raise


def run_validation(
    graph: PIDGraph,
    ingest: IngestResult | None,
    work: Path,
    settings: Settings,
    client: LLMClient,
    *,
    job_id: uuid.UUID | None = None,
) -> tuple[PIDGraph, ValidationReport]:
    status = StepStatus()
    raw_issues = rules.check(graph)
    flagged = [i for i in raw_issues if rules.llm_eligible(i)][: settings.validator_max_items]
    fixes: list[FixRecord] = []
    if flagged:
        try:
            graph, fixes, result = review(
                ValidatorAgent(client, settings), graph, flagged, ingest,
                job_id=job_id, max_tokens=settings.validator_max_tokens,
            )
            status.add(result)
            status.validator = "ok"
        except LLM_ERRORS as exc:
            log.warning("validator degraded", extra={"job_id": str(job_id), "error": type(exc).__name__})
            status.validator = degraded(exc)

    graph = attach_dimensions(graph, ingest, work, settings, client, status, job_id=job_id)
    return graph, ValidationReport(issues=rules.check(graph), raw_issues=raw_issues, fixes=fixes, llm=status)


# --- dimensions -------------------------------------------------------------------

def _node_page(node: Node, pages: dict[int, PageIngest]) -> PageIngest | None:
    if node.bbox is not None:
        return pages.get(node.bbox.page)
    return next(iter(pages.values())) if len(pages) == 1 else None


def find_dimensions(
    equipment: list[Node],
    ingest: IngestResult | None,
    work: Path,
    settings: Settings,
    client: LLMClient,
    status: StepStatus,
    *,
    job_id: uuid.UUID | None = None,
) -> dict[str, tuple[Dims, str]]:
    """node id -> (dims, "datasheet" | "llm") for tagged equipment whose datasheet gives a size."""
    pages = {p.number: p for p in ingest.pages} if ingest else {}
    found: dict[str, tuple[Dims, str]] = {}
    ask: dict[str, list[str]] = {}  # tag key -> size lines the regex could not parse
    by_key: dict[str, list[Node]] = {}
    raster: dict[int, list[Node]] = {}

    def take(key: str, lines: list[str]) -> None:
        if dims := parse_lines(lines):
            for n in by_key[key]:
                found[n.id] = (dims, "datasheet")
        elif hint := size_lines(lines):
            ask.setdefault(key, hint)

    first_page: dict[str, PageIngest] = {}
    for n in equipment:  # nodes sharing a tag share one datasheet
        page, key = _node_page(n, pages), tag_key(n.tag)
        if page is not None and key:
            by_key.setdefault(key, []).append(n)
            first_page.setdefault(key, page)
    for key, page in first_page.items():
        if page.is_vector:
            take(key, datasheet_lines(page, by_key[key][0].tag))
        else:
            raster.setdefault(page.number, []).append(by_key[key][0])

    try:
        reader = SpecReadAgent(client, settings)
        for number, nodes in raster.items():
            with Image.open(work / f"page_{number}.png") as image:
                png = png_bytes(image, settings.spec_image_max_px)
            result = reader.run(read_request([n.tag for n in nodes]), images=[png], job_id=job_id,
                                max_tokens=settings.spec_max_tokens)
            status.add(result)
            keys = {tag_key(n.tag) for n in nodes}
            for item in result.data.items:
                if (key := tag_key(item.tag)) in keys:
                    take(key, [" ".join(line.split())[:200] for line in item.lines[:10]])
        if ask:
            result = SpecAgent(client, settings).run(
                spec_request({by_key[k][0].tag: lines for k, lines in ask.items()}),
                job_id=job_id, max_tokens=settings.spec_max_tokens,
            )
            status.add(result)
            for item in result.data.items:
                key = tag_key(item.tag)
                if key in ask and (dims := from_spec_reply(item)):
                    for n in by_key[key]:
                        found.setdefault(n.id, (dims, "llm"))
        if raster or ask:
            status.spec = "ok"
    except LLM_ERRORS as exc:
        log.warning("spec degraded", extra={"job_id": str(job_id), "error": type(exc).__name__})
        status.spec = degraded(exc)
    return found


def orientation(node: Node, fallback: str | None) -> str | None:
    """Subtype marker ("separator_v"), else drawn shape (wider than tall = horizontal), else fallback."""
    sub = (node.subtype or "").lower()
    if sub.endswith("_v") or "vertical" in sub:
        return "vertical"
    if sub.endswith("_h") or "horizontal" in sub:
        return "horizontal"
    if node.bbox is not None and node.bbox.x1 > node.bbox.x0 and node.bbox.y1 > node.bbox.y0:
        b = node.bbox
        return "horizontal" if b.x1 - b.x0 >= b.y1 - b.y0 else "vertical"
    return fallback


def attach_dimensions(
    graph: PIDGraph,
    ingest: IngestResult | None,
    work: Path,
    settings: Settings,
    client: LLMClient,
    status: StepStatus,
    *,
    job_id: uuid.UUID | None = None,
) -> PIDGraph:
    """Equipment gets datasheet / LLM / default dims, valves default dims by line size (in `attrs`)."""
    equipment = [n for n in graph.nodes if n.kind == NodeKind.equipment]
    found = find_dimensions(equipment, ingest, work, settings, client, status, job_id=job_id)
    node_edges: dict[str, list] = {n.id: [] for n in graph.nodes}
    for e in graph.edges:
        node_edges[e.from_].append(e)
        node_edges[e.to].append(e)

    nodes = []
    for n in graph.nodes:
        attrs = {k: v for k, v in n.attrs.items() if k not in DIM_KEYS}
        if n.kind == NodeKind.equipment:
            default = equipment_defaults(n.subtype)
            if n.id in found:
                dims, source = found[n.id]
                attrs.update(diameter_m=dims.diameter_m, length_m=dims.length_m, dims_source=source)
                if way := dims.orientation or orientation(n, default.get("orientation")):
                    attrs["orientation"] = way
            else:
                if "orientation" in default:
                    default["orientation"] = orientation(n, default["orientation"])
                attrs.update(default, dims_source="default")
        elif n.kind == NodeKind.valve:
            attrs.update(valve_defaults(node_edges[n.id]), dims_source="default")
        nodes.append({**n.model_dump(mode="json"), "attrs": attrs})
    return PIDGraph.model_validate({**graph.model_dump(mode="json", by_alias=True), "nodes": nodes})
