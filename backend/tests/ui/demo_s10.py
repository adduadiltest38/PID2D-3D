"""Demo (visible Chrome): sheet 01 3D viewer — open from the project page, model loads, orbit + zoom,
click V-101 (tag + dims panel), toggle pipes / instruments / labels, download a valid .glb, dark + phone width.
Console errors and CSP violations are captured; any one fails the demo.

Setup runs through the API first: new project, upload sheet 01, ingest -> extract -> validate (LLM cache from
earlier runs, ~$0) -> approve -> layout -> build (headless Blender, BLENDER_PATH in backend/.env).

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_s10.py [--no-pause]
"""
import json
import struct
import sys
import time
from pathlib import Path

from playwright.sync_api import APIRequestContext, Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
API = BASE + "/api/v1"
SAMPLE = ROOT / "pids" / "01_HP_Separator_Kenexis.png"
OUT = ROOT / "data" / "demo" / "S10"
STEP_TIMEOUT_MS = 600_000  # extract runs synchronously (13 calls on a cache miss)
TAG = "V-101"

# Injected before any page script: CSP violations show up as console errors (CDP-level, not subject to CSP).
CSP_PROBE = """document.addEventListener('securitypolicyviolation',
  e => console.error(`CSP violation: ${e.violatedDirective} blocked ${e.blockedURI}`));"""


def step(msg: str) -> None:
    print(f"[S10 demo] {msg}", flush=True)


def highlight(el: Locator) -> Locator:
    el.scroll_into_view_if_needed()
    el.evaluate("e => { e.style.outline = '3px solid #e63946'; e.style.outlineOffset = '2px'; }")
    return el


def check(ok: bool, label: str) -> bool:
    step(f"  {'PASS' if ok else 'FAIL'}: {label}")
    return ok


def no_hscroll(page: Page) -> bool:
    return page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def setup(req: APIRequestContext) -> tuple[str, str]:
    """(project id, job id) with sheet 01 built."""
    name = f"S10 demo {time.strftime('%H:%M:%S')}"
    project_id = req.post(f"{API}/projects", data={"name": name}).json()["id"]
    step(f"setup: project '{name}', upload {SAMPLE.name}")
    doc = req.post(f"{API}/projects/{project_id}/documents", multipart={
        "file": {"name": SAMPLE.name, "mimeType": "image/png", "buffer": SAMPLE.read_bytes()},
    }).json()
    job_id = req.post(f"{API}/jobs", data={"document_id": doc["id"]}).json()["id"]
    for action in ("ingest", "extract", "validate", "approve", "layout", "build"):
        started = time.time()
        res = req.post(f"{API}/jobs/{job_id}/{action}", timeout=STEP_TIMEOUT_MS)
        step(f"setup: {action} -> {res.status} {res.json().get('state')} ({time.time() - started:.1f} s)")
        if not res.ok:
            raise SystemExit(f"setup failed at {action}: {res.text}")
    llm = req.get(f"{API}/jobs/{job_id}/issues").json()["llm"]
    step(f"setup: validate LLM calls {llm['calls']} (cached {llm['cached']}), ${llm['cost_usd']:.4f}")
    return project_id, job_id


def glb_summary(path: Path) -> dict:
    """Parse the GLB container (spec: 12-byte header, then a JSON chunk); raises if it is not valid."""
    data = path.read_bytes()
    magic, version, length = struct.unpack_from("<4sII", data, 0)
    chunk_len, chunk_type = struct.unpack_from("<II", data, 12)
    if magic != b"glTF" or version != 2 or length != len(data) or chunk_type != 0x4E4F534A:
        raise ValueError(f"bad GLB header: {magic!r} v{version} len {length}/{len(data)} chunk {chunk_type:#x}")
    doc = json.loads(data[20:20 + chunk_len])
    tagged = [n for n in doc.get("nodes", []) if (n.get("extras") or {}).get("id")]
    return {"bytes": len(data), "nodes": len(doc.get("nodes", [])), "items": len(tagged),
            "tags": {n["extras"].get("tag") for n in tagged}}


def selected_tag(page: Page) -> str | None:
    dd = page.locator("#model-details dt", has_text="Tag").locator("xpath=following-sibling::dd[1]")
    return dd.inner_text() if dd.count() else None


