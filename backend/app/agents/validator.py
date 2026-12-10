"""Validator agent: rule-flagged items + local context -> proposed fixes.

Only flagged items go to the (cheap, text) model, in one batched call. A fix may touch only the
nodes / edges of the issue it answers; each one is tried on a copy and kept only if the graph is
still a valid PIDGraph. The raw graph is never changed (fixes are logged in issues.json).
"""
import json
import math
import uuid

from pydantic import BaseModel, ValidationError

from app.agents.base import Agent
from app.agents.llm_client import LLMResult
from app.schemas.graph import NodeKind, PIDGraph
from app.schemas.ingest import IngestResult
from app.schemas.validation import FixOp, FixRecord, Issue

CONTEXT_RADIUS = 0.05  # nearby = centre within this share of the page diagonal
MAX_NEIGHBOURS = 8
MAX_NEARBY_NODES = 8
MAX_NEARBY_TEXT = 10
MAX_NODES_PER_ISSUE = 6  # a huge duplicate group is described by its first few nodes


class XFix(BaseModel):
    issue: int
    op: FixOp
    node_id: str | None
    edge_id: str | None
    value: str | None
    reason: str | None


class XFixes(BaseModel):
    fixes: list[XFix]


class ValidatorAgent(Agent[XFixes]):
    name = "validator"
    version = 1
    schema = XFixes


def _clean(text: str | None, limit: int = 200) -> str | None:
    text = " ".join(text.split())[:limit] if text else ""
    return text or None


def _centre(node: dict) -> tuple[int, float, float] | None:
    b = node.get("bbox")
    return (b["page"], (b["x0"] + b["x1"]) / 2, (b["y0"] + b["y1"]) / 2) if b else None


def _label(node: dict) -> str:
    return f"{node['id']} {node['kind']} {json.dumps(node['tag'])}"


class _Context:
    """Lookups for building the local context of a flagged item."""

    def __init__(self, graph: PIDGraph, ingest: IngestResult | None):
        self.nodes = {n.id: n.model_dump(mode="json") for n in graph.nodes}
        self.links: dict[str, list[tuple[str, str]]] = {nid: [] for nid in self.nodes}
        for e in graph.edges:
            service = e.service or "pipe"
            self.links[e.from_].append((e.to, service))
            self.links[e.to].append((e.from_, service))
        self.pages = {p.number: p for p in ingest.pages} if ingest else {}

    def radius(self, page: int) -> float:
        p = self.pages.get(page)
        return CONTEXT_RADIUS * math.hypot(p.image.width, p.image.height) if p else 0.0

    def describe(self, nid: str) -> list[str]:
        node = self.nodes[nid]
        c = _centre(node)
        where = f" page {c[0]} at ({round(c[1])}, {round(c[2])})" if c else ""
        out = [f"  node {_label(node)} subtype={json.dumps(node['subtype'])}{where}"]
        links = [f"{_label(self.nodes[o])} via {s}" for o, s in self.links[nid][:MAX_NEIGHBOURS]]
        out.append("    connected: " + ("; ".join(links) if links else "nothing"))
        if c is None or not (r := self.radius(c[0])):
            return out
        near = []
        for other in self.nodes.values():
            oc = _centre(other)
            if other["id"] != nid and oc and oc[0] == c[0] and math.dist(oc[1:], c[1:]) <= r:
                near.append((math.dist(oc[1:], c[1:]), _label(other)))
        if near:
            out.append("    nearby: " + "; ".join(label for _, label in sorted(near)[:MAX_NEARBY_NODES]))
        page = self.pages[c[0]]
        texts = []
        for span in page.spans:
            x0, y0, x1, y1 = (v * page.image.scale for v in span.bbox)
            d = math.dist(((x0 + x1) / 2, (y0 + y1) / 2), c[1:])
            if d <= r and (t := _clean(span.text, 80)):
                texts.append((d, t))
        if texts:
            out.append("    nearby text: " + "; ".join(json.dumps(t) for _, t in sorted(texts)[:MAX_NEARBY_TEXT]))
        return out


