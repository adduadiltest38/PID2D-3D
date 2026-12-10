"""Demo (visible Chrome): drop-and-go home page.

1. `/`: hero video plays at the top, drop box below.
2. Sheet 01 is dropped on the box (real drag events with a DataTransfer) -> the processing panel
   shows the page, a scan line, symbol boxes popping in, counters and issue badges -> built,
   with no click after the drop. The page is reloaded mid-run and resumes from its URL.
3. Blocking-error fixture: a job taken to review over the API, then a self-loop edge saved into its
   graph (a blocking error) -> opened on the home page with auto=1 -> "Needs review" + review link.
4. Light theme, 375 px phone width, prefers-reduced-motion (poster only, no motion).
5. Advanced page still lists projects, opens jobs, review panel and viewer.
Console errors and CSP violations are captured on every page; the only expected one is the
browser's own log line for the refused approve (HTTP 409) in step 3.
LLM replies come from the cache (earlier runs of sheet 01), so the demo costs ~$0.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_s15.py [--no-pause]
"""
import base64
import sys
import time
from pathlib import Path

from playwright.sync_api import Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
API = BASE + "/api/v1"
SAMPLE = ROOT / "pids" / "01_HP_Separator_Kenexis.png"
OUT = ROOT / "data" / "demo" / "S15"
RUN_TIMEOUT_MS = 600_000  # 13 extract calls on a cache miss

CSP_PROBE = """document.addEventListener('securitypolicyviolation',
  e => console.error(`CSP violation: ${e.violatedDirective} blocked ${e.blockedURI}`));"""

MAKE_DROP = """([b64, name]) => {
  const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  const dt = new DataTransfer();
  dt.items.add(new File([bytes], name, { type: 'image/png' }));
  return dt;
}"""

VIDEO_STATE = """() => { const v = document.getElementById('hero-video');
  return { paused: v.paused, t: v.currentTime, src: v.currentSrc, ready: v.readyState }; }"""


def step(msg: str) -> None:
    print(f"[S15 demo] {msg}", flush=True)


def highlight(el: Locator) -> Locator:
    el.scroll_into_view_if_needed()
    el.evaluate("e => { e.style.outline = '3px solid #e63946'; e.style.outlineOffset = '2px'; }")
    return el


def check(ok: bool, label: str) -> bool:
    step(f"  {'PASS' if ok else 'FAIL'}: {label}")
    return ok


def no_hscroll(page: Page) -> bool:
    return page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def job_of(page: Page) -> tuple[str, str]:
    q = page.evaluate("() => Object.fromEntries(new URLSearchParams(location.search))")
    return q.get("job", ""), q.get("p", "")


def counts(page: Page) -> list[int]:
    return [int(t) for t in page.locator(".count-n").all_inner_texts()]


def blocked_fixture(req) -> tuple[str, str]:
    """A job at review whose saved graph has a self-loop edge (blocking error), built over the API."""
    pid = req.post(f"{API}/projects", data={"name": f"S15 blocked {time.strftime('%H:%M:%S')}"}).json()["id"]
    doc = req.post(
        f"{API}/projects/{pid}/documents",
        multipart={"file": {"name": SAMPLE.name, "mimeType": "image/png", "buffer": SAMPLE.read_bytes()}},
    ).json()
    jid = req.post(f"{API}/jobs", data={"document_id": doc["id"]}).json()["id"]
    req.post(f"{API}/jobs/{jid}/run")
    deadline = time.monotonic() + RUN_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        job = req.get(f"{API}/jobs/{jid}").json()
        if job["state"] == "review" and job["run_status"] == "idle":
            break
        if job["state"] == "failed":
            raise SystemExit(f"fixture job failed: {job['error']}")
        time.sleep(1)
    else:
        raise SystemExit("fixture job never reached review")
    graph = req.get(f"{API}/jobs/{jid}/graph").json()
    eq = next(n for n in graph["nodes"] if n["kind"] == "equipment")
    graph["edges"].append({"id": "demo_self_loop", "from": eq["id"], "to": eq["id"]})
    report = req.put(f"{API}/jobs/{jid}/graph", data=graph).json()
    errors = [i for i in report["issues"] if i["severity"] == "error"]
    step(f"setup: fixture job {jid[:8]} at review, {len(errors)} blocking issue(s) after the self-loop edit")
    return jid, pid


