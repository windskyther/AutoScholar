"""Report writing continues the original request prefix across durable task boundaries."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from autoscholar.agent.database_models import AgentTaskRow, TaskLinkRow
from autoscholar.api.workbench_repository import WorkbenchRepository
from autoscholar.api.workbench_task_links import view
from autoscholar.core.errors import AppError
from autoscholar.llm.models import AssistantToolCallMessage, ChatMessage, ToolResultMessage
from autoscholar.llm.openai_compatible import OpenAICompatibleProvider
from autoscholar.orchestration.durable import DurableService
from autoscholar.research.quality import ResearchQuality
from tests.test_quality_recovery import InterruptedScreening
from tests.test_research_workflow import OBJECTIVE, research_script, research_service


@pytest.mark.parametrize("depth", ["quick", "standard"])
async def test_report_followup_appends_to_the_original_model_request(
    tmp_path: Path, depth: str
) -> None:
    provider = InterruptedScreening(interrupt=False)
    service, engine = await research_service(tmp_path, provider)
    for search in service.runner._research_services.values():
        search.results = {
            key: replace(value, published_at="2026-10-12") for key, value in search.results.items()
        }
    service.quality = ResearchQuality(
        service.provider, service.tasks, searches=list(service.runner._research_services.values())
    )
    payload = {
        "objective": OBJECTIVE,
        "workflow_kind": "research",
        "research_depth": depth,
        "project_id": "research-project",
    }
    durable = DurableService(service)

    async def finish(task_id: str) -> None:
        for _ in range(30):
            if not await DurableService(service).tick(task_id):
                break
        _, job = await durable.repository.snapshot(task_id)
        assert job.status == "succeeded", (job.status, job.error_code)

    def writer_messages() -> list[list[object]]:
        if depth == "quick":
            return [
                list(entry["messages"])
                for entry in provider.calls
                if entry.get("tools") and entry["tools"][0].name == "submit_research_report"
            ]
        return [
            list(messages)
            for command, messages in zip(provider.commands, provider.quality_requests, strict=True)
            if command.startswith("STAGE write")
        ]

    try:
        parent, _ = await durable.submit(payload, "first")
        await finish(parent)
        first = writer_messages()[0]
        assert all(isinstance(item, ChatMessage) for item in first)
        snapshot, _ = await durable.repository.snapshot(parent)
        assert snapshot.report_history is not None
        assert len(snapshot.report_history.turns) == 1

        followup_objective = OBJECTIVE + " — include limitations"
        second_script = deepcopy(research_script())
        second_script[0].tool_calls[0].arguments["goal"] = followup_objective
        provider.responses.extend(second_script)
        child, _ = await DurableService(service).submit(
            payload | {"objective": followup_objective, "continuation_of_task_id": parent},
            "second",
        )
        await finish(child)
        assert child != parent
        new, _ = await durable.repository.snapshot(child)
        assert new.report_history is not None
        assert len(new.report_history.turns) == 2
        second = writer_messages()[-1]
        # Compare the data passed to the actual Chat Completions serializer.
        prefix = second[: len(first)]
        assert prefix == first
        for before, after in zip(first, prefix, strict=True):
            assert isinstance(before, ChatMessage) and isinstance(after, ChatMessage)
            assert OpenAICompatibleProvider._serialize_message(before) == (
                OpenAICompatibleProvider._serialize_message(after)
            )
        assistant, acknowledgment = second[len(first) : len(first) + 2]
        assert isinstance(assistant, AssistantToolCallMessage)
        assert isinstance(acknowledgment, ToolResultMessage)
        assert assistant.tool_calls[0].id == acknowledgment.tool_call_id
        current = second[len(first) + 2]
        assert isinstance(current, ChatMessage)
        if depth == "standard":
            assert json.loads(current.content)["objective"] == followup_objective
        else:
            assert followup_objective in current.content
        # A subsequent append from the original goal must use the latest report.
        third, _ = await durable.submit(
            payload | {"continuation_of_task_id": parent},
            "third",
        )
        next_round, _ = await durable.repository.snapshot(third)
        assert next_round.prior_task_results[0].task_id == child
        assert next_round.report_continuation is not None
        assert next_round.report_continuation.history == new.report_history
        with pytest.raises(AppError) as blocked:
            await durable.submit(payload | {"continuation_of_task_id": parent}, "in-progress")
        assert blocked.value.code == "task_followup_in_progress"
        store = WorkbenchRepository(service.tasks.session_factory)
        assert not (await view(store, parent, limit=20, offset=0)).can_append
    finally:
        await engine.dispose()


async def test_goal_combines_round_usage_and_keeps_last_successful_report(tmp_path: Path) -> None:
    service, engine = await research_service(tmp_path, InterruptedScreening(interrupt=False))
    project_id = "research-project"
    try:
        async with service.tasks.session_factory.begin() as session:
            for task_id, status, answer, count, parent_id in [
                ("goal", "succeeded", "# Original", 10, None),
                ("early", "succeeded", "# First combined", 20, None),
                ("combined", "succeeded", "# Latest combined", 30, None),
                ("failed", "failed", "# Unverified draft", 40, None),
                ("internal", "succeeded", None, 999, "goal"),
                ("reference", "succeeded", "# Unrelated", 300, None),
            ]:
                session.add(
                    AgentTaskRow(
                        id=task_id,
                        objective=task_id,
                        status=status,
                        answer=answer,
                        mode="autonomous",
                        parent_task_id=parent_id,
                        project_id=project_id,
                        metrics={"input_tokens": count, "output_tokens": count // 2},
                    )
                )
                await session.flush()
            session.add_all(
                TaskLinkRow(task_id=task_id, source_task_id=source_id, kind=kind, position=0)
                for task_id, source_id, kind in [
                    ("early", "goal", "continuation"),
                    ("combined", "early", "continuation"),
                    ("failed", "combined", "continuation"),
                    ("combined", "reference", "reference"),
                ]
            )

        store = WorkbenchRepository(service.tasks.session_factory)
        listing = await store.tasks(
            project_id, status=None, mode=None, query=None, limit=20, offset=0
        )
        goal = next(item for item in listing.items if item.task_id == "goal")
        assert goal.goal_tokens is not None
        assert (goal.goal_tokens.input_tokens, goal.goal_tokens.output_tokens) == (100, 50)
        overview = await store.overview("goal", limit=20, offset=0)
        assert overview.task.goal_tokens == goal.goal_tokens
        assert overview.task.metrics.input_tokens == 10
        assert overview.answer == "# Latest combined" and overview.report_task_id == "combined"
        assert await store.markdown("goal") == ("goal", "# Latest combined")
        earlier = await store.overview("early", limit=20, offset=0)
        assert earlier.answer == "# First combined" and earlier.task.goal_tokens is None
        assert await store.markdown("early") == ("early", "# First combined")
        assert (await store.overview("failed", limit=20, offset=0)).answer == "# Unverified draft"
        links = await view(store, "goal", limit=20, offset=0)
        assert {item.task_id for item in links.followups.items} == {"early", "combined", "failed"}
        async with service.tasks.session_factory() as session:
            answer = await session.scalar(
                select(AgentTaskRow.answer).where(AgentTaskRow.id == "goal")
            )
            assert answer == "# Original"
    finally:
        await engine.dispose()
