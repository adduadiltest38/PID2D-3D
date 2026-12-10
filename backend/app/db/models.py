"""ORM tables. Filesystem paths are stored relative to DATA_DIR and never sent to clients."""
import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base


def _now() -> datetime:
    return datetime.now(UTC)


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    documents: Mapped[list["Document"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="Document.created_at"
    )


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    orig_name: Mapped[str] = mapped_column(String(255))
    stored_name: Mapped[str] = mapped_column(String(64), unique=True)
    mime: Mapped[str] = mapped_column(String(64))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    size: Mapped[int] = mapped_column(Integer)
    pages: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    project: Mapped[Project] = relationship(back_populates="documents")
    jobs: Mapped[list["Job"]] = relationship(
        back_populates="document", cascade="all, delete-orphan", order_by="Job.created_at"
    )


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    state: Mapped[str] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(Text, default=None)
    error_id: Mapped[str | None] = mapped_column(String(32), default=None)  # matches the server log entry
    # Worker queue: idle | queued | running; the queue is these rows, so it survives a restart.
    run_status: Mapped[str] = mapped_column(String(16), default="idle", index=True)
    run_from: Mapped[str | None] = mapped_column(String(16), default=None)  # rerun request, applied by the worker
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    step: Mapped[str | None] = mapped_column(String(16), default=None)  # current / last pipeline step
    progress: Mapped[int] = mapped_column(Integer, default=0)  # 0-100 over the whole pipeline
    message: Mapped[str | None] = mapped_column(String(200), default=None)
    # Animation clip render queue: idle | queued | rendering | failed (its own worker thread).
    anim_status: Mapped[str] = mapped_column(String(16), default="idle", index=True)
    anim_progress: Mapped[int] = mapped_column(Integer, default=0)  # 0-100 while rendering
    anim_error_id: Mapped[str | None] = mapped_column(String(32), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    document: Mapped[Document] = relationship(back_populates="jobs")
    artifacts: Mapped[list["Artifact"]] = relationship(back_populates="job", cascade="all, delete-orphan")

    # Read by JobOut; the state machine lives in the orchestrator (imported late: it imports this module).
    @property
    def next_step(self) -> str | None:
        from app.agents import orchestrator

        return orchestrator.next_step(self)

    @property
    def rerun_steps(self) -> list[str]:
        from app.agents import orchestrator

        return orchestrator.rerun_steps(self)


class Artifact(Base):
    __tablename__ = "artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    path: Mapped[str] = mapped_column(String(255))  # relative to DATA_DIR
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    job: Mapped[Job] = relationship(back_populates="artifacts")


class LLMCall(Base):
    """One real OpenRouter call: cache entry (status "ok") + token/cost log.

    Schema-invalid replies are kept as status "invalid" so their tokens still count toward
    the job budget, but they are never served from cache. Survives job deletion (job_id -> NULL).
    """

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    cache_key: Mapped[str] = mapped_column(String(64), index=True)
    agent: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(128))
    prompt_version: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))  # "ok" | "invalid"
    response: Mapped[str | None] = mapped_column(Text, default=None)  # validated JSON (status "ok" only)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float | None] = mapped_column(Float, default=None)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
