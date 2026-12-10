"""Demo (visible Chrome): live 3D reveal of the user's own drawing on the home page.

1. Sheet 01 dropped on the home page -> runs to built by itself -> the processing panel swaps the
   2D view for the 3D reveal: paper tilts in, symbols glow, objects fly to their places, pipes grow,
   the paper dims to a grid, the camera settles. Screenshots along the way.
2. Every object ends exactly at its glb position (and every scene item at its scene.json spot);
   V-101 clicked -> info panel shows 1.52 m / 5.64 m.
3. Replay measures the frame rate (requestAnimationFrame count over the whole reveal); Skip jumps to
   the final state at once.
4. Controls bar: Download .glb, Review graph links; Open full viewer -> viewer page works as before.
5. Drop another -> reveal disposed (no canvas), hero video plays again.
6. Sheet 06 in a recorded context (screen recording .webm in data/demo/S16).
7. Reload of a built job with prefers-reduced-motion -> final state at once, no tween; 375 px width.
Console errors and CSP violations are captured on every page.
LLM replies come from the cache (earlier runs of sheets 01 and 06), so the demo costs ~$0.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_s16.py [--no-pause]
"""
import base64
import sys
from pathlib import Path

from playwright.sync_api import Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
API = BASE + "/api/v1"
SHEET_01 = ROOT / "pids" / "01_HP_Separator_Kenexis.png"
SHEET_06 = ROOT / "pids" / "06_Wellhead_Line_Heater_Kimray.png"
OUT = ROOT / "data" / "demo" / "S16"
RUN_TIMEOUT_MS = 600_000  # extract calls on a cache miss
MIN_FPS = 30

CSP_PROBE = """document.addEventListener('securitypolicyviolation',
  e => console.error(`CSP violation: ${e.violatedDirective} blocked ${e.blockedURI}`));"""

MAKE_DROP = """([b64, name]) => {
  const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  const dt = new DataTransfer();
  dt.items.add(new File([bytes], name, { type: 'image/png' }));
  return dt;
}"""

VIDEO_STATE = """() => { const v = document.getElementById('hero-video');
  return { paused: v.paused, t: v.currentTime }; }"""

# Frames drawn from now until the reveal is done: { fps, frames, seconds, worst_ms }.
MEASURE_FPS = """() => new Promise((resolve) => {
  let frames = 0, last = performance.now(), worst = 0;
  const t0 = last;
  function tick(now) {
    frames += 1; worst = Math.max(worst, now - last); last = now;
    if (window.pidReveal && window.pidReveal.state === 'done') {
      const seconds = (now - t0) / 1000;
      resolve({ fps: frames / seconds, frames, seconds, worst_ms: worst });
    } else requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
})"""

STATE = "() => window.pidReveal ? window.pidReveal.state : null"


def step(msg: str) -> None:
    print(f"[S16 demo] {msg}", flush=True)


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


def drop(page: Page, sample: Path) -> tuple[str, str]:
    box = highlight(page.locator("#dropzone"))
    dt = page.evaluate_handle(MAKE_DROP, [base64.b64encode(sample.read_bytes()).decode(), sample.name])
    box.dispatch_event("dragenter", {"dataTransfer": dt})
    box.dispatch_event("dragover", {"dataTransfer": dt})
    box.dispatch_event("drop", {"dataTransfer": dt})
    page.wait_for_function("() => new URLSearchParams(location.search).get('auto') === '1'", timeout=60_000)
    return job_of(page)


def wait_state(page: Page, state: str, timeout: int = RUN_TIMEOUT_MS) -> None:
    page.wait_for_function(f"() => window.pidReveal && window.pidReveal.state === '{state}'", timeout=timeout)


