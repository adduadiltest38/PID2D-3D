"""Rules, validator + spec agents, defaults, validate step + API. LLM HTTP is mocked; no real calls."""
import json
import uuid

import httpx2
import pytest
from sqlalchemy import select

from app.agents.llm_client import LLMClient, strict_json_schema
from app.agents.spec import XRead, XSpec, XSpecItem, from_spec_reply, parse_size
from app.agents.validator import XFix, XFixes, apply_fixes
from app.db.models import Artifact
from app.pipeline import rules
from app.pipeline.defaults import equipment_defaults, parse_line_size, valve_defaults, valve_length_m
from app.schemas.graph import Edge, PIDGraph
from app.schemas.validation import FixOp, IssueCode, Severity
from tests.test_extract import FakeOpenRouter, edge, hp_separator_pdf, ingested_job, node, png_bytes, reply, user_text
from tests.test_llm_client import KEY, VISION

TEXT = "test/text"


def graph(nodes, edges=()) -> PIDGraph:
    return PIDGraph.model_validate({
        "nodes": [{"id": i, "kind": k, "tag": t, "subtype": s} for i, k, t, s in nodes],
        "edges": [{"id": f"e{n}", "from": a, "to": b, "service": svc, "size": size}
                  for n, (a, b, svc, size) in enumerate(edges, 1)],
    })


def codes(issues) -> list[tuple[str, list[str]]]:
    return [(i.code.value, i.node_ids) for i in issues]


# A small graph with one of each problem; n1-n4 + n9 are clean.
BROKEN = (
    [("n1", "equipment", "V-101", "separator_h"), ("n2", "valve", "PV-101", "control"),
     ("n3", "connector", "OBL", None), ("n4", "instrument", "PT-101", "PT"),
     ("n5", "instrument", "PT-101", "PT"),  # duplicate tag
     ("n6", "instrument", "QQZ-7", None),  # odd but valid ISA letters; signal edge only: not isolated
     ("n7", "instrument", "C-100", None),  # unknown ISA prefix "C"
     ("n8", "connector", None, None),  # no label + isolated
     ("n9", "valve", None, "gate")],  # dead end
    [("n1", "n2", None, '8"'), ("n2", "n3", None, '8"'), ("n4", "n1", None, None), ("n5", "n1", None, None),
     ("n6", "n2", "signal", None), ("n7", "n1", None, None), ("n9", "n1", None, None)],
)


# --- rules ----------------------------------------------------------------------

def test_rules_find_each_problem_once():
    issues = rules.check(graph(*BROKEN))
    assert codes(issues) == [
        ("duplicate_tag", ["n4", "n5"]),
        ("unknown_prefix", ["n7"]),
        ("isolated_node", ["n8"]),
        ("connector_no_target", ["n8"]),
        ("dangling_edge", ["n9"]),
    ]
    dangling = issues[-1]
    assert dangling.severity == Severity.info and dangling.edge_ids == ["e7"]
    assert not rules.llm_eligible(dangling) and all(rules.llm_eligible(i) for i in issues[:-1])


def test_rules_clean_graph_has_no_issues():
    nodes, edges = BROKEN
    clean = graph(nodes[:4], [e for e in edges if {e[0], e[1]} <= {"n1", "n2", "n3", "n4"}])
    assert rules.check(clean) == []


@pytest.mark.parametrize("kind,tag,ok", [
    ("instrument", "PT-101A", True), ("instrument", "PIC-101B", True), ("instrument", "FQI-101", True),
    ("instrument", "LG-101A", True), ("instrument", "TC-01", True), ("instrument", "HS-100", True),
    ("instrument", "FR", True), ("instrument", "C-100", False), ("instrument", "PT 1O1 X Y", False),
    ("valve", "PSV-1011", True), ("valve", "SDV-101", True), ("valve", "PV-101A", True),
    ("valve", "LV-101A", True), ("valve", "ESD-01", True), ("valve", "PCV-01", True), ("valve", "XV-9", True),
    ("valve", "PT-101", False), ("valve", "ZZZZZ-1", False),
    ("equipment", "V-101", True), ("equipment", "P-104A", True), ("equipment", "TK 200", True),
    ("equipment", "CIRCULATING OIL HEATER", False), ("equipment", "P-101A/B", True), ("equipment", "E-101 A", True),
    ("instrument", "PT-101A/B", True),
    ("connector", "2758 kPa FUEL GAS FROM PLANT", True), ("other", "anything", True),
])
def test_isa_prefix_check(kind, tag, ok):
    (n,) = graph([("n1", kind, tag, None)]).nodes
    assert (rules.prefix_problem(n) is None) == ok


