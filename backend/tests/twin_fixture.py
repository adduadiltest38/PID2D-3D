"""Synthetic separator train for the twin tests (drawn left -> right, page pixels):

  FROM WELLS -- TT-100 / FT-100 tap -- SDV-100 --> V-100 (horizontal separator)
     V-100 top    --> PCV-100 --> TO GAS        (PT-100 -> PIC-100 -> PCV-100)
     V-100 top    --> PSV-100 --> TO FLARE
     V-100 bottom --> P-100A (duty) / P-100B (standby) --> LV-100 -- FT-101 tap -- TO STORAGE
                                                    (LT-100 -> LIC-100 -> LV-100)
     LSLL-100 on V-100, LG-100 gauge glass, AT-100 analyser (not simulated)
"""
from functools import cache

from app.pipeline.scene_builder import build_scene
from app.schemas.graph import PIDGraph
from app.schemas.scene import SceneSpec


def _node(id, kind, box, subtype=None, tag=None, **attrs) -> dict:
    x0, y0, x1, y1 = box
    return {"id": id, "kind": kind, "tag": tag, "subtype": subtype,
            "bbox": {"page": 1, "x0": x0, "y0": y0, "x1": x1, "y1": y1}, "attrs": attrs}


NODES = [
    _node("feed", "connector", (0, 480, 60, 520), tag="FROM WELLS"),
    _node("tt", "instrument", (80, 420, 100, 440), "TT", "TT-100"),
    _node("ft", "instrument", (110, 420, 130, 440), "FT", "FT-100"),
    _node("sdv", "valve", (140, 490, 160, 510), "shutdown", "SDV-100", line_size_in=6, length_m=0.267),
    _node("v", "equipment", (200, 400, 500, 600), "separator_h", "V-100",
          diameter_m=2.0, length_m=6.0, orientation="horizontal"),
    _node("pt", "instrument", (520, 340, 540, 360), "PT", "PT-100"),
    _node("pic", "instrument", (560, 260, 580, 280), "PIC", "PIC-100"),
    _node("pcv", "valve", (600, 300, 620, 320), "control", "PCV-100", line_size_in=4, length_m=0.229),
    _node("gas", "connector", (700, 290, 760, 330), tag="TO GAS"),
    _node("psv", "valve", (340, 300, 360, 320), "relief", "PSV-100", line_size_in=2, length_m=0.178),
    _node("flare", "connector", (330, 200, 390, 240), tag="TO FLARE"),
    _node("lt", "instrument", (420, 640, 440, 660), "LT", "LT-100"),
    _node("lic", "instrument", (560, 760, 580, 780), "LIC", "LIC-100"),
    _node("lsll", "instrument", (240, 640, 260, 660), "LSLL", "LSLL-100"),
    _node("lg", "instrument", (300, 640, 320, 660), "LG", "LG-100"),
    _node("at", "instrument", (100, 560, 120, 580), "AT", "AT-100"),
    _node("pump", "equipment", (600, 700, 660, 740), "pump", "P-100A", length_m=1.5, width_m=0.6, height_m=0.8),
    _node("pumpb", "equipment", (600, 780, 660, 820), "pump", "P-100B", length_m=1.5, width_m=0.6, height_m=0.8),
    _node("lv", "valve", (700, 710, 720, 730), "control", "LV-100", line_size_in=3, length_m=0.203),
    _node("ft2", "instrument", (760, 660, 780, 680), "FT", "FT-101"),
    _node("liq", "connector", (820, 700, 880, 740), tag="TO STORAGE"),
]
EDGES = [
    ("feed", "sdv", None), ("tt", "feed", None), ("tt", "sdv", None), ("ft", "feed", None), ("ft", "sdv", None),
    ("sdv", "v", None), ("at", "v", None),
    ("v", "pcv", None), ("pcv", "gas", None), ("pt", "v", None), ("pt", "pic", "signal"), ("pic", "pcv", "signal"),
    ("v", "psv", None), ("psv", "flare", None),
    ("lt", "v", None), ("lt", "lic", "signal"), ("lic", "lv", "signal"), ("lsll", "v", None), ("lg", "v", None),
    ("v", "pump", None), ("pump", "lv", None), ("v", "pumpb", None), ("pumpb", "lv", None),
    ("lv", "liq", None), ("ft2", "lv", None), ("ft2", "liq", None),
]


def fixture_graph() -> PIDGraph:
    return PIDGraph.model_validate({
        "nodes": NODES,
        "edges": [{"id": f"e{i}", "from": a, "to": b, "service": svc} for i, (a, b, svc) in enumerate(EDGES, 1)],
        "meta": {"sheet_title": "TWIN FIXTURE"},
    })


@cache
def _scene_json() -> str:
    return build_scene(fixture_graph()).model_dump_json()


def fixture_scene() -> SceneSpec:
    return SceneSpec.model_validate_json(_scene_json())


def seed_twin_job(client, state: str = "built", scene: bool = True) -> str:
    """A job in `state` with the fixture's scene + validated graph written as artifacts (no pipeline run)."""
    import uuid

    from app.db.models import Artifact, Job
    from app.pipeline.scene_builder import SCENE, SCENE_FILE
    from app.pipeline.validate import GRAPH_VALIDATED, GRAPH_VALIDATED_FILE
    from app.services import storage
    from tests.conftest import SAMPLE_PNG, upload

    pid = client.post("/api/v1/projects", json={"name": "Twin"}).json()["id"]
    doc = upload(client, pid, SAMPLE_PNG.name, SAMPLE_PNG.read_bytes()).json()
    job_id = client.post("/api/v1/jobs", json={"document_id": doc["id"]}).json()["id"]
    data_dir = client.app.state.settings.data_dir
    work = storage.job_work_dir(data_dir, uuid.UUID(job_id))
    work.mkdir(parents=True, exist_ok=True)
    files = [(GRAPH_VALIDATED, GRAPH_VALIDATED_FILE, fixture_graph().model_dump_json(by_alias=True))]
    if scene:
        files.append((SCENE, SCENE_FILE, _scene_json()))
    with client.app.state.session_factory() as db:
        job = db.get(Job, uuid.UUID(job_id))
        for kind, name, text in files:
            (work / name).write_text(text, encoding="utf-8")
            db.add(Artifact(job_id=job.id, kind=kind, path=storage.rel_path(data_dir, work / name)))
        job.state = state
        db.commit()
    return job_id
