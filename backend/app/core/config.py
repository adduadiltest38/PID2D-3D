"""Application settings, read from backend/.env (never commit .env)."""
from functools import lru_cache
from pathlib import Path
from typing import Literal

import limits
from fastapi import Request
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_DIR = BACKEND_DIR.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openrouter_api_key: SecretStr = SecretStr("")
    openrouter_model_vision: str = ""
    openrouter_model_text: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    blender_path: str = ""
    data_dir: Path = Path("../data")
    max_upload_mb: int = 20
    max_pdf_pages: int = 20
    max_image_pixels: int = 100_000_000
    cors_origins: list[str] = ["http://localhost:8000", "http://127.0.0.1:8000"]
    log_level: str = "INFO"
    job_token_budget: int | None = Field(300_000, ge=1)  # empty in .env = no limit

    # Hardening: request body cap for every route except upload, per-client-IP rate limits
    # ("<count>/<second|minute|hour>", limits library syntax).
    max_json_body_mb: int = Field(10, ge=1, le=100)
    rate_limit_enabled: bool = True
    rate_upload: str = "10/minute"
    rate_run: str = "10/minute"  # run + rerun
    rate_step: str = "5/minute"  # debug steps: ingest, extract, validate, layout, build
    rate_edit: str = "30/minute"  # PUT graph, approve
    rate_render: str = "5/minute"  # animation render requests
    rate_twin: str = "30/minute"  # live twin start (the stream itself is capped by twin_max_streams)

    # LLM client: per-request timeout, total attempts on 429/5xx/network errors.
    llm_timeout_s: float = Field(120, gt=0)
    llm_max_attempts: int = Field(3, ge=1, le=10)

    # Ingest: page render + tiling, vector-vs-scanned thresholds.
    render_dpi: int = Field(200, ge=36, le=600)
    render_max_pixels: int = Field(40_000_000, ge=1_000_000)  # DPI is lowered for a page above this
    tile_size: int = Field(1024, ge=256, le=4096)
    tile_overlap: int = Field(128, ge=0)
    vector_min_words: int = Field(20, ge=0)
    vector_min_items: int = Field(50, ge=0)

    # Extractor: prompt file version, image size sent to the vision model, per-call output cap.
    extractor_prompt_version: int = Field(3, ge=1)
    extractor_image_max_px: int = Field(2048, ge=512, le=8192)  # long side of a downscaled page image
    extractor_max_spans: int = Field(1500, ge=0)  # vector text lines sent per page
    extractor_max_tokens: int = Field(32000, ge=1000)
    extractor_reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = None
    extractor_concurrency: int = Field(4, ge=1, le=16)  # parallel calls per page (tiles)

    # Validator + spec: flagged items per validator call (0 = no LLM review), output caps,
    # image size for reading datasheet text off raster pages.
    validator_max_items: int = Field(40, ge=0, le=500)
    validator_max_tokens: int = Field(4000, ge=500)
    spec_max_tokens: int = Field(4000, ge=500)
    spec_image_max_px: int = Field(2048, ge=512, le=8192)
    # Vision datasheet read: with no effort set, gemini-3.8-flash reasoned past 4000 tokens (truncated).
    spec_read_reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = "low"

    # Blender build: wall-clock limit of one headless run.
    blender_timeout_s: float = Field(180, gt=0, le=3600)
    # Animation clip (MP4 download): EEVEE samples (lower = faster, noisier) and wall-clock limit.
    animation_samples: int = Field(8, ge=1, le=64)
    animation_timeout_s: float = Field(1800, gt=0, le=7200)

    # Job worker: background threads running queued jobs (1 = one job at a time).
    worker_concurrency: int = Field(1, ge=1, le=4)

    # Live twin (in-memory simulation per job): live sessions, stop after this long without viewers,
    # trend history kept, tick period (= snapshot period), open SSE streams in total.
    twin_max_sessions: int = Field(3, ge=1, le=10)
    twin_idle_stop_s: float = Field(120, gt=0, le=3600)
    twin_history_s: float = Field(900, ge=30, le=3600)
    twin_tick_s: float = Field(0.5, ge=0.05, le=5)
    twin_max_streams: int = Field(6, ge=1, le=100)

    frontend_dir: Path = PROJECT_DIR / "frontend"

    @field_validator("extractor_reasoning_effort", "spec_read_reasoning_effort", mode="before")
    @classmethod
    def _empty_effort_to_none(cls, v):
        return None if v == "" else v

    @field_validator("job_token_budget", mode="before")
    @classmethod
    def _empty_to_none(cls, v):
        return None if v == "" else v

    @field_validator("rate_upload", "rate_run", "rate_step", "rate_edit", "rate_render", "rate_twin")
    @classmethod
    def _valid_rate(cls, v: str) -> str:
        limits.parse(v)  # ValueError on a bad rate string
        return v

    @field_validator("data_dir")
    @classmethod
    def _resolve_data_dir(cls, v: Path) -> Path:
        # Relative paths are relative to backend/, not the process cwd.
        return v if v.is_absolute() else (BACKEND_DIR / v).resolve()

    @model_validator(mode="after")
    def _tile_overlap_below_size(self):
        if self.tile_overlap >= self.tile_size:
            raise ValueError("TILE_OVERLAP must be smaller than TILE_SIZE")
        return self

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def max_json_body_bytes(self) -> int:
        return self.max_json_body_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()


def get_app_settings(request: Request) -> Settings:
    """Dependency: settings the running app was built with (lets tests inject their own)."""
    return request.app.state.settings
