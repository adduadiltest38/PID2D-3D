"""Demo (visible Chrome): create project, upload P&ID, watch job status, error cases, phone width.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_s02.py
"""
import sys
import time
from pathlib import Path

from playwright.sync_api import Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
SAMPLE = next((ROOT / "pids").glob("06_*.png"))
OUT = ROOT / "data" / "demo" / "S02"
TYPE_ERROR = "Unsupported or mismatched file type. Allowed: PDF, PNG, JPG."  # server
CLIENT_TYPE_ERROR = "Unsupported file type. Allowed: PDF, PNG, JPG."  # upload.js pre-check


def step(msg: str) -> None:
    print(f"[S02 demo] {msg}", flush=True)


def highlight(el: Locator) -> Locator:
    el.scroll_into_view_if_needed()
    el.evaluate("e => { e.style.outline = '3px solid #e63946'; e.style.outlineOffset = '2px'; }")
    return el


def check(ok: bool, label: str) -> bool:
    step(f"  {'PASS' if ok else 'FAIL'}: {label}")
    return ok


def no_hscroll(page: Page) -> bool:
    return page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    fake_png = OUT / "notes_really_txt.png"
    fake_png.write_text("this is plain text, not a PNG\n")
    ok = True

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)
        page = browser.new_page(viewport={"width": 1280, "height": 860})
        page.on("pageerror", lambda exc: step(f"  JS error: {exc}"))

        step("open /")
        page.goto(BASE + "/")
        expect(page.locator("#api-status")).to_have_text("ok")
        ok &= check(True, "footer shows API ok")

        name = f"S02 demo {time.strftime('%H:%M:%S')}"
        step(f"create project '{name}'")
        highlight(page.locator("#project-name")).fill(name)
        highlight(page.get_by_role("button", name="Create")).click()
        expect(page.locator("#project-msg")).to_contain_text("Created")
        expect(page.locator("#project-list")).to_contain_text(name)
        ok &= check(page.locator("#upload-project option:checked").inner_text() == name,
                    "new project listed and pre-selected for upload")
        page.screenshot(path=OUT / "01_project_created.png", full_page=True)

        step("drop a .txt file on the drop zone -> client pre-check")
        drop = page.evaluate_handle(
            "() => { const dt = new DataTransfer();"
            " dt.items.add(new File(['hello'], 'notes.txt', {type: 'text/plain'})); return dt; }"
        )
        highlight(page.locator("#dropzone")).dispatch_event("drop", {"dataTransfer": drop})
        expect(page.locator("#upload-msg")).to_have_text(CLIENT_TYPE_ERROR)
        ok &= check(page.locator("#upload-btn").is_disabled(), "upload button stays disabled")
        page.screenshot(path=OUT / "02_txt_client_error.png", full_page=True)

        step(".txt sent straight to the API -> server error")
        project_id = page.locator("#upload-project").input_value()
        res = page.request.post(
            f"{BASE}/api/v1/projects/{project_id}/documents",
            multipart={"file": {"name": "notes.txt", "mimeType": "text/plain", "buffer": b"hello"}},
        )
        step(f"  -> {res.status} {res.json()}")
        ok &= check(res.status == 400 and res.json()["detail"] == TYPE_ERROR, "server rejects .txt with 400")

        step(f"upload {fake_png.name} (text renamed .png) -> server error shown in UI")
        highlight(page.locator("#dropzone"))
        page.locator("#file-input").set_input_files(fake_png)
        highlight(page.locator("#upload-btn")).click()
        expect(page.locator("#upload-msg")).to_have_text(TYPE_ERROR)
        ok &= check("message-error" in page.locator("#upload-msg").get_attribute("class"),
                    "server message shown as error")
        page.screenshot(path=OUT / "03_server_error.png", full_page=True)

        step(f"upload {SAMPLE.name}")
        page.locator("#file-input").set_input_files(SAMPLE)
        expect(page.locator("#file-name")).to_have_text(SAMPLE.name)
        jobs_polls = []
        page.on("request", lambda r: "/api/v1/jobs?document_id=" in r.url and jobs_polls.append(time.time()))
        highlight(page.locator("#upload-btn")).click()

        step("project page: job state badge")
        page.wait_for_url("**/project.html?id=*")
        badge = page.locator(".jobs .badge").first
        expect(badge).to_have_text("uploaded")
        highlight(badge)
        ok &= check(page.locator(".doc-name").first.inner_text() == SAMPLE.name, "document listed")
        expect(page.locator("#poll-status")).to_contain_text("Auto-refresh every 3 s")
        page.screenshot(path=OUT / "04_job_uploaded.png", full_page=True)

        step("watch polling for 7 s")
        page.wait_for_timeout(7000)
        gaps = [round(b - a, 1) for a, b in zip(jobs_polls, jobs_polls[1:])]
        step(f"  job requests: {len(jobs_polls)}, gaps (s): {gaps}")
        ok &= check(len(jobs_polls) >= 3, "polls jobs while not terminal")

        step("phone width 375 px")
        page.set_viewport_size({"width": 375, "height": 800})
        page.wait_for_timeout(500)
        ok &= check(no_hscroll(page), "project page: no horizontal scroll")
        page.screenshot(path=OUT / "05_project_375px.png", full_page=True)
        page.goto(BASE + "/")
        expect(page.locator("#project-list li").first).to_be_visible()
        ok &= check(no_hscroll(page), "home page: no horizontal scroll")
        page.screenshot(path=OUT / "06_home_375px.png", full_page=True)

        step("dark mode")
        page.emulate_media(color_scheme="dark")
        page.set_viewport_size({"width": 1280, "height": 860})
        page.screenshot(path=OUT / "07_home_dark.png", full_page=True)

        step(f"RESULT: {'PASS' if ok else 'FAIL'}  (screenshots in {OUT})")
        step("window stays open - close the Playwright Inspector (Resume) when done")
        page.pause()
        browser.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
