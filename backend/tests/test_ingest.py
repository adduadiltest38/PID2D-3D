import io
import json
import random
import uuid

import pymupdf
import pytest
from PIL import Image
from pydantic import ValidationError

from app.core.config import Settings
from app.db.models import Job
from app.pipeline import ingest as ingest_step
from app.schemas.graph import PIDGraph
from app.services import pdf_extract, raster, storage
from tests.conftest import SAMPLE_PDF, SAMPLE_PNG, upload

MISSING = "00000000-0000-0000-0000-000000000000"
HP_SEPARATOR_PAGE = 3  # kenexis.pdf: 1 = PFD, 2 = legend, 3..7 = pids/01..05


def _job(client, project_id, name, content) -> str:
    doc = upload(client, project_id, name, content).json()
    return client.post("/api/v1/jobs", json={"document_id": doc["id"]}).json()["id"]


def _data_dir(client):
    return client.app.state.settings.data_dir


def _ingest_json(client, job_id) -> dict:
    return json.loads((_data_dir(client) / storage.WORK / job_id / "ingest.json").read_text("utf-8"))


def _kinds(client, job_id) -> dict[str, int]:
    res = client.get(f"/api/v1/jobs/{job_id}/artifacts")
    assert res.status_code == 200
    return {a["kind"]: a["count"] for a in res.json()}


# --- services ---------------------------------------------------------------

def test_pdf_extract_kenexis_hp_separator():
    with pymupdf.open(SAMPLE_PDF) as pdf:
        vp = pdf_extract.extract_page(pdf[HP_SEPARATOR_PAGE - 1])
    text = " ".join(s.text for s in vp.spans)
    for tag in ("V-101", "PSV", "SDV"):
        assert tag in text
    assert pdf_extract.is_vector(vp, 20, 50)
    assert len(vp.segments) > 100
    assert all(0 <= x <= vp.width + 1 and 0 <= y <= vp.height + 1 for s in vp.spans for x, y in [s.bbox[:2]])


def test_rotated_pdf_page_coords_match_render():
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=612, height=792)
        page.insert_text((72, 100), "ROT-TAG", fontsize=24)
        page.set_rotation(90)
        vp = pdf_extract.extract_page(page)
        image, dpi = raster.render_page(page, 72, 40_000_000)
    assert (vp.width, vp.height) == (792, 612)  # displayed (rotated) size
    assert image.size == (792, 612)
    span = next(s for s in vp.spans if s.text == "ROT-TAG")
    x0, y0, x1, y1 = (round(v * dpi / 72) for v in span.bbox)
    assert 0 <= x0 < x1 <= image.width and 0 <= y0 < y1 <= image.height
    # Text pixels sit inside the span bbox, i.e. vector coords and render share one frame.
    assert image.convert("L").crop((x0, y0, x1, y1)).getextrema()[0] < 100


def test_scanned_pdf_is_not_vector():
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=612, height=792)
        page.insert_image(page.rect, filename=str(SAMPLE_PNG))
        vp = pdf_extract.extract_page(page)
    assert vp.word_count == 0
    assert not pdf_extract.is_vector(vp, 20, 50)


def test_tile_grid_covers_image_and_round_trips():
    w, h, size, overlap = 50, 30, 16, 4
    tiles = raster.tile_grid(w, h, size, overlap)
    covered = {(x, y) for x0, y0, x1, y1 in tiles for x in range(x0, x1) for y in range(y0, y1)}
    assert covered == {(x, y) for x in range(w) for y in range(h)}
    assert all(x1 - x0 <= size and y1 - y0 <= size and x1 <= w and y1 <= h for x0, y0, x1, y1 in tiles)

    rng = random.Random(0)
    for tile in tiles:
        for _ in range(20):
            x, y = rng.uniform(0, w), rng.uniform(0, h)
            assert raster.tile_to_page(tile, *raster.page_to_tile(tile, x, y)) == pytest.approx((x, y))

    # Kenexis page at 200 DPI: 4 x 3 tiles, last row/column snapped to the edge.
    big = raster.tile_grid(3403, 2203, 1024, 128)
    assert len(big) == 12 and big[-1] == (2379, 1179, 3403, 2203)
    assert raster.tile_grid(500, 400, 1024, 128) == [(0, 0, 500, 400)]


@pytest.mark.parametrize("size,overlap", [(0, 0), (100, 100), (100, -1)])
def test_tile_grid_rejects_bad_params(size, overlap):
    with pytest.raises(ValueError):
        raster.tile_grid(100, 100, size, overlap)


def test_fit_dpi_respects_pixel_cap():
    assert raster.fit_dpi(1224.75, 792.75, 200, 40_000_000) == 200
    dpi = raster.fit_dpi(1224.75, 792.75, 600, 40_000_000)
    assert dpi < 600
    with pymupdf.open(SAMPLE_PDF) as pdf:
        image, used = raster.render_page(pdf[0], 600, 40_000_000)
    assert used == dpi and image.width * image.height <= 40_000_000


