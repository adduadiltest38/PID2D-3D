"""Demo (visible Chrome): sheet 01 graph review — overlay, issue highlight, edit a tag, add + delete a
node, save, reload (edit persists), approve (job -> approved), phone width.

Setup runs through the API first: new project, upload sheet 01, ingest -> extract -> validate. The LLM
calls are served from the cache when sheet 01 was extracted before, so it costs ~$0.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_s07.py
"""
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import APIRequestContext, Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
API = BASE + "/api/v1"
SAMPLE = ROOT / "pids" / "01_HP_Separator_Kenexis.png"
OUT = ROOT / "data" / "demo" / "S07"
STEP_TIMEOUT_MS = 600_000  # extract runs synchronously (13 calls on a cache miss)
OLD_TAG, NEW_TAG = "V-101", "V-101A"


def step(msg: str) -> None:
    print(f"[S07 demo] {msg}", flush=True)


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
    """(project id, job id) with sheet 01 waiting in review."""
    name = f"S07 demo {time.strftime('%H:%M:%S')}"
    project_id = req.post(f"{API}/projects", data={"name": name}).json()["id"]
    step(f"setup: project '{name}', upload {SAMPLE.name}")
    doc = req.post(f"{API}/projects/{project_id}/documents", multipart={
        "file": {"name": SAMPLE.name, "mimeType": "image/png", "buffer": SAMPLE.read_bytes()},
    }).json()
    job_id = req.post(f"{API}/jobs", data={"document_id": doc["id"]}).json()["id"]
    for action in ("ingest", "extract", "validate"):
        started = time.time()
        res = req.post(f"{API}/jobs/{job_id}/{action}", timeout=STEP_TIMEOUT_MS)
        step(f"setup: {action} -> {res.status} {res.json().get('state')} ({time.time() - started:.1f} s)")
        if not res.ok:
            raise SystemExit(f"setup failed at {action}: {res.text}")
    llm = req.get(f"{API}/jobs/{job_id}/issues").json()["llm"]
    step(f"setup: validate LLM calls {llm['calls']} (cached {llm['cached']}), ${llm['cost_usd']:.4f}")
    return project_id, job_id


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    ok = True

    with sync_playwright() as pw:
        req = pw.request.new_context()
        project_id, job_id = setup(req)
        graph = req.get(f"{API}/jobs/{job_id}/graph").json()
        on_page1 = sum(1 for n in graph["nodes"] if n.get("bbox") and n["bbox"]["page"] == 1)

        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        page.on("pageerror", lambda exc: step(f"  JS error: {exc}"))

        step("open the project page")
        page.goto(f"{BASE}/project.html?id={project_id}")
        link = page.get_by_role("link", name="Review graph")
        expect(link).to_be_visible()
        highlight(link).click()

        step("review panel: page image + overlay")
        page.wait_for_url(f"**/project.html?id={project_id}&job={job_id}")
        expect(page.locator("#review-state .badge")).to_have_text("review")
        boxes = page.locator("#overlay g.box")
        expect(boxes).to_have_count(on_page1)
        ok &= check(True, f"overlay has {on_page1} boxes = nodes on page 1")
        size = page.evaluate("() => [document.getElementById('page-img').naturalWidth,"
                             " document.getElementById('overlay').viewBox.baseVal.width]")
        ok &= check(size[0] == size[1] > 0, f"overlay viewBox width = image width ({size[0]} px)")
        page.wait_for_timeout(1500)
        page.screenshot(path=OUT / "01_review_overlay.png")

        step("zoom in with the toolbar, then Fit")
        for _ in range(3):
            highlight(page.locator("#zoom-in")).click()
        page.screenshot(path=OUT / "02_zoomed.png")
        highlight(page.locator("#zoom-fit")).click()

        step("click the first issue -> its node is selected and centred")
        issue = page.locator("#issue-list .list-button").first
        if issue.count():
            step(f"  issue: {issue.inner_text()}")
            highlight(issue).click()
            expect(page.locator("#overlay g.box.selected")).to_have_count(1)
            ok &= check(True, "issue click highlights its node on the drawing")
            page.wait_for_timeout(1000)
            page.screenshot(path=OUT / "03_issue_highlight.png")
        step("Esc deselects")
        page.locator("#viewer").focus()
        page.keyboard.press("Escape")
        expect(page.locator("#overlay g.box.selected")).to_have_count(0)
        ok &= check(True, "Esc clears the selection")

        step(f"open the node list, select {OLD_TAG}")
        highlight(page.locator("summary", has_text="Nodes")).click()
        highlight(page.locator("#node-list .list-button", has_text=re.compile(rf"^{re.escape(OLD_TAG)} ·"))).click()
        tag = page.locator("#f-Tag")
        expect(tag).to_have_value(OLD_TAG)
        page.wait_for_timeout(1000)
        page.screenshot(path=OUT / "04_v101_selected.png")

        step(f"edit the tag: {OLD_TAG} -> {NEW_TAG}")
        highlight(tag).fill(NEW_TAG)
        tag.press("Enter")
        expect(page.locator("#overlay g.box.selected text")).to_have_text(NEW_TAG)
        ok &= check(page.locator("#approve-graph").is_disabled(), "Approve disabled while edits are unsaved")
        ok &= check(page.locator("#save-graph").is_enabled(), "Save enabled after an edit")

        step("Add node: drag a box on the drawing, then Delete removes it")
        highlight(page.locator("#add-node")).click()
        v = page.locator("#viewer").bounding_box()
        x, y = v["x"] + 60, v["y"] + 60
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 90, y + 60, steps=8)
        page.mouse.up()
        expect(page.locator("#overlay g.box")).to_have_count(on_page1 + 1)
        ok &= check(page.locator("#f-Kind").input_value() == "other", "new node u1 added (kind other), selected")
        page.screenshot(path=OUT / "05_node_drawn.png")
        page.locator("#viewer").focus()
        page.keyboard.press("Delete")
        expect(page.locator("#overlay g.box")).to_have_count(on_page1)
        ok &= check(True, "Delete key removed the drawn node")

        step("Save")
        highlight(page.locator("#save-graph")).click()
        expect(page.locator("#review-msg")).to_contain_text("Saved")
        ok &= check(page.locator("#approve-graph").is_enabled(), "Approve enabled after save (no blocking issues)")
        page.screenshot(path=OUT / "06_saved.png")

        step("Reload -> the edit persists")
        page.reload()
        expect(page.locator("#overlay g.box")).to_have_count(on_page1)
        page.locator("summary", has_text="Nodes").click()
        persisted = page.locator("#node-list .list-button", has_text=re.compile(rf"^{re.escape(NEW_TAG)} ·"))
        expect(persisted).to_have_count(1)
        highlight(persisted).click()
        ok &= check(page.locator("#f-Tag").input_value() == NEW_TAG, f"tag {NEW_TAG} still there after reload")
        server_tags = {n["tag"] for n in req.get(f"{API}/jobs/{job_id}/graph").json()["nodes"]}
        ok &= check(NEW_TAG in server_tags and OLD_TAG not in server_tags, "server graph has the new tag")
        page.screenshot(path=OUT / "07_after_reload.png")

        step("Approve (confirm dialog accepted)")
        page.once("dialog", lambda d: (step(f"  dialog: {d.message}"), d.accept()))
        highlight(page.locator("#approve-graph")).click()
        expect(page.locator("#review-msg")).to_have_text("Graph approved.")
        expect(page.locator("#review-state .badge")).to_have_text("approved")
        state = req.get(f"{API}/jobs/{job_id}").json()["state"]
        ok &= check(state == "approved", f"job state via API = {state}")
        ok &= check(page.locator("#f-Tag").is_disabled() and page.locator("#save-graph").is_disabled(),
                    "graph is read-only after approve")
        page.screenshot(path=OUT / "08_approved.png")

        step("phone width 375 px")
        page.set_viewport_size({"width": 375, "height": 800})
        page.wait_for_timeout(800)
        ok &= check(no_hscroll(page), "review page: no horizontal scroll")
        page.screenshot(path=OUT / "09_review_375px.png", full_page=True)
        page.set_viewport_size({"width": 1400, "height": 900})

        step(f"RESULT: {'PASS' if ok else 'FAIL'}  (screenshots in {OUT})")
        step("window stays open - close the Playwright Inspector (Resume) when done")
        page.pause()
        browser.close()
        req.dispose()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