def check_positions(results: list[bool], page: Page, label: str) -> dict:
    c = page.evaluate("() => window.pidReveal.check()")
    step(f"   {label}: {c}")
    results.append(check(c["glb"] < 1e-6 and c["scene"] < 1e-3 and c["clipped"] == 0,
                         f"{label}: all {c['objects']} objects at their glb position "
                         f"(max {c['glb']:.1e} m; scene.json max {c['scene']:.1e} m), no pipe left clipped"))
    return c


def click_tag(page: Page, *tags: str) -> str | None:
    for tag in tags:
        pt = page.evaluate("(t) => window.pidReveal.screenPoint(t)", tag)
        if pt:
            page.mouse.click(pt["x"], pt["y"])
            return tag
    return None


def main() -> int:
    pause = "--no-pause" not in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    results: list[bool] = []
    errors: list[str] = []
    phase = {"name": "main"}

    def on_console(msg) -> None:
        if msg.type == "error":
            errors.append(f"[{phase['name']}] {msg.text}")

    with sync_playwright() as pw:
        req = pw.request.new_context()
        if req.get(f"{API}/health").status != 200:
            raise SystemExit("server not running on :8000")
        csp = req.get(BASE + "/").headers["content-security-policy"]
        results.append(check("'sha256-" in csp and "unsafe-inline" not in csp, f"/ served with importmap CSP ({csp[:60]}…)"))

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)

        def new_context(**kw):
            ctx = browser.new_context(**kw)
            ctx.add_init_script(CSP_PROBE)
            ctx.on("console", on_console)
            ctx.on("weberror", lambda e: errors.append(f"[{phase['name']}] page error: {e.error}"))
            return ctx

        context = new_context(viewport={"width": 1400, "height": 900})
        page = context.new_page()
        three_requests: list[str] = []
        page.on("request", lambda r: three_requests.append(r.url) if "/vendor/three/" in r.url else None)

        # 1. Drop sheet 01 and watch it run to the reveal.
        step(f"1. open / and drop {SHEET_01.name}")
        page.goto(BASE + "/")
        page.wait_for_timeout(1500)
        results.append(check(not three_requests, "plain home visit loads no three.js"))
        job_id, project_id = drop(page, SHEET_01)
        step(f"   job {job_id[:8]}: waiting for built + reveal…")
        wait_state(page, "playing")
        step("   reveal playing")
        results.append(check(bool(three_requests), f"three.js loaded for the reveal ({len(three_requests)} files)"))
        results.append(check(page.locator("#xview").is_hidden() and page.locator("#reveal").is_visible(),
                             "3D reveal replaced the 2D extraction view"))
        v = page.evaluate(VIDEO_STATE)
        results.append(check(v["paused"], "hero video paused during the reveal"))
        reveal = page.locator(".reveal-view")
        reveal.scroll_into_view_if_needed()
        for i, wait in enumerate((300, 900, 900, 1100, 1200)):
            page.wait_for_timeout(wait)
            reveal.screenshot(path=OUT / f"01_reveal_{i + 1}.png")
        wait_state(page, "done", 30_000)
        page.wait_for_timeout(500)
        reveal.screenshot(path=OUT / "02_reveal_done.png")
        page.screenshot(path=OUT / "03_home_done.png", full_page=True)
        rail = page.locator(".rail-step").evaluate_all("els => els.map(e => e.dataset.state)")
        results.append(check(rail == ["done"] * 6, f"all 6 stages ticked ({rail})"))

        # 2. End positions + V-101 info.
        step("2. end positions + V-101 info panel")
        c01 = check_positions(results, page, "sheet 01")
        results.append(check(c01["drawn"] > 0 and c01["glows"] > 0 and c01["pipes"] > 0,
                             f"{c01['drawn']} objects flew from the drawing, {c01['glows']} symbols glowed, "
                             f"{c01['pipes']} pipes grew"))
        tag = click_tag(page, "V-101", "V-101A")
        page.wait_for_timeout(800)
        info = page.locator(".reveal-details").inner_text()
        step(f"   clicked {tag}: {' | '.join(info.splitlines()[:8])}")
        results.append(check(bool(tag) and "1.52 m" in info and "5.64 m" in info, f"{tag} info shows 1.52 m / 5.64 m"))
        highlight(page.locator(".reveal-details"))
        page.screenshot(path=OUT / "04_v101_info.png")

        # 3. Replay (fps) + Skip.
        step("3. Replay (frame rate over the whole reveal)")
        highlight(page.get_by_role("button", name="Replay")).click()
        fps = page.evaluate(MEASURE_FPS)
        step(f"   {fps['frames']} frames in {fps['seconds']:.2f} s = {fps['fps']:.1f} fps, worst frame {fps['worst_ms']:.0f} ms")
        results.append(check(fps["fps"] >= MIN_FPS, f"reveal >= {MIN_FPS} fps ({fps['fps']:.1f})"))
        results.append(check(5.5 <= fps["seconds"] <= 9, f"reveal lasts ~6-8 s ({fps['seconds']:.2f} s)"))
        check_positions(results, page, "after replay")
        step("   Replay, then Skip half-way")
        page.get_by_role("button", name="Replay").click()
        page.wait_for_timeout(1200)
        skip = highlight(page.get_by_role("button", name="Skip"))
        results.append(check(page.evaluate(STATE) == "playing" and skip.is_enabled(), "Skip enabled while playing"))
        skip.click()
        page.wait_for_timeout(300)
        results.append(check(page.evaluate(STATE) == "done" and skip.is_disabled(), "Skip jumps to the final state"))
        check_positions(results, page, "after skip")
        page.screenshot(path=OUT / "05_after_skip.png")

        # 4. Controls bar links.
        step("4. controls bar links")
        dl = page.get_by_role("link", name="Download .glb")
        results.append(check(dl.get_attribute("href") == f"/api/v1/jobs/{job_id}/model.glb"
                             and dl.get_attribute("download") is not None, "Download .glb link"))
        with page.expect_download() as got:
            highlight(dl).click()
        name = got.value.suggested_filename
        results.append(check(name.endswith(".glb"), f"download saves {name}"))
        results.append(check(page.get_by_role("link", name="Review graph").get_attribute("href")
                             == f"project.html?id={project_id}&job={job_id}", "Review graph link"))
        highlight(page.get_by_role("link", name="Open full viewer")).click()
        expect(page).to_have_url(f"{BASE}/viewer.html?id={project_id}&job={job_id}")
        page.wait_for_function("() => document.getElementById('model-view').dataset.ready === 'true'", timeout=30_000)
        page.wait_for_timeout(1500)
        meta = page.locator("#model-meta").inner_text()
        labels = page.locator(".label3d").count()
        pt = page.evaluate("() => window.pidViewer.screenPoint('V-101') || window.pidViewer.screenPoint('V-101A')")
        page.mouse.click(pt["x"], pt["y"])
        page.wait_for_timeout(800)
        vinfo = page.locator("#model-details").inner_text()
        step(f"   viewer: {meta}; {labels} labels; picked: {' | '.join(vinfo.splitlines()[:4])}")
        results.append(check(f"{c01['objects']} objects" in meta and labels > 0 and "1.52 m" in vinfo,
                             "full viewer: same object count, labels, picking + details as before"))
        page.get_by_label("Pipes").uncheck()
        page.wait_for_timeout(500)
        page.screenshot(path=OUT / "06_viewer.png")
        page.get_by_label("Pipes").check()
        page.get_by_role("button", name="Fit").click()
        page.go_back()

        # 5. Drop another -> disposed, video back.
        step("5. back home (resume = reveal again), then Drop another")
        wait_state(page, "playing", 60_000)
        highlight(page.get_by_role("button", name="Drop another")).click()
        page.wait_for_timeout(2500)
        v1 = page.evaluate(VIDEO_STATE)
        page.wait_for_timeout(1000)
        v2 = page.evaluate(VIDEO_STATE)
        results.append(check(page.locator("#reveal canvas").count() == 0 and page.locator("#reveal").is_hidden(),
                             "Drop another disposes the reveal (no canvas left)"))
        results.append(check(not v2["paused"] and v2["t"] != v1["t"], "hero video plays again"))
        results.append(check(page.evaluate("() => window.pidReveal === undefined"), "demo hook removed on dispose"))
        context.close()

        # 6. Sheet 06, screen recording.
        step(f"6. {SHEET_06.name} (screen recording)")
        phase["name"] = "sheet06"
        rec = new_context(viewport={"width": 1400, "height": 900}, record_video_dir=str(OUT),
                          record_video_size={"width": 1400, "height": 900})
        p6 = rec.new_page()
        p6.goto(BASE + "/")
        job06, project06 = drop(p6, SHEET_06)
        wait_state(p6, "playing")
        p6.locator(".reveal-view").scroll_into_view_if_needed()
        p6.wait_for_timeout(2500)
        p6.locator(".reveal-view").screenshot(path=OUT / "07_sheet06_mid.png")
        wait_state(p6, "done", 30_000)
        p6.wait_for_timeout(1500)
        p6.locator(".reveal-view").screenshot(path=OUT / "08_sheet06_done.png")
        c06 = check_positions(results, p6, "sheet 06")
        results.append(check(c06["drawn"] > 0, f"sheet 06: {c06['drawn']} objects flew from the drawing"))
        # Same page replays sheet 01 for the recording.
        p6.goto(f"{BASE}/?job={job_id}&p={project_id}&auto=1")
        wait_state(p6, "done", 60_000)
        p6.wait_for_timeout(1500)
        video_path = p6.video.path()
        rec.close()
        target = OUT / "reveal_06_then_01.webm"
        target.unlink(missing_ok=True)
        Path(video_path).rename(target)
        step(f"   recording saved: {target.name} ({target.stat().st_size / 1e6:.1f} MB)")
        results.append(check(target.stat().st_size > 100_000, "screen recording saved"))

        # 7. Reduced motion + phone width on a reload of the built job.
        step("7. reduced motion reload + 375 px")
        phase["name"] = "calm"
        calm = new_context(viewport={"width": 375, "height": 812}, reduced_motion="reduce")
        p7 = calm.new_page()
        seen: list[str] = []
        p7.expose_function("pidSeen", lambda s: seen.append(s))
        p7.add_init_script("""setInterval(() => { if (window.pidReveal) window.pidSeen(window.pidReveal.state); }, 50);""")
        p7.goto(f"{BASE}/?job={job_id}&p={project_id}&auto=1")
        wait_state(p7, "done", 60_000)
        p7.wait_for_timeout(800)
        results.append(check("playing" not in seen, f"reduced motion: final state at once, no tween (states seen {sorted(set(seen))})"))
        check_positions(results, p7, "reduced motion")
        v = p7.evaluate(VIDEO_STATE)
        results.append(check(v["paused"] and v["t"] == 0, "reduced motion: video stays on the poster"))
        results.append(check(no_hscroll(p7), "375 px with the reveal: no horizontal scroll"))
        p7.screenshot(path=OUT / "09_phone_reduced.png", full_page=True)
        calm.close()

        for e in errors:
            step(f"   console: {e}")
        results.append(check(not errors, f"0 console / CSP errors ({len(errors)})"))

        passed = sum(results)
        step(f"RESULT: {passed}/{len(results)} PASS — screenshots + recording in {OUT}")
        if pause:
            final = new_context(viewport={"width": 1400, "height": 900})
            pf = final.new_page()
            pf.goto(f"{BASE}/?job={job_id}&p={project_id}&auto=1")
            step("window stays open — close the Playwright Inspector (Resume) when done")
            pf.pause()
        browser.close()
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
