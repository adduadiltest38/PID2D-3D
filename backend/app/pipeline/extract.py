"""Extract step: ingest artifacts -> graph.raw.json via the extractor agent."""
import logging

from sqlalchemy.orm import Session

from app.agents.extractor import ExtractorAgent, ExtractStats, ProgressFn, extract_graph
from app.agents.llm_client import BudgetExceeded, LLMClient, LLMConfigError, LLMResponseInvalid, LLMUnavailable
from app.core.config import Settings
from app.db.models import Artifact, Job
from app.schemas.ingest import IngestResult
from app.schemas.job import JobState
from app.services import storage

log = logging.getLogger(__name__)

EXTRACTABLE = {JobState.ingested, JobState.extracted, JobState.failed}
GRAPH_RAW = "graph_raw"
GRAPH_RAW_FILE = "graph.raw.json"

# Safe, user-facing job errors per failure type (details stay in the server log).
_ERRORS = {
    BudgetExceeded: "Extraction stopped: job token budget used up.",
    LLMConfigError: "Extraction failed: LLM is not configured.",
    LLMUnavailable: "Extraction failed: LLM service unavailable.",
    LLMResponseInvalid: "Extraction failed: invalid model reply.",
}
FAILED_MSG = "Extraction failed."


class ExtractStateError(Exception):
    """Job has no ingest output, or is past extraction."""


def extract(
    db: Session, settings: Settings, client: LLMClient, job: Job, on_progress: ProgressFn | None = None
) -> tuple[Artifact, ExtractStats]:
    """Run (or re-run) extraction for a job. On error: job -> failed, exception re-raised."""
    ingest_artifact = next((a for a in job.artifacts if a.kind == "ingest"), None)
    if job.state not in EXTRACTABLE or ingest_artifact is None:
        raise ExtractStateError(job.state)

    try:
        for old in [a for a in job.artifacts if a.kind == GRAPH_RAW]:
            storage.delete_file(settings.data_dir, old.path)
            db.delete(old)
        db.commit()

        ingest_path = storage.safe_join(settings.data_dir, ingest_artifact.path)
        ingest = IngestResult.model_validate_json(ingest_path.read_text(encoding="utf-8"))
        work = storage.job_work_dir(settings.data_dir, job.id)
        graph, stats = extract_graph(
            ExtractorAgent(client, settings), ingest, work, settings, job_id=job.id, source=job.document.orig_name,
            on_progress=on_progress,
        )

        path = work / GRAPH_RAW_FILE
        path.write_text(graph.model_dump_json(by_alias=True), encoding="utf-8")
        artifact = Artifact(job_id=job.id, kind=GRAPH_RAW, path=storage.rel_path(settings.data_dir, path))
        db.add(artifact)
        job.state, job.error = JobState.extracted, None
        db.commit()
        log.info("extract done", extra={
            "job_id": str(job.id), "nodes": len(graph.nodes), "edges": len(graph.edges),
            "calls": stats.calls, "cached": stats.cached, "prompt_tokens": stats.prompt_tokens,
            "completion_tokens": stats.completion_tokens, "cost_usd": round(stats.cost_usd, 6),
        })
        return artifact, stats
    except Exception as exc:
        db.rollback()
        log.warning("extract failed", extra={"job_id": str(job.id), "error": type(exc).__name__})
        job.state = JobState.failed
        job.error = next((msg for cls, msg in _ERRORS.items() if isinstance(exc, cls)), FAILED_MSG)
        db.commit()
        raise