# --- spec regex + defaults --------------------------------------------------------

@pytest.mark.parametrize("text,diameter,length,orient", [
    ('SIZE: 60" I.D. (1.52 M) X 18\'-6" S/S (5.64 M)', 1.52, 5.64, None),  # Kenexis V-101
    ('SIZE: 42" I.D. (1.07 M) X 13\'-6" S/S (4.11 M)', 1.07, 4.11, None),  # Kenexis V-102
    ('SIZE: 60" I.D. X 18\'-6" S/S', 1.524, 5.639, None),  # imperial only
    ("SIZE: 18'-6\" S/S X 60\" I.D.", 1.524, 5.639, None),  # diameter written second
    ("1500 MM ID x 4500 MM T/T", 1.5, 4.5, None),
    ("DIA 2.4 M X 6 M HIGH", 2.4, 6.0, "vertical"),
    ('SIZE: 60 1/2" I.D. X 18\'-6 1/2" S/S', 1.537, 5.652, None),  # fractional inches
])
def test_parse_size(text, diameter, length, orient):
    d = parse_size(text)
    assert (d.diameter_m, d.length_m, d.orientation) == (pytest.approx(diameter), pytest.approx(length), orient)


@pytest.mark.parametrize("text", [
    "CAPACITY: 100 GPM (0.38 SCM) @ 2200 PSIG (151.7 BAR)", "DESIGN: 1200 PSIG (82.7 BAR)/FV AT 300F",
    'SIZE: 60" I.D.', "SIZE: 0 M X 5 M", "SIZE: 500 M X 5 M", "",
])
def test_parse_size_rejects_non_sizes(text):
    assert parse_size(text) is None


def test_spec_reply_range_checked():
    assert from_spec_reply(XSpecItem(tag="V", diameter_m=1.5, length_m=6, orientation=None)).length_m == 6
    assert from_spec_reply(XSpecItem(tag="V", diameter_m=1.5, length_m=None, orientation=None)) is None
    assert from_spec_reply(XSpecItem(tag="V", diameter_m=1e6, length_m=6, orientation=None)) is None


def test_defaults():
    assert equipment_defaults("separator_h") == {"diameter_m": 1.5, "length_m": 4.5, "orientation": "horizontal"}
    assert equipment_defaults("pump")["height_m"] == 0.8
    assert equipment_defaults("tank")["orientation"] == "vertical"
    assert equipment_defaults(None) == equipment_defaults("mystery") == {"length_m": 1.0, "width_m": 1.0, "height_m": 1.0}
    assert [parse_line_size(s) for s in ('8"', "1-1/2\"", "88,9 mm O.D.", "6", "4 IN", "P-1", None, "DN150", "150")] == \
        [8, 1.5, 3.5, 6, 4, None, None, 5.91, None]
    assert valve_length_m(8) == 0.292 and valve_length_m(5) == 0.229 and valve_length_m(0.25) == 0.108
    assert valve_length_m(24) == pytest.approx(0.61)
    e = [Edge.model_validate({"id": "a", "from": "v", "to": "x", "size": '4"'}),
         Edge.model_validate({"id": "b", "from": "v", "to": "y", "size": '8"'}),
         Edge.model_validate({"id": "c", "from": "v", "to": "z", "size": '14"', "service": "signal"})]
    assert valve_defaults(e) == {"line_size_in": 8, "length_m": 0.292}
    assert valve_defaults([]) == {"line_size_in": 2.0, "length_m": 0.178}


def test_reply_schemas_are_strict_mode_friendly():
    for schema in (XFixes, XRead, XSpec):
        text = json.dumps(strict_json_schema(schema))
        for word in ("minimum", "maxLength", "pattern", "oneOf", "minItems", "format"):
            assert word not in text


# --- fix application --------------------------------------------------------------

def fix(issue, op, node_id=None, edge_id=None, value=None, reason=None) -> XFix:
    return XFix(issue=issue, op=op, node_id=node_id, edge_id=edge_id, value=value, reason=reason)


