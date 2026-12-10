"""Full demo (visible Chrome): the whole app as one walk-through, ready to show.

1. Home: hover + drag-over glow on the drop box, sheet 01 dropped -> "lock-in" -> stages tick one by
   one -> the 3D reveal plays -> orbit (drag) -> Download .glb (toast) -> button ripples.
2. Review page (project.html) and full viewer in the same dark theme; light / dark switch (remembered
   over a reload) on the viewer.
3. Demo mode: `/?demo=sample01` replays the pre-built sheet 01 job (tools/seed_demo.py): no upload, $0.
4. Styled empty / error states: file refused before upload, upload refused by the server, API down
   (drop box locked, "Check again"), token budget used up, Blender missing, demo not set up.
5. Reduced motion (lock-in skips straight on), 375 px and 1920 px screenshots of every page.
Console errors and CSP violations are captured on every page; the error-state phase expects the
browser's own "Failed to load resource" lines for the refused requests and ignores only those.
LLM replies come from the cache (earlier runs of sheet 01): billed LLM calls of the new job are counted
from the dev DB and must be 0.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
and the demo seeded once:  cd backend && .venv/Scripts/python -m tools.seed_demo   (server stopped)
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_full.py [--no-pause]
"""
import base64
import json
import sqlite3
import sys
import uuid
from pathlib import Path

from playwright.sync_api import Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
API = BASE + "/api/v1"
SHEET_01 = ROOT / "pids" / "01_HP_Separator_Kenexis.png"
DB = ROOT / "data" / "app.db"
OUT = ROOT / "data" / "demo" / "S17"
RUN_TIMEOUT_MS = 600_000  # extract calls on a cache miss
PAGES = ("/", "/project.html", "/viewer.html")

CSP_PROBE = """document.addEventListener('securitypolicyviolation',
  e => console.error(`CSP violation: ${e.violatedDirective} blocked ${e.blockedURI}`));"""

# Counts the micro-interactions as they happen (ripple spans, lock-in class, toasts).
FX_PROBE = """window.__fx = { ripple: 0, locked: 0, toasts: [] };
new MutationObserver((muts) => {
  for (const m of muts) {
    for (const n of m.addedNodes) {
      if (!n.classList) continue;
      if (n.classList.contains('ripple')) window.__fx.ripple += 1;
      if (n.classList.contains('toast')) window.__fx.toasts.push(n.textContent);
    }
    if (m.type === 'attributes' && m.target.classList && m.target.classList.contains('is-locked')) window.__fx.locked += 1;
  }
}).observe(document, { subtree: true, childList: true, attributes: true, attributeFilter: ['class'] });"""

MAKE_DROP = """([b64, name, type]) => {
  const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  const dt = new DataTransfer();
  dt.items.add(new File([bytes], name, { type }));
  return dt;
}"""

STATE = "() => window.pidReveal ? window.pidReveal.state : null"
FX = "() => window.__fx"


def step(msg: str) -> None:
    print(f"[S17 demo] {msg}", flush=True)


def highlight(el: Locator) -> Locator:
    el.scroll_into_view_if_needed()
    el.evaluate("e => { e.style.outline = '3px solid #e63946'; e.style.outlineOffset = '2px'; }")
    return el


def unhighlight(el: Locator) -> None:
    el.evaluate("e => { e.style.outline = ''; e.style.outlineOffset = ''; }")


def check(ok: bool, label: str) -> bool:
    step(f"  {'PASS' if ok else 'FAIL'}: {label}")
    return ok


def no_hscroll(page: Page) -> bool:
    return page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def job_of(page: Page) -> tuple[str, str]:
    q = page.evaluate("() => Object.fromEntries(new URLSearchParams(location.search))")
    return q.get("job", ""), q.get("p", "")


def drop_file(page: Page, content: bytes, name: str, mime: str) -> None:
    box = highlight(page.locator("#dropzone"))
    dt = page.evaluate_handle(MAKE_DROP, [base64.b64encode(content).decode(), name, mime])
    box.dispatch_event("dragenter", {"dataTransfer": dt})
    box.dispatch_event("dragover", {"dataTransfer": dt})
    page.wait_for_timeout(400)
    box.dispatch_event("drop", {"dataTransfer": dt})


def wait_state(page: Page, state: str, timeout: int = RUN_TIMEOUT_MS) -> None:
    page.wait_for_function(f"() => window.pidReveal && window.pidReveal.state === '{state}'", timeout=timeout)


def billed_calls(job_id: str) -> int:
    """LLM calls billed to this job (a cache hit adds no row). Read-only look at the dev DB."""
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as db:
        return db.execute("select count(*) from llm_calls where job_id = ?", (uuid.UUID(job_id).hex,)).fetchone()[0]


def body_bg(page: Page) -> str:
    return page.evaluate("() => getComputedStyle(document.body).backgroundColor")


