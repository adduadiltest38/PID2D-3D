"""Visible browser demo of the live twin (headed Chrome, slow motion).

Needs the dev server on :8000 with demo mode set up (tools.seed_demo), started with its log in a file:
  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000 --timeout-graceful-shutdown 3 > ../data/demo_server_s19.log 2>&1
Run:
  backend/.venv/Scripts/python backend/tests/ui/demo_twin_stream.py [--no-pause] [--server-log PATH]

Steps: home `/?demo=sample01` -> "Open live twin" -> values update + liquid / flow dashes move ->
click the separator (live values in the side panel) -> Values toggle -> fps while streaming ->
close the tab and wait for the server's idle stop log line -> window stays open (Playwright Inspector).
Screenshots in data/demo/S19.
"""
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
API = BASE + "/api/v1"
OUT = ROOT / "data" / "demo" / "S19"
DEFAULT_LOG = ROOT / "data" / "demo_server_s19.log"
MIN_FPS = 40
IDLE_WAIT_S = 200  # server idle stop is 120 s after the last viewer leaves

CSP_PROBE = """document.addEventListener('securitypolicyviolation',
  e => console.error(`CSP violation: ${e.violatedDirective} blocked ${e.blockedURI}`));"""

MEASURE_FPS = """(seconds) => new Promise((resolve) => {
  let frames = 0, last = performance.now(), worst = 0;
  const t0 = last;
  function tick(now) {
    frames += 1; worst = Math.max(worst, now - last); last = now;
    if (now - t0 >= seconds * 1000) resolve({ fps: frames / ((now - t0) / 1000), frames, worst_ms: worst });
    else requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
})"""


def step(msg: str) -> None:
    print(f"[S19 demo] {msg}", flush=True)


def highlight(el: Locator) -> Locator:
    el.scroll_into_view_if_needed()
    el.evaluate("e => { e.style.outline = '3px solid #e63946'; e.style.outlineOffset = '2px'; }")
    return el


def check(ok: bool, label: str) -> bool:
    step(f"  {'PASS' if ok else 'FAIL'}: {label}")
    return ok


def click_tag(page: Page, *tags: str) -> str | None:
    """Click an object by tag; pipes in front of its centre may take the click, so nearby points are
    tried until the details panel shows that tag."""
    offsets = [(0, 0), (0, -25), (0, 25), (-40, 0), (40, 0), (-40, -25), (40, -25), (-40, 25), (40, 25)]
    for tag in tags:
        pt = page.evaluate("(t) => window.pidTwin.screenPoint(t)", tag)
        if not pt:
            continue
        for dx, dy in offsets:
            page.mouse.click(pt["x"] + dx, pt["y"] + dy)
            first = page.locator("#twin-details dl dd").first
            if first.count() and first.inner_text() == tag:  # equipment rows start with its tag
                return tag
    return None


def idle_stop_logged(log: Path, job_id: str, since: int) -> bool:
    if not log.is_file():
        return False
    with log.open(encoding="utf-8", errors="replace") as f:
        f.seek(since)
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("msg") == "twin session stopped" and rec.get("job_id") == job_id and rec.get("reason") == "idle":
                step(f"   server log: {line.strip()}")
                return True
    return False


