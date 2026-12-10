"""Demo (visible Chrome): the 3D viewer loads sheet 01 with every non-localhost request blocked (vendored
three.js, no CDN); the vendored GSAP loads through js/motion.js.
Console errors and CSP violations are captured; any one fails the demo.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
and one built job for sheet 01 in the dev DB (any earlier S10 / S11 demo or e2e run).
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_s13.py [--no-pause]
"""
import sys
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import APIRequestContext, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
API = BASE + "/api/v1"
OUT = ROOT / "data" / "demo" / "S13"
LOCAL_HOSTS = {"127.0.0.1", "localhost"}

CSP_PROBE = """document.addEventListener('securitypolicyviolation',
  e => console.error(`CSP violation: ${e.violatedDirective} blocked ${e.blockedURI}`));"""


def step(msg: str) -> None:
    print(f"[S13 demo] {msg}", flush=True)


def check(ok: bool, label: str) -> bool:
    step(f"  {'PASS' if ok else 'FAIL'}: {label}")
    return ok


def built_sheet01_job(req: APIRequestContext) -> tuple[str, str] | None:
    for project in reversed(req.get(f"{API}/projects").json()):
        detail = req.get(f"{API}/projects/{project['id']}").json()
        for doc in detail["documents"]:
            if not doc["orig_name"].startswith("01_"):
                continue
            for job in req.get(f"{API}/jobs", params={"document_id": doc["id"]}).json():
                if job["state"] == "built":
                    return project["id"], job["id"]
    return None


def main() -> int:
    pause = "--no-pause" not in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    results: list[bool] = []
    errors: list[str] = []
    external: list[str] = []

    with sync_playwright() as pw:
        req = pw.request.new_context()
        if req.get(f"{API}/health").status != 200:
            step("server not running on :8000")
            return 1
        target = built_sheet01_job(req)

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        context.add_init_script(CSP_PROBE)

        # Network cut to localhost only: anything else is recorded and aborted.
        def gate(route):
            if urlparse(route.request.url).hostname in LOCAL_HOSTS:
                return route.continue_()
            external.append(route.request.url)
            return route.abort()
        context.route("**/*", gate)

        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(f"JS error: {exc}"))
        page.on("console", lambda m: errors.append(f"console {m.type}: {m.text}") if m.type == "error" else None)

        step("viewer: sheet 01 model with non-localhost requests blocked")
        if target is None:
            results.append(check(False, "a built sheet 01 job exists in the dev DB"))
        else:
            project_id, job_id = target
            page.goto(f"{BASE}/viewer.html?id={project_id}&job={job_id}")
            expect(page.locator("#model-view")).to_have_attribute("data-ready", "true", timeout=30_000)
            meta = page.locator("#model-meta").inner_text()
            results.append(check(True, f"model loaded ({meta})"))
            three = page.evaluate("() => performance.getEntriesByType('resource').map(e => e.name)"
                                  ".filter(n => n.includes('three'))")
            results.append(check(bool(three) and all(n.startswith(BASE + "/vendor/three/") for n in three),
                                 f"{len(three)} three.js modules from /vendor/three"))
            page.screenshot(path=str(OUT / "viewer_offline.png"))

        step("motion.js: vendored GSAP loads")
        version = page.evaluate("async () => (await import('/js/motion.js')).gsap.version")
        results.append(check(version == "3.13.0", f"GSAP {version} from /vendor/gsap"))

        results.append(check(not external, f"no non-localhost requests ({external[:3]})"))
        results.append(check(not errors, f"0 console / CSP errors {errors[:3]}"))

        passed = sum(results)
        step(f"RESULT: {passed}/{len(results)} checks passed; screenshots in {OUT}")
        if pause:
            step("window stays open — close the Playwright Inspector (Resume) when done")
            page.pause()
        browser.close()
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
