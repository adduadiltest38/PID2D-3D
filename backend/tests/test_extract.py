"""Extractor agent + extract step + graph API. LLM HTTP is mocked (httpx2.MockTransport); no real calls."""
import io
import json
import threading

import httpx2
import pymupdf
import pytest
from PIL import Image
from sqlalchemy import select

from app.agents.base import INJECTION_GUARD, OPEN_TAG
from app.agents.extractor import (
    PageGraph,
    XEdge,
    XGraph,
    XNode,
    overlap_ratio,
    span_lines,
    tag_key,
    to_page_box,
)
from app.agents.llm_client import LLMClient
from app.db.models import Artifact, LLMCall
from app.schemas.graph import NodeKind
from app.schemas.ingest import PageImage, PageIngest, TextSpan
from tests.conftest import SAMPLE_PDF, upload
from tests.test_llm_client import KEY, VISION, completion

HP_SEPARATOR_PAGE = 3


def node(id, kind="valve", box=(100, 100, 200, 200), tag=None, subtype=None) -> dict:
    return {"id": id, "tag": tag, "kind": kind, "subtype": subtype, "box_2d": list(box)}


def edge(a, b, service=None) -> dict:
    return {"source": a, "target": b, "service": service, "line_tag": None, "size": None}


def reply(nodes=(), edges=(), title=None) -> str:
    return json.dumps({"sheet_title": title, "drawing_no": None, "nodes": list(nodes), "edges": list(edges)})


def xgraph(nodes=(), edges=()) -> XGraph:
    return XGraph.model_validate_json(reply(nodes, edges))


class FakeOpenRouter:
    """Thread-safe fake: `answer(body)` builds each reply; records request bodies."""

    def __init__(self, answer):
        self.answer = answer
        self.bodies: list[dict] = []
        self._lock = threading.Lock()

    def __call__(self, request: httpx2.Request):
        body = json.loads(request.content)
        with self._lock:
            self.bodies.append(body)
        result = self.answer(body)
        return result if isinstance(result, httpx2.Response) else completion(result, prompt=100, out=50)


def user_text(body: dict) -> str:
    return body["messages"][1]["content"][0]["text"]


def images(body: dict) -> list[str]:
    return [p for p in body["messages"][1]["content"] if p["type"] == "image_url"]


@pytest.fixture
def app_client(make_client):
    return make_client(openrouter_api_key=KEY, openrouter_model_vision=VISION, openrouter_model_text="test/text")


def use_fake(tc, fake: FakeOpenRouter) -> None:
    state = tc.app.state
    state.llm_client = LLMClient(
        state.settings, state.session_factory, http_client=httpx2.Client(transport=httpx2.MockTransport(fake))
    )


def png_bytes(w: int, h: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "PNG")
    return buf.getvalue()


def ingested_job(tc, name: str, content: bytes) -> str:
    pid = tc.post("/api/v1/projects", json={"name": "X"}).json()["id"]
    doc = upload(tc, pid, name, content).json()
    job_id = tc.post("/api/v1/jobs", json={"document_id": doc["id"]}).json()["id"]
    assert tc.post(f"/api/v1/jobs/{job_id}/ingest").status_code == 200
    return job_id


def hp_separator_pdf() -> bytes:
    with pymupdf.open(SAMPLE_PDF) as src, pymupdf.open() as one:
        one.insert_pdf(src, from_page=HP_SEPARATOR_PAGE - 1, to_page=HP_SEPARATOR_PAGE - 1)
        return one.tobytes()


# --- pure helpers -------------------------------------------------------------

def test_to_page_box_maps_normalized_yx_box_into_frame():
    # [ymin, xmin, ymax, xmax] 0-1000 on a tile at (1000, 500) sized 400 x 200
    assert to_page_box([500, 250, 1000, 750], (1000, 500, 400, 200)) == (1100, 600, 1300, 700)
    assert to_page_box([0, 0, 1200, 1000], (0, 0, 10, 10)) == (0, 0, 10, 10)  # clamped
    assert to_page_box([10, 10, 5, 20], (0, 0, 10, 10)) is None  # ymax < ymin
    assert to_page_box([1, 2, 3], (0, 0, 10, 10)) is None


def test_tag_key_and_overlap():
    assert tag_key("PT-101A") == tag_key("pt 101a") == tag_key("PT101A") == "PT101A"
    assert tag_key(None) == ""
    assert overlap_ratio((0, 0, 10, 10), (5, 5, 10, 10)) == 1.0  # small box inside big one
    assert overlap_ratio((0, 0, 10, 10), (10, 0, 20, 10)) == 0.0
    assert overlap_ratio((0, 0, 10, 10), None) == 0.0