def main() -> int:
    pause = "--no-pause" not in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    ok = True
    errors: list[str] = []
    with sync_playwright() as pw:
        req = pw.request.new_context()
        project_id, job_id = setup(req)
        scene = req.get(f"{API}/jobs/{job_id}/scene").json()
        vessel = next(e for e in scene["equipment"] if e.get("tag") == TAG)

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)
        context = browser.new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True)
        context.add_init_script(CSP_PROBE)
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(f"JS error: {exc}"))
        page.on("console", lambda m: errors.append(f"console {m.type}: {m.text}") if m.type == "error" else None)

        step("open the project page -> 'View 3D'")
        page.goto(f"{BASE}/project.html?id={project_id}")
        link = page.get_by_role("link", name="View 3D")
        expect(link).to_be_visible()
        highlight(link).click()
        page.wait_for_url(f"**/viewer.html?id={project_id}&job={job_id}")

        step("model loads (three.js 0.187.0 from the pinned CDN, SRI-checked)")
        expect(page.locator("#model-view")).to_have_attribute("data-ready", "true", timeout=30_000)
        meta = page.locator("#model-meta").inner_text()
        step(f"  {meta}")
        page.wait_for_timeout(1000)
        page.screenshot(path=OUT / "01_model_loaded.png")
        labels = page.locator(".label3d")
        ok &= check(labels.count() > 0, f"{labels.count()} tag labels drawn")

        start = page.evaluate(f"() => window.pidViewer.screenPoint({json.dumps(TAG)})")
        ok &= check(start is not None, f"{TAG} is in the model")
        canvas = page.locator("#model-view canvas")
        box = canvas.bounding_box()
        cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

        step("orbit: drag across the canvas")
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx + 220, cy + 60, steps=20)
        page.mouse.up()
        orbited = page.evaluate(f"() => window.pidViewer.screenPoint({json.dumps(TAG)})")
        ok &= check(abs(orbited["x"] - start["x"]) + abs(orbited["y"] - start["y"]) > 20, "camera orbited")
        page.screenshot(path=OUT / "02_orbit.png")

        step("zoom: mouse wheel in")
        page.mouse.move(cx, cy)
        for _ in range(5):
            page.mouse.wheel(0, -240)
            page.wait_for_timeout(150)
        zoomed = page.evaluate(f"() => window.pidViewer.screenPoint({json.dumps(TAG)})")
        ok &= check(zoomed != orbited, "camera zoomed")
        page.screenshot(path=OUT / "03_zoom.png")

        step("Fit")
        highlight(page.locator("#fit-view")).click()
        page.wait_for_timeout(500)

        step(f"click {TAG} in the 3D view")
        point = page.evaluate(f"() => window.pidViewer.screenPoint({json.dumps(TAG)})")
        page.mouse.click(point["x"], point["y"])
        expect(page.locator("#model-details dl")).to_be_visible()
        got = selected_tag(page)
        ok &= check(got == TAG, f"details panel tag = {got}")
        panel = page.locator("#model-details").inner_text()
        step("  panel: " + " | ".join(line for line in panel.splitlines() if line.strip()))
        want_dia, want_len = f"{vessel['diameter_m']:.2f} m", f"{vessel['length_m']:.2f} m"
        ok &= check(want_dia in panel and want_len in panel, f"dims shown: diameter {want_dia}, length {want_len}")
        page.wait_for_timeout(800)
        page.screenshot(path=OUT / "04_v101_selected.png")

        step("toggle layers: pipes off, instruments off, labels off")
        visible_labels = lambda: page.locator(".label-layer:not([hidden]) .label3d:visible").count()  # noqa: E731
        before = visible_labels()
        highlight(page.locator("label.toggle", has_text="Pipes")).click()
        page.screenshot(path=OUT / "05_no_pipes.png")
        highlight(page.locator("label.toggle", has_text="Instruments")).click()
        no_inst = visible_labels()
        ok &= check(no_inst < before, f"instrument labels hidden with instruments ({before} -> {no_inst})")
        page.screenshot(path=OUT / "06_equipment_valves_only.png")
        highlight(page.locator("label.toggle", has_text="Labels")).click()
        ok &= check(visible_labels() == 0, "labels off")
        page.screenshot(path=OUT / "07_no_labels.png")
        step("toggle all back on")
        for name in ("Pipes", "Instruments", "Labels"):
            highlight(page.locator("label.toggle", has_text=name)).click()
        ok &= check(visible_labels() == before, "all layers back")

        step("Download .glb")
        with page.expect_download() as dl:
            highlight(page.locator("#download-model")).click()
        download = dl.value
        target = OUT / download.suggested_filename
        download.save_as(target)
        try:
            glb = glb_summary(target)
            ok &= check(True, f"valid GLB v2: {target.name}, {glb['bytes'] / 1e6:.2f} MB, {glb['items']} items")
            ok &= check(TAG in glb["tags"], f"{TAG} in the downloaded file")
            ok &= check(meta.startswith(f"{glb['items']} objects"), "viewer object count = file items")
        except (ValueError, struct.error) as exc:
            ok &= check(False, f"downloaded glb invalid: {exc}")

        step("dark mode")
        page.emulate_media(color_scheme="dark")
        page.wait_for_timeout(800)
        page.screenshot(path=OUT / "08_dark.png")
        page.emulate_media(color_scheme="light")

        step("phone width 375 px")
        page.set_viewport_size({"width": 375, "height": 800})
        page.wait_for_timeout(800)
        highlight(page.locator("#fit-view")).click()
        ok &= check(no_hscroll(page), "viewer page: no horizontal scroll")
        page.screenshot(path=OUT / "09_viewer_375px.png", full_page=True)
        page.set_viewport_size({"width": 1400, "height": 900})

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
