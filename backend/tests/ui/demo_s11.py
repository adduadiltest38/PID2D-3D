"""Demo (visible Chrome): one click runs the pipeline in the background worker.

Upload sheet 01 on the home page -> the job runs by itself (progress + message in the jobs table)
and pauses at `review` -> Review graph -> Approve -> layout + 3D build run in the background ->
`built` + View 3D -> Re-run from build -> built again. Phone width + console / CSP errors checked.
LLM replies come from the cache (earlier runs of sheet 01), so the demo costs ~$0.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_s11.py [--no-pause]
"""
import sys
import time
from pathlib import Path

from playwright.sync_api import Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
API = BASE + "/api/v1"
SAMPLE = ROOT / "pids" / "01_HP_Separator_Kenexis.png"
OUT = ROOT / "data" / "demo" / "S11"
RUN_TIMEOUT_MS = 600_000  # 13 extract calls on a cache miss

CSP_PROBE = """document.addEventListener('securitypolicyviolation',
  e => console.error(`CSP violation: ${e.violatedDirective} blocked ${e.blockedURI}`));"""


def step(msg: str) -> None:
    print(f"[S11 demo] {msg}", flush=True)


def highlight(el: Locator) -> Locator:
    el.scroll_into_view_if_needed()
    el.evaluate("e => { e.style.outline = '3px solid #e63946'; e.style.outlineOffset = '2px'; }")
    return el


def check(ok: bool, label: str) -> bool:
    step(f"  {'PASS' if ok else 'FAIL'}: {label}")
    return ok


def no_hscroll(page: Page) -> bool:
    return page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def watch(page: Page, row: Locator, until_state: str, shot: str) -> list[str]:
    """Print each new progress text of the job row until its badge shows `until_state`."""
    seen: list[str] = []
    deadline = time.monotonic() + RUN_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        state = row.locator(".badge").inner_text().strip().lower()
        progress = row.locator(".progress-cell").inner_text().strip()
        text = f"{state} | {progress}"
        if not seen or seen[-1] != text:
            seen.append(text)
            step(f"    {text}")
            if len(seen) == 2:
                page.screenshot(path=OUT / shot)
        if state == until_state.replace("_", " ") and "…" not in row.locator(".run-cell").inner_text():
            return seen
        page.wait_for_timeout(500)
    raise SystemExit(f"timed out waiting for {until_state}")


def main() -> int:
    pause = "--no-pause" not in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    ok = True
    errors: list[str] = []
    with sync_playwright() as pw:
        req = pw.request.new_context()
        name = f"S11 demo {time.strftime('%H:%M:%S')}"
        project_id = req.post(f"{API}/projects", data={"name": name}).json()["id"]
        step(f"setup: project '{name}' (API)")

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)
        context = browser.new_context(viewport={"width": 1400, "height": 900})
        context.add_init_script(CSP_PROBE)
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(f"JS error: {exc}"))
        page.on("console", lambda m: errors.append(f"console {m.type}: {m.text}") if m.type == "error" else None)

        def accept(dialog):
            step(f"  confirm dialog: '{dialog.message}' -> OK")
            dialog.accept()

        page.on("dialog", accept)

        step("home page: pick the project, choose sheet 01, Upload (one click starts the pipeline)")
        page.goto(BASE)
        highlight(page.locator("#upload-project")).select_option(project_id)
        page.locator("#file-input").set_input_files(SAMPLE)
        expect(page.locator("#file-name")).to_contain_text(SAMPLE.name)
        highlight(page.locator("#upload-btn")).click()
        page.wait_for_url(f"**/project.html?id={project_id}")

        row = page.locator("tr[data-job-id]").first
        expect(row).to_be_visible()
        job_id = row.get_attribute("data-job-id")
        step(f"project page: job {job_id} runs in the background (table polls every 3 s)")
        seen = watch(page, row, "review", "01_running.png")
        step(f"  {len(seen)} progress updates seen (cache hits make steps fast; polling is every 3 s)")
        ok &= check("75%" in seen[-1] and "Waiting for review" in seen[-1], "paused at review: 75% · Waiting for review")
        page.wait_for_timeout(1000)
        ok &= check(page.locator("#poll-status").inner_text() == "No job running.",
                    "polling stopped while the job waits for the human")
        page.screenshot(path=OUT / "02_review_waiting.png")

        step("Review graph -> Approve")
        highlight(row.get_by_role("link", name="Review graph")).click()
        page.wait_for_url(f"**job={job_id}")
        expect(page.locator("#review")).to_be_visible()
        approve = page.locator("#approve-graph")
        expect(approve).to_be_enabled(timeout=15_000)
        highlight(approve).click()
        expect(page.locator("#review-msg")).to_contain_text("3D build", timeout=15_000)
        ok &= check("3D build started" in page.locator("#review-msg").inner_text(),
                    "approve queued the layout + 3D build")
        page.screenshot(path=OUT / "03_approved.png")

        row = page.locator(f'tr[data-job-id="{job_id}"]')
        highlight(row)
        watch(page, row, "built", "04_building.png")
        ok &= check("100%" in row.locator(".progress-cell").inner_text(), "built: 100% · Done")
        view = row.get_by_role("link", name="View 3D")
        ok &= check(view.is_visible(), "View 3D link shown")
        page.screenshot(path=OUT / "05_built.png")

        step("Re-run from build (scene kept, model rebuilt)")
        rerun_select = row.locator('select[aria-label="Re-run from step"]')
        highlight(rerun_select).select_option("build")
        highlight(row.get_by_role("button", name="Re-run")).click()
        seen = watch(page, row, "built", "06_rerun.png")
        ok &= check(len(seen) >= 2, "re-run went through the worker and back to built")
        job = req.get(f"{API}/jobs/{job_id}").json()
        ok &= check(job["state"] == "built" and job["error"] is None, f"API: state {job['state']}, step {job['step']}")

        step("phone width 375 px")
        page.set_viewport_size({"width": 375, "height": 800})
        page.wait_for_timeout(800)
        ok &= check(no_hscroll(page), "project page: no horizontal scroll")
        page.screenshot(path=OUT / "07_project_375px.png", full_page=True)
        page.set_viewport_size({"width": 1400, "height": 900})

        step("open the 3D viewer")
        highlight(row.get_by_role("link", name="View 3D")).click()
        expect(page.locator("#model-view")).to_have_attribute("data-ready", "true", timeout=30_000)
        page.wait_for_timeout(1000)
        page.screenshot(path=OUT / "08_viewer.png")

        csp = [e for e in errors if "Content Security Policy" in e or "CSP violation" in e]
        ok &= check(not csp, f"no CSP errors in the console ({len(csp)})")
        ok &= check(not errors, f"no console / JS errors ({len(errors)})")
        for e in errors:
            step(f"    {e}")

        step(f"RESULT: {'PASS' if ok else 'FAIL'}  (screenshots in {OUT})")
        if pause:
            step("window stays open - close the Playwright Inspector (Resume) when done")
            page.pause()
        browser.close()
        req.dispose()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