# --- API: raster path -------------------------------------------------------

def _jpg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.open(SAMPLE_PNG).convert("RGB").save(buf, "JPEG", quality=85)
    return buf.getvalue()


@pytest.mark.parametrize("name,content", [
    (SAMPLE_PNG.name, SAMPLE_PNG.read_bytes()),
    ("sample.jpg", _jpg_bytes()),
])
def test_ingest_image(client, project_id, name, content):
    job_id = _job(client, project_id, name, content)
    res = client.post(f"/api/v1/jobs/{job_id}/ingest")
    assert res.status_code == 200
    assert res.json()["state"] == "ingested" and res.json()["error"] is None
    assert _kinds(client, job_id) == {"ingest": 1, "page": 1, "tile": 12}
    assert "path" not in client.get(f"/api/v1/jobs/{job_id}/artifacts").text

    data = _ingest_json(client, job_id)
    page = data["pages"][0]
    assert data["source_kind"] == name.rsplit(".", 1)[1]
    assert page["unit"] == "px" and not page["is_vector"]
    assert (page["image"]["width"], page["image"]["height"]) == (3403, 2203)
    assert page["image"]["scale"] == 1

    img = client.get(f"/api/v1/jobs/{job_id}/page/1.png")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(img.content)).size == (3403, 2203)

    settings = client.app.state.settings
    tiles = sorted((_data_dir(client) / storage.WORK / job_id / "tiles").glob("*.png"))
    assert len(tiles) == 12
    for path, tile in zip(sorted(tiles, key=lambda p: int(p.stem.split("_")[1])), page["tiles"]):
        with Image.open(path) as t:
            x0, y0, x1, y1 = tile["box"]
            assert t.size == (x1 - x0, y1 - y0)
            assert t.width <= settings.tile_size and t.height <= settings.tile_size
    assert 3403 * 2203 <= settings.render_max_pixels


def test_ingest_image_downscaled_to_render_cap(make_client):
    client = make_client(render_max_pixels=2_000_000)
    project_id = client.post("/api/v1/projects", json={"name": "Cap"}).json()["id"]
    job_id = _job(client, project_id, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes())
    assert client.post(f"/api/v1/jobs/{job_id}/ingest").status_code == 200
    page = _ingest_json(client, job_id)["pages"][0]
    assert page["image"]["width"] * page["image"]["height"] <= 2_000_000
    assert page["image"]["scale"] < 1 and (page["width"], page["height"]) == (3403, 2203)


# --- API: vector PDF path ---------------------------------------------------

def test_ingest_kenexis_pdf(client, project_id):
    job_id = _job(client, project_id, SAMPLE_PDF.name, SAMPLE_PDF.read_bytes())
    res = client.post(f"/api/v1/jobs/{job_id}/ingest")
    assert res.status_code == 200 and res.json()["state"] == "ingested"

    data = _ingest_json(client, job_id)
    assert data["source_kind"] == "pdf" and len(data["pages"]) == 7
    page = data["pages"][HP_SEPARATOR_PAGE - 1]
    assert page["number"] == HP_SEPARATOR_PAGE and page["unit"] == "pt" and page["is_vector"]
    texts = [s["text"] for s in page["spans"]]
    assert "V-101" in texts
    assert any("PSV" in t for t in texts) and any("SDV" in t for t in texts)
    assert len(page["segments"]) > 100
    assert page["image"]["dpi"] == 200 and page["image"]["scale"] == pytest.approx(200 / 72)
    scale, img_w, img_h = page["image"]["scale"], page["image"]["width"], page["image"]["height"]
    for span in page["spans"]:
        x0, y0, x1, y1 = (v * scale for v in span["bbox"])
        assert -1 <= x0 <= x1 <= img_w + 1 and -1 <= y0 <= y1 <= img_h + 1
    assert (page["image"]["width"], page["image"]["height"]) == (3403, 2203)  # = pids/01 size

    kinds = _kinds(client, job_id)
    assert kinds["ingest"] == 1 and kinds["page"] == 7
    assert kinds["tile"] == sum(len(p["tiles"]) for p in data["pages"])

    assert client.get(f"/api/v1/jobs/{job_id}/page/{HP_SEPARATOR_PAGE}.png").status_code == 200
    for bad in ("0", "8", "-1"):
        assert client.get(f"/api/v1/jobs/{job_id}/page/{bad}.png").status_code == 404
    assert client.get(f"/api/v1/jobs/{job_id}/page/x.png").status_code == 422


# --- states, re-run, failure, cleanup -----------------------------------------