def test_page_graph_merges_tiles_by_tag_and_overlap():
    pg = PageGraph(1)
    left, right = (0, 0, 600, 600), (500, 0, 600, 600)  # two tiles overlapping by 100 px
    pg.add(xgraph(
        [node("a", "equipment", (0, 0, 1000, 1000), "V-101"), node("v", "valve", (500, 900, 600, 1000))],
        [edge("a", "v")],
    ), left)
    pg.add(xgraph(
        [node("b", "equipment", (0, 0, 500, 500), "v 101"),  # same tag, different box -> same node
         node("w", "valve", (500, 0, 600, 150), None),  # mostly overlaps the left tile's valve -> same node
         node("o1", "connector", (0, 0, 10, 10), "OBL"), node("o2", "connector", (900, 900, 1000, 1000), "OBL")],
        [edge("b", "w"), edge("w", "o1"), edge("w", "ghost"), edge("o2", "o2")],
    ), right)
    assert [(n.kind, n.tag) for n in pg.nodes] == [
        ("equipment", "V-101"), ("valve", None), ("connector", "OBL"), ("connector", "OBL"),
    ]
    assert pg.nodes[1].box == (540, 300, 600, 360)  # kept from the first reply
    assert len(pg.edges) == 2  # a-v (seen twice) + v-o1
    assert pg.dropped_edges == 2  # unknown id + self loop


def test_page_graph_keeps_different_tags_apart_and_normalizes_signal():
    pg = PageGraph(1)
    pg.add(xgraph(
        [node("a", "instrument", (0, 0, 100, 100), "PT-1"), node("b", "instrument", (0, 0, 100, 100), "PT-2")],
        [edge("a", "b", " Signal ")],
    ), (0, 0, 1000, 1000))
    assert len(pg.nodes) == 2
    (e,) = pg.edges.values()
    assert e["service"] == "signal"


def test_span_lines_normalizes_to_page_image():
    page = PageIngest(
        number=1, width=500, height=250, unit="pt", is_vector=True, word_count=3, drawing_items=60,
        spans=[TextSpan(text=" V-101 \n", bbox=(50, 25, 100, 50), size=9, font="f"),
               TextSpan(text="   ", bbox=(0, 0, 1, 1), size=9, font="f")],
        segments=[], rects=[], curves=[],
        image=PageImage(width=1000, height=500, dpi=144, scale=2.0), tiles=[],
    )
    assert span_lines(page, 100) == "[100,100,200,200] V-101"
    assert span_lines(page, 0) == ""


def test_xgraph_schema_is_strict_mode_friendly():
    from app.agents.llm_client import strict_json_schema

    text = json.dumps(strict_json_schema(XGraph))
    for word in ("minimum", "maxLength", "pattern", "oneOf", "minItems", "format"):
        assert word not in text
    assert XNode.model_fields.keys() >= {"box_2d"} and XEdge.model_fields.keys() >= {"source", "target"}


# --- extract step via API -----------------------------------------------------

def test_extract_raster_overview_plus_tiles(app_client):
    tc = app_client
    job_id = ingested_job(tc, "p.png", png_bytes(2000, 1500))  # 1024/128 tiles -> 3 x 2 = 6

    def answer(body):
        text = user_text(body)
        if text.startswith(f"{OPEN_TAG}\nWhole page"):
            return reply([node("s", "equipment", (100, 100, 900, 500), "V-101", "separator_h"),
                          node("c", "connector", (0, 0, 50, 50), "OBL")],
                         [edge("s", "c")], title="HP Separator")
        return reply([node("t", "equipment", (0, 0, 1000, 1000), "V-101"),
                      node("p", "instrument", (100, 100, 200, 200), "PT-101")], [edge("t", "p")])

    fake = FakeOpenRouter(answer)
    use_fake(tc, fake)
    res = tc.post(f"/api/v1/jobs/{job_id}/extract")
    assert res.status_code == 200 and res.json()["state"] == "extracted"

    assert len(fake.bodies) == 7
    for body in fake.bodies:
        assert body["model"] == VISION
        assert body["response_format"]["json_schema"]["name"] == "XGraph"
        assert body["messages"][0]["content"].endswith(INJECTION_GUARD)
        assert user_text(body).startswith(OPEN_TAG) and len(images(body)) == 1
        assert body["max_tokens"] <= tc.app.state.settings.extractor_max_tokens
        assert "reasoning" not in body

    graph = tc.get(f"/api/v1/jobs/{job_id}/graph").json()
    tags = sorted(n["tag"] for n in graph["nodes"])
    assert tags == ["OBL", "PT-101", "V-101"]  # V-101 seen in 7 replies, PT-101 in 6 overlapping tiles
    assert graph["meta"]["sheet_title"] == "HP Separator" and graph["meta"]["source"] == "p.png"
    sep = next(n for n in graph["nodes"] if n["tag"] == "V-101")
    assert sep["bbox"] == {"page": 1, "x0": 200.0, "y0": 150.0, "x1": 1000.0, "y1": 1350.0}
    assert sep["subtype"] == "separator_h"
    assert {(e["from"], e["to"]) for e in graph["edges"]} >= {(sep["id"], "n2")}
    assert all(e["from"] != e["to"] for e in graph["edges"])
    kinds = {a["kind"]: a["count"] for a in tc.get(f"/api/v1/jobs/{job_id}/artifacts").json()}
    assert kinds["graph_raw"] == 1

    # Re-run: every call is a cache hit, nothing billed twice, still one graph artifact.
    with tc.app.state.session_factory() as db:
        billed = db.scalars(select(LLMCall)).all()
    assert len(billed) == 7 and all(r.job_id is not None for r in billed)
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").status_code == 200
    assert len(fake.bodies) == 7
    with tc.app.state.session_factory() as db:
        assert len(db.scalars(select(LLMCall)).all()) == 7
        assert len(db.scalars(select(Artifact).where(Artifact.kind == "graph_raw")).all()) == 1
    assert tc.get(f"/api/v1/jobs/{job_id}/graph").json() == graph


