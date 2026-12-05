"""Bounded browser-facing records; no runtime credentials or checkpoint internals."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from autoscholar.agent.records import ResolvedAgentMode, TaskStatus
from autoscholar.api.artifact_models import ArtifactResponse, ExperimentResponse
from autoscholar.api.routes.agent import AgentMetricsResponse, EvidenceResponse
from autoscholar.core.budget import BudgetLimits
from autoscholar.experiment.models import ExperimentSpecification
from autoscholar.orchestration.approvals import ApprovalDecision
from autoscholar.orchestration.durable_repository import ExpectedWorkflowState, QualityRecovery
from autoscholar.orchestration.models import TaskPlan


class GoalTokens(BaseModel):
    input_tokens: int
    output_tokens: int
    active: bool


class TaskSummary(BaseModel):
    task_id: str
    project_id: str | None
    parent_task_id: str | None
    objective: str
    mode: ResolvedAgentMode
    status: TaskStatus
    metrics: AgentMetricsResponse
    goal_tokens: GoalTokens | None = None
    error_code: str | None
    created_at: datetime
    updated_at: datetime


class TaskListResponse(BaseModel):
    project_id: str
    items: list[TaskSummary]
    total: int
    limit: int
    offset: int


class ChildTaskPage(BaseModel):
    items: list[TaskSummary]
    total: int
    limit: int
    offset: int


class PlanSummary(BaseModel):
    version: int
    plan: TaskPlan


class ExecutionSummary(BaseModel):
    model_profile_name: str | None = None
    model_name: str | None = None
    status: TaskStatus
    stage: str | None
    plan_version: int | None
    checkpoint_sequence: int
    budget_used: dict[str, int]
    budget_limits: BudgetLimits | None
    active_seconds: float
    pending_call_count: int
    error_code: str | None
    cause_error_code: str | None = None
    research_depth: str = "quick"
    quality_phase: str | None = None
    quality_sources: int = 0
    quality_reads: int = 0
    quality_rounds: int = 0
    quality_accepted: bool = False


class ResourceCounts(BaseModel):
    evidence: int
    experiments: int
    artifacts: int


class TaskOverviewResponse(BaseModel):
    task: TaskSummary
    children: ChildTaskPage
    current_plan: PlanSummary | None
    execution: ExecutionSummary | None
    resources: ResourceCounts
    answer: str | None
    answer_truncated: bool
    report_task_id: str | None = None
    # A single shared budget belongs to the root; never sum parent and child usage.
    usage_scope: str = "root_task_only"
    monetary_cost: None = None


class OwnedEvidenceResponse(EvidenceResponse):
    task_id: str


class FamilyEvidenceResponse(BaseModel):
    task_id: str
    items: list[OwnedEvidenceResponse]
    total: int
    limit: int
    offset: int


class FamilyExperimentResponse(BaseModel):
    task_id: str
    items: list[ExperimentResponse]
    total: int
    limit: int
    offset: int


class FamilyArtifactResponse(BaseModel):
    task_id: str
    items: list[ArtifactResponse]
    total: int
    limit: int
    offset: int


class WorkbenchSessionResponse(BaseModel):
    status: str = "connected"
    authentication: str = "local"
    api_version: str
    capabilities: dict[str, Any]


class WorkflowEventSummary(BaseModel):
    task_id: str
    sequence: int
    kind: str
    payload: dict[str, str | int | bool]
    created_at: datetime


class WorkflowEventPage(BaseModel):
    task_id: str
    status: TaskStatus
    durable: bool
    items: list[WorkflowEventSummary]
    next_cursor: int
    has_more: bool
    has_older: bool


class WorkbenchExpectedState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: TaskStatus
    checkpoint_sequence: int = Field(ge=1, strict=True)
    event_sequence: int = Field(ge=0, le=9007199254740991, strict=True)

    def guard(self) -> ExpectedWorkflowState:
        return ExpectedWorkflowState(**self.model_dump())


class WorkbenchControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected: WorkbenchExpectedState


class WorkbenchRecoveryRequest(WorkbenchControlRequest):
    model_profile_id: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    call_id: str = Field(min_length=1, max_length=64)


class WorkbenchDecisionRequest(ApprovalDecision):
    expected: WorkbenchExpectedState


class WorkbenchControlState(BaseModel):
    task_id: str
    status: TaskStatus
    expected: WorkbenchExpectedState | None
    actions: list[Literal["pause", "resume", "cancel"]]
    recovery: QualityRecovery | None = None


class WorkbenchApproval(BaseModel):
    id: str
    operation_sha256: str
    status: Literal["pending", "approved", "rejected", "expired", "superseded", "consumed"]
    plan_version: int
    step_id: str
    specification: ExperimentSpecification
    budget_limits: BudgetLimits
    cost_units: int
    risk_level: Literal[3] = 3
    reason: str
    expires_at: datetime
    actions: list[Literal["approve", "reject", "modify"]]


class WorkbenchApprovalPage(BaseModel):
    task_id: str
    items: list[WorkbenchApproval]
    total: int
    limit: int
    offset: int
