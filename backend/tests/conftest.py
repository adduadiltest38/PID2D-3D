import socket
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import PROJECT_DIR, Settings
from app.main import create_app
from app.services import blender_runner

PIDS = PROJECT_DIR / "pids"
SAMPLE_PNG = PIDS / "01_HP_Separator_Kenexis.png"
SAMPLE_PDF = PIDS / "_source" / "kenexis.pdf"  # 7 pages

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_real_connect = socket.socket.connect


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests never reach the network. Loopback stays allowed (asyncio self-pipe on Windows)."""

    def guarded(sock, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in _LOOPBACK:
            raise RuntimeError(f"network access blocked in tests: {address!r}")
        return _real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture(autouse=True)
def blender_runs_allowed():
    """A lifespan test stops the worker, which blocks Blender runs process-wide until the next start."""
    blender_runner.allow_runs()


@pytest.fixture
def make_client(tmp_path: Path):
    """Build an app on a throwaway DATA_DIR; keyword args override settings. Rate limits are off
    unless a test passes `rate_limit_enabled=True` (step tests call endpoints many times a minute)."""

    def _make(**overrides) -> TestClient:
        overrides.setdefault("rate_limit_enabled", False)
        settings = Settings(_env_file=None, data_dir=tmp_path / "data", **overrides)
        return TestClient(create_app(settings), raise_server_exceptions=False)

    return _make


@pytest.fixture
def client(make_client) -> TestClient:
    return make_client()


@pytest.fixture
def project_id(client: TestClient) -> str:
    return client.post("/api/v1/projects", json={"name": "Test"}).json()["id"]


def upload(client: TestClient, project_id: str, name: str, content: bytes, mime="application/octet-stream"):
    return client.post(f"/api/v1/projects/{project_id}/documents", files={"file": (name, content, mime)})