def test_apply_fixes_only_in_scope_and_valid():
    g = graph(*BROKEN)
    flagged = [i for i in rules.check(g) if rules.llm_eligible(i)]  # 0 dup, 1 prefix, 2 isolated, 3 no target
    fixed, records = apply_fixes(g, flagged, [
        fix(0, FixOp.remove_node, "n5", reason="same balloon read twice"),
        fix(1, FixOp.set_kind, "n7", value="other"),
        fix(1, FixOp.set_subtype, "n7", value="corrosion   coupon"),
        fix(1, FixOp.set_tag, "n1", value="X"),  # n1 is not part of issue 1
        fix(2, FixOp.set_kind, "n8", value="pipe"),  # not a node kind
        fix(0, FixOp.set_tag, "n5", value="PT-101B"),  # n5 already removed
        fix(9, FixOp.remove_node, "n1"),  # no such issue
        fix(0, FixOp.remove_edge, edge_id="e1"),  # edge n1-n2 does not touch n4 / n5
        fix(0, FixOp.remove_edge, edge_id="e3"),  # n4-n1 touches n4, but is not an edge of the issue
        fix(1, FixOp.set_tag, "n7", value="x" * 300),  # cleaned to 200 chars, still valid
    ])
    assert [(r.op, r.status, r.why) for r in records] == [
        ("remove_node", "applied", None),
        ("set_kind", "applied", None),
        ("set_subtype", "applied", None),
        ("set_tag", "rejected", "node is not part of this issue"),
        ("set_kind", "rejected", "unknown kind"),
        ("set_tag", "rejected", "node not found (already removed)"),
        ("remove_node", "rejected", "unknown issue number"),
        ("remove_edge", "rejected", "edge is not part of this issue"),
        ("remove_edge", "rejected", "edge is not part of this issue"),
        ("set_tag", "applied", None),
    ]
    assert records[0].issue_code == IssueCode.duplicate_tag and records[0].reason == "same balloon read twice"
    nodes = {n.id: n for n in fixed.nodes}
    assert "n5" not in nodes and all("n5" not in (e.from_, e.to) for e in fixed.edges)
    assert (nodes["n7"].kind, nodes["n7"].subtype, len(nodes["n7"].tag)) == ("other", "corrosion coupon", 200)
    assert {e.id for e in fixed.edges} == {"e1", "e2", "e3", "e5", "e6", "e7"}  # e4 (n5-n1) went with n5
    assert records[1].old == "instrument" and records[1].new == "other"
    assert len(g.nodes) == 9  # input graph untouched


# --- validate step via API ----------------------------------------------------------

@pytest.fixture
def app_client(make_client):
    return make_client(openrouter_api_key=KEY, openrouter_model_vision=VISION, openrouter_model_text=TEXT)


def schema_name(body: dict) -> str:
    return body["response_format"]["json_schema"]["name"]


class Fake(FakeOpenRouter):
    """Routes by reply schema: XGraph (extract) / XFixes / XRead / XSpec."""

    def __init__(self, extract: str, **answers):
        self.answers = {"XGraph": extract, **answers}
        super().__init__(lambda body: self.answers[schema_name(body)])

    def calls(self, name: str) -> list[dict]:
        return [b for b in self.bodies if schema_name(b) == name]


def use(tc, fake) -> None:
    state = tc.app.state
    state.llm_client = LLMClient(state.settings, state.session_factory, sleep=lambda s: None,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(fake)))


def extracted_job(tc, fake, name="p.png", content=None) -> str:
    use(tc, fake)
    job_id = ingested_job(tc, name, content or png_bytes(800, 600))  # one tile: one extract call
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").json()["state"] == "extracted"
    return job_id


def xnodes(*items):
    return [node(i, k, (100 + 10 * n, 100, 150 + 10 * n, 200), t, s) for n, (i, k, t, s) in enumerate(items)]


CLEAN_EXTRACT = reply(
    xnodes(("s", "equipment", "V-101", "separator_h"), ("v", "valve", None, "gate"), ("c", "connector", "OBL", None)),
    [edge("s", "v"), edge("v", "c")],
)


def test_vector_pdf_v101_dims_from_datasheet_with_no_llm_calls(app_client):
    tc = app_client
    fake = Fake(CLEAN_EXTRACT)
    job_id = extracted_job(tc, fake, "hp.pdf", hp_separator_pdf())
    res = tc.post(f"/api/v1/jobs/{job_id}/validate")
    assert res.status_code == 200 and res.json()["state"] == "review"
    assert len(fake.bodies) == 1  # only the extract call: no flagged items, regex found the size

    nodes = {n["tag"]: n for n in tc.get(f"/api/v1/jobs/{job_id}/graph").json()["nodes"]}
    assert nodes["V-101"]["attrs"] == {
        "diameter_m": 1.52, "length_m": 5.64, "orientation": "horizontal", "dims_source": "datasheet",
    }
    valve = next(n for n in nodes.values() if n["kind"] == "valve")
    assert valve["attrs"] == {"line_size_in": 2.0, "length_m": 0.178, "dims_source": "default"}
    assert nodes["OBL"]["attrs"] == {}
    report = tc.get(f"/api/v1/jobs/{job_id}/issues").json()
    assert report["issues"] == report["raw_issues"] == [] and report["fixes"] == []
    assert report["llm"]["validator"] == report["llm"]["spec"] == "skipped" and report["llm"]["calls"] == 0


