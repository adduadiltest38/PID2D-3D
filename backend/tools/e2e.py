"""End-to-end run: sample sheets through the whole pipeline via the background job worker.

Run from backend/ while the dev server is NOT running (this process starts its own worker on the
dev DB and DATA_DIR from backend/.env, so earlier LLM replies are served from the cache):
  .venv/Scripts/python.exe -m tools.e2e                                  # sheets 01, 06, 09
  .venv/Scripts/python.exe -m tools.e2e ../pids/10_Pig_Receiver_typical.png --no-auto-approve

Auto-approve (default on, for this test only) does what a reviewer's Approve click does
(`POST /approve`); a graph with blocking issues is reported as such, never forced through.
Costs real tokens for sheets not in the cache; the per-job token budget still applies.
"""
import argparse
import sys
import time
import urllib.request
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import PROJECT_DIR
from app.db.models import Artifact, LLMCall
from app.main import create_app
from app.pipeline.scene_builder import MODEL
from app.services import storage

PIDS = PROJECT_DIR / "pids"
DEFAULT_SHEETS = [
    PIDS / "01_HP_Separator_Kenexis.png",
    PIDS / "06_Wellhead_Line_Heater_Kimray.png",
    PIDS / "09_Three_Phase_Separator_typical.png",
]
PROJECT = "e2e"
API = "/api/v1"
SERVER_HEALTH = "http://127.0.0.1:8000/api/v1/health"


def server_running() -> bool:
    try:
        with urllib.request.urlopen(SERVER_HEALTH, timeout=1):
            return True
    except OSError:
        return False


def wait_idle(tc: TestClient, job_id: str, timeout_s: float, seen: list[str]) -> dict:
    """Poll the job until the worker lets go of it; print each new step / message."""
    deadline = time.monotonic() + timeout_s
    last = None
    while True:
        job = tc.get(f"{API}/jobs/{job_id}").json()
        if not seen or seen[-1] != job["state"]:
            seen.append(job["state"])
        line = f"    {job['state']:<9} {job['progress']:>3}%  {job['message'] or ''}"
        if line != last:
            print(line, flush=True)
            last = line
        if job["run_status"] == "idle":
            return job
        if time.monotonic() > deadline:
            raise TimeoutError(f"job {job_id} still {job['run_status']} after {timeout_s:.0f} s")
        time.sleep(1)


def start(tc: TestClient, job_id: str) -> None:
    res = tc.post(f"{API}/jobs/{job_id}/run")
    if res.status_code != 202:
        raise RuntimeError(f"run refused: {res.status_code} {res.text}")


def run_sheet(tc: TestClient, project_id: str, path: Path, auto_approve: bool, timeout_s: float) -> dict:
    print(f"\n== {path.name}", flush=True)
    started = time.perf_counter()
    doc = tc.post(f"{API}/projects/{project_id}/documents", files={"file": (path.name, path.read_bytes())})
    doc.raise_for_status()
    job_id = tc.post(f"{API}/jobs", json={"document_id": doc.json()["id"]}).json()["id"]
    seen: list[str] = []
    note = ""

    start(tc, job_id)
    job = wait_idle(tc, job_id, timeout_s, seen)
    if job["state"] == "review":
        if not auto_approve:
            note = "stopped at review (--no-auto-approve)"
        else:
            res = tc.post(f"{API}/jobs/{job_id}/approve")
            if res.status_code != 200:
                note = f"approve refused: {res.json().get('detail')}"
            else:
                seen.append("approved")
                start(tc, job_id)
                job = wait_idle(tc, job_id, timeout_s, seen)
    return {"sheet": path.name, "job_id": job_id, "job": job, "states": seen, "note": note,
            "seconds": time.perf_counter() - started}


def usage_and_model(app, result: dict) -> None:
    """LLM calls billed to this job (cache hits add no row) + the model file, from the DB."""
    job_id = uuid.UUID(result["job_id"])
    with app.state.session_factory() as db:
        calls, prompt, completion, cost = db.execute(
            select(func.count(), func.coalesce(func.sum(LLMCall.prompt_tokens), 0),
                   func.coalesce(func.sum(LLMCall.completion_tokens), 0), func.coalesce(func.sum(LLMCall.cost_usd), 0.0))
            .where(LLMCall.job_id == job_id)
        ).one()
        model = db.scalar(select(Artifact).where(Artifact.job_id == job_id, Artifact.kind == MODEL))
    glb = storage.safe_join(app.state.settings.data_dir, model.path) if model else None
    result.update(calls=calls, prompt_tokens=prompt, completion_tokens=completion, cost_usd=cost,
                  glb=glb if glb is not None and glb.is_file() else None)


def print_report(results: list[dict]) -> None:
    print("\n== E2E report")
    for r in results:
        job = r["job"]
        print(f"- {r['sheet']}  job {r['job_id']}")
        print(f"    final: {job['state']}  ({r['seconds']:.1f} s)  states: {' -> '.join(r['states'])}")
        if job["error"]:
            print(f"    error: {job['error']} (step {job['step']}, error id {job['error_id']})")
        if r["note"]:
            print(f"    note: {r['note']}")
        print(f"    llm: {r['calls']} billed calls, {r['prompt_tokens']} prompt + {r['completion_tokens']} "
              f"completion tokens, ${r['cost_usd']:.4f}")
        if r["glb"]:
            print(f"    glb: {r['glb']} ({r['glb'].stat().st_size / 1e6:.2f} MB)")
    built = sum(r["job"]["state"] == "built" for r in results)
    print(f"\n{built}/{len(results)} sheets built")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sheets", nargs="*", type=Path, default=DEFAULT_SHEETS, help="P&ID files (default: 01, 06, 09)")
    ap.add_argument("--no-auto-approve", dest="auto_approve", action="store_false",
                    help="stop each job at the graph review")
    ap.add_argument("--timeout", type=float, default=1800, help="seconds per run before giving up (default 1800)")
    args = ap.parse_args(argv)

    if server_running():
        print("The dev server is running on :8000. Stop it first: two workers on one DB would both "
              "resume the same interrupted jobs.", file=sys.stderr)
        return 2
    missing = [p for p in args.sheets if not p.is_file()]
    if missing:
        print(f"Not found: {', '.join(map(str, missing))}", file=sys.stderr)
        return 2

    app = create_app()
    results = []
    with TestClient(app) as tc:  # lifespan: the job worker thread runs the pipeline
        projects = [p for p in tc.get(f"{API}/projects").json() if p["name"] == PROJECT]
        project_id = projects[0]["id"] if projects else tc.post(f"{API}/projects", json={"name": PROJECT}).json()["id"]
        for path in args.sheets:
            result = run_sheet(tc, project_id, path, args.auto_approve, args.timeout)
            usage_and_model(app, result)
            results.append(result)
    print_report(results)
    return 0 if all(r["job"]["state"] == "built" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
