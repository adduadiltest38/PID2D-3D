"""Manual smoke test (real OpenRouter call, costs a fraction of a cent). Not collected by pytest.

Run from backend/:  .venv/Scripts/python.exe -m tests.smoke_llm
Checks: configured slugs exist on OpenRouter; per model (text + vision slug) a tiny call returns
valid JSON, an LLMCall row is written, and the second identical call is a cache hit. Never prints the API key.
"""
import sys

import httpx
from pydantic import BaseModel
from sqlalchemy import func, select

from app.agents.base import Agent
from app.agents.llm_client import LLMClient
from app.core.config import get_settings
from app.db.models import LLMCall
from app.db.session import init_db


class SmokeReply(BaseModel):
    tag: str
    count: int


class SmokeAgent(Agent[SmokeReply]):
    name = "smoke"
    version = 1
    schema = SmokeReply
    model_kind = "text"


class SmokeVisionAgent(SmokeAgent):
    model_kind = "vision"  # same prompt, vision slug: proves it accepts strict JSON too


def check_slugs(settings) -> None:
    res = httpx.get(f"{settings.openrouter_base_url}/models", timeout=30)
    res.raise_for_status()
    models = {m["id"]: m for m in res.json()["data"]}
    for kind, slug in (("vision", settings.openrouter_model_vision), ("text", settings.openrouter_model_text)):
        m = models.get(slug)
        if m is None:
            sys.exit(f"FAIL: {kind} model {slug!r} not on OpenRouter")
        has_image = "image" in m["architecture"].get("input_modalities", [])
        structured = "structured_outputs" in (m.get("supported_parameters") or [])
        print(f"{kind:6} {slug}: listed, image_in={has_image}, structured_outputs={structured}")
        if (kind == "vision" and not has_image) or not structured:
            sys.exit(f"FAIL: {kind} model {slug!r} lacks a needed capability")


def main() -> None:
    settings = get_settings()
    check_slugs(settings)
    _, sessions = init_db(settings)
    client = LLMClient(settings, sessions)
    data = "Drawing text: V-101 HP SEPARATOR, P-201A/B, E-301 cooler, line 6\"-P-1001"
    ok = all(smoke(cls(client, settings), sessions, data) for cls in (SmokeAgent, SmokeVisionAgent))
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


def smoke(agent: SmokeAgent, sessions, data: str) -> bool:
    def count() -> int:
        with sessions() as db:
            return db.scalar(select(func.count()).select_from(LLMCall).where(LLMCall.model == agent.model))

    before = count()
    first = agent.run(data)
    print(f"[{agent.model}] call 1: {first.data.model_dump()} cached={first.cached} "
          f"tokens={first.prompt_tokens}+{first.completion_tokens} cost_usd={first.cost_usd}")
    second = agent.run(data)
    after = count()
    print(f"[{agent.model}] call 2: {second.data.model_dump()} cached={second.cached}; LLMCall rows {before} -> {after}")
    return second.cached and second.data == first.data and after == before + (0 if first.cached else 1)


if __name__ == "__main__":
    main()
