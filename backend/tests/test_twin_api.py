"""Live twin API: start / join, SSE stream, history, caps, rate limit, headers, generic errors."""
import uuid

import pytest

from app.core.security import CSP_STRICT
from app.twin.schema import Snapshot, TwinHistoryOut, TwinStartOut
from tests.test_twin_session import FakeClock
from tests.twin_fixture import seed_twin_job

API = "/api/v1"
MISSING = "00000000-0000-0000-0000-000000000000"


def fake_clock(client) -> FakeClock:
    """TestClient runs no lifespan (no ticker thread): drive the manager by hand."""
    clock = FakeClock()
    client.app.state.twin_manager.clock = clock
    return clock


def start(client, job_id: str):
    return client.post(f"{API}/jobs/{job_id}/twin")


def events(text: str) -> list[tuple[str, str]]:
    out = []
    for block in text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if line and not line.startswith(":"))
        if "event" in fields:
            out.append((fields["event"], fields["data"]))
    return out


def test_start_returns_the_summary_and_joins_the_running_session(client):
    job_id = seed_twin_job(client)
    res = start(client, job_id)
    assert res.status_code == 200
    out = TwinStartOut.model_validate(res.json())
    assert out.job_id == job_id and out.vessels and out.pipe_ids and out.scenarios
    tags = {b.tag for b in out.bindings}
    assert {"LIC-100", "PIC-100"} <= tags and "AT-100" in {u.tag for u in out.unbound}
    assert all(b.hi > b.lo and b.unit for b in out.bindings)
    assert start(client, job_id).json() == res.json()
    assert len(client.app.state.twin_manager.sessions()) == 1


def test_start_needs_a_job_with_a_scene(client):
    assert start(client, MISSING).status_code == 404
    assert start(client, "not-a-uuid").status_code == 422
    no_scene = seed_twin_job(client, scene=False)
    assert start(client, no_scene).status_code == 409
    early = seed_twin_job(client, state="review")
    res = start(client, early)
    assert res.status_code == 409 and res.json()["detail"] == "Run the layout step first."
    assert start(client, seed_twin_job(client, state="laid_out")).status_code == 200


def test_new_layout_replaces_the_session(client):
    job_id = seed_twin_job(client)
    start(client, job_id)
    manager = client.app.state.twin_manager
    first = manager.get(job_id)
    with client.app.state.session_factory() as db:
        from app.db.models import Artifact
        art = db.query(Artifact).filter_by(job_id=uuid.UUID(job_id), kind="scene").one()
        path = client.app.state.settings.data_dir / art.path
    path.write_text(path.read_text(encoding="utf-8").replace("TWIN FIXTURE", "TWIN FIXTURE B"), encoding="utf-8")
    start(client, job_id)
    assert first.closed and first.close_reason == "replaced" and manager.get(job_id) is not first


def test_stream_once_is_one_parsable_snapshot_with_sse_and_security_headers(client):
    job_id = seed_twin_job(client)
    assert client.get(f"{API}/jobs/{job_id}/twin/stream?once=true").status_code == 404
    start(client, job_id)
    res = client.get(f"{API}/jobs/{job_id}/twin/stream?once=true")
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/event-stream")
    assert res.headers["cache-control"] == "no-store" and res.headers["x-accel-buffering"] == "no"
    assert res.headers["x-content-type-options"] == "nosniff" and res.headers["content-security-policy"] == CSP_STRICT
    assert res.text.startswith("retry: 3000\n\n")
    ((name, data),) = events(res.text)
    snap = Snapshot.model_validate_json(data)
    assert name == "snapshot" and snap.t_s == 0.0 and "LIC-100" in snap.tags
    assert not client.app.state.twin_manager.get(job_id).leases  # released at the end


