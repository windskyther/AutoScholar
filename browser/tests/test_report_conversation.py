"""Report writing continues the original request prefix across durable task boundaries."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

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
    finally:
        await engine.dispose()