def build_request(graph: PIDGraph, flagged: list[Issue], ingest: IngestResult | None) -> str:
    """One text block: every flagged issue (numbered) with its nodes and their local context."""
    ctx = _Context(graph, ingest)
    lines = []
    for i, issue in enumerate(flagged):
        lines.append(f"Issue {i}: {issue.code} - {issue.message}")
        for nid in issue.node_ids[:MAX_NODES_PER_ISSUE]:
            lines += ctx.describe(nid)
        if len(issue.node_ids) > MAX_NODES_PER_ISSUE:
            lines.append(f"  ... and {len(issue.node_ids) - MAX_NODES_PER_ISSUE} more nodes: "
                         + " ".join(issue.node_ids[MAX_NODES_PER_ISSUE:]))
        lines += [f"  edge {eid}" for eid in issue.edge_ids]
    return "\n".join(lines)


def _record(issue: Issue | None, fix: XFix, old=None, new=None, why: str | None = None) -> FixRecord:
    return FixRecord(
        issue_code=issue.code if issue else None, op=fix.op, node_id=_clean(fix.node_id, 64),
        edge_id=_clean(fix.edge_id, 64), old=old, new=new, reason=_clean(fix.reason),
        status="rejected" if why else "applied", why=why,
    )


def apply_fixes(graph: PIDGraph, flagged: list[Issue], fixes: list[XFix]) -> tuple[PIDGraph, list[FixRecord]]:
    """Apply in order; each fix is kept only if it is in scope and leaves a valid PIDGraph."""
    data = graph.model_dump(mode="json", by_alias=True)
    records: list[FixRecord] = []
    for fix in fixes:
        issue = flagged[fix.issue] if 0 <= fix.issue < len(flagged) else None
        if issue is None:
            records.append(_record(None, fix, why="unknown issue number"))
            continue
        nodes = {n["id"]: n for n in data["nodes"]}
        trial = json.loads(json.dumps(data))
        old = new = None
        if fix.op == FixOp.remove_edge:
            edge = next((e for e in data["edges"] if e["id"] == fix.edge_id), None)
            if edge is None:
                records.append(_record(issue, fix, why="edge not found"))
                continue
            if edge["id"] not in issue.edge_ids:
                records.append(_record(issue, fix, why="edge is not part of this issue"))
                continue
            trial["edges"] = [e for e in trial["edges"] if e["id"] != edge["id"]]
            old = f"{edge['from']}-{edge['to']}"
        else:
            if fix.node_id not in issue.node_ids:
                records.append(_record(issue, fix, why="node is not part of this issue"))
                continue
            if fix.node_id not in nodes:
                records.append(_record(issue, fix, why="node not found (already removed)"))
                continue
            node = next(n for n in trial["nodes"] if n["id"] == fix.node_id)
            if fix.op == FixOp.remove_node:
                trial["nodes"] = [n for n in trial["nodes"] if n["id"] != fix.node_id]
                trial["edges"] = [e for e in trial["edges"] if fix.node_id not in (e["from"], e["to"])]
                old = node["tag"]
            else:
                field = {FixOp.set_tag: "tag", FixOp.set_kind: "kind", FixOp.set_subtype: "subtype"}[fix.op]
                new = _clean(fix.value)
                if fix.op == FixOp.set_kind and new not in set(NodeKind):
                    records.append(_record(issue, fix, why="unknown kind"))
                    continue
                old, node[field] = node[field], new
        try:
            PIDGraph.model_validate(trial)
        except ValidationError:
            records.append(_record(issue, fix, old, new, why="result is not a valid graph"))
            continue
        data = trial
        records.append(_record(issue, fix, old, new))
    return PIDGraph.model_validate(data), records


def review(
    agent: ValidatorAgent,
    graph: PIDGraph,
    flagged: list[Issue],
    ingest: IngestResult | None,
    *,
    job_id: uuid.UUID | None = None,
    max_tokens: int | None = None,
) -> tuple[PIDGraph, list[FixRecord], LLMResult[XFixes]]:
    """One LLM call for all flagged issues; returns the fixed graph and a record per proposed fix."""
    result = agent.run(build_request(graph, flagged, ingest), job_id=job_id, max_tokens=max_tokens)
    fixed, records = apply_fixes(graph, flagged, result.data.fixes)
    return fixed, records, result
