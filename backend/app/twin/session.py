"""Live twin sessions: one simulation per job, kept in memory (never in the DB, never a job state).

`TwinManager` holds at most `max_sessions` sessions. One tick thread advances all of them on the wall
clock and publishes one snapshot per tick as a ready JSON string, shared by every viewer of that job.
A viewer = a `Lease` (one per SSE stream). A session with no lease for `idle_stop_s` stops; when a new
job needs a slot, the session idle the longest is evicted. A stopped session is gone: opening the twin
again starts a fresh engine at t = 0 with the same seed, so a demo always starts steady.

Locks: the manager lock guards the session dict and leases; each session's lock guards its engine,
history and frame. The two are never held together. Only the tick thread steps an engine.
"""
import hashlib
import itertools
import logging
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from app.twin import scenarios
from app.twin.alarms import LIMITS_PCT
from app.twin.engine import TwinEngine
from app.twin.schema import TwinHistoryOut, TwinModel, TwinStartOut

log = logging.getLogger(__name__)

Clock = Callable[[], float]
DEFAULT_SEED = 0
MAX_CATCHUP_S = 5.0  # one tick never replays more wall time than this (a stalled thread, a debugger)
STALE_LEASE_S = 30.0  # a stream that has not touched its lease for this long is counted gone
HISTORY_MAX_POINTS = 600
HISTORY_MAX_TAGS = 20


class TwinCapacityError(Exception):
    """Every session slot has a viewer; nothing can be evicted."""


class TooManyStreams(Exception):
    """The open stream cap is reached."""


class UnknownTag(ValueError):
    pass


def source_key(scene_text: str, graph_text: str) -> str:
    """Identity of the inputs a session was built from: a re-layout or graph edit changes it."""
    digest = hashlib.sha256()
    for text in (scene_text, graph_text):
        digest.update(text.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:32]


def summarize(job_id: str, model: TwinModel, *, seed: int, tick_s: float, history_s: float) -> TwinStartOut:
    pipe_ids = sorted({pid for p in model.paths for pid in p.pipe_ids})  # = the snapshot's pipe items
    return TwinStartOut(
        job_id=job_id, seed=seed, tick_s=tick_s, history_s=history_s, meta=model.meta,
        vessels=model.vessels, valves=model.valves, pumps=model.pumps, pipe_ids=pipe_ids,
        bindings=model.bindings, unbound=model.unbound, scenarios=scenarios.available(model),
        limits_pct=dict(LIMITS_PCT),
    )


@dataclass(frozen=True)
class Frame:
    """One published snapshot. Immutable, so streams read it without a lock."""

    seq: int
    t_s: float
    json: str


