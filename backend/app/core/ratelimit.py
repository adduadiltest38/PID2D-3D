"""Per-client-IP rate limits on upload and CPU/LLM-heavy endpoints, even without login.

One in-memory limiter per app (`app.state.rate_limiter`), so test apps never share counters.
Endpoints opt in with `dependencies=[Depends(rate_limit("upload"))]`; limits come from settings.
"""
import math
import time
from collections.abc import Callable
from typing import Literal

import limits
from fastapi import HTTPException, Request, status
from limits.storage import MemoryStorage
from limits.strategies import MovingWindowRateLimiter

from app.core.config import Settings

Group = Literal["upload", "run", "step", "edit", "render", "twin"]


class RateLimiter:
    def __init__(self, settings: Settings):
        self.enabled = settings.rate_limit_enabled
        self._items = {
            "upload": limits.parse(settings.rate_upload),
            "run": limits.parse(settings.rate_run),
            "step": limits.parse(settings.rate_step),
            "edit": limits.parse(settings.rate_edit),
            "render": limits.parse(settings.rate_render),
            "twin": limits.parse(settings.rate_twin),
        }
        self._limiter = MovingWindowRateLimiter(MemoryStorage())

    def check(self, group: Group, client: str) -> None:
        """Count one request; raise 429 (with Retry-After) once the group's limit is used up."""
        if not self.enabled:
            return
        item = self._items[group]
        if self._limiter.hit(item, group, client):
            return
        reset = self._limiter.get_window_stats(item, group, client).reset_time
        retry_after = max(1, math.ceil(reset - time.time()))
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests.", headers={"Retry-After": str(retry_after)}
        )


def rate_limit(group: Group) -> Callable[[Request], None]:
    """Dependency factory: limit by client IP (no login yet; behind a proxy this would be the proxy's IP)."""

    def dependency(request: Request) -> None:
        client = request.client.host if request.client else "unknown"
        request.app.state.rate_limiter.check(group, client)

    return dependency


RATE_LIMITED = {429: {"description": "Too many requests from this client (see Retry-After)"}}
