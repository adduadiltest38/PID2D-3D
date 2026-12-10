"""Demo (visible Chrome): the hero loop video from frontend/media plays and loops inside a page under
the server's strict CSP (WebM, then the MP4 fallback) and the poster loads.

The home page with the video is S15, so the demo serves a minimal test page at the server's origin
(Playwright route) carrying the exact CSP header the server sends for `/`; the media files come from
the real server. Console errors and CSP violations are captured; any one fails the demo.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
and the rendered files in frontend/media (tools.render_hero).
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_s14.py [--no-pause]
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
TEST_PAGE = BASE + "/__demo_s14.html"  # answered by the Playwright route, never by the server
OUT = ROOT / "data" / "demo" / "S14"
LOOP_S = 8.0

CSP_PROBE = """document.addEventListener('securitypolicyviolation',
  e => console.error(`CSP violation: ${e.violatedDirective} blocked ${e.blockedURI}`));"""

# No inline script or style: the page must work under the server's CSP as is.
PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>S14 hero check</title>
<link rel="icon" href="data:,"></head>
<body><video id="hero" src="/media/{name}" poster="/media/hero-poster.jpg" width="1280" height="720"
 autoplay muted loop playsinline></video></body></html>"""

# Count wraps of currentTime (a jump back = one loop finished).
WATCH = """async () => {
  const v = document.getElementById('hero');
  window.__wraps = 0; let last = 0;
  v.addEventListener('timeupdate', () => { if (v.currentTime + 1 < last) window.__wraps++; last = v.currentTime; });
  if (v.paused) await v.play();
  return {w: v.videoWidth, h: v.videoHeight, duration: v.duration, loop: v.loop, src: v.currentSrc};
}"""


def step(msg: str) -> None:
    print(f"[S14 demo] {msg}", flush=True)


def check(ok: bool, label: str) -> bool:
    step(f"  {'PASS' if ok else 'FAIL'}: {label}")
    return ok


def main() -> int:
    pause = "--no-pause" not in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    results: list[bool] = []
    errors: list[str] = []

    with sync_playwright() as pw:
        req = pw.request.new_context()
        home = req.get(BASE + "/")
        if home.status != 200:
            step("server not running on :8000")
            return 1
        csp = home.headers["content-security-policy"]
        step(f"server CSP for pages: {csp}")
        for name, mime in (("hero.webm", "video/webm"), ("hero.mp4", "video/mp4"), ("hero-poster.jpg", "image/jpeg")):
            head = req.head(f"{BASE}/media/{name}")
            results.append(check(head.status == 200 and head.headers.get("content-type") == mime,
                                 f"/media/{name}: HTTP {head.status}, {head.headers.get('content-type')}"))

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)
        context = browser.new_context(viewport={"width": 1300, "height": 760})
        context.add_init_script(CSP_PROBE)
        current = {"name": "hero.webm"}
        context.route(TEST_PAGE, lambda route: route.fulfill(
            status=200, content_type="text/html; charset=utf-8", headers={"content-security-policy": csp},
            body=PAGE.format(name=current["name"])))
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(f"JS error: {exc}"))
        page.on("console", lambda m: errors.append(f"console {m.type}: {m.text}") if m.type == "error" else None)

        for name in ("hero.webm", "hero.mp4"):
            step(f"test page with <video src=/media/{name} loop autoplay muted>, watch more than one loop")
            current["name"] = name
            page.goto(TEST_PAGE)
            info = page.evaluate(WATCH)
            results.append(check(info["src"].endswith(name) and info["loop"], f"{name}: loaded, loop on"))
            results.append(check(info["w"] == 1280 and info["h"] == 720, f"{name}: {info['w']}x{info['h']}"))
            results.append(check(abs(info["duration"] - LOOP_S) < 0.2, f"{name}: duration {info['duration']:.2f} s"))
            page.locator("#hero").highlight()
            page.wait_for_timeout(int(LOOP_S * 1000 * 0.7))
            page.screenshot(path=str(OUT / f"demo_{name.replace('.', '_')}_playing.png"))
            page.wait_for_timeout(int(LOOP_S * 1000 * 0.8))
            wraps = page.evaluate("window.__wraps")
            results.append(check(wraps >= 1, f"{name}: looped {wraps} time(s)"))
            playing = page.evaluate("(() => { const v = document.getElementById('hero'); return !v.paused && !v.ended; })()")
            results.append(check(playing, f"{name}: still playing after the loop"))

        results.append(check(not errors, f"no console / CSP errors ({len(errors)})"))
        for e in errors:
            step(f"    {e}")
        step(f"screens in {OUT}")
        step(f"RESULT: {sum(results)}/{len(results)} PASS")
        if pause:
            step("window stays open (WebM looping) - resume (F8) in the Playwright Inspector to close")
            current["name"] = "hero.webm"
            page.goto(TEST_PAGE)
            page.pause()
        browser.close()
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