def test_extract_vector_pdf_sends_text_and_one_image(app_client):
    tc = app_client
    job_id = ingested_job(tc, "hp.pdf", hp_separator_pdf())
    fake = FakeOpenRouter(lambda body: reply([node("s", "equipment", (360, 320, 620, 680), "V-101")]))
    use_fake(tc, fake)
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").status_code == 200

    (body,) = fake.bodies  # vector page: a single call
    text = user_text(body)
    assert "Text on this page:" in text and "] V-101" in text and "] PT\n" in text
    assert len(images(body)) == 1
    url = images(body)[0]["image_url"]["url"]
    import base64

    with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as im:
        assert max(im.size) == tc.app.state.settings.extractor_image_max_px and im.mode == "L"
    (n,) = tc.get(f"/api/v1/jobs/{job_id}/graph").json()["nodes"]
    assert n["bbox"]["page"] == 1 and n["bbox"]["x0"] == pytest.approx(0.32 * 3403, abs=1)


def test_extract_state_rules(app_client):
    tc = app_client
    missing = "00000000-0000-0000-0000-000000000000"
    assert tc.post(f"/api/v1/jobs/{missing}/extract").status_code == 404
    assert tc.get(f"/api/v1/jobs/{missing}/graph").status_code == 404

    pid = tc.post("/api/v1/projects", json={"name": "X"}).json()["id"]
    doc = upload(tc, pid, "a.png", png_bytes(64, 64)).json()
    job_id = tc.post("/api/v1/jobs", json={"document_id": doc["id"]}).json()["id"]
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").status_code == 409  # not ingested
    assert tc.get(f"/api/v1/jobs/{job_id}/graph").status_code == 404


def test_invalid_reply_fails_job_without_graph(app_client):
    tc = app_client
    job_id = ingested_job(tc, "a.png", png_bytes(64, 64))
    use_fake(tc, FakeOpenRouter(lambda body: '{"nodes": "nope"}'))
    res = tc.post(f"/api/v1/jobs/{job_id}/extract")
    assert res.status_code == 500 and "nope" not in res.text
    job = tc.get(f"/api/v1/jobs/{job_id}").json()
    assert job["state"] == "failed" and job["error"] == "Extraction failed: invalid model reply."
    assert tc.get(f"/api/v1/jobs/{job_id}/graph").status_code == 404

    # failed with ingest output -> extract may run again
    use_fake(tc, FakeOpenRouter(lambda body: reply([node("a", "valve")])))
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").json()["state"] == "extracted"


def test_budget_exceeded_stops_extraction(make_client):
    tc = make_client(openrouter_api_key=KEY, openrouter_model_vision=VISION,
                     job_token_budget=120, extractor_concurrency=1)
    job_id = ingested_job(tc, "p.png", png_bytes(2000, 1500))
    fake = FakeOpenRouter(lambda body: reply([node("a", "valve")]))  # 150 tokens per reply
    use_fake(tc, fake)
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").status_code == 500
    assert len(fake.bodies) == 1
    job = tc.get(f"/api/v1/jobs/{job_id}").json()
    assert job["state"] == "failed" and job["error"] == "Extraction stopped: job token budget used up."


def test_missing_key_fails_cleanly(make_client):
    tc = make_client(openrouter_model_vision=VISION)  # no API key
    job_id = ingested_job(tc, "a.png", png_bytes(64, 64))
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").status_code == 500
    assert tc.get(f"/api/v1/jobs/{job_id}").json()["error"] == "Extraction failed: LLM is not configured."