def put_raw(tc, job_id: str, g: PIDGraph) -> None:
    """Swap the job's graph.raw.json (the extractor merges same-tag nodes, so crafted graphs go here)."""
    with tc.app.state.session_factory() as db:
        artifact = db.scalar(select(Artifact).where(Artifact.job_id == uuid.UUID(job_id), Artifact.kind == "graph_raw"))
    (tc.app.state.settings.data_dir / artifact.path).write_text(g.model_dump_json(by_alias=True), encoding="utf-8")


def test_broken_graph_one_validator_call_with_only_flagged_items(app_client):
    tc = app_client
    fixes = {"fixes": [
        {"issue": 1, "op": "set_kind", "node_id": "n7", "edge_id": None, "value": "other", "reason": "coupon"},
        {"issue": 0, "op": "set_tag", "node_id": "n5", "edge_id": None, "value": "PT-102", "reason": None},
        {"issue": 0, "op": "remove_node", "node_id": "n1", "edge_id": None, "value": None, "reason": "nope"},
    ]}
    fake = Fake(CLEAN_EXTRACT, XFixes=json.dumps(fixes), XRead=json.dumps({"items": []}))
    job_id = extracted_job(tc, fake)
    put_raw(tc, job_id, graph(*BROKEN))
    assert tc.post(f"/api/v1/jobs/{job_id}/validate").json()["state"] == "review"

    (body,) = fake.calls("XFixes")  # one batched call
    assert body["model"] == TEXT and "image_url" not in json.dumps(body)
    text = user_text(body)
    assert "Issue 0: duplicate_tag" in text and "Issue 3: connector_no_target" in text
    assert "Issue 4" not in text and "dangling" not in text  # info-level: not sent
    described = {line.split()[1] for line in text.splitlines() if line.startswith("  node ")}
    assert described == {"n4", "n5", "n7", "n8"}  # only flagged nodes; neighbours appear as context only
    assert len(fake.calls("XRead")) == 1  # V-101 on a raster page: datasheet read

    report = tc.get(f"/api/v1/jobs/{job_id}/issues").json()
    assert [i["code"] for i in report["raw_issues"]] == [
        "duplicate_tag", "unknown_prefix", "isolated_node", "connector_no_target", "dangling_edge",
    ]
    assert [i["code"] for i in report["issues"]] == ["isolated_node", "connector_no_target", "dangling_edge"]
    assert [(f["op"], f["status"]) for f in report["fixes"]] == [
        ("set_kind", "applied"), ("set_tag", "applied"), ("remove_node", "rejected"),
    ]
    assert report["llm"]["validator"] == "ok" and report["llm"]["calls"] == 2
    validated = {n["id"]: n for n in tc.get(f"/api/v1/jobs/{job_id}/graph").json()["nodes"]}
    assert validated["n5"]["tag"] == "PT-102" and validated["n7"]["kind"] == "other" and "n1" in validated
    raw = {n["id"]: n for n in tc.get(f"/api/v1/jobs/{job_id}/graph?stage=raw").json()["nodes"]}
    assert raw["n5"]["tag"] == "PT-101" and raw["n7"]["kind"] == "instrument"  # original kept


def test_raster_datasheet_read_by_vision_then_regex(app_client):
    tc = app_client
    read = {"items": [{"tag": "V-101", "lines": ["HIGH PRESSURE SEPARATOR", 'SIZE: 60" I.D. (1.52 M) X 18\'-6" S/S (5.64 M)']}]}
    fake = Fake(CLEAN_EXTRACT, XRead=json.dumps(read))
    job_id = extracted_job(tc, fake)
    tc.post(f"/api/v1/jobs/{job_id}/validate")

    (body,) = fake.calls("XRead")
    assert body["model"] == VISION and "V-101" in user_text(body)
    assert body["reasoning"] == {"effort": "low"}  # spec_read_reasoning_effort default
    assert sum(p["type"] == "image_url" for p in body["messages"][1]["content"]) == 1
    assert not fake.calls("XSpec") and not fake.calls("XFixes")
    v101 = next(n for n in tc.get(f"/api/v1/jobs/{job_id}/graph").json()["nodes"] if n["tag"] == "V-101")
    assert (v101["attrs"]["diameter_m"], v101["attrs"]["length_m"], v101["attrs"]["dims_source"]) == (1.52, 5.64, "datasheet")
    assert tc.get(f"/api/v1/jobs/{job_id}/issues").json()["llm"]["spec"] == "ok"


