"""Review step: the human's edited graph -> graph.reviewed.json; approve -> `approved`.

The validated graph stays untouched; the reviewed graph sits next to it and wins on read.
Rules re-run on every save, and approval is refused while any `error` finding remains.
"""
import logging

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import Artifact, Job
from app.pipeline import rules
from app.pipeline.validate import GRAPH_REVIEWED, GRAPH_REVIEWED_FILE, GRAPH_VALIDATED, ISSUES
from app.schemas.graph import PIDGraph
from app.schemas.job import JobState
from app.schemas.validation import Issue, ValidationReport
from app.services import storage

log = logging.getLogger(__name__)


class ReviewStateError(Exception):
    """Job is not waiting for review, or has no validated graph."""


class ApprovalBlocked(Exception):
    """The graph still has `error` findings."""

    def __init__(self, issues: list[Issue]):
        super().__init__(f"{len(issues)} blocking issue(s)")
        self.issues = issues


def _artifact(job: Job, kind: str) -> Artifact | None:
    return next((a for a in job.artifacts if a.kind == kind), None)


def _require_review(job: Job) -> tuple[Artifact, Artifact]:
    """(graph artifact to read: reviewed else validated, issues artifact)."""
    graph = _artifact(job, GRAPH_REVIEWED) or _artifact(job, GRAPH_VALIDATED)
    issues = _artifact(job, ISSUES)
    if job.state != JobState.review or graph is None or issues is None:
        raise ReviewStateError(job.state)
    return graph, issues


def save_review(db: Session, settings: Settings, job: Job, graph: PIDGraph) -> ValidationReport:
    """Store the edited graph and refresh `issues` in issues.json (fixes / LLM status stay)."""
    _, issues_artifact = _require_review(job)
    issues_path = storage.safe_join(settings.data_dir, issues_artifact.path)
    report = ValidationReport.model_validate_json(issues_path.read_text(encoding="utf-8"))
    report.issues = rules.check(graph)

    graph_path = storage.job_work_dir(settings.data_dir, job.id) / GRAPH_REVIEWED_FILE
    storage.write_atomic(graph_path, graph.model_dump_json(by_alias=True))
    storage.write_atomic(issues_path, report.model_dump_json())
    if _artifact(job, GRAPH_REVIEWED) is None:
        db.add(Artifact(job_id=job.id, kind=GRAPH_REVIEWED, path=storage.rel_path(settings.data_dir, graph_path)))
    db.commit()
    log.info("review saved", extra={
        "job_id": str(job.id), "nodes": len(graph.nodes), "edges": len(graph.edges), "issues": len(report.issues),
    })
    return report


def approve(db: Session, settings: Settings, job: Job) -> Job:
    """`review -> approved`, only when the latest graph has no `error` findings."""
    graph_artifact, _ = _require_review(job)
    graph = PIDGraph.model_validate_json(
        storage.safe_join(settings.data_dir, graph_artifact.path).read_text(encoding="utf-8")
    )
    if blockers := rules.blocking(rules.check(graph)):
        raise ApprovalBlocked(blockers)
    job.state, job.error = JobState.approved, None
    db.commit()
    log.info("graph approved", extra={"job_id": str(job.id), "graph": graph_artifact.kind})
    return job
