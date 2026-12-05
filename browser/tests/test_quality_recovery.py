"""Recover one uncertain model call on an existing research follow-up."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from autoscholar.agent.database_models import AgentTaskRow, TaskLinkRow
from autoscholar.api.routes.workbench import router
from autoscholar.core.config import Settings
from autoscholar.core.errors import register_exception_handlers
from autoscholar.llm.errors import LLMUnavailableError
from autoscholar.llm.models import ConversationMessage, LLMResult, ToolChoice, ToolDefinition
from autoscholar.llm.profiles import ModelProfileRow, ModelProfiles, current_model_profile
from autoscholar.orchestration.durable import DurableService
from autoscholar.orchestration.durable_models import WorkflowEventRow
from autoscholar.research.quality import ResearchQuality
from tests.test_agent_runner import ScriptedProvider
from tests.test_autonomous import call
from tests.test_research_workflow import OBJECTIVE, research_script, research_service


class InterruptedScreening(ScriptedProvider):
    def __init__(self, *, interrupt: bool = True) -> None:
        super().__init__(research_script())
        self.interrupt = interrupt
        self.commands: list[str] = []
        self.quality_requests: list[list[ConversationMessage]] = []

    async def generate(
        self,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolDefinition] | None = None,
        tool_choice: ToolChoice = "none",
    ) -> LLMResult:
        if not tools or tools[0].name != "submit_research_quality":
            return await super().generate(messages, tools=tools, tool_choice=tool_choice)
        command = messages[-1].content
        assert isinstance(command, str)
        self.commands.append(command)
        self.quality_requests.append(messages)
        result: dict[str, Any] = dict(assessments=[], sections=[], issues=[], decision="continue")
        if self.interrupt and len(self.commands) == 1:
            return call("submit_research_quality", result)
        if self.interrupt and len(self.commands) == 2:
            raise httpx.ReadTimeout("fixture: result unknown")
        bundle = messages[-2].content
        assert isinstance(bundle, str)
        materials = json.loads(bundle)["materials"]
        if command.startswith(("STAGE screen", "STAGE refine")):
            result["assessments"] = [
                dict(
                    source_id=item["id"],
                    verdict="keep",
                    relevance=0.9,
                    time_fit="within_scope" if item["published_at"] else "unknown",
                    reason="Relevant to the requested research",
                    quote=item["text"][:200],
                )
                for item in materials
            ]
        elif command.startswith("STAGE write"):
            result["sections"] = [
                {
                    "heading": "Evidence synthesis",
                    "claims": [
                        {
                            "text": "Low-rank updates adapt model weights",
                            "citations": [
                                {"source_id": item["id"], "quote": item["text"][:200]}
                                for item in materials[:1]
                            ],
                        }
                    ],
                }
            ]
        else:
            assert command.startswith("STAGE check")
            result["decision"] = "accept"
        return call("submit_research_quality", result)


@pytest.mark.parametrize("decision", ["retry", "budget", "cancel"])
async def test_followup_recovery_is_explicit_and_checkpointed(
    tmp_path: Path, decision: str
) -> None:
    provider = InterruptedScreening()
    service, engine = await research_service(
        tmp_path,
        provider,
        database_url="sqlite+aiosqlite:///" + (tmp_path / "recovery.sqlite3").as_posix(),
    )
    for search in service.runner._research_services.values():
        search.results = {
            key: replace(value, published_at="2026-10-12") for key, value in search.results.items()
        }
    service.quality = ResearchQuality(
        service.provider, service.tasks, searches=list(service.runner._research_services.values())
    )
    durable = DurableService(service)
    try:
        async with service.tasks.session_factory.begin() as session:
            session.add(
                AgentTaskRow(
                    id="previous",
                    objective="Previous goal",
                    answer="Previous report",
                    project_id="research-project",
                    status="succeeded",
                    mode="autonomous",
                )
            )
        task_id, _ = await durable.submit(
            {
                "objective": OBJECTIVE,
                "workflow_kind": "research",
                "research_depth": "standard",
                "project_id": "research-project",
                "continuation_of_task_id": "previous",
            },
            "followup-recovery",
        )
        for _ in range(20):
            if not await durable.tick(task_id):
                break
        snapshot, job = await durable.repository.snapshot(task_id)
        assert snapshot.stage == "quality" and snapshot.quality.phase == "screen"
        assert snapshot.quality.correction in provider.commands[-1]
        assert snapshot.quality.correction.startswith("\nCorrection: ")
        assert job.status == "recovery_required" and job.error_code == "external_result_uncertain"
        active_call = next(iter(job.pending_calls))
        prior_usage = dict(job.usage)

        # Reconstruct the service before exposing controls, as on a desktop restart.
        durable = DurableService(service)
        if decision == "budget":
            service.limits = service.limits.model_copy(
                update={"model_calls": prior_usage["model_calls"]}
            )
        app = FastAPI()
        register_exception_handlers(app)
        app.state.agent_repository = service.tasks
        app.state.durable_service = durable
        app.include_router(router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = f"/workbench/tasks/{task_id}"
            response = await client.get(base + "/controls")
            assert response.status_code == 200, response.text
            state = response.json()
            recovery = state["recovery"]
            assert recovery["phase"] == "screen" and recovery["call_id"] == active_call
            assert recovery["completed_steps"] > 0
            assert recovery["can_retry"] == (decision != "budget")
            assert state["actions"] == ["cancel"]
            assert not await durable.tick(task_id)
            assert len(provider.commands) == 2
            payload = {"expected": state["expected"], "call_id": active_call}
            path = base + "/recovery/retry"
            mismatch = await client.post(path, json=payload | {"call_id": "another-call"})
            assert mismatch.status_code == 409
            if decision == "retry":
                responses = await asyncio.gather(
                    client.post(path, json=payload), client.post(path, json=payload)
                )
                assert sorted(response.status_code for response in responses) == [200, 409]
            elif decision == "budget":
                rejected = await client.post(path, json=payload)
                assert rejected.status_code == 409
                assert rejected.json()["error"]["code"] == "autonomous_budget_exceeded"
            else:
                cancelled = await client.post(
                    base + "/control/cancel", json={"expected": state["expected"]}
                )
                assert cancelled.status_code == 200
                assert (await client.post(path, json=payload)).status_code == 409

        assert len(provider.commands) == 2
        saved, current = await durable.repository.snapshot(task_id)
        assert saved.results == snapshot.results and current.usage == prior_usage
        assert saved.prior_task_results == snapshot.prior_task_results
        if decision == "retry":
            assert current.status == "queued" and not current.pending_calls and not current.active
            for _ in range(20):
                if not await DurableService(service).tick(task_id):
                    break
            final, result = await durable.repository.snapshot(task_id)
            assert result.status == "succeeded", (result.error_code, final.quality.phase)
            assert final.quality.accepted and final.answer
            assert final.results == snapshot.results
            assert provider.commands[2] == provider.commands[1]
            assert result.usage["model_calls"] > prior_usage["model_calls"]
            async with service.tasks.session_factory() as session:
                events = list(
                    await session.scalars(
                        select(WorkflowEventRow).where(
                            WorkflowEventRow.task_id == task_id,
                            WorkflowEventRow.kind == "quality_retry_authorized",
                        )
                    )
                )
                assert len(events) == 1 and events[0].payload["call_id"] == active_call
                link = await session.scalar(
                    select(TaskLinkRow).where(TaskLinkRow.task_id == task_id)
                )
                assert link is not None and link.source_task_id == "previous"
        else:
            assert current.status == ("recovery_required" if decision == "budget" else "cancelled")
            assert not await durable.tick(task_id)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("switch", [False, True])
async def test_review_first_planner_call_then_continue_same_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: bool
) -> None:
    provider = ScriptedProvider(research_script())
    service, engine = await research_service(tmp_path, provider)
    durable = DurableService(service)
    try:
        task_id, _ = await durable.submit(
            {"objective": OBJECTIVE, "workflow_kind": "research", "project_id": "research-project"},
            "planner-recovery",
        )

        async def interrupted(*args: Any, **kwargs: Any) -> LLMResult:
            raise LLMUnavailableError(code="llm_connect_timeout", message="fixture")

        with monkeypatch.context() as patch:
            patch.setattr(provider, "generate", interrupted)
            assert await durable.tick(task_id)
        app = FastAPI()
        app.state.agent_repository = service.tasks
        app.state.durable_service = durable
        app.state.model_profiles = ModelProfiles(service.tasks.session_factory, Settings())
        register_exception_handlers(app)
        app.include_router(router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = f"/workbench/tasks/{task_id}"
            state = (await client.get(base + "/controls")).json()
            assert state["recovery"]["phase"] == "planner" and state["recovery"]["can_retry"]
            assert state["recovery"]["model_error"] == "llm_connect_timeout"
            expected = {"expected": state["expected"]}
            receipt = await client.post(base + "/recovery/reconcile", json=expected)
            assert receipt.json()["status"] == "recovery_required"
            assert not provider.calls
            payload = expected | {"call_id": state["recovery"]["call_id"]}
            alternate = "11111111-1111-4111-8111-111111111111"
            if switch:
                payload["model_profile_id"] = alternate
                unavailable = await client.post(base + "/recovery/retry", json=payload)
                assert unavailable.status_code == 422
                async with service.tasks.session_factory.begin() as session:
                    session.add(
                        ModelProfileRow(
                            id=alternate,
                            name="Backup",
                            model="backup-model",
                            enabled=True,
                            base_url="https://fixture.invalid",
                            compatibility_profile="auto",
                            encrypted_key="unused",
                        )
                    )

                async def offline(*args: Any, **kwargs: Any) -> httpx.Response:
                    raise httpx.ConnectTimeout("offline")

                with monkeypatch.context() as patch:
                    patch.setattr(httpx.AsyncClient, "head", offline)
                    denied = await client.post(base + "/recovery/retry", json=payload)
                assert denied.json()["error"]["code"] == "model_connection_unreachable"
                assert (await client.get(base + "/controls")).json() == state
                assert not provider.calls

                async def reachable(*args: Any, **kwargs: Any) -> httpx.Response:
                    return httpx.Response(405)

                monkeypatch.setattr(httpx.AsyncClient, "head", reachable)
                original = provider.generate

                async def assert_selected(*args: Any, **kwargs: Any) -> LLMResult:
                    assert current_model_profile.get() == alternate
                    return await original(*args, **kwargs)

                monkeypatch.setattr(provider, "generate", assert_selected)
            assert (await client.post(base + "/recovery/retry", json=payload)).json() == {
                "task_id": task_id,
                "status": "queued",
            }
            assert (await client.post(base + "/recovery/retry", json=payload)).status_code == 409
        for _ in range(30):
            if not await durable.tick(task_id):
                break
        _, job = await durable.repository.snapshot(task_id)
        assert job.status == "succeeded"
    finally:
        await engine.dispose()