def test_unparsed_size_goes_to_text_llm_once(app_client):
    tc = app_client
    extract = reply(
        xnodes(("s", "equipment", "V-101", "separator_h"), ("t", "equipment", "T-1", "tank"),
               ("p", "equipment", "P-1", "pump")),
        [edge("s", "t"), edge("t", "p")],
    )
    read = {"items": [
        {"tag": "V-101", "lines": ["SIZE: FIVE FEET I.D., TWENTY FEET S/S"]},
        {"tag": "T-1", "lines": ["SIZE: 3 M I.D. / 4 M HIGH"]},
        {"tag": "P-1", "lines": ["CAPACITY: 100 GPM"]},  # no size words: never sent to the LLM
    ]}
    spec = {"items": [
        {"tag": "V-101", "diameter_m": 1.524, "length_m": 6.096, "orientation": None},
        {"tag": "T-1", "diameter_m": 3, "length_m": 9999, "orientation": "vertical"},  # out of range
    ]}
    fake = Fake(extract, XRead=json.dumps(read), XSpec=json.dumps(spec))
    job_id = extracted_job(tc, fake)
    tc.post(f"/api/v1/jobs/{job_id}/validate")

    (body,) = fake.calls("XSpec")
    text = user_text(body)
    assert body["model"] == TEXT and "Tag: V-101" in text and "Tag: T-1" in text and "P-1" not in text
    nodes = {n["tag"]: n["attrs"] for n in tc.get(f"/api/v1/jobs/{job_id}/graph").json()["nodes"]}
    assert (nodes["V-101"]["length_m"], nodes["V-101"]["dims_source"]) == (6.096, "llm")
    assert nodes["T-1"]["dims_source"] == "default" and nodes["T-1"]["diameter_m"] == 4.0
    assert nodes["P-1"] == {"length_m": 1.5, "width_m": 0.6, "height_m": 0.8, "dims_source": "default"}


def test_llm_trouble_degrades_but_job_reaches_review(app_client):
    tc = app_client
    extract = reply(xnodes(("s", "equipment", "V-101", "separator_h"), ("k", "instrument", "C-100", None)),
                    [edge("k", "s")])
    fake = Fake(extract, XFixes="not json", XRead=httpx2.Response(400, json={"error": {"message": "bad"}}))
    job_id = extracted_job(tc, fake)
    res = tc.post(f"/api/v1/jobs/{job_id}/validate")
    assert res.status_code == 200 and res.json()["state"] == "review" and res.json()["error"] is None

    report = tc.get(f"/api/v1/jobs/{job_id}/issues").json()
    assert report["llm"]["validator"] == "degraded: invalid model reply"
    assert report["llm"]["spec"] == "degraded: LLM unavailable"
    assert [i["code"] for i in report["issues"]] == ["unknown_prefix"]  # rules output kept
    v101 = next(n for n in tc.get(f"/api/v1/jobs/{job_id}/graph").json()["nodes"] if n["tag"] == "V-101")
    assert v101["attrs"]["dims_source"] == "default"


def test_budget_used_up_degrades(make_client):
    tc = make_client(openrouter_api_key=KEY, openrouter_model_vision=VISION, openrouter_model_text=TEXT,
                     job_token_budget=150)  # the extract call (150 tokens) uses it all
    extract = reply(xnodes(("s", "equipment", "V-101", None), ("k", "instrument", "C-100", None)), [edge("k", "s")])
    fake = Fake(extract)
    job_id = extracted_job(tc, fake)
    assert tc.post(f"/api/v1/jobs/{job_id}/validate").json()["state"] == "review"
    assert len(fake.bodies) == 1
    llm = tc.get(f"/api/v1/jobs/{job_id}/issues").json()["llm"]
    assert llm["validator"] == llm["spec"] == "degraded: token budget used up"


