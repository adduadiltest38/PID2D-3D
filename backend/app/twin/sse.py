"""Server-Sent Events for a live twin session: one `snapshot` event per published frame.

The stream ends with an `end` event when the session stops (reason idle / evicted / replaced /
shutdown / error) and after `max_s` (reason refresh: the browser reconnects at once), which also
bounds how long an open stream can hold up a server shutdown.
"""
import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable

from app.twin.session import Lease, TwinSession

RETRY_MS = 3000
POLL_S = 0.1
KEEPALIVE_S = 10.0
STREAM_MAX_S = 60.0


def format_event(name: str, data: str, event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {name}\ndata: {data}\n\n"


def end_event(session: TwinSession, reason: str) -> str:
    body = {"reason": reason}
    if reason == "error" and session.error_id:
        body |= {"detail": "Twin simulation stopped.", "error_id": session.error_id}
    return format_event("end", json.dumps(body))


async def event_stream(
    session: TwinSession,
    lease: Lease,
    *,
    once: bool = False,
    is_disconnected: Callable[[], Awaitable[bool]],
    clock: Callable[[], float] = time.monotonic,
    poll_s: float = POLL_S,
    keepalive_s: float = KEEPALIVE_S,
    max_s: float = STREAM_MAX_S,
) -> AsyncIterator[str]:
    started = last_sent = clock()
    last_seq = -1
    try:
        yield f"retry: {RETRY_MS}\n\n"
        while True:
            if session.closed:
                yield end_event(session, session.close_reason or "ended")
                return
            frame = session.frame
            now = clock()
            if frame.seq != last_seq:
                last_seq, last_sent = frame.seq, now
                lease.touch()
                yield format_event("snapshot", frame.json, frame.seq)
                if once:
                    return
            elif now - last_sent >= keepalive_s:
                last_sent = now
                lease.touch()
                yield ": keep-alive\n\n"
            if now - started >= max_s:
                yield end_event(session, "refresh")
                return
            await asyncio.sleep(poll_s)
            if await is_disconnected():
                return
    finally:
        lease.close()