def fake_job(job_id: str, doc_id: str, error: str, step_name: str) -> str:
    return json.dumps({
        "id": job_id, "document_id": doc_id, "state": "failed", "run_status": "idle", "step": step_name,
        "progress": 80, "message": None, "error": error, "error_id": "demo0000", "next_step": step_name,
        "rerun_steps": [], "created_at": "2026-11-23T00:00:00Z", "updated_at": "2026-11-23T00:00:00Z",
    })


def serve_json(body: str, status: int = 200):
    """Route handler that answers with a fixed JSON body (Playwright passes route + request)."""
    return lambda route, _request: route.fulfill(status=status, content_type="application/json", body=body)


def main() -> int:
    pause = "--no-pause" not in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    results: list[bool] = []
    errors: list[str] = []
    expected_errors: list[str] = []
    phase = {"name": "main"}

    def on_console(msg) -> None:
        if msg.type != "error":
            return
        line = f"[{phase['name']}] {msg.text}"
        # Deliberately refused requests show up as the browser's own resource errors.
        if phase["name"] == "errors" and msg.text.startswith("Failed to load resource"):
            expected_errors.append(line)
        else:
            errors.append(line)

    with sync_playwright() as pw:
        req = pw.request.new_context()
        if req.get(f"{API}/health").status != 200:
            raise SystemExit("server not running on :8000")
        demo = req.get(f"{API}/demo/sample01")
        if demo.status != 200:
            raise SystemExit("demo not seeded: run `python -m tools.seed_demo` with the server stopped")
        for path in PAGES:
            csp = req.get(BASE + path).headers["content-security-policy"]
            scripts = "script-src 'self'" in csp or ("default-src 'self'" in csp and "script-src" not in csp)
            results.append(check(scripts and "unsafe-inline" not in csp, f"{path}: strict CSP (scripts 'self' only)"))

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)

        def new_context(**kw):
            ctx = browser.new_context(**kw)
            ctx.add_init_script(CSP_PROBE)
            ctx.add_init_script(FX_PROBE)
            ctx.on("console", on_console)
            ctx.on("weberror", lambda e: errors.append(f"[{phase['name']}] page error: {e.error}"))
            return ctx

        context = new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True)
        page = context.new_page()

        # 1. Drop sheet 01 -> stages -> reveal -> orbit -> download.
        step("1. home: hover + drag-over glow, then drop sheet 01")
        page.goto(BASE + "/")
        page.wait_for_timeout(1200)
        dz = page.locator("#dropzone")
        dz.hover()
        page.wait_for_timeout(500)
        scale = dz.evaluate("e => new DOMMatrix(getComputedStyle(e).transform).a")
        results.append(check(scale > 1.0, f"hover lifts the drop box (scale {scale:.3f})"))
        dt = page.evaluate_handle(MAKE_DROP, [base64.b64encode(SHEET_01.read_bytes()).decode(), SHEET_01.name, "image/png"])
        dz.dispatch_event("dragenter", {"dataTransfer": dt})
        dz.dispatch_event("dragover", {"dataTransfer": dt})
        page.wait_for_timeout(500)
        results.append(check("is-over" in (dz.get_attribute("class") or ""), "drag-over glow on"))
        page.screenshot(path=OUT / "01_drag_over.png")
        dz.dispatch_event("drop", {"dataTransfer": dt})
        page.wait_for_function("() => new URLSearchParams(location.search).get('auto') === '1'", timeout=60_000)
        job_id, project_id = job_of(page)
        results.append(check(page.evaluate(FX)["locked"] > 0, "file accepted: lock-in played"))
        step(f"   job {job_id[:8]}: stages running…")
        page.wait_for_timeout(1500)
        page.locator("#proc").screenshot(path=OUT / "02_stages.png")
        wait_state(page, "playing")
        step("   reveal playing")
        page.locator(".reveal-view").scroll_into_view_if_needed()
        page.wait_for_timeout(2500)
        page.screenshot(path=OUT / "03_reveal_mid.png")
        wait_state(page, "done", 30_000)
        rail = page.locator(".rail-step").evaluate_all("els => els.map(e => e.dataset.state)")
        results.append(check(rail == ["done"] * 6, f"all 6 stages ticked ({rail})"))
        results.append(check(billed_calls(job_id) == 0, "0 billed LLM calls for this job (cache hits, $0)"))

        step("   orbit: drag on the model")
        before = page.evaluate("() => window.pidReveal.screenPoint('V-101') || window.pidReveal.screenPoint('V-101A')")
        box = page.locator(".reveal-view").bounding_box()
        cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        page.mouse.move(cx, cy)
        page.mouse.down()
        for i in range(1, 11):
            page.mouse.move(cx + i * 18, cy + i * 4)
        page.mouse.up()
        page.wait_for_timeout(600)
        after = page.evaluate("() => window.pidReveal.screenPoint('V-101') || window.pidReveal.screenPoint('V-101A')")
        moved = before and after and abs(after["x"] - before["x"]) + abs(after["y"] - before["y"]) > 20
        results.append(check(bool(moved), f"orbit moved the view (V-101 {before} -> {after})"))
        page.screenshot(path=OUT / "04_orbit.png")

        step("   Download .glb")
        dl = highlight(page.get_by_role("link", name="Download .glb"))
        with page.expect_download() as got:
            dl.click()
        name = got.value.suggested_filename
        results.append(check(name.endswith(".glb"), f"download saves {name}"))
        page.wait_for_timeout(400)
        toasts = page.evaluate(FX)["toasts"]
        results.append(check(any("Download started" in t for t in toasts), "download toast shown"))
        page.screenshot(path=OUT / "05_download_toast.png")
        highlight(page.get_by_role("button", name="Replay")).click()
        page.wait_for_timeout(300)
        results.append(check(page.evaluate(FX)["ripple"] > 0, "button ripple on click"))
        wait_state(page, "done", 30_000)

        # 2. Review page + viewer in the same theme; light / dark switch.
        step("2. review page + full viewer: same dark theme")
        home_bg = body_bg(page)
        page.get_by_role("link", name="Review graph").click()
        expect(page).to_have_url(f"{BASE}/project.html?id={project_id}&job={job_id}")
        page.wait_for_timeout(2500)
        results.append(check(body_bg(page) == home_bg, f"review page background = home ({body_bg(page)})"))
        page.screenshot(path=OUT / "06_review_dark.png")
        page.goto(f"{BASE}/viewer.html?id={project_id}&job={job_id}")
        page.wait_for_function("() => document.getElementById('model-view').dataset.ready === 'true'", timeout=30_000)
        page.wait_for_timeout(1500)
        results.append(check(body_bg(page) == home_bg, "viewer background = home"))
        results.append(check(page.locator(".label3d").count() > 0, "viewer: model + labels loaded"))
        page.screenshot(path=OUT / "07_viewer_dark.png")
        step("   light theme on, reload, then back to dark")
        highlight(page.locator("#theme-toggle")).click()
        page.wait_for_timeout(600)
        light = page.evaluate("() => document.documentElement.dataset.theme")
        page.screenshot(path=OUT / "08_viewer_light.png")
        page.reload()
        page.wait_for_function("() => document.getElementById('model-view').dataset.ready === 'true'", timeout=30_000)
        kept = page.evaluate("() => document.documentElement.dataset.theme")
        results.append(check(light == "light" and kept == "light", "light theme on, kept after reload"))
        page.goto(f"{BASE}/project.html?id={project_id}&job={job_id}")
        page.wait_for_timeout(2000)
        page.screenshot(path=OUT / "09_review_light.png")
        page.locator("#theme-toggle").click()
        page.wait_for_timeout(400)
        results.append(check(page.evaluate("() => document.documentElement.dataset.theme") is None, "back to dark"))
        context.close()

        # 3. Demo mode.
        step("3. demo mode: /?demo=sample01")
        phase["name"] = "demo"
        dctx = new_context(viewport={"width": 1400, "height": 900})
        dp = dctx.new_page()
        dp.goto(BASE + "/?demo=sample01")
        wait_state(dp, "playing", 60_000)
        title = dp.locator("#proc-title").inner_text()
        toasts = dp.evaluate(FX)["toasts"]
        results.append(check(title.startswith("Demo:") and any("Demo mode" in t for t in toasts),
                             f"demo title + toast ({title})"))
        dp.locator(".reveal-view").scroll_into_view_if_needed()
        dp.wait_for_timeout(2500)
        dp.screenshot(path=OUT / "10_demo_mode.png")
        wait_state(dp, "done", 30_000)
        results.append(check(dp.locator(".rail-step[data-state='done']").count() == 6, "demo: all stages done"))
        dctx.close()

        # 4. Styled error / empty states.
        step("4. error states")
        phase["name"] = "errors"
        ectx = new_context(viewport={"width": 1400, "height": 900})
        ep = ectx.new_page()
        ep.goto(BASE + "/")
        ep.wait_for_timeout(800)
        step("   a .txt file: refused before upload")
        drop_file(ep, b"hello", "notes.txt", "text/plain")
        ep.wait_for_timeout(500)
        msg = ep.locator("#drop-msg").inner_text()
        results.append(check("Unsupported file type" in msg, f"refused before upload: {msg}"))
        ep.screenshot(path=OUT / "11_refused_client.png")

        step("   a fake .png: refused by the server")
        drop_file(ep, b"not really a png at all", "fake.png", "image/png")
        notice = ep.locator("#proc-notice .notice")
        expect(notice).to_be_visible(timeout=10_000)
        results.append(check("Upload refused" in notice.inner_text()
                             and ep.get_by_role("button", name="Try another file").is_visible(),
                             "upload refused: notice + Try another file"))
        ep.screenshot(path=OUT / "12_refused_server.png")
        highlight(ep.get_by_role("button", name="Try another file")).click()
        ep.wait_for_timeout(600)
        results.append(check(ep.locator("#drop-panel").is_visible(), "Try another file -> drop box again"))

        step("   API down: health blocked")
        ep.route("**/api/v1/health", lambda route: route.abort())
        ep.reload()
        ep.wait_for_timeout(1200)
        locked = "is-disabled" in (ep.locator("#dropzone").get_attribute("class") or "")
        results.append(check(locked and "Server unreachable" in ep.locator("#drop-notice").inner_text(),
                             "API down: drop box locked + notice"))
        ep.screenshot(path=OUT / "13_api_down.png")
        ep.unroute("**/api/v1/health")
        highlight(ep.get_by_role("button", name="Check again")).click()
        ep.wait_for_timeout(1000)
        results.append(check(ep.locator("#drop-notice").is_hidden()
                             and "is-disabled" not in (ep.locator("#dropzone").get_attribute("class") or ""),
                             "Check again: drop box back"))

        demo_ids = demo.json()
        project = req.get(f"{API}/projects/{demo_ids['project_id']}").json()
        doc_id = project["documents"][0]["id"]
        for error, step_name, title, shot in (
            ("Extraction stopped: job token budget used up.", "extract", "Token budget used up", "14_budget.png"),
            ("3D builder not available.", "build", "Blender is not set up", "15_blender_missing.png"),
        ):
            step(f"   failed job: {error}")
            fake_id = str(uuid.uuid4())
            body = fake_job(fake_id, doc_id, error, step_name)
            ep.route(f"**/api/v1/jobs/{fake_id}", serve_json(body))
            ep.goto(f"{BASE}/?job={fake_id}&p={demo_ids['project_id']}")
            notice = ep.locator("#proc-notice .notice")
            expect(notice).to_be_visible(timeout=10_000)
            results.append(check(title in notice.inner_text() and ep.get_by_role("button", name="Retry").is_visible(),
                                 f"{title}: hint + Retry"))
            ep.screenshot(path=OUT / shot)

        step("   demo not set up")
        ep.route("**/api/v1/demo/sample01",
                 serve_json(json.dumps({"detail": "Demo not set up. Run: python -m tools.seed_demo"}), 404))
        ep.goto(BASE + "/?demo=sample01")
        notice = ep.locator("#drop-notice .notice")
        expect(notice).to_be_visible(timeout=10_000)
        results.append(check("Demo not available" in notice.inner_text(), "demo not set up: notice"))
        ep.screenshot(path=OUT / "16_demo_missing.png")
        ectx.close()

        # 5. Reduced motion + widths.
        step("5. reduced motion + 375 / 1920 px")
        phase["name"] = "widths"
        rctx = new_context(viewport={"width": 1400, "height": 900}, reduced_motion="reduce")
        rp = rctx.new_page()
        rp.goto(BASE + "/")
        rp.wait_for_timeout(800)
        rp.locator(".drop-browse").dispatch_event("pointerdown", {"button": 0})
        rp.wait_for_timeout(300)
        results.append(check(rp.evaluate(FX)["ripple"] == 0, "reduced motion: no ripple"))
        rp.screenshot(path=OUT / "17_reduced_motion.png")
        rctx.close()
        urls = {"/": "home", f"/project.html?id={project_id}&job={job_id}": "review",
                f"/viewer.html?id={project_id}&job={job_id}": "viewer"}
        for width, height in ((375, 812), (1920, 1080)):
            wctx = new_context(viewport={"width": width, "height": height})
            wp = wctx.new_page()
            for path, label in urls.items():
                wp.goto(BASE + path)
                wp.wait_for_timeout(2500)
                results.append(check(no_hscroll(wp), f"{label} at {width} px: no horizontal scroll"))
                wp.screenshot(path=OUT / f"w{width}_{label}.png", full_page=True)
            wctx.close()

        for e in expected_errors:
            step(f"   expected: {e}")
        for e in errors:
            step(f"   console: {e}")
        results.append(check(not errors, f"0 console / CSP errors ({len(errors)}; {len(expected_errors)} expected resource errors in phase 4)"))

        passed = sum(results)
        step(f"RESULT: {passed}/{len(results)} PASS — screenshots in {OUT}")
        if pause:
            final = new_context(viewport={"width": 1400, "height": 900})
            pf = final.new_page()
            pf.goto(BASE + "/?demo=sample01")
            step("window stays open — close the Playwright Inspector (Resume) when done")
            pf.pause()
        browser.close()
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
