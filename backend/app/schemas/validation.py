"""issues.json: rule findings on a graph, the validator's fixes and what the LLM steps did."""
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Severity(StrEnum):
    error = "error"
    warning = "warning"
    info = "info"


class IssueCode(StrEnum):
    duplicate_tag = "duplicate_tag"
    unknown_prefix = "unknown_prefix"
    isolated_node = "isolated_node"
    connector_no_target = "connector_no_target"
    dangling_edge = "dangling_edge"
    # errors: block approval; left for the human, never sent to the validator LLM
    no_equipment = "no_equipment"
    self_loop = "self_loop"
    duplicate_edge = "duplicate_edge"


class Issue(_Strict):
    code: IssueCode
    severity: Severity
    node_ids: list[str] = Field(default_factory=list)
    edge_ids: list[str] = Field(default_factory=list)
    message: str


class FixOp(StrEnum):
    set_tag = "set_tag"
    set_kind = "set_kind"
    set_subtype = "set_subtype"
    remove_node = "remove_node"
    remove_edge = "remove_edge"


class FixRecord(_Strict):
    """One fix the validator proposed; `status` says whether it was applied (`why` = reason if not)."""

    issue_code: IssueCode | None
    op: FixOp
    node_id: str | None = None
    edge_id: str | None = None
    old: str | None = None
    new: str | None = None
    reason: str | None = None  # model's own words: untrusted text
    status: Literal["applied", "rejected"]
    why: str | None = None


class StepStatus(_Strict):
    """What an LLM-backed step did: `ok`, `skipped` (nothing to ask), or `degraded: <reason>`."""

    validator: str = "skipped"
    spec: str = "skipped"
    calls: int = 0
    cached: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, result) -> None:
        """Count one `LLMResult`."""
        self.calls += 1
        self.cached += result.cached
        self.prompt_tokens += result.prompt_tokens
        self.completion_tokens += result.completion_tokens
        self.cost_usd += result.cost_usd or 0.0


class ValidationReport(_Strict):
    issues: list[Issue]  # on the validated graph
    raw_issues: list[Issue]  # on graph.raw.json, before fixes
    fixes: list[FixRecord]
    llm: StepStatus