def test_stream_follows_ticks_and_is_gone_after_the_session_stops(client):
    clock = fake_clock(client)
    job_id = seed_twin_job(client)
    start(client, job_id)
    manager = client.app.state.twin_manager
    session = manager.get(job_id)
    for _ in range(3):
        clock.advance(0.5)
        manager.tick()
    ((_, data),) = events(client.get(f"{API}/jobs/{job_id}/twin/stream?once=true").text)
    assert Snapshot.model_validate_json(data).t_s == 1.5
    with manager._lock:
        manager._close(session, "idle")
    assert client.get(f"{API}/jobs/{job_id}/twin/stream?once=true").status_code == 404


def test_stream_cap_gives_429(make_client):
    client = make_client(twin_max_streams=1)
    job_id = seed_twin_job(client)
    start(client, job_id)
    manager = client.app.state.twin_manager
    lease = manager.subscribe(manager.get(job_id))
    res = client.get(f"{API}/jobs/{job_id}/twin/stream?once=true")
    assert res.status_code == 429 and res.headers["retry-after"] == "5"
    lease.close()
    assert client.get(f"{API}/jobs/{job_id}/twin/stream?once=true").status_code == 200


def test_all_slots_watched_gives_503(make_client):
    client = make_client(twin_max_sessions=1)
    first, second = seed_twin_job(client), seed_twin_job(client)
    start(client, first)
    manager = client.app.state.twin_manager
    lease = manager.subscribe(manager.get(first))
    res = start(client, second)
    assert res.status_code == 503 and res.headers["retry-after"] == "30"
    lease.close()
    assert start(client, second).status_code == 200 and manager.get(first) is None


def test_history_shape_and_caps(client):
    clock = fake_clock(client)
    job_id = seed_twin_job(client)
    assert client.get(f"{API}/jobs/{job_id}/twin/history").status_code == 404
    start(client, job_id)
    manager = client.app.state.twin_manager
    for _ in range(40):
        clock.advance(0.5)
        manager.tick()
    res = client.get(f"{API}/jobs/{job_id}/twin/history?tags=LIC-100,PIC-100&seconds=10")
    assert res.status_code == 200
    out = TwinHistoryOut.model_validate(res.json())
    assert set(out.series) == {"LIC-100", "PIC-100"} and len(out.t_s) == 21 and out.units["PIC-100"] == "barg"
    everything = client.get(f"{API}/jobs/{job_id}/twin/history").json()
    assert len(everything["series"]) == min(20, len(manager.get(job_id).keys))
    assert client.get(f"{API}/jobs/{job_id}/twin/history?tags=NOPE").status_code == 404
    many = ",".join(f"T{i}" for i in range(21))
    assert client.get(f"{API}/jobs/{job_id}/twin/history?tags={many}").status_code == 422
    assert client.get(f"{API}/jobs/{job_id}/twin/history?seconds=4000").status_code == 422


def test_start_is_rate_limited(make_client):
    client = make_client(rate_limit_enabled=True, rate_twin="2/minute")
    job_id = seed_twin_job(client)
    assert [start(client, job_id).status_code for _ in range(3)] == [200, 200, 429]


def test_build_failure_is_a_generic_500_with_error_id(client, monkeypatch):
    import app.api.v1.twin as twin_api

    def boom(scene, graph):
        raise RuntimeError("secret internals C:\\data\\work")

    monkeypatch.setattr(twin_api, "build_model", boom)
    res = start(client, seed_twin_job(client))
    assert res.status_code == 500 and "secret" not in res.text and len(res.json()["error_id"]) == 32
    assert res.headers["content-security-policy"] == CSP_STRICT


def test_twin_page_is_served_with_its_importmap_csp(client):
    res = client.get("/twin.html")
    assert res.status_code == 200 and "sha256-" in res.headers["content-security-policy"]
    assert "Simulated data" in res.text


@pytest.mark.parametrize("path", ["/twin.html", f"{API}/jobs/{MISSING}/twin/stream"])
def test_security_headers_on_twin_routes(client, path):
    res = client.get(path)
    assert res.headers["x-frame-options"] == "DENY" and res.headers["referrer-policy"] == "no-referrer"
