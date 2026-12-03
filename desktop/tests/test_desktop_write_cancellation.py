import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from autoscholar.agent.database_models import AgentTaskRow
from autoscholar.core.audit import AuditEvent, DatabaseAuditSink
from autoscholar.desktop.storage import DesktopDatabase
from autoscholar.orchestration.durable_models import WorkflowJobRow
from autoscholar.orchestration.durable_repository import DurableRepository, ExpectedWorkflowState


@pytest.mark.parametrize("operation", ["audit", "event_sequence", "event_insert", "expect"])
@pytest.mark.parametrize("timeout", [False, True], ids=["cancel", "deadline"])
async def test_interrupted_write_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, timeout: bool
) -> None:
    path = tmp_path / "library.sqlite3"
    db = DesktopDatabase(path)
    repo = DurableRepository(db.session_factory)
    audit = DatabaseAuditSink(db.session_factory)
    record = AuditEvent("one", "request", "local", "read", "GET", "admitted", "dispatch_pending")
    await db.initialize()
    try:
        async with db.session_factory.begin() as session:
            session.add(AgentTaskRow(id="task", status="running", objective="fixture"))
            await session.flush()
            job = WorkflowJobRow(
                task_id="task",
                idempotency_key="key",
                request_sha256="a" * 64,
                status="running",
                owner="worker",
                generation=1,
                lease_until=datetime.now(UTC) + timedelta(minutes=1),
            )
            session.add(job)

        original = aiosqlite.Cursor.execute
        deadline = asyncio.timeout(5)
        target = {
            "audit": "INSERT INTO security_audit",
            "event_sequence": "UPDATE agent_tasks",
            "event_insert": "INSERT INTO workflow_events",
            "expect": "UPDATE agent_tasks",
        }[operation]

        async def pause_after_write(
            cursor: aiosqlite.Cursor, sql: str, *args: Any
        ) -> aiosqlite.Cursor:
            result = await original(cursor, sql, *args)
            if sql.startswith(target):
                if timeout:
                    deadline.reschedule(asyncio.get_running_loop().time())
                else:
                    task.cancel()
                await asyncio.Future()
            return result

        async def write() -> None:
            async with deadline:
                if operation == "audit":
                    await audit.write(record)
                else:
                    async with db.session_factory() as session:
                        if operation.startswith("event"):
                            await repo.event(session, "task", "fixture")
                        else:
                            await repo.expect(session, job, ExpectedWorkflowState("running", 0, 0))
                        await session.commit()

        with monkeypatch.context() as patch:
            patch.setattr(aiosqlite.Cursor, "execute", pause_after_write)
            task = asyncio.create_task(write())
            with pytest.raises(TimeoutError if timeout else asyncio.CancelledError) as retained:
                await task

        # Keep the exception (and its cursor frame) alive during the independent probe.
        with closing(sqlite3.connect(path, timeout=0)) as probe:
            probe.execute("BEGIN IMMEDIATE")
            assert probe.execute("SELECT count(*) FROM security_audit").fetchone() == (0,)
            assert probe.execute("SELECT event_sequence FROM agent_tasks").fetchone() == (0,)
            probe.rollback()
        assert retained.value is not None
        await asyncio.gather(audit.write(record), repo.heartbeat("task", "worker", 1, 60))
        with closing(sqlite3.connect(path)) as probe:
            assert probe.execute("SELECT created_at FROM security_audit").fetchone()[0]
    finally:
        await db.close()
