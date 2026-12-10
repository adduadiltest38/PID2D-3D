"""Error-level rules, PUT /graph (human edits) and POST /approve. LLM HTTP is mocked; no real calls."""
import pytest

from app.pipeline import rules
from app.schemas.validation import Severity
from tests.test_extract import hp_separator_pdf
from tests.test_validate import CLEAN_EXTRACT, Fake, app_client, extracted_job, graph  # noqa: F401 (fixture)

API = "/api/v1/jobs"


# --- error rules ------------------------------------------------------------------

def test_error_rules_block_and_skip_the_llm():
    g = graph(
        [("a", "valve", "XV-1", None), ("b", "valve", "XV-2", None)],
        [("a", "a", None, None), ("a", "b", None, None), ("b", "a", None, None), ("a", "b", "signal", None)],
    )
    errors = rules.blocking(rules.check(g))
    assert [(i.code.value, i.node_ids, i.edge_ids) for i in errors] == [
        ("no_equipment", [], []),
        ("self_loop", ["a"], ["e1"]),
        ("duplicate_edge", ["a", "b"], ["e2", "e3"]),  # pipe pair both ways; the signal edge is not a duplicate
    ]
    assert all(i.severity == Severity.error and not rules.llm_eligible(i) for i in errors)


# --- review API -------------------------------------------------------------------

@pytest.fixture
def review_job(app_client) -> str:
    job_id = extracted_job(app_client, Fake(CLEAN_EXTRACT), "hp.pdf", hp_separator_pdf())  # vector: no spec calls
    assert app_client.post(f"{API}/{job_id}/validate").json()["state"] == "review"
    return job_id


def test_put_saves_reviewed_graph_and_keeps_validated(app_client, review_job):
    tc = app_client
    g = tc.get(f"{API}/{review_job}/graph").json()
    g["nodes"][0]["tag"] = "V-102"
    res = tc.put(f"{API}/{review_job}/graph", json=g)
    assert res.status_code == 200 and res.json()["issues"] == []

    assert tc.get(f"{API}/{review_job}/graph").json()["nodes"][0]["tag"] == "V-102"  # latest = reviewed
    assert tc.get(f"{API}/{review_job}/graph?stage=reviewed").json() == g
    assert tc.get(f"{API}/{review_job}/graph?stage=validated").json()["nodes"][0]["tag"] == "V-101"
    assert tc.get(f"{API}/{review_job}/issues").json()["issues"] == []


def test_put_reruns_rules_and_returns_issues(app_client, review_job):
    tc = app_client
    g = tc.get(f"{API}/{review_job}/graph").json()
    g["edges"].append({"id": "loop", "from": g["nodes"][0]["id"], "to": g["nodes"][0]["id"]})
    report = tc.put(f"{API}/{review_job}/graph", json=g).json()
    assert [(i["code"], i["severity"]) for i in report["issues"]] == [("self_loop", "error")]
    assert report["llm"]["validator"] == "skipped"  # rest of the report kept
    assert tc.get(f"{API}/{review_job}/issues").json() == report


@pytest.mark.parametrize("change", [
    lambda g: g["edges"].append({"id": "x", "from": "nope", "to": g["nodes"][0]["id"]}),  # unknown node
    lambda g: g["nodes"].append(dict(g["nodes"][0])),  # duplicate node id
    lambda g: g["nodes"][0].update(kind="spaceship"),
    lambda g: g["nodes"][0].update(bbox={"page": 1, "x0": 50, "y0": 0, "x1": 10, "y1": 5}),
    lambda g: g["nodes"][0].update(evil="<script>"),  # extra field
])
def test_invalid_graph_put_is_422_and_changes_nothing(app_client, review_job, change):
    tc = app_client
    before = tc.get(f"{API}/{review_job}/graph").json()
    g = tc.get(f"{API}/{review_job}/graph").json()
    change(g)
    assert tc.put(f"{API}/{review_job}/graph", json=g).status_code == 422
    assert tc.get(f"{API}/{review_job}/graph").json() == before


def test_put_and_approve_outside_review_are_409(app_client):
    tc = app_client
    job_id = extracted_job(tc, Fake(CLEAN_EXTRACT))  # state extracted: no validated graph yet
    g = tc.get(f"{API}/{job_id}/graph").json()
    assert tc.put(f"{API}/{job_id}/graph", json=g).status_code == 409
    assert tc.post(f"{API}/{job_id}/approve").status_code == 409
    missing = "00000000-0000-0000-0000-000000000000"
    assert tc.put(f"{API}/{missing}/graph", json=g).status_code == 404
    assert tc.post(f"{API}/{missing}/approve").status_code == 404


def test_approve_with_blocking_issues_is_409(app_client, review_job):
    tc = app_client
    g = tc.get(f"{API}/{review_job}/graph").json()
    g["nodes"] = [n for n in g["nodes"] if n["kind"] != "equipment"]
    g["edges"] = [e for e in g["edges"] if {e["from"], e["to"]} <= {n["id"] for n in g["nodes"]}]
    assert tc.put(f"{API}/{review_job}/graph", json=g).status_code == 200
    res = tc.post(f"{API}/{review_job}/approve")
    assert res.status_code == 409 and "1 blocking issue" in res.json()["detail"]
    assert tc.get(f"{API}/{review_job}").json()["state"] == "review"


def test_approve_then_graph_is_read_only(app_client, review_job):
    tc = app_client
    g = tc.get(f"{API}/{review_job}/graph").json()
    res = tc.post(f"{API}/{review_job}/approve")
    assert res.status_code == 200 and res.json()["state"] == "approved"
    assert tc.put(f"{API}/{review_job}/graph", json=g).status_code == 409
    assert tc.post(f"{API}/{review_job}/approve").status_code == 409


def test_validate_rerun_drops_the_reviewed_graph(app_client, review_job):
    tc = app_client
    g = tc.get(f"{API}/{review_job}/graph").json()
    g["nodes"][0]["tag"] = "V-102"
    tc.put(f"{API}/{review_job}/graph", json=g)
    assert tc.post(f"{API}/{review_job}/validate").json()["state"] == "review"
    assert tc.get(f"{API}/{review_job}/graph").json()["nodes"][0]["tag"] == "V-101"
    assert tc.get(f"{API}/{review_job}/graph?stage=reviewed").status_code == 404