def main() -> int:
    pause = "--no-pause" not in sys.argv
    log = Path(sys.argv[sys.argv.index("--server-log") + 1]) if "--server-log" in sys.argv else DEFAULT_LOG
    OUT.mkdir(parents=True, exist_ok=True)
    results: list[bool] = []
    errors: list[str] = []

    with sync_playwright() as pw:
        req = pw.request.new_context()
        if req.get(f"{API}/health").status != 200:
            raise SystemExit("server not running on :8000")
        demo = req.get(f"{API}/demo/sample01")
        if demo.status != 200:
            raise SystemExit("demo not set up: run tools.seed_demo")
        job_id = demo.json()["job_id"]
        csp = req.get(BASE + "/twin.html").headers["content-security-policy"]
        results.append(check("'sha256-" in csp and "unsafe-inline" not in csp, "/twin.html served with its importmap CSP"))

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx.add_init_script(CSP_PROBE)
        ctx.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        ctx.on("weberror", lambda e: errors.append(str(e.error)))
        page = ctx.new_page()

        step("1. Home in demo mode -> wait for the built controls")
        page.goto(BASE + "/?demo=sample01")
        link = page.get_by_role("link", name="Open live twin")
        expect(link).to_be_visible(timeout=120_000)
        highlight(link)
        page.screenshot(path=OUT / "01_home_twin_link.png")
        step("2. Click 'Open live twin'")
        link.click()
        page.wait_for_function("() => document.getElementById('twin-view').dataset.ready === 'true'", timeout=60_000)
        page.wait_for_function("() => window.pidTwin.state === 'live'", timeout=30_000)
        results.append(check("twin.html" in page.url and f"job={job_id}" in page.url, "twin page opened for the demo job"))
        expect(page.locator(".sim-banner")).to_contain_text("Simulated data")
        results.append(check(True, "banner says the data is simulated"))

        step("3. Values change while the stream runs")
        tags = page.evaluate("() => window.pidTwin.tags()")
        t0 = page.evaluate("() => window.pidTwin.t")
        before = {t: page.evaluate("(t) => window.pidTwin.labelText(t)", t) for t in tags}
        page.wait_for_timeout(4000)
        t1 = page.evaluate("() => window.pidTwin.t")
        after = {t: page.evaluate("(t) => window.pidTwin.labelText(t)", t) for t in tags}
        changed = [t for t in tags if before[t] != after[t] and after[t] not in (None, "…")]
        step(f"   sim t {t0} -> {t1}; {len(changed)}/{len(tags)} labels changed, e.g. "
             + ", ".join(f"{t}: {before[t]} -> {after[t]}" for t in changed[:3]))
        results.append(check(t1 > t0 + 2, "sim time advances (~1 s per s)"))
        results.append(check(len(changed) >= max(1, len(tags) // 3), "value labels update"))
        s0 = page.evaluate("() => window.pidTwin.stats()")
        page.wait_for_timeout(1000)
        s1 = page.evaluate("() => window.pidTwin.stats()")
        step(f"   visuals: {s1}")
        results.append(check(s1["flowing"] > 0 and abs(s1["offset"] - s0["offset"]) > 1e-3, "flow dashes are moving"))
        results.append(check(s1["vessels"] > 0 and s1["labels"] > 0, "liquid fills + value labels built"))
        page.locator("#twin-view").screenshot(path=OUT / "02_twin_live.png")

        step("4. fps while streaming (10 s, after the screenshot settles)")
        page.wait_for_timeout(2000)
        fps = page.evaluate(MEASURE_FPS, 10)
        step(f"   {fps}")
        results.append(check(fps["fps"] >= MIN_FPS, f"fps {fps['fps']:.1f} >= {MIN_FPS}"))

        step("5. Click the separator -> live values in the side panel")
        tag = click_tag(page, "V-101A", "V-101", "V-100")
        page.wait_for_timeout(1200)
        live = page.locator("#twin-live").inner_text()
        step(f"   clicked {tag}; panel: {live[:120]!r}")
        results.append(check(tag is not None and "Level" in live and "Pressure" in live, "vessel live values shown"))
        highlight(page.locator("#twin-live"))
        page.screenshot(path=OUT / "03_twin_selected.png")

        step("6. Values toggle off / on")
        toggle = highlight(page.locator("#show-values"))
        toggle.uncheck()
        hidden = page.evaluate("() => document.querySelector('#twin-view .label-layer').hidden")
        toggle.check()
        shown = not page.evaluate("() => document.querySelector('#twin-view .label-layer').hidden")
        results.append(check(hidden and shown, "Values toggle hides and shows the labels"))

        results.append(check(not errors, f"0 console / CSP errors ({len(errors)})"))
        for e in errors[:10]:
            step(f"   error: {e}")

        step(f"7. Close the tab -> server stops the session after its idle timeout (waiting up to {IDLE_WAIT_S} s)")
        since = log.stat().st_size if log.is_file() else 0
        page.close()
        ctx.close()
        deadline = time.monotonic() + IDLE_WAIT_S
        stopped = False
        while time.monotonic() < deadline and not (stopped := idle_stop_logged(log, job_id, since)):
            time.sleep(5)
        results.append(check(stopped, "session stopped after the tab closed (idle log line)"))

        if pause:
            step("Window stays open: look around, then resume in the Playwright Inspector to finish.")
            final = browser.new_context(viewport={"width": 1440, "height": 900})
            pf = final.new_page()
            pf.goto(BASE + "/twin.html?demo=sample01")
            pf.pause()
        browser.close()

    step(f"RESULT: {sum(results)}/{len(results)} PASS")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
