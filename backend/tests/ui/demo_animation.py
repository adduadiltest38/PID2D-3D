"""Demo (visible Chrome): "Download animation" on a built job. Viewer page: click, watch the render
progress on the button, the MP4 downloads by itself when ready. Home page: the kept clip downloads at once.
Console errors and CSP violations are captured; any one fails the demo.

Uses the newest built job (or --job <id>); its clip is dropped first (DELETE is not offered, so a
`POST /jobs/{id}/build` rebuild is used) unless --keep. The render is real: headless Blender, a few minutes.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_animation.py [--job ID] [--keep] [--no-pause]
"""
import sys
import time
from pathlib import Path

from playwright.sync_api import APIRequestContext, Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
API = BASE + "/api/v1"
OUT = ROOT / "data" / "demo" / "animation"
RENDER_TIMEOUT_MS = 1_800_000

CSP_PROBE = """document.addEventListener('securitypolicyviolation',
  e => console.error(`CSP violation: ${e.violatedDirective} blocked ${e.blockedURI}`));"""


def step(msg: str) -> None:
    print(f"[animation demo] {msg}", flush=True)


def check(ok: bool, label: str) -> bool:
    step(f"  {'PASS' if ok else 'FAIL'}: {label}")
    return ok


def highlight(el: Locator) -> Locator:
    el.scroll_into_view_if_needed()
    el.evaluate("e => { e.style.outline = '3px solid #e63946'; e.style.outlineOffset = '2px'; }")
    return el


def find_job(req: APIRequestContext, job_id: str | None) -> tuple[str, str]:
    """(project id, job id) of the given job, or of the newest built job."""
    for project in req.get(f"{API}/projects").json():
        detail = req.get(f"{API}/projects/{project['id']}").json()
        for doc in detail.get("documents", []):
            for job in req.get(f"{API}/jobs?document_id={doc['id']}").json():
                if (job_id and job["id"] == job_id) or (not job_id and job["state"] == "built"):
                    return project["id"], job["id"]
    raise SystemExit("no built job found (drop a drawing first, or pass --job)")


def mp4_ok(path: Path) -> bool:
    head = path.read_bytes()[:12]
    return head[4:8] == b"ftyp" and path.stat().st_size > 100_000


def no_hscroll(page: Page) -> bool:
    return page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def main() -> int:
    pause = "--no-pause" not in sys.argv
    job_arg = sys.argv[sys.argv.index("--job") + 1] if "--job" in sys.argv else None
    OUT.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    results: list[bool] = []
    with sync_playwright() as pw:
        req = pw.request.new_context()
        project_id, job_id = find_job(req, job_arg)
        step(f"job {job_id} (project {project_id})")
        if "--keep" not in sys.argv:
            res = req.post(f"{API}/jobs/{job_id}/build", timeout=300_000)
            step(f"rebuild to drop an old clip -> {res.status} {res.json().get('state')}")
        step(f"animation status before: {req.get(f'{API}/jobs/{job_id}/animation').json()}")

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=400)
        context = browser.new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True)
        context.add_init_script(CSP_PROBE)
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(f"JS error: {exc}"))
        page.on("console", lambda m: errors.append(f"console {m.type}: {m.text}") if m.type == "error" else None)

        step("viewer: open, wait for the model")
        page.goto(f"{BASE}/viewer.html?id={project_id}&job={job_id}")
        expect(page.locator("#model-view[data-ready='true']")).to_be_attached(timeout=60_000)
        button = page.get_by_role("button", name="Download animation")
        expect(button).to_be_visible()
        results.append(check(True, "viewer shows 'Download animation' next to 'Download .glb'"))
        highlight(button)
        page.screenshot(path=str(OUT / "1_viewer_button.png"))

        step("viewer: click -> render runs, progress on the button, download when ready")
        started = time.time()
        labels: list[str] = []
        page.expose_function("noteLabel", lambda text: labels.append(text))
        page.evaluate("""() => {
          const b = [...document.querySelectorAll('button')].find(x => x.textContent === 'Download animation');
          new MutationObserver(() => window.noteLabel(b.textContent)).observe(b, { childList: true, characterData: true, subtree: true });
        }""")
        with page.expect_download(timeout=RENDER_TIMEOUT_MS) as dl:
            button.click()
            page.wait_for_timeout(8000)
            page.screenshot(path=str(OUT / "2_viewer_rendering.png"))
        clip = OUT / "viewer_clip.mp4"
        dl.value.save_as(clip)
        seconds = time.time() - started
        percents = [int(t.split()[1]) for t in labels if t.startswith("Rendering ")]
        step(f"labels seen: {labels[:3]} ... {labels[-3:]} ({len(labels)} changes), {seconds:.0f} s")
        results.append(check(dl.value.suggested_filename.endswith(".mp4"), f"download name {dl.value.suggested_filename}"))
        results.append(check(mp4_ok(clip), f"valid MP4, {clip.stat().st_size / 1e6:.2f} MB"))
        results.append(check(len(percents) >= 2 and percents == sorted(percents) and 0 < max(percents) < 100,
                             f"progress shown and rising: {percents[:1]} .. {percents[-1:]}"))
        expect(button).to_have_text("Download animation")
        page.screenshot(path=str(OUT / "3_viewer_done.png"))

        step("viewer: phone width")
        page.set_viewport_size({"width": 375, "height": 800})
        page.wait_for_timeout(800)
        results.append(check(no_hscroll(page), "375 px: no horizontal scroll"))
        page.screenshot(path=str(OUT / "4_viewer_phone.png"), full_page=True)
        page.set_viewport_size({"width": 1400, "height": 900})

        step("home: built job -> the kept clip downloads at once")
        page.goto(f"{BASE}/?job={job_id}&p={project_id}")
        home_button = page.get_by_role("button", name="Download animation")
        expect(home_button).to_be_visible(timeout=60_000)
        highlight(home_button)
        page.wait_for_timeout(1500)
        t0 = time.time()
        with page.expect_download(timeout=15_000) as dl2:
            home_button.click()
        dl2.value.save_as(OUT / "home_clip.mp4")
        results.append(check(time.time() - t0 < 10 and mp4_ok(OUT / "home_clip.mp4"), "home download instant + valid"))
        page.screenshot(path=str(OUT / "5_home.png"))

        results.append(check(not errors, f"0 console / CSP errors ({len(errors)})"))
        for e in errors:
            step(f"    {e}")
        step(f"RESULT: {sum(results)}/{len(results)} PASS; screens + clips in {OUT}")
        if pause:
            page.pause()
        browser.close()
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