def main() -> int:
    pause = "--no-pause" not in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    results: list[bool] = []
    errors: list[str] = []
    expected_409: list[str] = []
    phase = {"name": "main"}

    def on_console(msg) -> None:
        if msg.type != "error":
            return
        if phase["name"] == "blocked" and "status of 409" in msg.text:
            expected_409.append(msg.text)
        else:
            errors.append(f"[{phase['name']}] {msg.text}")

    with sync_playwright() as pw:
        req = pw.request.new_context()
        if req.get(f"{API}/health").status != 200:
            raise SystemExit("server not running on :8000")

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)

        def new_context(**kw):
            ctx = browser.new_context(**kw)
            ctx.add_init_script(CSP_PROBE)
            ctx.on("console", on_console)
            ctx.on("weberror", lambda e: errors.append(f"[{phase['name']}] page error: {e.error}"))
            return ctx

        context = new_context(viewport={"width": 1400, "height": 900})
        page = context.new_page()

        # 1. Video on top, drop box below.
        step("1. open / : hero video + drop box")
        page.goto(BASE + "/")
        highlight(page.locator("#hero-video"))
        page.wait_for_timeout(2500)
        v1 = page.evaluate(VIDEO_STATE)
        page.wait_for_timeout(1500)
        v2 = page.evaluate(VIDEO_STATE)
        step(f"   video {v2['src'].rsplit('/', 1)[-1]} t={v1['t']:.2f}->{v2['t']:.2f} paused={v2['paused']}")
        results.append(check(not v2["paused"] and v2["t"] != v1["t"], "hero video plays (time advances)"))
        hero_box = page.locator(".hero").bounding_box()
        drop_box = page.locator("#dropzone").bounding_box()
        results.append(check(hero_box["y"] < drop_box["y"], "video above the drop box"))
        page.screenshot(path=OUT / "01_home.png")

        # 2. Drop sheet 01.
        step(f"2. drop {SAMPLE.name} on the drop box (drag events)")
        drop = highlight(page.locator("#dropzone"))
        dt = page.evaluate_handle(MAKE_DROP, [base64.b64encode(SAMPLE.read_bytes()).decode(), SAMPLE.name])
        drop.dispatch_event("dragenter", {"dataTransfer": dt})
        drop.dispatch_event("dragover", {"dataTransfer": dt})
        results.append(check("is-over" in (drop.get_attribute("class") or ""), "drop box glows on drag-over"))
        page.screenshot(path=OUT / "02_drag_over.png")
        drop.dispatch_event("drop", {"dataTransfer": dt})

        expect(page.locator("#proc")).to_be_visible()
        page.wait_for_function("() => new URLSearchParams(location.search).get('auto') === '1'", timeout=60_000)
        job_id, project_id = job_of(page)
        step(f"   URL now {page.url.replace(BASE, '')}")
        results.append(check(bool(job_id and project_id), "URL carries job + project + auto=1"))

        # Reload mid-run, right after the drop (a cached run is quick).
        state_at_reload = req.get(f"{API}/jobs/{job_id}").json()["state"]
        step(f"   reload mid-run (job state {state_at_reload})")
        results.append(check(state_at_reload != "built", "reload happens before the job is built"))
        page.reload()
        expect(page.locator("#proc")).to_be_visible()
        results.append(check(job_of(page) == (job_id, project_id), "reload keeps the same job (resumes)"))

        step("   waiting for the page image + scan line…")
        page.wait_for_function(
            "() => { const i = document.querySelector('.xview-img'); return i && i.naturalWidth > 0; }",
            timeout=RUN_TIMEOUT_MS,
        )
        page.wait_for_timeout(1200)
        results.append(check(page.locator(".xview-scan").is_visible(), "scan line sweeps the page"))
        page.screenshot(path=OUT / "03_page_scan.png")

        step("   waiting for symbol boxes…")
        page.wait_for_function("() => document.querySelectorAll('.xbox').length > 0", timeout=RUN_TIMEOUT_MS)
        page.wait_for_timeout(2500)
        n_boxes = page.locator(".xbox").count()
        c = counts(page)
        step(f"   {n_boxes} boxes on page 1; counters {c} ({page.locator('.counts').inner_text()})")
        results.append(check(n_boxes > 0 and sum(c) > 0, "symbol boxes + counters shown"))
        page.screenshot(path=OUT / "04_symbols.png")

        step("   waiting for built (no clicks)…")
        rail_seen: list[str] = []
        deadline = time.monotonic() + RUN_TIMEOUT_MS / 1000
        open_btn = page.get_by_role("link", name="Open full viewer")
        while time.monotonic() < deadline and not open_btn.is_visible():
            text = page.locator("#proc-status").inner_text().strip()
            if not rail_seen or rail_seen[-1] != text:
                rail_seen.append(text)
                step(f"     status: {text}")
            page.wait_for_timeout(500)
        results.append(check(open_btn.is_visible(), "Open full viewer shown without any click after the drop"))
        job = req.get(f"{API}/jobs/{job_id}").json()
        results.append(check(job["state"] == "built", f"job state = {job['state']}"))
        rail = page.locator(".rail-step").evaluate_all("els => els.map(e => e.dataset.state)")
        results.append(check(rail == ["done"] * 6, f"all 6 stages ticked ({rail})"))
        c_final = counts(page)
        badges = page.locator(".xbadge").count()
        step(f"   issue badges on page 1: {badges}; caption: {page.locator('.xview-caption').inner_text()}")
        highlight(open_btn)
        page.screenshot(path=OUT / "05_built.png", full_page=True)
        expect(open_btn).to_have_attribute("href", f"viewer.html?id={project_id}&job={job_id}")

        # Light theme on the finished screen.
        step("   light theme")
        page.evaluate("() => { document.documentElement.dataset.theme = 'light'; }")
        page.wait_for_timeout(800)
        page.screenshot(path=OUT / "06_built_light.png", full_page=True)
        page.evaluate("() => { delete document.documentElement.dataset.theme; }")

        # 3. Blocking-error fixture.
        step("3. blocking-error fixture (API) -> home with auto=1")
        fx_job, fx_project = blocked_fixture(req)
        phase["name"] = "blocked"
        page.goto(f"{BASE}/?job={fx_job}&p={fx_project}&auto=1")
        status = page.locator("#proc-status")
        expect(status).to_contain_text("Needs review", timeout=30_000)
        review = page.get_by_role("link", name="Open review")
        highlight(review)
        step(f"   status: {status.inner_text()}")
        results.append(check(review.get_attribute("href") == f"project.html?id={fx_project}&job={fx_job}",
                             "Needs review links to the review page"))
        blocked_rail = page.locator(".rail-step").evaluate_all("els => els.map(e => e.dataset.state)")
        results.append(check(blocked_rail[3] == "blocked", f"Check stage marked blocked ({blocked_rail})"))
        fx_state = req.get(f"{API}/jobs/{fx_job}").json()["state"]
        results.append(check(fx_state == "review", f"fixture job still in review ({fx_state})"))
        page.wait_for_function("() => document.querySelectorAll('.xbox').length > 0", timeout=30_000)
        page.wait_for_timeout(3000)
        page.screenshot(path=OUT / "07_needs_review.png", full_page=True)
        review.click()
        expect(page.locator("#review")).to_be_visible(timeout=15_000)
        results.append(check(True, "review page opens with the graph review panel"))
        page.screenshot(path=OUT / "08_review_page.png")
        phase["name"] = "main"

        # 4a. Phone width.
        step("4. phone width 375 px")
        phone = new_context(viewport={"width": 375, "height": 812})
        p2 = phone.new_page()
        p2.goto(BASE + "/")
        p2.wait_for_timeout(1500)
        results.append(check(no_hscroll(p2), "375 px home: no horizontal scroll"))
        p2.screenshot(path=OUT / "09_phone_home.png", full_page=True)
        p2.goto(f"{BASE}/?job={job_id}&p={project_id}&auto=1")
        expect(p2.get_by_role("link", name="Open full viewer")).to_be_visible(timeout=30_000)
        p2.wait_for_timeout(2500)
        results.append(check(no_hscroll(p2), "375 px finished run: no horizontal scroll"))
        p2.screenshot(path=OUT / "10_phone_built.png", full_page=True)
        phone.close()

        # 4b. Reduced motion.
        step("   prefers-reduced-motion: reduce")
        calm = new_context(viewport={"width": 1400, "height": 900}, reduced_motion="reduce")
        p3 = calm.new_page()
        p3.goto(BASE + "/")
        p3.wait_for_timeout(2500)
        v = p3.evaluate(VIDEO_STATE)
        results.append(check(v["paused"] and v["t"] == 0, f"reduced motion: video stays on the poster ({v})"))
        p3.goto(f"{BASE}/?job={job_id}&p={project_id}&auto=1")
        expect(p3.get_by_role("link", name="Open full viewer")).to_be_visible(timeout=30_000)
        p3.wait_for_function("() => document.querySelectorAll('.xbox').length > 0", timeout=30_000)
        opacity = p3.locator(".xbox").first.evaluate("e => getComputedStyle(e).opacity")
        results.append(check(opacity == "1" and counts(p3) == c_final, f"reduced motion: boxes + counters at end state at once "
                             f"(opacity {opacity}, counters {counts(p3)})"))
        results.append(check(p3.locator(".xview-scan").is_hidden(), "reduced motion: no scan line"))
        p3.screenshot(path=OUT / "11_reduced_motion.png", full_page=True)
        calm.close()

        # 5. Advanced page still works.
        step("5. Advanced page")
        page.goto(BASE + "/")
        highlight(page.get_by_role("link", name="Advanced")).click()
        expect(page).to_have_url(f"{BASE}/advanced.html")
        project_link = page.locator(f'#project-list a[href="project.html?id={project_id}"]')
        expect(project_link).to_be_visible(timeout=15_000)
        results.append(check(page.locator("#project-list li").count() > 0, "Advanced lists projects"))
        page.screenshot(path=OUT / "12_advanced.png")
        highlight(project_link).click()
        row = page.locator(f'tr[data-job-id="{job_id}"]')
        expect(row).to_be_visible(timeout=15_000)
        results.append(check("built" in row.locator(".badge").inner_text().lower(), "project page shows the built job"))
        highlight(row.locator(".review-link")).click()
        expect(page.locator("#review")).to_be_visible(timeout=15_000)
        results.append(check(True, "review panel opens from Advanced"))
        page.screenshot(path=OUT / "13_advanced_review.png")
        highlight(page.locator(f'tr[data-job-id="{job_id}"] .model-link')).click()
        page.wait_for_function("() => document.querySelector('canvas') !== null", timeout=30_000)
        page.wait_for_timeout(3000)
        results.append(check(page.locator("canvas").count() > 0, "viewer opens the 3D model"))
        page.screenshot(path=OUT / "14_viewer.png")
        highlight(page.locator(".back")).click()
        page.locator(".back").click()
        expect(page).to_have_url(f"{BASE}/advanced.html")
        results.append(check(True, "back links lead to the Advanced project list"))

        step(f"expected browser log for the refused approve: {len(expected_409)} line(s)")
        for e in errors:
            step(f"   console: {e}")
        results.append(check(not errors, f"0 console / CSP errors ({len(errors)})"))

        passed = sum(results)
        step(f"RESULT: {passed}/{len(results)} PASS — screenshots in {OUT}")
        if pause:
            step("window stays open — close the Playwright Inspector (Resume) when done")
            page.pause()
        browser.close()
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