class TwinSession:
    def __init__(self, job_id: str, key: str, model: TwinModel, *, seed: int, tick_s: float,
                 history_s: float, now: float):
        self.job_id, self.source_key, self.model = job_id, key, model
        self.engine = TwinEngine(model, seed=seed)
        self.summary = summarize(job_id, model, seed=seed, tick_s=tick_s, history_s=history_s)
        self.keys = tuple(b.key for b in model.bindings)
        self._units = {b.key: b.unit for b in model.bindings}
        self.lock = threading.Lock()
        self.history: deque[tuple[float, tuple[float | None, ...]]] = deque(maxlen=max(2, round(history_s / tick_s)))
        self.last_tick = now
        self.frame = Frame(-1, 0.0, "")
        # Guarded by the manager lock:
        self.leases: dict[int, float] = {}  # lease id -> last touch
        self.idle_since: float | None = now  # no viewer yet counts as idle
        self.closed = False
        self.close_reason: str | None = None
        self.error_id: str | None = None  # set when the simulation failed (same id as in the log)
        self._publish()  # frame 0 at t = 0 (not shared yet, no lock): a stream gets data before the first tick

    def step(self, now: float) -> int:
        """Advance by the wall time since the last tick; publish when the sim moved. Tick thread only."""
        with self.lock:
            dt = min(max(0.0, now - self.last_tick), MAX_CATCHUP_S)
            self.last_tick = now
            steps = self.engine.advance(dt)
            if steps:
                self._publish()
            return steps

    def _publish(self) -> None:
        snap = self.engine.snapshot()
        self.history.append((snap.t_s, tuple(snap.tags[k].value for k in self.keys)))
        self.frame = Frame(self.frame.seq + 1, snap.t_s, snap.model_dump_json())

    def history_series(self, tags: list[str], seconds: float, max_points: int = HISTORY_MAX_POINTS) -> TwinHistoryOut:
        index = {k: i for i, k in enumerate(self.keys)}
        unknown = [t for t in tags if t not in index]
        if unknown:
            raise UnknownTag(unknown[0])
        with self.lock:
            rows = list(self.history)
        if rows:
            start = rows[-1][0] - seconds
            rows = [r for r in rows if r[0] >= start]
        stride = max(1, -(-len(rows) // max_points))
        rows = rows[::-1][::stride][::-1]  # keep the newest point
        return TwinHistoryOut(
            t_s=[t for t, _ in rows],
            series={tag: [vals[index[tag]] for _, vals in rows] for tag in tags},
            units={tag: self._units[tag] for tag in tags},
        )


class Lease:
    """One open stream on a session. `close` is idempotent."""

    def __init__(self, manager: "TwinManager", session: TwinSession, lease_id: int):
        self._manager, self.session, self.id = manager, session, lease_id

    def touch(self) -> None:
        self._manager._touch(self)

    def close(self) -> None:
        self._manager._release(self)


class TwinManager:
    def __init__(self, *, max_sessions: int = 3, idle_stop_s: float = 120.0, history_s: float = 900.0,
                 tick_s: float = 0.5, max_streams: int = 6, seed: int = DEFAULT_SEED,
                 clock: Clock = time.monotonic):
        self.max_sessions, self.idle_stop_s, self.history_s = max_sessions, idle_stop_s, history_s
        self.tick_s, self.max_streams, self.seed, self.clock = tick_s, max_streams, seed, clock
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()  # one model build at a time (CPU-heavy on big sheets)
        self._sessions: dict[str, TwinSession] = {}
        self._lease_ids = itertools.count(1)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- lifecycle ---------------------------------------------------------------------
    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="twin-ticker", daemon=True)
        self._thread.start()
        log.info("twin ticker started", extra={"tick_s": self.tick_s})

    def stop(self, timeout: float = 5.0) -> None:
        """Ends every session (open streams then send their end event and close)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
        with self._lock:
            for session in list(self._sessions.values()):
                self._close(session, "shutdown")

    def _loop(self) -> None:
        while not self._stop.wait(self.tick_s):
            try:
                self.tick()
            except Exception:
                log.exception("twin tick failed")

    # --- sessions ----------------------------------------------------------------------
    def get(self, job_id: str) -> TwinSession | None:
        with self._lock:
            return self._sessions.get(job_id)

    def sessions(self) -> list[TwinSession]:
        with self._lock:
            return list(self._sessions.values())

    def get_or_start(self, job_id: str, key: str, build: Callable[[], TwinModel]) -> TwinSession:
        """The job's live session if it was built from the same inputs; else a new one at t = 0.
        Raises TwinCapacityError when all slots have viewers."""
        with self._lock:
            session = self._sessions.get(job_id)
            if session is not None and session.source_key == key:
                return session
        with self._build_lock:
            with self._lock:  # another request may have built it while we waited
                session = self._sessions.get(job_id)
                if session is not None and session.source_key == key:
                    return session
                if session is None and len(self._sessions) >= self.max_sessions and self._evictee() is None:
                    raise TwinCapacityError
            model = build()
            new = TwinSession(job_id, key, model, seed=self.seed, tick_s=self.tick_s,
                              history_s=self.history_s, now=self.clock())
            with self._lock:
                old = self._sessions.get(job_id)
                if old is not None:
                    self._close(old, "replaced")
                elif len(self._sessions) >= self.max_sessions:
                    victim = self._evictee()
                    if victim is None:
                        raise TwinCapacityError
                    self._close(victim, "evicted")
                self._sessions[job_id] = new
                count = len(self._sessions)
        log.info("twin session started", extra={
            "job_id": job_id, "sessions": count, "bindings": len(model.bindings), "paths": len(model.paths),
        })
        return new

    def _evictee(self) -> TwinSession | None:
        """Manager lock held. The session without viewers that has been idle the longest."""
        self._reap(self.clock())
        idle = [s for s in self._sessions.values() if not s.leases and s.idle_since is not None]
        return min(idle, key=lambda s: s.idle_since) if idle else None

    def _close(self, session: TwinSession, reason: str) -> None:
        """Manager lock held."""
        if session.closed:
            return
        session.close_reason = reason  # before `closed`: streams read both without a lock
        session.closed = True
        session.leases.clear()
        if self._sessions.get(session.job_id) is session:
            del self._sessions[session.job_id]
        log.info("twin session stopped", extra={
            "job_id": session.job_id, "reason": reason, "sim_s": session.frame.t_s,
        })

    # --- streams -----------------------------------------------------------------------
    def subscribe(self, session: TwinSession) -> Lease:
        with self._lock:
            now = self.clock()
            self._reap(now)
            if sum(len(s.leases) for s in self._sessions.values()) >= self.max_streams:
                raise TooManyStreams
            lease = Lease(self, session, next(self._lease_ids))
            if not session.closed:
                session.leases[lease.id] = now
                session.idle_since = None
            return lease

    def _touch(self, lease: Lease) -> None:
        with self._lock:
            if lease.id in lease.session.leases:
                lease.session.leases[lease.id] = self.clock()

    def _release(self, lease: Lease) -> None:
        with self._lock:
            session = lease.session
            if session.leases.pop(lease.id, None) is not None and not session.leases:
                session.idle_since = self.clock()

    def _reap(self, now: float) -> None:
        """Manager lock held. Drop leases of streams that stopped touching them."""
        for s in self._sessions.values():
            stale = [i for i, touched in s.leases.items() if now - touched > STALE_LEASE_S]
            for i in stale:
                del s.leases[i]
            if stale and not s.leases:
                s.idle_since = now

    # --- driving -----------------------------------------------------------------------
    def tick(self) -> int:
        """Stop idle sessions, advance the rest. Returns how many advanced."""
        now = self.clock()
        with self._lock:
            self._reap(now)
            for s in list(self._sessions.values()):
                if s.idle_since is not None and now - s.idle_since >= self.idle_stop_s:
                    self._close(s, "idle")
            live = list(self._sessions.values())
        advanced = 0
        for s in live:
            try:
                s.step(now)
                advanced += 1
            except Exception:
                error_id = uuid.uuid4().hex
                log.exception("twin session failed", extra={"job_id": s.job_id, "error_id": error_id})
                s.error_id = error_id
                with self._lock:
                    self._close(s, "error")
        return advanced
