"""Demo (visible Chrome): upload via Swagger /docs.

Needs the server running:  cd backend && .venv/Scripts/python -m uvicorn app.main:app --port 8000
Run:                       backend/.venv/Scripts/python backend/tests/ui/demo_s01_upload.py
"""
import json
import sys
from pathlib import Path

from playwright.sync_api import Locator, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:8000"
SAMPLE = ROOT / "pids" / "01_HP_Separator_Kenexis.png"
OUT = ROOT / "data" / "demo" / "S01"


def step(msg: str) -> None:
    print(f"[S01 demo] {msg}", flush=True)


def highlight(el: Locator) -> Locator:
    el.scroll_into_view_if_needed()
    el.evaluate("e => { e.style.outline = '3px solid #e63946'; e.style.outlineOffset = '2px'; }")
    return el


def open_op(page: Page, op_id: str) -> Locator:
    block = page.locator(f"#operations-{op_id}")
    highlight(block.locator(".opblock-summary")).click()
    highlight(block.get_by_role("button", name="Try it out")).click()
    return block


def execute(block: Locator) -> tuple[int, str]:
    highlight(block.get_by_role("button", name="Execute")).click()
    status = block.locator(".live-responses-table .response .response-col_status").first
    expect(status).to_be_visible(timeout=15_000)
    body = block.locator(".live-responses-table .response-col_description pre").first
    highlight(body)
    # Cell reads e.g. "400\nBad Request"; keep the code only.
    return int(status.inner_text().split()[0]), body.inner_text()


def upload(page: Page, project_id: str, file: Path, shot: str) -> tuple[int, str]:
    block = open_op(page, "documents-upload_document_api_v1_projects__project_id__documents_post")
    highlight(block.locator('input[placeholder="project_id"]')).fill(project_id)
    highlight(block.locator('input[type="file"]')).set_input_files(file)
    code, body = execute(block)
    page.screenshot(path=OUT / shot, full_page=True)
    # Collapse so the next run of this operation starts clean.
    block.get_by_role("button", name="Cancel").click()
    block.locator(".opblock-summary").click()
    return code, body


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    fake = OUT / "notes_really_txt.pdf"
    fake.write_text("this is plain text, not a PDF\n")
    ok = True

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=False, slow_mo=500)
        page = browser.new_page(viewport={"width": 1400, "height": 900})

        step("open /docs")
        res = page.goto(f"{BASE}/docs")
        csp = res.headers.get("content-security-policy", "")
        step(f"/docs CSP: {csp[:60]}...")
        expect(page.locator(".swagger-ui .info")).to_be_visible()

        step("POST /projects -> create project 'S01 demo'")
        block = open_op(page, "projects-create_project_api_v1_projects_post")
        highlight(block.locator("textarea.body-param__text")).fill(json.dumps({"name": "S01 demo"}))
        code, body = execute(block)
        page.screenshot(path=OUT / "01_create_project.png", full_page=True)
        project_id = json.loads(body)["id"]
        step(f"  -> {code}, project id {project_id}")
        ok &= code == 201

        step(f"upload {SAMPLE.name}")
        code, body = upload(page, project_id, SAMPLE, "02_upload_png_201.png")
        step(f"  -> {code} {body[:120].replace(chr(10), ' ')}")
        ok &= code == 201 and "uploads" not in body

        step(f"upload {fake.name} (text renamed .pdf)")
        code, body = upload(page, project_id, fake, "03_upload_fake_pdf_400.png")
        step(f"  -> {code} {body.strip()}")
        ok &= code == 400

        step("check security headers on API response")
        api = page.request.get(f"{BASE}/api/v1/projects/{project_id}")
        for key in ("content-security-policy", "x-content-type-options", "x-frame-options", "referrer-policy"):
            step(f"  {key}: {api.headers.get(key)}")
            ok &= key in api.headers

        step(f"RESULT: {'PASS' if ok else 'FAIL'}  (screenshots in {OUT})")
        step("window stays open - close the Playwright Inspector (Resume) when done")
        page.pause()
        browser.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
