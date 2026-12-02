"""Explicit task links and bounded copies of results included in a submission."""

from typing import Annotated, Literal, cast

from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import CTE, SQLColumnExpression, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from autoscholar.agent.database_models import AgentTaskRow, TaskLinkRow
from autoscholar.core.errors import AppError
from autoscholar.orchestration.durable_models import WorkflowEventRow

TaskId = Annotated[str, StringConstraints(min_length=1, max_length=36)]
ReferenceIds = Annotated[list[TaskId], Field(max_length=5)]
ENDED = frozenset({"succeeded", "partial", "failed", "budget_exceeded", "cancelled"})


class PriorTaskResult(BaseModel):
    task_id: TaskId
    kind: Literal["continuation", "reference"]
    objective: str = Field(max_length=1000)
    status: str
    answer_excerpt: str | None = Field(max_length=4000)


def task_deleted(task_id: str | SQLColumnExpression[str]) -> ColumnElement[bool]:
    return (
        select(WorkflowEventRow.id)
        .where(WorkflowEventRow.task_id == task_id, WorkflowEventRow.kind == "task_deleted")
        .exists()
    )


def continuation_scope(project_id: str | None, task_ids: list[str]) -> CTE:
    """Visible continuation descendants, including the selected tasks."""
    scope = (
        select(AgentTaskRow.id.label("goal_id"), AgentTaskRow.id.label("task_id"))
        .where(AgentTaskRow.project_id == project_id, AgentTaskRow.id.in_(task_ids))
        .cte(recursive=True)
    )
    child = aliased(AgentTaskRow)
    return scope.union(
        select(scope.c.goal_id, child.id)
        .select_from(scope)
        .join(TaskLinkRow, TaskLinkRow.source_task_id == scope.c.task_id)
        .join(child, child.id == TaskLinkRow.task_id)
        .where(
            TaskLinkRow.kind == "continuation",
            child.project_id == project_id,
            child.parent_task_id.is_(None),
            ~task_deleted(child.id),
        )
    )


async def continuation_origin(session: AsyncSession, project_id: str, task_id: str) -> str:
    ancestors = (
        select(AgentTaskRow.id.label("task_id"))
        .where(AgentTaskRow.id == task_id, AgentTaskRow.project_id == project_id)
        .cte(recursive=True)
    )
    parent = aliased(AgentTaskRow)
    ancestors = ancestors.union(
        select(parent.id)
        .select_from(ancestors)
        .join(TaskLinkRow, TaskLinkRow.task_id == ancestors.c.task_id)
        .join(parent, parent.id == TaskLinkRow.source_task_id)
        .where(
            TaskLinkRow.kind == "continuation",
            parent.project_id == project_id,
            parent.parent_task_id.is_(None),
            ~task_deleted(parent.id),
        )
    )
    parent_in_scope = ancestors.alias()
    origin = await session.scalar(
        select(ancestors.c.task_id).where(
            ~select(TaskLinkRow.task_id)
            .join(parent_in_scope, parent_in_scope.c.task_id == TaskLinkRow.source_task_id)
            .where(
                TaskLinkRow.kind == "continuation",
                TaskLinkRow.task_id == ancestors.c.task_id,
            )
            .correlate(ancestors)
            .exists()
        )
    )
    return str(origin) if origin is not None else task_id


async def latest_followup_report(
    session: AsyncSession, scope: CTE, task_id: str
) -> AgentTaskRow | None:
    next_round = aliased(AgentTaskRow)
    statement = (
        select(AgentTaskRow)
        .join(scope, AgentTaskRow.id == scope.c.task_id)
        .where(
            AgentTaskRow.id != task_id,
            AgentTaskRow.status == "succeeded",
            func.trim(AgentTaskRow.answer) != "",
            ~select(TaskLinkRow.task_id)
            .join(next_round, next_round.id == TaskLinkRow.task_id)
            .where(
                TaskLinkRow.source_task_id == AgentTaskRow.id,
                TaskLinkRow.kind == "continuation",
                next_round.status == "succeeded",
                next_round.project_id == AgentTaskRow.project_id,
                next_round.parent_task_id.is_(None),
                func.trim(next_round.answer) != "",
                ~task_deleted(next_round.id),
            )
            .exists(),
        )
        .order_by(AgentTaskRow.created_at.desc(), AgentTaskRow.id.desc())
        .limit(1)
    )
    return cast(AgentTaskRow | None, await session.scalar(statement))


def reference_eligible() -> ColumnElement[bool]:
    return AgentTaskRow.status.in_(ENDED) & (func.trim(AgentTaskRow.answer) != "")


def reference_error() -> AppError:
    return AppError(
        status_code=422,
        code="task_reference_unavailable",
        message="Select distinct, completed tasks with output from the same project",
    )


async def load_reference_rows(
    session: AsyncSession,
    project_id: str | None,
    task_id: str,
    reference_ids: list[str],
    continuation_id: str | None = None,
) -> dict[str, AgentTaskRow]:
    ids = ([continuation_id] if continuation_id else []) + reference_ids
    if not ids:
        return {}
    if not project_id or task_id in ids or len(ids) != len(set(ids)) or len(reference_ids) > 5:
        raise reference_error()
    rows = {
        row.id: row
        for row in await session.scalars(
            select(AgentTaskRow).where(
                AgentTaskRow.id.in_(ids),
                AgentTaskRow.project_id == project_id,
                AgentTaskRow.parent_task_id.is_(None),
                AgentTaskRow.status.in_(ENDED),
                ~task_deleted(AgentTaskRow.id),
            )
        )
    }
    if continuation_id and (
        continuation_id not in rows or rows[continuation_id].mode != "autonomous"
    ):
        raise AppError(
            status_code=422,
            code="task_continuation_unavailable",
            message="The preceding research task must be finished and in the same project",
        )
    if any(item not in rows or not (rows[item].answer or "").strip() for item in reference_ids):
        raise reference_error()
    return rows


def result_excerpt(answer: str | None) -> str | None:
    if answer is None or len(answer) <= 4000:
        return answer
    return answer[:1990] + "\n[...omitted...]\n" + answer[-1990:]


async def prepare_submission_links(
    session: AsyncSession,
    project_id: str | None,
    task_id: str,
    reference_ids: list[str],
    continuation_id: str | None,
) -> tuple[list[TaskLinkRow], list[PriorTaskResult]]:
    rows = await load_reference_rows(session, project_id, task_id, reference_ids, continuation_id)
    links: list[TaskLinkRow] = []
    results: list[PriorTaskResult] = []
    for position, (source_id, kind) in enumerate(
        ([(continuation_id, "continuation")] if continuation_id else [])
        + [(source, "reference") for source in reference_ids]
    ):
        row = rows[source_id]
        links.append(
            TaskLinkRow(task_id=task_id, source_task_id=source_id, kind=kind, position=position)
        )
        results.append(
            PriorTaskResult(
                task_id=source_id,
                kind="continuation" if kind == "continuation" else "reference",
                objective=row.objective[:1000],
                status=row.status,
                answer_excerpt=result_excerpt(row.answer),
            )
        )
    return links, results
