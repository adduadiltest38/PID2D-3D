"""Set up demo mode: run sample sheet 01 through the whole pipeline into the project "Demo sample 01".

The home page plays the newest built job of that project at `/?demo=sample01` (no upload, no LLM calls),
a backup for live demos when the network or OpenRouter is down.

Run from backend/ while the dev server is NOT running (same rules as tools.e2e):
  .venv/Scripts/python.exe -m tools.seed_demo

Earlier LLM replies for the sheet are served from the cache ($0); on a fresh DB the first run costs real
tokens (about $0.05). Auto-approves at review like a reviewer's Approve click; blocking issues stop it.
"""
import sys

from fastapi.testclient import TestClient

from app.api.v1.demo import DEMO_PROJECTS
from app.main import create_app
from tools.e2e import API, PIDS, print_report, run_sheet, server_running, usage_and_model

SHEET = PIDS / "01_HP_Separator_Kenexis.png"
PROJECT = DEMO_PROJECTS["sample01"]


def main() -> int:
    if server_running():
        print("The dev server is running on :8000. Stop it first: two workers on one DB would both "
              "resume the same interrupted jobs.", file=sys.stderr)
        return 2
    if not SHEET.is_file():
        print(f"Not found: {SHEET}", file=sys.stderr)
        return 2

    app = create_app()
    with TestClient(app) as tc:  # lifespan: the job worker thread runs the pipeline
        projects = [p for p in tc.get(f"{API}/projects").json() if p["name"] == PROJECT]
        project_id = projects[0]["id"] if projects else tc.post(f"{API}/projects", json={"name": PROJECT}).json()["id"]
        result = run_sheet(tc, project_id, SHEET, auto_approve=True, timeout_s=1800)
        usage_and_model(app, result)
    print_report([result])
    if result["job"]["state"] != "built":
        return 1
    print("\nDemo ready: open http://localhost:8000/?demo=sample01")
    return 0


if __name__ == "__main__":
    sys.exit(main())
