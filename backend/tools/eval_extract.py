"""Score an extracted PIDGraph against hand-made ground truth (pids/ground_truth/*.json).

Run from backend/:
  .venv/Scripts/python.exe -m tools.eval_extract --truth ../pids/ground_truth/01_HP_Separator.json --pred graph.json
  .venv/Scripts/python.exe -m tools.eval_extract --truth ../pids/ground_truth/01_HP_Separator.json \
      --run ../pids/01_HP_Separator_Kenexis.png            # real pipeline: upload, ingest, extract (costs tokens)
  ... --run ../pids/_source/kenexis.pdf --page 3           # one PDF page (vector path)

Matching: tagged truth nodes by tag key first (nearest box wins among same tags), then every
unmatched truth node to an unmatched predicted node of the same kind whose box centre is within
`tol` px (default 2% of the page diagonal) — or, for equipment, inside the truth box — closest pairs
first. Edges are undirected.
"""
import argparse
import math
import sys
import uuid
from collections import Counter
from pathlib import Path

from app.agents.extractor import tag_key
from app.core.config import PROJECT_DIR
from app.schemas.graph import Node, NodeKind, PIDGraph

PIDS = PROJECT_DIR / "pids"


def _centre(n: Node) -> tuple[float, float] | None:
    b = n.bbox
    return ((b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2) if b else None


def _dist(a: Node, b: Node) -> float:
    ca, cb = _centre(a), _centre(b)
    if ca is None or cb is None or (a.bbox.page != b.bbox.page):
        return math.inf
    return math.dist(ca, cb)


def _inside(t: Node, p: Node) -> bool:
    c = _centre(p)
    b = t.bbox
    return c is not None and b is not None and p.bbox.page == b.page and b.x0 <= c[0] <= b.x1 and b.y0 <= c[1] <= b.y1


def match_nodes(pred: PIDGraph, truth: PIDGraph, tol: float) -> dict[str, str]:
    """truth node id -> pred node id (one to one)."""
    pairs: dict[str, str] = {}
    used: set[str] = set()
    for t in truth.nodes:
        key = tag_key(t.tag)
        if not key:
            continue
        cands = [p for p in pred.nodes if p.id not in used and tag_key(p.tag) == key]
        if cands:
            best = min(cands, key=lambda p: _dist(t, p))
            pairs[t.id] = best.id
            used.add(best.id)
    near = sorted(
        (d, t.id, p.id)
        for t in truth.nodes if t.id not in pairs
        for p in pred.nodes if p.id not in used and p.kind == t.kind
        if (d := _dist(t, p)) <= tol or (t.kind == NodeKind.equipment and _inside(t, p))
    )
    for _, tid, pid in near:
        if tid not in pairs and pid not in used:
            pairs[tid] = pid
            used.add(pid)
    return pairs


def _adjacency(g: PIDGraph) -> dict[str, set[str]]:
    adj: dict[str, set[str]] = {n.id: set() for n in g.nodes}
    for e in g.edges:
        adj[e.from_].add(e.to)
        adj[e.to].add(e.from_)
    return adj


def _ratio(a: int, b: int) -> float | None:
    return a / b if b else None


def evaluate(pred: PIDGraph, truth: PIDGraph, tol: float) -> dict:
    pairs = match_nodes(pred, truth, tol)
    tnodes = {n.id: n for n in truth.nodes}
    pnodes = {n.id: n for n in pred.nodes}
    back = {p: t for t, p in pairs.items()}

    kinds = sorted({n.kind.value for n in truth.nodes} | {n.kind.value for n in pred.nodes})
    t_count = Counter(n.kind.value for n in truth.nodes)
    p_count = Counter(n.kind.value for n in pred.nodes)
    m_count = Counter(tnodes[t].kind.value for t in pairs)
    per_kind = {k: (m_count[k], t_count[k], p_count[k]) for k in kinds}

    tagged = [t for t in pairs if tag_key(tnodes[t].tag)]
    tag_ok = sum(tag_key(tnodes[t].tag) == tag_key(pnodes[pairs[t]].tag) for t in tagged)
    kind_ok = sum(tnodes[t].kind == pnodes[p].kind for t, p in pairs.items())

    padj = _adjacency(pred)
    tadj = _adjacency(truth)

    def edge_scores(signal: bool) -> dict:
        tedges = [e for e in truth.edges if (e.service == "signal") == signal]
        strict = hop2 = 0
        for e in tedges:
            a, b = pairs.get(e.from_), pairs.get(e.to)
            if a is None or b is None:
                continue
            if b in padj[a]:
                strict += 1
                hop2 += 1
            elif padj[a] & padj[b]:
                hop2 += 1
        pedges = [e for e in pred.edges if (e.service == "signal") == signal]
        correct = sum(
            1 for e in pedges
            if (a := back.get(e.from_)) is not None and (b := back.get(e.to)) is not None and b in tadj[a]
        )
        return {
            "truth": len(tedges), "pred": len(pedges),
            "recall": _ratio(strict, len(tedges)), "recall_2hop": _ratio(hop2, len(tedges)),
            "precision": _ratio(correct, len(pedges)),
        }

    return {
        "tol_px": tol,
        "nodes": {"truth": len(truth.nodes), "pred": len(pred.nodes), "matched": len(pairs),
                  "precision": _ratio(len(pairs), len(pred.nodes)), "recall": _ratio(len(pairs), len(truth.nodes))},
        "per_kind": per_kind,
        "tag_accuracy": _ratio(tag_ok, len(tagged)),
        "kind_accuracy": _ratio(kind_ok, len(pairs)),
        "process_edges": edge_scores(signal=False),
        "signal_edges": edge_scores(signal=True),
        "missed": sorted(tnodes[t].tag or t for t in tnodes if t not in pairs),
    }


def _f(v: float | None) -> str:
    return "  -  " if v is None else f"{v:5.2f}"


def print_report(r: dict, title: str) -> None:
    n = r["nodes"]
    print(f"\n== {title}  (match tol {r['tol_px']:.0f} px)")
    print(f"{'metric':<22}{'value':>7}   detail")
    print(f"{'node precision':<22}{_f(n['precision']):>7}   {n['matched']} matched / {n['pred']} predicted")
    print(f"{'node recall':<22}{_f(n['recall']):>7}   {n['matched']} matched / {n['truth']} in truth")
    print(f"{'tag accuracy':<22}{_f(r['tag_accuracy']):>7}   matched tagged nodes with the right tag")
    print(f"{'kind accuracy':<22}{_f(r['kind_accuracy']):>7}")
    for name in ("process_edges", "signal_edges"):
        e = r[name]
        label = name.replace("_", " ")
        print(f"{label + ' recall':<22}{_f(e['recall']):>7}   2-hop {_f(e['recall_2hop']).strip()}, "
              f"precision {_f(e['precision']).strip()}  ({e['truth']} truth / {e['pred']} predicted)")
    print(f"{'per kind':<22}{'recall':>7}   matched/truth (predicted)")
    for kind, (m, t, p) in r["per_kind"].items():
        print(f"  {kind:<20}{_f(_ratio(m, t)):>7}   {m}/{t} ({p})")
    print(f"missed: {', '.join(r['missed']) or '-'}")


def default_tol(truth: PIDGraph, frac: float = 0.02) -> float:
    """2% of the page diagonal; page size from the sample image named in truth meta.source."""
    from PIL import Image

    src = truth.meta.source and PIDS / truth.meta.source
    if not src or not src.is_file():
        raise SystemExit("cannot find the page image for meta.source; pass --tol")
    with Image.open(src) as im:
        return frac * math.hypot(*im.size)


def run_pipeline(path: Path, page: int | None) -> tuple[PIDGraph, dict]:
    """Upload -> ingest -> extract on the real app (DATA_DIR, DB and OpenRouter key from backend/.env)."""
    from fastapi.testclient import TestClient
    from sqlalchemy import func, select

    from app.db.models import Job, LLMCall
    from app.main import create_app
    from app.pipeline.extract import extract

    content, name = path.read_bytes(), path.name
    if page is not None:
        import pymupdf

        with pymupdf.open(path) as src, pymupdf.open() as one:
            one.insert_pdf(src, from_page=page - 1, to_page=page - 1)
            content, name = one.tobytes(), f"{path.stem}_p{page}.pdf"

    app = create_app()
    with TestClient(app) as tc:
        projects = [p for p in tc.get("/api/v1/projects").json() if p["name"] == "eval_extract"]
        pid = projects[0]["id"] if projects else tc.post("/api/v1/projects", json={"name": "eval_extract"}).json()["id"]
        doc = tc.post(f"/api/v1/projects/{pid}/documents", files={"file": (name, content)})
        doc.raise_for_status()
        job_id = tc.post("/api/v1/jobs", json={"document_id": doc.json()["id"]}).json()["id"]
        tc.post(f"/api/v1/jobs/{job_id}/ingest").raise_for_status()
        with app.state.session_factory() as db:
            job = db.get(Job, uuid.UUID(job_id))
            _, stats = extract(db, app.state.settings, app.state.llm_client, job)
            billed = db.execute(
                select(func.count(), func.coalesce(func.sum(LLMCall.prompt_tokens), 0),
                       func.coalesce(func.sum(LLMCall.completion_tokens), 0))
                .where(LLMCall.job_id == job.id)
            ).one()
        graph = PIDGraph.model_validate(tc.get(f"/api/v1/jobs/{job_id}/graph").json())
    info = {"job_id": job_id, "calls": stats.calls, "cached": stats.cached,
            "prompt_tokens": stats.prompt_tokens, "completion_tokens": stats.completion_tokens,
            "cost_usd": stats.cost_usd, "billed_rows": billed[0],
            "prompt_version": app.state.settings.extractor_prompt_version}
    return graph, info


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--truth", type=Path, required=True)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--pred", type=Path, help="predicted PIDGraph JSON")
    src.add_argument("--run", type=Path, help="P&ID file to run through the real pipeline")
    ap.add_argument("--page", type=int, help="with --run on a PDF: use only this 1-based page")
    ap.add_argument("--tol", type=float, help="centre match tolerance in px (default 2%% of page diagonal)")
    ap.add_argument("--save", type=Path, help="write the predicted graph here")
    args = ap.parse_args(argv)

    truth = PIDGraph.model_validate_json(args.truth.read_text(encoding="utf-8"))
    tol = args.tol or default_tol(truth)
    if args.pred:
        pred, title = PIDGraph.model_validate_json(args.pred.read_text(encoding="utf-8")), args.pred.name
    else:
        pred, info = run_pipeline(args.run, args.page)
        title = f"{args.run.name}{f' p{args.page}' if args.page else ''} (extractor.v{info['prompt_version']})"
        print(f"job {info['job_id']}: {info['calls']} calls ({info['cached']} cached), "
              f"{info['prompt_tokens']} prompt + {info['completion_tokens']} completion tokens, "
              f"${info['cost_usd']:.4f}")
    if args.save:
        args.save.write_text(pred.model_dump_json(by_alias=True, indent=1), encoding="utf-8")
    print_report(evaluate(pred, truth, tol), title)


if __name__ == "__main__":
    sys.exit(main())