def test_ingest_rerun_and_state_rules(client, project_id):
    job_id = _job(client, project_id, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes())
    work = _data_dir(client) / storage.WORK / job_id
    assert client.post(f"/api/v1/jobs/{job_id}/ingest").status_code == 200
    stale = work / "tiles" / "stale.png"
    stale.write_bytes(b"x")

    assert client.post(f"/api/v1/jobs/{job_id}/ingest").status_code == 200  # re-run from ingested
    assert not stale.exists()
    assert _kinds(client, job_id) == {"ingest": 1, "page": 1, "tile": 12}

    with client.app.state.session_factory() as db:
        db.get(Job, uuid.UUID(job_id)).state = "built"
        db.commit()
    assert client.post(f"/api/v1/jobs/{job_id}/ingest").status_code == 409

    assert client.post(f"/api/v1/jobs/{MISSING}/ingest").status_code == 404
    assert client.get(f"/api/v1/jobs/{MISSING}/artifacts").status_code == 404
    assert client.get(f"/api/v1/jobs/{MISSING}/page/1.png").status_code == 404


def test_ingest_failure_sets_failed(client, project_id):
    doc = upload(client, project_id, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes()).json()
    job_id = client.post("/api/v1/jobs", json={"document_id": doc["id"]}).json()["id"]
    for f in (_data_dir(client) / storage.UPLOADS).iterdir():
        f.unlink()  # source file vanished

    res = client.post(f"/api/v1/jobs/{job_id}/ingest")
    assert res.status_code == 500
    assert res.json()["detail"] == "Internal server error." and "error_id" in res.json()
    job = client.get(f"/api/v1/jobs/{job_id}").json()
    assert job["state"] == "failed" and job["error"] == "Ingest failed."
    assert _kinds(client, job_id) == {}
    assert not (_data_dir(client) / storage.WORK / job_id).exists()


def test_ingest_cleanup_error_sets_failed(client, project_id, monkeypatch):
    job_id = _job(client, project_id, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes())
    assert client.post(f"/api/v1/jobs/{job_id}/ingest").status_code == 200

    def locked(*_args):
        raise PermissionError("file in use")

    monkeypatch.setattr(ingest_step.storage, "delete_job_work", locked)
    assert client.post(f"/api/v1/jobs/{job_id}/ingest").status_code == 500
    job = client.get(f"/api/v1/jobs/{job_id}").json()
    assert job["state"] == "failed" and job["error"] == "Ingest failed."
    assert _kinds(client, job_id) == {}


@pytest.mark.parametrize("overrides", [
    {"tile_size": 512, "tile_overlap": 512},
    {"tile_size": 0},
    {"render_dpi": 0},
    {"render_max_pixels": 10},
])
def test_ingest_settings_validated(tmp_path, overrides):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, data_dir=tmp_path, **overrides)


def test_project_delete_removes_work_dir(client, project_id):
    job_id = _job(client, project_id, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes())
    assert client.post(f"/api/v1/jobs/{job_id}/ingest").status_code == 200
    work = _data_dir(client) / storage.WORK / job_id
    assert work.is_dir()
    assert client.delete(f"/api/v1/projects/{project_id}").status_code == 204
    assert not work.exists()


# --- PIDGraph schema ---------------------------------------------------------

GRAPH = {
    "nodes": [
        {"id": "n1", "tag": "V-101", "kind": "equipment", "subtype": "separator_h",
         "bbox": {"page": 1, "x0": 10, "y0": 10, "x1": 200, "y1": 90}},
        {"id": "n2", "tag": "PSV-1011", "kind": "valve", "attrs": {"set_psig": 1440}},
    ],
    "edges": [{"id": "e1", "from": "n1", "to": "n2", "size": '2"'}],
    "meta": {"sheet_title": "HP Separator", "drawing_no": "SHT 1"},
}


def test_pidgraph_valid_round_trip():
    graph = PIDGraph.model_validate(GRAPH)
    assert graph.edges[0].from_ == "n1"
    assert PIDGraph.model_validate(graph.model_dump(by_alias=True)) == graph


@pytest.mark.parametrize("mutate", [
    lambda g: g["nodes"][0].update(color="red"),                    # extra field
    lambda g: g["nodes"][1].update(id="n1"),                        # duplicate node id
    lambda g: g["edges"][0].update(to="n9"),                        # unknown node
    lambda g: g["nodes"][0].update(kind="pump"),                    # bad kind
    lambda g: g["nodes"][0]["bbox"].update(x1=5),                   # x1 < x0
    lambda g: g["nodes"][0]["bbox"].update(page=0),                 # page is 1-based
    lambda g: g["edges"].append(dict(g["edges"][0])),               # duplicate edge id
    lambda g: g["nodes"][1].update(attrs={"x": {"nested": 1}}),     # attrs are scalars only
])
def test_pidgraph_rejects_bad_input(mutate):
    graph = json.loads(json.dumps(GRAPH))
    mutate(graph)
    with pytest.raises(ValidationError):
        PIDGraph.model_validate(graph)
