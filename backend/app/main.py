"""App factory: API routers under /api/v1, frontend shell served at /. The job and animation workers
and the live twin ticker run in the lifespan."""
import mimetypes
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from PIL import Image

from app.agents.llm_client import LLMClient
from app.api.v1 import animation, demo, documents, graph, health, jobs, models3d, projects, scene, twin
from app.core.config import Settings, get_settings
from app.core.logging import install_error_handlers, setup_logging
from app.core.ratelimit import RateLimiter
from app.core.security import install_http_security
from app.db.session import init_db
from app.twin.session import TwinManager
from app.workers.anim_queue import AnimationQueue
from app.workers.job_queue import JobQueue


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.job_queue.start()  # first: it re-allows Blender runs
    app.state.anim_queue.start()
    app.state.twin_manager.start()
    try:
        yield
    finally:
        # uvicorn drains open connections before this runs; twin streams end on their own within
        # their refresh period (run.py also caps the graceful shutdown).
        app.state.twin_manager.stop()
        app.state.anim_queue.stop()
        app.state.job_queue.stop()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging(settings.log_level, secrets=(settings.openrouter_api_key.get_secret_value(),))
    # StaticFiles takes the .js type from the Windows registry; text/plain there + nosniff would block the modules.
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("font/woff2", ".woff2")
    mimetypes.add_type("video/webm", ".webm")
    mimetypes.add_type("video/mp4", ".mp4")
    # Pillow's decompression-bomb guard follows our cap (process-wide; uploads above it are refused first).
    Image.MAX_IMAGE_PIXELS = settings.max_image_pixels

    app = FastAPI(title="PID_3D", version="0.1.0", redoc_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine, app.state.session_factory = init_db(settings)
    app.state.llm_client = LLMClient(settings, app.state.session_factory)
    app.state.job_queue = JobQueue(app.state)  # threads start with the lifespan (not in plain TestClient)
    app.state.anim_queue = AnimationQueue(app.state)
    app.state.rate_limiter = RateLimiter(settings)
    app.state.twin_manager = TwinManager(
        max_sessions=settings.twin_max_sessions, idle_stop_s=settings.twin_idle_stop_s,
        history_s=settings.twin_history_s, tick_s=settings.twin_tick_s, max_streams=settings.twin_max_streams,
    )

    install_error_handlers(app)
    install_http_security(app, settings)

    for module in (health, projects, documents, jobs, graph, scene, models3d, animation, demo, twin):
        app.include_router(module.router, prefix="/api/v1")

    # Mounted last so /api routes take precedence over static files.
    app.mount("/", StaticFiles(directory=settings.frontend_dir, html=True), name="frontend")
    return app


app = create_app()
