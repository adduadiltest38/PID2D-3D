"""Deterministic graph checks. Pure functions: PIDGraph in, issues out."""
import re
from collections import defaultdict
from itertools import product

from app.agents.extractor import tag_key
from app.schemas.graph import Node, NodeKind, PIDGraph
from app.schemas.validation import Issue, IssueCode, Severity

# ISA-5.1 identification letters: measured variable (any letter), optional variable modifier,
# then the common readout / output function groups.
_FIRST = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_MODIFIERS = ("", "D", "F", "J", "K", "Q", "S")
_FUNCTIONS = (
    "A", "AH", "AL", "AHH", "ALL", "B", "C", "CV", "E", "G", "I", "IA", "IAH", "IAL", "IC", "ICV", "IR",
    "IRC", "IS", "IT", "K", "L", "O", "P", "R", "RC", "S", "SH", "SL", "SHH", "SLL", "SHL", "T", "TC", "U",
    "V", "W", "X", "Y", "Z",
)
ISA_LETTERS = frozenset("".join(p) for p in product(_FIRST, _MODIFIERS, _FUNCTIONS))
# Valve tags in common use that are not plain ISA letter strings.
VALVE_PREFIXES = frozenset({"ESD", "ESDV", "SDV", "BDV", "MOV", "PRV", "PSV", "PSE", "TSV", "CV", "CHV", "NRV"})

_LETTERS_RE = re.compile(r"[A-Z]+")
_SUFFIX = r"(?:\s*/\s*[A-Z0-9-]+)*(?:\s[A-Z])?"  # "P-101A/B", "E-101 A"
_EQUIPMENT_TAG_RE = re.compile(r"[A-Z]{1,4}\s*-?\s*\d[A-Z0-9-]*" + _SUFFIX)
_INSTRUMENT_TAG_RE = re.compile(r"[A-Z]{1,6}(\s*-?\s*\d[A-Z0-9-]*" + _SUFFIX + ")?")


def tag_letters(tag: str) -> str:
    """Leading letters of a tag: "PSV-1011" -> "PSV"."""
    m = _LETTERS_RE.match(tag.strip().upper())
    return m.group(0) if m else ""


def prefix_problem(node: Node) -> str | None:
    """Why `node.tag` is not an ISA-style tag for its kind, or None if it looks fine."""
    if not node.tag or node.kind in (NodeKind.connector, NodeKind.other):
        return None
    tag = node.tag.strip().upper()
    if node.kind == NodeKind.equipment:
        return None if _EQUIPMENT_TAG_RE.fullmatch(tag) else "equipment tag is not like 'V-101'"
    letters = tag_letters(tag)
    if not _INSTRUMENT_TAG_RE.fullmatch(tag):
        return f"{node.kind} tag is not like 'PT-101'"
    if node.kind == NodeKind.valve:
        if letters in VALVE_PREFIXES or (letters in ISA_LETTERS and letters[-1] in "VE"):
            return None
        return f"unknown valve prefix {letters!r}"
    return None if letters in ISA_LETTERS else f"unknown ISA-5.1 prefix {letters!r}"


def check(graph: PIDGraph) -> list[Issue]:
    """All rule findings, in a fixed order (by rule, then by node / edge order)."""
    issues: list[Issue] = []
    pipe_edges: dict[str, list[str]] = defaultdict(list)
    any_edges: dict[str, int] = defaultdict(int)
    for e in graph.edges:
        for nid in (e.from_, e.to):
            any_edges[nid] += 1
            if e.service != "signal":
                pipe_edges[nid].append(e.id)

    by_tag: dict[str, list[Node]] = defaultdict(list)
    for n in graph.nodes:
        if n.kind != NodeKind.connector and tag_key(n.tag):
            by_tag[tag_key(n.tag)].append(n)
    for group in by_tag.values():
        if len(group) > 1:
            issues.append(Issue(
                code=IssueCode.duplicate_tag, severity=Severity.warning, node_ids=[n.id for n in group],
                message=f"tag {group[0].tag!r} is used by {len(group)} nodes",
            ))

    for n in graph.nodes:
        if problem := prefix_problem(n):
            issues.append(Issue(
                code=IssueCode.unknown_prefix, severity=Severity.warning, node_ids=[n.id],
                message=f"{n.tag!r}: {problem}",
            ))

    for n in graph.nodes:
        if any_edges[n.id] == 0:
            issues.append(Issue(
                code=IssueCode.isolated_node, severity=Severity.warning, node_ids=[n.id],
                message=f"{n.kind} {n.tag or n.id} has no connections",
            ))

    for n in graph.nodes:
        if n.kind == NodeKind.connector and not n.tag:
            issues.append(Issue(
                code=IssueCode.connector_no_target, severity=Severity.warning, node_ids=[n.id],
                message="off-sheet connector has no label (destination unknown)",
            ))

    for n in graph.nodes:
        if n.kind == NodeKind.valve and len(pipe_edges[n.id]) == 1:
            issues.append(Issue(
                code=IssueCode.dangling_edge, severity=Severity.info, node_ids=[n.id], edge_ids=pipe_edges[n.id],
                message=f"valve {n.tag or n.id} has pipe on one side only (dead end; fine for drains / vents)",
            ))

    if not any(n.kind == NodeKind.equipment for n in graph.nodes):
        issues.append(Issue(
            code=IssueCode.no_equipment, severity=Severity.error,
            message="graph has no equipment (nothing to lay out in 3D)",
        ))

    for e in graph.edges:
        if e.from_ == e.to:
            issues.append(Issue(
                code=IssueCode.self_loop, severity=Severity.error, node_ids=[e.from_], edge_ids=[e.id],
                message=f"edge {e.id} connects {e.from_} to itself",
            ))

    by_pair: dict[tuple, list[str]] = defaultdict(list)
    for e in graph.edges:
        if e.from_ != e.to:
            by_pair[(frozenset((e.from_, e.to)), e.service == "signal")].append(e.id)
    for (pair, _), ids in by_pair.items():
        if len(ids) > 1:
            issues.append(Issue(
                code=IssueCode.duplicate_edge, severity=Severity.error, node_ids=sorted(pair), edge_ids=ids,
                message=f"{len(ids)} edges join the same two nodes (keep one)",
            ))
    return issues


def blocking(issues: list[Issue]) -> list[Issue]:
    """Issues that block approval."""
    return [i for i in issues if i.severity == Severity.error]


def llm_eligible(issue: Issue) -> bool:
    """Issues worth a validator LLM look: warnings only (info and errors stay for the human review)."""
    return issue.severity == Severity.warning
