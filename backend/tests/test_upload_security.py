import io
import re

import pytest
from fastapi import HTTPException
from PIL import Image

from app.core.security import check_filename
from tests.conftest import SAMPLE_PDF, SAMPLE_PNG, upload

UUID_NAME = re.compile(r"^[0-9a-f]{32}\.(pdf|png|jpg)$")


def stored_files(client):
    return sorted(p.name for p in (client.app.state.settings.data_dir / "uploads").glob("*"))


def test_upload_png_sample(client, project_id):
    res = upload(client, project_id, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes(), "image/png")
    assert res.status_code == 201, res.text
    doc = res.json()
    assert doc["mime"] == "image/png" and doc["pages"] == 1
    assert doc["orig_name"] == SAMPLE_PNG.name
    assert doc["size"] == SAMPLE_PNG.stat().st_size
    files = stored_files(client)
    assert len(files) == 1 and UUID_NAME.match(files[0]) and files[0].endswith(".png")


def test_upload_pdf_sample(client, project_id):
    res = upload(client, project_id, "kenexis.PDF", SAMPLE_PDF.read_bytes(), "application/pdf")
    assert res.status_code == 201, res.text
    assert res.json()["mime"] == "application/pdf" and res.json()["pages"] == 7
    assert UUID_NAME.match(stored_files(client)[0])


def test_upload_jpeg(client, project_id):
    buf = io.BytesIO()
    Image.new("RGB", (64, 32), "white").save(buf, "JPEG")
    res = upload(client, project_id, "scan.jpeg", buf.getvalue(), "image/jpeg")
    assert res.status_code == 201, res.text
    assert stored_files(client)[0].endswith(".jpg")


def test_response_has_no_server_paths(client, project_id):
    res = upload(client, project_id, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes(), "image/png")
    body = res.text + client.get(f"/api/v1/projects/{project_id}").text
    data_dir = str(client.app.state.settings.data_dir)
    for leak in (data_dir, data_dir.replace("\\", "/"), "uploads", "stored_name", stored_files(client)[0]):
        assert leak not in body


def test_reject_txt_renamed_pdf(client, project_id):
    res = upload(client, project_id, "notes.pdf", b"just some text\n" * 10, "application/pdf")
    assert res.status_code == 400
    assert stored_files(client) == []


def test_reject_extension_magic_mismatch(client, project_id):
    res = upload(client, project_id, "drawing.pdf", SAMPLE_PNG.read_bytes(), "application/pdf")
    assert res.status_code == 400


@pytest.mark.parametrize("name", ["drawing.txt", "drawing", "drawing.png.exe"])
def test_reject_disallowed_extension(client, project_id, name):
    assert upload(client, project_id, name, SAMPLE_PNG.read_bytes()).status_code == 400


def test_reject_corrupt_pdf(client, project_id):
    assert upload(client, project_id, "bad.pdf", b"%PDF-1.7\n garbage").status_code == 400


def test_reject_empty_file(client, project_id):
    assert upload(client, project_id, "empty.pdf", b"").status_code == 400


def test_reject_oversize(make_client):
    client = make_client(max_upload_mb=1)
    pid = client.post("/api/v1/projects", json={"name": "x"}).json()["id"]
    res = upload(client, pid, "big.pdf", b"%PDF-" + b"0" * (1024 * 1024))
    assert res.status_code == 413
    assert stored_files(client) == []


def test_reject_oversize_by_content_length(make_client):
    client = make_client(max_upload_mb=1)
    pid = client.post("/api/v1/projects", json={"name": "x"}).json()["id"]
    res = upload(client, pid, "big.pdf", b"%PDF-" + b"0" * (3 * 1024 * 1024))
    assert res.status_code == 413
    assert res.json() == {"detail": "File too large."}


def test_reject_too_many_pdf_pages(make_client):
    client = make_client(max_pdf_pages=5)
    pid = client.post("/api/v1/projects", json={"name": "x"}).json()["id"]
    assert upload(client, pid, "kenexis.pdf", SAMPLE_PDF.read_bytes()).status_code == 400


def test_reject_pixel_bomb(make_client):
    client = make_client(max_image_pixels=1_000_000)
    pid = client.post("/api/v1/projects", json={"name": "x"}).json()["id"]
    res = upload(client, pid, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes(), "image/png")  # 7.5 MP
    assert res.status_code == 400
    assert stored_files(client) == []


PATH_LIKE = ["../evil.pdf", "..\\evil.pdf", "sub/evil.pdf", "/etc/evil.pdf", "...", " "]


@pytest.mark.parametrize("name", PATH_LIKE)
def test_reject_path_like_filename(client, project_id, name):
    res = upload(client, project_id, name, SAMPLE_PDF.read_bytes(), "application/pdf")
    assert res.status_code == 400, (name, res.status_code)
    assert stored_files(client) == []


@pytest.mark.parametrize("name", PATH_LIKE + ["C:\\evil.pdf", "ev\x00il.pdf", "a:b.pdf", "x" * 256, "", None])
def test_check_filename_rejects(name):
    # Some names never reach the server raw (multipart strips "C:\..." paths,
    # httpx escapes NUL), so the check itself is tested directly as well.
    with pytest.raises(HTTPException) as err:
        check_filename(name)
    assert err.value.status_code == 400


def test_ie_style_full_path_never_stored(client, project_id):
    res = upload(client, project_id, "C:\\Users\\me\\scan.png", SAMPLE_PNG.read_bytes(), "image/png")
    if res.status_code == 201:
        assert not set(res.json()["orig_name"]) & set("/\\:")
    else:
        assert res.status_code == 400


def test_upload_unknown_project(client):
    res = upload(client, "00000000-0000-0000-0000-000000000000", "a.png", SAMPLE_PNG.read_bytes())
    assert res.status_code == 404