def test_reasoning_effort_and_prompt_version_from_settings(make_client, tmp_path):
    tc = make_client(openrouter_api_key=KEY, openrouter_model_vision=VISION, extractor_reasoning_effort="low")
    job_id = ingested_job(tc, "a.png", png_bytes(64, 64))
    fake = FakeOpenRouter(lambda body: reply())
    use_fake(tc, fake)
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").status_code == 200
    assert fake.bodies[0]["reasoning"] == {"effort": "low"}
    with tc.app.state.session_factory() as db:
        assert db.scalars(select(LLMCall.prompt_version)).all() == ["extractor.v3"]

    bad = make_client(openrouter_api_key=KEY, openrouter_model_vision=VISION, extractor_prompt_version=99)
    job_id = ingested_job(bad, "a.png", png_bytes(64, 64))
    use_fake(bad, FakeOpenRouter(lambda body: reply()))
    assert bad.post(f"/api/v1/jobs/{job_id}/extract").status_code == 500  # no prompts/extractor.v99.md
    assert bad.get(f"/api/v1/jobs/{job_id}").json()["error"] == "Extraction failed."


def test_eval_matches_by_tag_then_position():
    from app.schemas.graph import PIDGraph
    from tools.eval_extract import evaluate

    def g(nodes, edges=()):
        return PIDGraph.model_validate({
            "nodes": [{"id": i, "tag": t, "kind": k, "bbox": {"page": 1, "x0": x, "y0": y, "x1": x + 10, "y1": y + 10}}
                      for i, t, k, x, y in nodes],
            "edges": [{"id": f"e{j}", "from": a, "to": b, **({"service": s} if s else {})}
                      for j, (a, b, s) in enumerate(edges)],
        })

    truth = g([("t1", "PT-1", "instrument", 0, 0), ("t2", None, "valve", 100, 0), ("t3", None, "valve", 300, 0)],
              [("t1", "t2", None), ("t2", "t3", None), ("t1", "t3", "signal")])
    pred = g([("p1", "pt 1", "instrument", 500, 500),  # tag match despite far away
              ("p2", None, "valve", 105, 3),  # position match
              ("p3", None, "instrument", 300, 0),  # wrong kind -> no match
              ("p4", None, "valve", 200, 0)],
             [("p1", "p4", None), ("p4", "p2", None)])
    r = evaluate(pred, truth, tol=20)
    assert r["nodes"]["matched"] == 2 and r["nodes"]["recall"] == pytest.approx(2 / 3)
    assert r["nodes"]["precision"] == 0.5 and r["tag_accuracy"] == 1.0
    pe = r["process_edges"]
    assert pe["recall"] == 0.0 and pe["recall_2hop"] == 0.5  # t1-t2 via p4; t2-t3 has unmatched t3
    assert pe["precision"] == 0.0 and r["signal_edges"]["truth"] == 1
    assert r["missed"] == ["t3"]
    assert NodeKind.valve in {NodeKind(k) for k in r["per_kind"]}


def test_cache_key_reasoning_only_when_set():
    from app.agents.llm_client import cache_key

    args = ("m", "p.v1", [{"role": "user", "content": "x"}], {"type": "object"})
    assert cache_key(*args) == cache_key(*args, None)  # keys from before the option stay valid
    assert cache_key(*args, {"effort": "low"}) != cache_key(*args)


def test_equipment_fragments_from_tiles_merge_into_one_outline():
    pg = PageGraph(1)
    pg.add(xgraph([node("a", "equipment", (0, 0, 1000, 600), subtype="heater")]), (0, 0, 1000, 1000))
    pg.add(xgraph([node("b", "equipment", (0, 500, 1000, 1000), subtype="vessel")]), (0, 0, 1000, 1000))  # 20%
    pg.add(xgraph([node("c", "equipment", (0, 0, 100, 100), subtype="pump")]), (2000, 0, 1000, 1000))
    assert [(n.subtype, n.box) for n in pg.nodes] == [("heater", (0, 0, 1000, 1000)), ("pump", (2000, 0, 2100, 100))]


def test_tag_cut_by_tile_edge_merges_and_keeps_full_tag():
    pg = PageGraph(1)
    pg.add(xgraph([node("a", "instrument", (0, 0, 100, 100), "LT")]), (0, 0, 1000, 1000))
    pg.add(xgraph([node("b", "instrument", (0, 0, 100, 100), "LT-101B"),
                   node("c", "instrument", (0, 0, 100, 100), "PT-7")]), (0, 0, 1000, 1000))
    assert [n.tag for n in pg.nodes] == ["LT-101B", "PT-7"]
