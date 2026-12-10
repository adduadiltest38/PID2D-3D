"""OpenRouter client shared by all agents: retry, timeout, strict JSON output, cache, budget, usage log.

The API key never appears in logs, errors or DB rows. LLM output is only parsed into Pydantic
models — it is never executed.
"""
import base64
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

import httpx2
import openai
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.models import LLMCall

log = logging.getLogger("pid3d.llm")

# SDK / transport debug logs carry request details (headers); keep them quiet.
for _name in ("openai", "httpx2", "httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

T = TypeVar("T", bound=BaseModel)

MAX_RETRY_DELAY_S = 30.0
# 429, 5xx (InternalServerError), timeouts and connection errors are worth another attempt.
_RETRYABLE = (openai.RateLimitError, openai.InternalServerError, openai.APIConnectionError)
_DROP_KEYS = {"title", "default", "examples"}  # noise, or unsupported by strict mode


class LLMError(Exception):
    """Base for LLM client failures. Messages are safe to log and store."""


class LLMConfigError(LLMError):
    """API key or model slug missing."""


class BudgetExceeded(LLMError):
    """The job used up JOB_TOKEN_BUDGET."""


class LLMUnavailable(LLMError):
    """OpenRouter refused the request, or retries ran out."""


class LLMResponseInvalid(LLMError):
    """Reply empty, truncated, not JSON, or not matching the schema."""


@dataclass(frozen=True)
class LLMResult(Generic[T]):
    data: T
    cached: bool
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float | None = None


def image_part(png: bytes) -> dict:
    """Chat content part for one PNG image (base64 data URL)."""
    url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    return {"type": "image_url", "image_url": {"url": url}}


def strict_json_schema(schema: type[BaseModel]) -> dict:
    """Pydantic JSON schema -> strict structured-output schema: closed objects, every property required."""

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        out = {}
        for key, value in node.items():
            if key in ("properties", "$defs"):
                out[key] = {name: walk(sub) for name, sub in value.items()}
            elif key not in _DROP_KEYS:
                out[key] = walk(value)
        if "properties" in out:
            out["required"] = list(out["properties"])
            out.setdefault("additionalProperties", False)
        return out

    return walk(schema.model_json_schema())


def cache_key(
    model: str, prompt_version: str, messages: list[dict], json_schema: dict, reasoning: dict | None = None
) -> str:
    """sha256 over every input that changes the reply (images are inside `messages`)."""
    payload = {"model": model, "prompt_version": prompt_version, "messages": messages, "schema": json_schema}
    if reasoning is not None:  # only when set, so keys made before this option stay valid
        payload["reasoning"] = reasoning
    blob = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _retry_after(exc: Exception) -> float:
    response = getattr(exc, "response", None)
    try:
        return float(response.headers.get("retry-after", 0)) if response is not None else 0.0
    except ValueError:  # HTTP-date form: fall back to own backoff
        return 0.0


CHARS_PER_TOKEN = 4
IMAGE_TOKENS_ESTIMATE = 1500  # one image part, on the high side for 1024-2048 px images


def estimate_usage(messages: list[dict], reply: Any, max_tokens: int | None) -> tuple[int, int]:
    """(prompt, completion) tokens guessed from text length, for a reply without `usage`: the call
    still counts toward the job budget instead of being free. A truncated reply counts `max_tokens`."""
    chars, images = 0, 0
    for message in messages:
        content = message.get("content")
        for part in [content] if isinstance(content, str) else content or []:
            if isinstance(part, str):
                chars += len(part)
            elif part.get("type") == "text":
                chars += len(part.get("text", ""))
            elif part.get("type") == "image_url":
                images += 1
    prompt = -(-chars // CHARS_PER_TOKEN) + images * IMAGE_TOKENS_ESTIMATE
    choices = getattr(reply, "choices", None) or []
    choice = choices[0] if choices else None
    if choice is not None and choice.finish_reason == "length" and max_tokens:
        return prompt, max_tokens
    text = (choice.message.content if choice is not None else None) or ""
    return prompt, -(-len(text) // CHARS_PER_TOKEN)


def _reply_content(reply: Any) -> tuple[str | None, str | None]:
    """(content, error). OpenRouter may answer 200 with an error body and no choices."""
    choices = getattr(reply, "choices", None)
    if not choices:
        return None, "reply has no choices"
    choice = choices[0]
    if choice.finish_reason == "length":
        return None, "reply truncated (max_tokens reached)"
    if not choice.message.content:
        return None, "reply has no content"
    return choice.message.content, None


class LLMClient:
    """One client per app. `http_client` and `sleep` are injectable for tests (no real network)."""

    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        *,
        http_client: httpx2.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._settings = settings
        self._sessions = session_factory
        self._http_client = http_client
        self._sleep = sleep
        self._sdk: openai.OpenAI | None = None

    def _client(self) -> openai.OpenAI:
        if self._sdk is None:
            key = self._settings.openrouter_api_key.get_secret_value()
            if not key:
                raise LLMConfigError("OPENROUTER_API_KEY is not set")
            self._sdk = openai.OpenAI(
                api_key=key,
                base_url=self._settings.openrouter_base_url,
                timeout=self._settings.llm_timeout_s,
                max_retries=0,  # own retry loop below (logged, testable)
                http_client=self._http_client,
            )
        return self._sdk

    def complete(
        self,
        *,
        agent: str,
        model: str,
        prompt_version: str,
        messages: list[dict],
        schema: type[T],
        job_id: uuid.UUID | None = None,
        max_tokens: int | None = None,
        reasoning: dict | None = None,
    ) -> LLMResult[T]:
        """Cached, budgeted call; returns the reply parsed into `schema` or raises an LLMError.

        `reasoning` is passed to OpenRouter as is (e.g. {"effort": "low"}) and is part of the cache key.
        """
        if not model:
            raise LLMConfigError(f"no model configured for agent {agent!r}")
        json_schema = strict_json_schema(schema)
        key = cache_key(model, prompt_version, messages, json_schema, reasoning)
        meta = {"agent": agent, "model": model, "prompt_version": prompt_version, "job_id": job_id}

        with self._sessions() as db:
            hit = db.scalars(
                select(LLMCall)
                .where(LLMCall.cache_key == key, LLMCall.status == "ok")
                .order_by(LLMCall.id.desc())
                .limit(1)
            ).first()
            if hit is not None:
                try:
                    data = schema.model_validate_json(hit.response)
                except ValidationError:
                    data = None  # schema rules changed since then: call again
                if data is not None:
                    log.info("llm call", extra={**meta, "cached": True})
                    return LLMResult(data, cached=True)
            remaining = self._remaining_budget(db, job_id)

        if remaining is not None:
            max_tokens = min(max_tokens or remaining, remaining)
        reply, attempts, latency_ms = self._call_with_retry(
            model, messages, schema, json_schema, max_tokens, reasoning, meta
        )

        usage = getattr(reply, "usage", None)
        prompt_tokens = (usage.prompt_tokens or 0) if usage else 0
        completion_tokens = (usage.completion_tokens or 0) if usage else 0
        usage_estimated = prompt_tokens == 0 and completion_tokens == 0
        if usage_estimated:
            prompt_tokens, completion_tokens = estimate_usage(messages, reply, max_tokens)
        cost = getattr(usage, "cost", None) if usage else None
        cost_usd = float(cost) if isinstance(cost, int | float) else None

        content, error = _reply_content(reply)
        data = None
        if error is None:
            try:
                data = schema.model_validate_json(content)
            except ValidationError as exc:
                error = f"reply does not match schema {schema.__name__} ({exc.error_count()} errors)"

        with self._sessions() as db:
            db.add(
                LLMCall(
                    job_id=job_id,
                    cache_key=key,
                    agent=agent,
                    model=model,
                    prompt_version=prompt_version,
                    status="ok" if data is not None else "invalid",
                    response=data.model_dump_json() if data is not None else None,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost_usd,
                    latency_ms=latency_ms,
                )
            )
            db.commit()

        usage_log = {
            **meta,
            "cached": False,
            "attempts": attempts,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "usage_estimated": usage_estimated,
            "cost_usd": cost_usd,
            "latency_ms": latency_ms,
        }
        if data is None:
            log.warning("llm reply rejected", extra={**usage_log, "reason": error})
            raise LLMResponseInvalid(error)
        log.info("llm call", extra=usage_log)
        return LLMResult(data, False, prompt_tokens, completion_tokens, cost_usd)

    def _remaining_budget(self, db: Session, job_id: uuid.UUID | None) -> int | None:
        """Tokens left for this job (None = no limit). Invalid replies count too."""
        budget = self._settings.job_token_budget
        if job_id is None or budget is None:
            return None
        used = db.scalar(
            select(func.coalesce(func.sum(LLMCall.prompt_tokens + LLMCall.completion_tokens), 0)).where(
                LLMCall.job_id == job_id
            )
        )
        if used >= budget:
            raise BudgetExceeded(f"job token budget used up ({used}/{budget} tokens)")
        return budget - used

    def _call_with_retry(self, model, messages, schema, json_schema, max_tokens, reasoning, meta):
        sdk = self._client()
        name = re.sub(r"[^a-zA-Z0-9_-]", "_", schema.__name__)[:64]
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": name, "strict": True, "schema": json_schema},
            },
            # Only route to providers that honour response_format; ask for cost in usage.
            "extra_body": {"provider": {"require_parameters": True}, "usage": {"include": True}},
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if reasoning is not None:
            kwargs["extra_body"]["reasoning"] = reasoning

        attempts = self._settings.llm_max_attempts
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                reply = sdk.chat.completions.create(**kwargs)
                return reply, attempt, int((time.perf_counter() - started) * 1000)
            except _RETRYABLE as exc:
                error = type(exc).__name__
                if attempt == attempts:
                    raise LLMUnavailable(f"OpenRouter unavailable after {attempt} attempts ({error})") from None
                delay = min(max(2.0 ** (attempt - 1), _retry_after(exc)), MAX_RETRY_DELAY_S)
                log.warning("llm retry", extra={**meta, "attempt": attempt, "error": error, "delay_s": delay})
                self._sleep(delay)
            except openai.APIStatusError as exc:  # 400/401/402/403/404/422: retrying will not help
                raise LLMUnavailable(f"OpenRouter rejected the request (HTTP {exc.status_code})") from None
        raise AssertionError("unreachable")