def test_validate_state_rules_and_rerun_uses_cache(app_client):
    tc = app_client
    fake = Fake(CLEAN_EXTRACT, XRead=json.dumps({"items": []}))
    use(tc, fake)
    job_id = ingested_job(tc, "p.png", png_bytes(800, 600))
    assert tc.post(f"/api/v1/jobs/{job_id}/validate").status_code == 409  # not extracted yet
    assert tc.get(f"/api/v1/jobs/{job_id}/issues").status_code == 404
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").status_code == 200
    assert tc.get(f"/api/v1/jobs/{job_id}/graph?stage=validated").status_code == 404
    assert tc.get(f"/api/v1/jobs/{job_id}/graph?stage=bogus").status_code == 422

    assert tc.post(f"/api/v1/jobs/{job_id}/validate").json()["state"] == "review"
    calls = len(fake.bodies)
    assert tc.post(f"/api/v1/jobs/{job_id}/validate").json()["state"] == "review"  # re-run from review
    assert len(fake.bodies) == calls  # cache hit
    kinds = {a["kind"]: a["count"] for a in tc.get(f"/api/v1/jobs/{job_id}/artifacts").json()}
    assert kinds["graph_validated"] == kinds["issues"] == kinds["graph_raw"] == 1
    assert tc.get(f"/api/v1/jobs/{job_id}/graph").json() == tc.get(f"/api/v1/jobs/{job_id}/graph?stage=validated").json()
    assert tc.post(f"/api/v1/jobs/{job_id}/extract").status_code == 409  # past extraction
    assert tc.post("/api/v1/jobs/00000000-0000-0000-0000-000000000000/validate").status_code == 404


def test_validate_internal_error_fails_job(app_client, monkeypatch):
    tc = app_client
    job_id = extracted_job(tc, Fake(CLEAN_EXTRACT))

    def boom(*a, **k):
        raise RuntimeError("secret detail")

    monkeypatch.setattr("app.pipeline.validate.run_validation", boom)
    res = tc.post(f"/api/v1/jobs/{job_id}/validate")
    assert res.status_code == 500 and "secret" not in res.text
    job = tc.get(f"/api/v1/jobs/{job_id}").json()
    assert job["state"] == "failed" and job["error"] == "Validation failed."
    monkeypatch.undo()
    use(tc, Fake(CLEAN_EXTRACT, XRead=json.dumps({"items": []})))
    assert tc.post(f"/api/v1/jobs/{job_id}/validate").json()["state"] == "review"  # re-run from failed


def test_big_duplicate_group_described_by_first_nodes_only():
    from app.agents.validator import MAX_NODES_PER_ISSUE, build_request

    g = graph([(f"n{i}", "valve", "XV-1", "gate") for i in range(20)])
    text = build_request(g, rules.check(g)[:1], None)
    assert sum(line.startswith("  node ") for line in text.splitlines()) == MAX_NODES_PER_ISSUE
    assert "... and 14 more nodes: n6 n7" in text


def test_datasheet_dims_without_orientation_hint_keep_graph_valid(app_client):
    """A pump with datasheet dims, no bbox, no orientation default: no `orientation: null` in attrs."""
    tc = app_client
    read = {"items": [{"tag": "P-1", "lines": ["SIZE: 12\" O.D. X 4'-0\" LG"]}]}
    fake = Fake(CLEAN_EXTRACT, XRead=json.dumps(read))
    job_id = extracted_job(tc, fake)
    put_raw(tc, job_id, graph([("n1", "equipment", "P-1", "pump"), ("n2", "valve", None, "gate")],
                              [("n1", "n2", None, None)]))
    assert tc.post(f"/api/v1/jobs/{job_id}/validate").json()["state"] == "review"
    res = tc.get(f"/api/v1/jobs/{job_id}/graph")
    assert res.status_code == 200
    assert res.json()["nodes"][0]["attrs"] == {"diameter_m": 0.305, "length_m": 1.219, "dims_source": "datasheet"}


def test_unmapped_sdk_error_degrades(app_client, monkeypatch):
    import openai

    tc = app_client
    job_id = extracted_job(tc, Fake(CLEAN_EXTRACT))

    def raise_sdk(*a, **k):
        raise openai.OpenAIError("odd")

    monkeypatch.setattr("app.agents.spec.SpecReadAgent.run", raise_sdk)
    assert tc.post(f"/api/v1/jobs/{job_id}/validate").json()["state"] == "review"
    assert tc.get(f"/api/v1/jobs/{job_id}/issues").json()["llm"]["spec"] == "degraded: LLM error"
