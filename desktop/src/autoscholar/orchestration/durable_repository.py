"""Transactional queue, fenced leases, immutable checkpoints and operation accounting."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from autoscholar.agent.database_models import AgentTaskRow
from autoscholar.core.budget import BudgetLimits
from autoscholar.core.errors import AppError
from autoscholar.evidence.store import enqueue_publication, exclude_unfinished_reuse, finish_reuse
from autoscholar.llm.profiles import ModelProfileRow
from autoscholar.llm.report_conversation import MAX_REPORT_CHARS, ReportContinuation, ReportHistory
from autoscholar.orchestration.checkpoints import Snapshot, digest
from autoscholar.orchestration.durable_models import (
    WorkflowApprovalRow,
    WorkflowCheckpointRow,
    WorkflowEventRow,
    WorkflowJobRow,
)
from autoscholar.orchestration.task_links import (
    ENDED,
    continuation_origin,
    continuation_scope,
    latest_followup_report,
    prepare_submission_links,
)
from autoscholar.orchestration.task_types import is_research
from autoscholar.rag.database_models import DocumentRow, ProjectRow
from autoscholar.research.quality_models import QUALITY_MODEL_RESERVE, QualityModelPhase

TERMINAL = {"succeeded", "failed", "budget_exceeded", "cancelled"}


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def conflict(code: str, message: str) -> AppError:
    return AppError(status_code=409, code=code, message=message)


class LeaseLost(RuntimeError):
    pass


@dataclass(frozen=True)
class ExpectedWorkflowState:
    status: str
    checkpoint_sequence: int
    event_sequence: int


@dataclass(frozen=True)
class QualityRecovery:
    phase: QualityModelPhase | Literal["planner", "replanner", "reviewer", "writer"]
    call_id: str
    checkpoint_sequence: int
    completed_steps: int
    has_draft: bool
    remaining_model_calls: int
    remaining_tokens: int
    remaining_seconds: int
    can_retry: bool
    model_profile_name: str | None
    model_error: str | None


def quality_recovery(
    snapshot: Snapshot, job: WorkflowJobRow, ceiling: BudgetLimits
) -> QualityRecovery | None:
    """Authorize a single uncertain model call at a replayable checkpoint."""
    if (
        job.status != "recovery_required"
        or job.error_code != "external_result_uncertain"
        or job.owner is not None
        or job.active != {"stage": snapshot.stage, "version": snapshot.version}
        or list(job.pending_calls.values()) != ["llm"]
    ):
        return None
    phase: QualityModelPhase | Literal["planner", "replanner", "reviewer", "writer"]
    if snapshot.stage == "quality" and snapshot.quality.phase in QUALITY_MODEL_RESERVE:
        phase = snapshot.quality.phase
        reserve = QUALITY_MODEL_RESERVE[phase]
    elif snapshot.stage in ("planner", "replanner", "reviewer", "writer"):
        phase = snapshot.stage
        reserve = 1
    else:
        return None
    limits = snapshot.limits.bounded_by(ceiling)
    calls = max(0, limits.model_calls - job.usage.get("model_calls", 0))
    tokens = max(0, limits.total_tokens - job.usage.get("total_tokens", 0))
    seconds = max(0, int(limits.wall_seconds - job.active_seconds))
    return QualityRecovery(
        phase=phase,
        model_profile_name=snapshot.model_profile_name,
        model_error=snapshot.model_error,
        call_id=next(iter(job.pending_calls)),
        checkpoint_sequence=job.checkpoint_sequence,
        completed_steps=sum(
            item.get("status") == "succeeded" for item in snapshot.results.values()
        ),
        has_draft=bool(snapshot.quality.sections),
        remaining_model_calls=calls,
        remaining_tokens=tokens,
        remaining_seconds=seconds,
        can_retry=calls >= reserve and tokens > 0 and seconds > 0,
    )


class DurableRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    @staticmethod
    async def event(session: AsyncSession, task_id: str, kind: str, **payload: Any) -> None:
        # The task-row update serializes all writers until commit. Allocation and event
        # insertion share the caller's transaction, so rollback cannot leave a gap.
        sequence = await session.scalar(
            update(AgentTaskRow)
            .where(AgentTaskRow.id == task_id)
            .values(event_sequence=AgentTaskRow.event_sequence + 1)
            .returning(AgentTaskRow.event_sequence)
            .execution_options(synchronize_session=False)
        )
        if sequence is None:
            raise AppError(status_code=404, code="workflow_not_found", message="Task not found")
        session.add(
            WorkflowEventRow(
                id=str(uuid4()),
                task_id=task_id,
                sequence=sequence,
                kind=kind,
                payload=payload,
            )
        )

    @staticmethod
    async def locked(session: AsyncSession, task_id: str) -> WorkflowJobRow:
        row = await session.scalar(
            select(WorkflowJobRow).where(WorkflowJobRow.task_id == task_id).with_for_update()
        )
        if row is None:
            raise AppError(status_code=404, code="workflow_not_found", message="Workflow not found")
        return row

    @staticmethod
    def fence(row: WorkflowJobRow, owner: str, generation: int) -> None:
        if (
            row.owner != owner
            or row.generation != generation
            or row.lease_until is None
            or utc(row.lease_until) <= datetime.now(UTC)
        ):
            raise LeaseLost("Workflow lease expired or belongs to another worker")

    @staticmethod
    async def expect(
        session: AsyncSession, row: WorkflowJobRow, expected: ExpectedWorkflowState
    ) -> None:
        # Called under the job lock, in the mutation transaction. The conditional
        # task-row write also fences event-only writers (e.g. Memory settings).
        if (row.status, row.checkpoint_sequence) != (expected.status, expected.checkpoint_sequence):
            raise conflict("workbench_state_stale", "Task changed; refresh before deciding")
        matched = await session.scalar(
            update(AgentTaskRow)
            .where(
                AgentTaskRow.id == row.task_id,
                AgentTaskRow.parent_task_id.is_(None),
                AgentTaskRow.event_sequence == expected.event_sequence,
            )
            .values(event_sequence=AgentTaskRow.event_sequence)
            .returning(AgentTaskRow.id)
            .execution_options(synchronize_session=False)
        )
        if matched is None:
            raise conflict("workbench_state_stale", "Task changed; refresh before deciding")

    @staticmethod
    async def status(session: AsyncSession, row: WorkflowJobRow, status: str) -> None:
        row.status = status
        task = await session.get(AgentTaskRow, row.task_id)
        assert task is not None
        task.status = status
        task.metrics = dict(row.usage) | {"wall_seconds": int(row.active_seconds)}
        task.error_code = row.error_code
        task.error_message = (
            "Execution needs inspection; no automatic replay of uncertain operations"
            if status == "recovery_required"
            else None
        )

    @staticmethod
    def checkpoint(session: AsyncSession, row: WorkflowJobRow, snapshot: Snapshot) -> None:
        payload = snapshot.model_dump(mode="json")
        row.checkpoint_sequence += 1
        session.add(
            WorkflowCheckpointRow(
                id=str(uuid4()),
                task_id=row.task_id,
                sequence=row.checkpoint_sequence,
                payload=payload,
                sha256=digest(payload),
            )
        )

    async def enqueue(
        self,
        snapshot: Snapshot,
        key: str,
        request_hash: str,
        *,
        require_managed: bool = False,
        continuation_id: str | None = None,
        reference_ids: list[str] | None = None,
    ) -> tuple[str, bool]:
        async with self.sessions() as session:
            existing = await session.scalar(
                select(WorkflowJobRow).where(WorkflowJobRow.idempotency_key == key)
            )
            if existing is not None:
                if existing.request_sha256 != request_hash:
                    raise conflict("idempotency_conflict", "Key was used with a different request")
                return existing.task_id, False
            if require_managed:
                if not snapshot.model_profile_id:
                    raise AppError(
                        status_code=422,
                        code="model_selection_required",
                        message="Select a managed model",
                    )
                if not is_research(snapshot.workflow_kind):
                    raise AppError(
                        status_code=422,
                        code="task_type_removed",
                        message="Choose a supported task type",
                    )
                if snapshot.workflow_kind == "document_analysis" and (
                    not snapshot.project_id or snapshot.document_ids == []
                ):
                    raise AppError(
                        status_code=422,
                        code="documents_selection_required",
                        message="Select project documents",
                    )
            if snapshot.model_profile_id:
                await self.bind_model(session, snapshot, snapshot.model_profile_id)
            if snapshot.project_id:
                project = await session.scalar(
                    select(ProjectRow)
                    .where(ProjectRow.id == snapshot.project_id, ProjectRow.deleted_at.is_(None))
                    .with_for_update()
                )
                if project is None:
                    raise AppError(
                        status_code=404, code="project_not_found", message="Project not found"
                    )
            if (
                is_research(snapshot.workflow_kind)
                and snapshot.project_id is not None
                and snapshot.document_ids is None
            ):
                # Freeze the current ready set; an empty library is not a required source.
                snapshot.document_ids = list(
                    await session.scalars(
                        select(DocumentRow.id)
                        .where(
                            DocumentRow.project_id == snapshot.project_id,
                            DocumentRow.status == "ready",
                        )
                        .order_by(DocumentRow.id)
                    )
                )
            if snapshot.document_ids:
                ready_ids = set(
                    await session.scalars(
                        select(DocumentRow.id).where(
                            DocumentRow.id.in_(snapshot.document_ids),
                            DocumentRow.project_id == snapshot.project_id,
                            DocumentRow.status == "ready",
                        )
                    )
                )
                if not snapshot.project_id or ready_ids != set(snapshot.document_ids):
                    raise AppError(
                        status_code=422,
                        code="selected_documents_unavailable",
                        message="Selected documents must be ready and belong to the project",
                    )
            if (
                require_managed
                and snapshot.workflow_kind == "document_analysis"
                and not snapshot.document_ids
            ):
                raise AppError(
                    status_code=422,
                    code="documents_selection_required",
                    message="Project documents are required",
                )
            links, snapshot.prior_task_results = await prepare_submission_links(
                session, snapshot.project_id, snapshot.task_id, reference_ids or [], continuation_id
            )
            if continuation_id and snapshot.project_id and is_research(snapshot.workflow_kind):
                origin = await continuation_origin(session, snapshot.project_id, continuation_id)
                scope = continuation_scope(snapshot.project_id, [origin])
                active = await session.scalar(
                    select(AgentTaskRow.id)
                    .join(scope, AgentTaskRow.id == scope.c.task_id)
                    .where(AgentTaskRow.status.not_in(ENDED))
                    .limit(1)
                )
                if active is not None:
                    raise conflict(
                        "task_followup_in_progress", "A round of this goal is still active"
                    )
                latest = await latest_followup_report(session, scope, origin)
                # If the previous append failed, resume from the last successful report.
                previous = latest.id if latest is not None else origin
                if previous != continuation_id:
                    references = [item for item in reference_ids or [] if item != previous]
                    links, snapshot.prior_task_results = await prepare_submission_links(
                        session, snapshot.project_id, snapshot.task_id, references, previous
                    )
                snapshot.report_continuation = await self.report_continuation(
                    session, snapshot, previous
                )
            session.add(
                AgentTaskRow(
                    id=snapshot.task_id,
                    objective=snapshot.objective,
                    project_id=snapshot.project_id,
                    status="queued",
                    mode="autonomous",
                    plan=[],
                    metrics={},
                    research_sources=snapshot.research_sources,
                )
            )
            await session.flush()
            session.add_all(links)
            row = WorkflowJobRow(
                task_id=snapshot.task_id,
                idempotency_key=key,
                request_sha256=request_hash,
                status="queued",
                checkpoint_sequence=0,
                generation=0,
                active={},
                pending_calls={},
                usage={},
                active_seconds=0,
            )
            session.add(row)
            self.checkpoint(session, row, snapshot)
            try:
                await self.event(session, row.task_id, "submitted")
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                existing = await session.scalar(
                    select(WorkflowJobRow).where(WorkflowJobRow.idempotency_key == key)
                )
                if existing is None:
                    raise
                if existing.request_sha256 != request_hash:
                    raise conflict(
                        "idempotency_conflict", "Key was used with a different request"
                    ) from exc
                return existing.task_id, False
        return snapshot.task_id, True

    async def report_continuation(
        self, session: AsyncSession, target: Snapshot, continuation_id: str
    ) -> ReportContinuation | None:
        # The link has already been validated against a visible root in this project.
        source = await session.get(AgentTaskRow, continuation_id)
        if source is None or not (source.answer or "").strip():
            return None
        assert source.answer is not None
        history: ReportHistory | None = None
        job = await session.get(WorkflowJobRow, continuation_id)
        if job is not None and job.status == "succeeded":
            try:
                previous = await self.load_checkpoint(session, job)
            except (AppError, ValidationError):
                previous = None
            if (
                previous is not None
                and previous.workflow_kind == target.workflow_kind
                and previous.model_profile_id == target.model_profile_id
                and previous.model_name == target.model_name
                and previous.document_ids == target.document_ids
                and previous.research_sources == target.research_sources
            ):
                history = previous.report_history
        answer = source.answer
        if len(answer) > MAX_REPORT_CHARS:
            keep = MAX_REPORT_CHARS // 2 - 10
            answer = answer[:keep] + "\n[...omitted...]\n" + answer[-keep:]
        return ReportContinuation(objective=source.objective[:1000], answer=answer, history=history)

    async def snapshot(self, task_id: str) -> tuple[Snapshot, WorkflowJobRow]:
        async with self.sessions() as session:
            row = await session.get(WorkflowJobRow, task_id)
            if row is None:
                raise AppError(
                    status_code=404, code="workflow_not_found", message="Workflow not found"
                )
            snapshot = await self.load_checkpoint(session, row)
            session.expunge(row)
            return snapshot, row

    @staticmethod
    async def load_checkpoint(session: AsyncSession, row: WorkflowJobRow) -> Snapshot:
        checkpoint = await session.scalar(
            select(WorkflowCheckpointRow).where(
                WorkflowCheckpointRow.task_id == row.task_id,
                WorkflowCheckpointRow.sequence == row.checkpoint_sequence,
            )
        )
        if checkpoint is None or checkpoint.sha256 != digest(checkpoint.payload):
            raise conflict("checkpoint_integrity_failed", "Checkpoint integrity check failed")
        snapshot = Snapshot.model_validate(checkpoint.payload)
        if snapshot.task_id != row.task_id:
            raise conflict("checkpoint_integrity_failed", "Checkpoint task mismatch")
        return snapshot

    @staticmethod
    async def bind_model(session: AsyncSession, snapshot: Snapshot, profile_id: str) -> None:
        profile = await session.scalar(
            select(ModelProfileRow)
            .where(
                ModelProfileRow.id == profile_id,
                ModelProfileRow.enabled.is_(True),
            )
            .with_for_update()
        )
        if profile is None:
            raise AppError(
                status_code=422,
                code="model_profile_unavailable",
                message="Selected model is missing or disabled",
            )
        snapshot.model_profile_name = profile.name
        snapshot.model_name = profile.model
        snapshot.model_profile_id = profile_id

    async def retry_quality_call(
        self,
        task_id: str,
        expected: ExpectedWorkflowState,
        call_id: str,
        ceiling: BudgetLimits,
        model_profile_id: str | None = None,
    ) -> str:
        async with self.sessions() as session:
            job = await self.locked(session, task_id)
            await self.expect(session, job, expected)
            snapshot = await self.load_checkpoint(session, job)
            recovery = quality_recovery(snapshot, job, ceiling)
            if recovery is None or recovery.call_id != call_id:
                raise conflict("workflow_state_conflict", "This call cannot be retried")
            if not recovery.can_retry:
                raise conflict("autonomous_budget_exceeded", "Insufficient remaining budget")
            if model_profile_id is not None and model_profile_id != snapshot.model_profile_id:
                # Provider-specific report turns cannot serve as a prefix on another connection.
                snapshot.report_history = None
                if snapshot.report_continuation:
                    snapshot.report_continuation.history = None
                await self.bind_model(session, snapshot, model_profile_id)
                snapshot.model_error = None
                self.checkpoint(session, job, snapshot)
            # Keep the original call journal and accounted usage. Clear the in-flight
            # markers only for this authorized call, in the same transaction as requeue.
            job.pending_calls = {}
            job.active = {}
            job.error_code = None
            await self.status(session, job, "queued")
            await self.event(
                session,
                task_id,
                "quality_retry_authorized",
                call_id=call_id,
                checkpoint_sequence=job.checkpoint_sequence,
                phase=recovery.phase,
                model_profile_id=snapshot.model_profile_id,
            )
            await session.commit()
            return job.status

    async def claim(
        self,
        owner: str,
        lease_seconds: int,
        task_id: str | None = None,
    ) -> tuple[str, int] | None:
        now = datetime.now(UTC)
        async with self.sessions() as session:
            query = (
                select(WorkflowJobRow)
                .where(
                    or_(
                        WorkflowJobRow.status == "queued",
                        WorkflowJobRow.status.in_(
                            ["running", "pause_requested", "cancel_requested"]
                        )
                        & (WorkflowJobRow.lease_until < now),
                    )
                )
                .order_by(WorkflowJobRow.created_at, WorkflowJobRow.task_id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if task_id is not None:
                query = query.where(WorkflowJobRow.task_id == task_id)
            row = await session.scalar(query)
            if row is None:
                return None
            prior = row.status
            row.generation += 1
            row.owner = owner
            row.lease_until = datetime.now(UTC) + timedelta(seconds=lease_seconds)
            # An expired in-flight unit must be reconciled by the worker, never replayed blindly.
            if prior == "queued":
                await self.status(session, row, "running")
            await self.event(
                session, row.task_id, "claimed", generation=row.generation, previous=prior
            )
            await session.commit()
            return row.task_id, row.generation

    async def heartbeat(self, task_id: str, owner: str, generation: int, seconds: int) -> str:
        async with self.sessions() as session:
            row = await self.locked(session, task_id)
            self.fence(row, owner, generation)
            row.lease_until = datetime.now(UTC) + timedelta(seconds=seconds)
            await session.commit()
            return row.status

    async def reconcile_calls(
        self,
        task_id: str,
        *,
        owner: str | None = None,
        generation: int | None = None,
        checkpoint_sequence: int | None = None,
    ) -> dict[str, str]:
        from autoscholar.tool_platform.operation_models import CoreToolCallRow
        from autoscholar.tool_platform.registry import InvocationRegistry

        async with self.sessions() as session:
            job = await self.locked(session, task_id)
            if owner is not None and generation is not None:
                self.fence(job, owner, generation)
            elif (
                job.status != "recovery_required"
                or job.owner is not None
                or job.checkpoint_sequence != checkpoint_sequence
            ):
                raise conflict("workflow_state_conflict", "Recovery state or checkpoint changed")
            pending = dict(job.pending_calls)
            for operation_id, kind in list(pending.items()):
                call = await session.get(CoreToolCallRow, operation_id)
                if call is None or call.parent_task_id != task_id or kind != "mcp:" + call.tool:
                    continue
                if await InvocationRegistry.receipt_status(session, call) != "completed":
                    continue
                pending.pop(operation_id)
                await self.event(
                    session,
                    task_id,
                    "call_reconciled",
                    call_id=operation_id,
                    service=call.service,
                    tool=call.tool,
                )
            job.pending_calls = pending
            await session.commit()
            return pending

    async def queue_reconciled(self, task_id: str, checkpoint_sequence: int) -> str:
        async with self.sessions() as session:
            job = await self.locked(session, task_id)
            if (
                job.status != "recovery_required"
                or job.owner is not None
                or job.checkpoint_sequence != checkpoint_sequence
                or job.pending_calls
            ):
                raise conflict("workflow_state_conflict", "Recovery state changed")
            job.error_code = None
            await self.status(session, job, "queued")
            await self.event(
                session, task_id, "recovery_verified", checkpoint_sequence=checkpoint_sequence
            )
            await session.commit()
            return job.status

    async def quarantine(self, task_id: str, owner: str, generation: int) -> None:
        async with self.sessions() as session:
            row = await self.locked(session, task_id)
            self.fence(row, owner, generation)
            row.error_code = "checkpoint_integrity_failed"
            row.owner, row.lease_until = None, None
            await self.status(session, row, "recovery_required")
            await self.event(session, task_id, "checkpoint_rejected")
            await session.commit()

    async def begin(
        self,
        task_id: str,
        owner: str,
        generation: int,
        active: dict[str, Any],
    ) -> str:
        async with self.sessions() as session:
            row = await self.locked(session, task_id)
            self.fence(row, owner, generation)
            if row.active or row.pending_calls:
                raise conflict("operation_uncertain", "An earlier operation needs reconciliation")
            if row.status == "running":
                if operation_hash := active.get("operation_sha256"):
                    approval = await session.scalar(
                        select(WorkflowApprovalRow).where(
                            WorkflowApprovalRow.task_id == task_id,
                            WorkflowApprovalRow.operation_sha256 == operation_hash,
                        )
                    )
                    if (
                        approval is None
                        or approval.status != "approved"
                        or utc(approval.expires_at) <= datetime.now(UTC)
                    ):
                        raise conflict("approval_required", "A current approval is required")
                    approval.status = "consumed"
                    await self.event(session, task_id, "approval_consumed", approval_id=approval.id)
                row.active = active
                await self.event(session, task_id, "unit_started", **active)
            await session.commit()
            return row.status

    async def journal(
        self,
        task_id: str,
        owner: str,
        generation: int,
        call_id: str,
        kind: str,
        starting: bool,
        usage: dict[str, int],
        elapsed: float,
    ) -> None:
        async with self.sessions() as session:
            row = await self.locked(session, task_id)
            self.fence(row, owner, generation)
            pending = dict(row.pending_calls)
            if kind == "budget":
                pass
            elif kind == "llm_local_rejected":
                if starting:
                    raise LeaseLost("Local rejection cannot start an external operation")
                if call_id:
                    if pending.pop(call_id, None) != "llm":
                        raise LeaseLost("Local rejection journal mismatch")
                    # Undo only this proven-unsent reservation. All token totals stay intact.
                    row.usage = {
                        **row.usage,
                        "model_calls": max(0, row.usage.get("model_calls", 0) - 1),
                    }
            elif starting:
                if pending:
                    raise conflict("operation_uncertain", "Previous external result is uncertain")
                if row.status == "cancel_requested":
                    raise conflict("workflow_cancel_requested", "Cancellation was requested")
                pending[call_id] = kind
            else:
                if pending.pop(call_id, None) != kind:
                    raise LeaseLost("Operation journal mismatch")
            row.pending_calls = pending
            row.usage = {key: max(value, row.usage.get(key, 0)) for key, value in usage.items()}
            row.active_seconds = max(row.active_seconds, elapsed)
            await self.event(
                session,
                task_id,
                "budget_saved"
                if kind == "budget"
                else (
                    "local_request_rejected"
                    if kind == "llm_local_rejected"
                    else ("call_started" if starting else "call_finished")
                ),
                call_id=call_id,
                kind_name=kind,
                **({"dispatched": False} if kind == "llm_local_rejected" else {}),
            )
            await session.commit()

    async def save(
        self,
        task_id: str,
        owner: str,
        generation: int,
        snapshot: Snapshot,
        usage: dict[str, int],
        elapsed: float,
        *,
        status: str = "queued",
        error_code: str | None = None,
    ) -> None:
        async with self.sessions() as session:
            row = await self.locked(session, task_id)
            self.fence(row, owner, generation)
            if row.status == "cancel_requested":
                status = "cancelled"
            elif row.pending_calls and status not in {"cancelled", "budget_exceeded"}:
                if list(row.pending_calls.values()) == ["llm"] and error_code in {
                    "llm_connect_timeout",
                    "llm_timeout",
                    "llm_unavailable",
                    "llm_rate_limited",
                    "llm_authentication_failed",
                    "llm_upstream_error",
                }:
                    snapshot.model_error = error_code
                status, error_code = "recovery_required", "external_result_uncertain"
            elif row.status == "pause_requested" and status == "queued":
                status = "paused"
            row.usage = {key: max(value, row.usage.get(key, 0)) for key, value in usage.items()}
            row.active_seconds = max(row.active_seconds, elapsed)
            row.error_code = error_code
            self.checkpoint(session, row, snapshot)
            if status != "recovery_required":
                row.active = {}
            row.owner, row.lease_until = None, None
            await self.status(session, row, status)
            task = await session.get(AgentTaskRow, task_id)
            assert task is not None
            task.plan = [step.description for step in snapshot.plan.steps] if snapshot.plan else []
            task.answer = (
                snapshot.answer
                if (
                    status == "succeeded"
                    or (
                        status in {"failed", "budget_exceeded"}
                        and snapshot.quality.sections
                        and not snapshot.quality.accepted
                    )
                )
                else None
            )
            children = (
                await session.scalars(
                    select(AgentTaskRow).where(
                        AgentTaskRow.parent_task_id == task_id,
                    )
                )
            ).all()
            task.metrics = dict(task.metrics) | {
                key: sum(child.metrics.get(key, 0) for child in children)
                for key in (
                    "artifact_count",
                    "artifact_bytes",
                    "files_written",
                    "experiment_duration_ms",
                    "experiments_started",
                    "experiments_succeeded",
                )
            }
            await self.event(
                session,
                task_id,
                "checkpoint_saved",
                sequence=row.checkpoint_sequence,
                stage=snapshot.stage,
                status=status,
            )
            if status == "succeeded":
                await finish_reuse(session, snapshot)
                await enqueue_publication(session, snapshot, row.checkpoint_sequence)
            elif status in TERMINAL:
                await exclude_unfinished_reuse(session, task_id)
            await session.commit()

    async def control(
        self, task_id: str, action: str, *, expected: ExpectedWorkflowState | None = None
    ) -> str:
        async with self.sessions() as session:
            row = await self.locked(session, task_id)
            if expected is not None:
                await self.expect(session, row, expected)
                allowed = {
                    "pause": {"queued", "running"},
                    "resume": {"paused"},
                    "cancel": {
                        "queued",
                        "running",
                        "paused",
                        "pause_requested",
                        "awaiting_approval",
                        "recovery_required",
                    },
                }
                if row.status not in allowed.get(action, set()):
                    raise conflict(
                        "workflow_state_conflict", "Control is unavailable in this state"
                    )
            status = row.status
            if action == "pause":
                if status in {"queued", "paused"}:
                    status = "paused"
                elif status in {"running", "pause_requested"}:
                    status = "pause_requested"
                else:
                    raise conflict("workflow_state_conflict", "Task cannot be paused in this state")
            elif action == "resume":
                if status == "paused":
                    status = "queued"
                elif status not in {"queued", "running"}:
                    raise conflict(
                        "workflow_state_conflict", "Resolve approval/recovery before resume"
                    )
            elif action == "cancel":
                if status in TERMINAL:
                    return status
                if status in {"running", "pause_requested", "cancel_requested"}:
                    status = "cancel_requested"
                elif status not in TERMINAL:
                    status = "cancelled"
            else:
                raise ValueError("Unknown workflow action")
            await self.status(session, row, status)
            if status == "cancelled":
                await exclude_unfinished_reuse(session, task_id)
            await self.event(session, task_id, action, status=status)
            await session.commit()
            return status

    async def history(self, task_id: str, kind: str, limit: int = 50) -> list[dict[str, Any]]:
        async with self.sessions() as session:
            await self.locked(session, task_id)
            if kind == "checkpoints":
                checkpoints = (
                    await session.scalars(
                        select(WorkflowCheckpointRow)
                        .where(
                            WorkflowCheckpointRow.task_id == task_id,
                        )
                        .order_by(WorkflowCheckpointRow.sequence.desc())
                        .limit(limit)
                    )
                ).all()
                return [
                    {
                        "sequence": row.sequence,
                        "sha256": row.sha256,
                        "stage": row.payload["stage"],
                        "plan_version": row.payload["version"],
                        "created_at": row.created_at.isoformat(),
                    }
                    for row in checkpoints
                ]
            events = (
                await session.scalars(
                    select(WorkflowEventRow)
                    .where(
                        WorkflowEventRow.task_id == task_id,
                    )
                    .order_by(WorkflowEventRow.sequence.desc())
                    .limit(limit)
                )
            ).all()
            return [
                {
                    "id": row.id,
                    "sequence": row.sequence,
                    "kind": row.kind,
                    "payload": row.payload,
                    "created_at": row.created_at.isoformat(),
                }
                for row in events
            ]
