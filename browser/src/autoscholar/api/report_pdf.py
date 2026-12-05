"""One task-owned, compiled paper PDF. Uploaded reports never enter the RAG pipeline."""

import hashlib
from io import BytesIO
from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from pypdf import PdfReader
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from autoscholar.agent.database_models import TaskReportPDFRow
from autoscholar.api.workbench_repository import WorkbenchRepository
from autoscholar.core.errors import AppError

router = APIRouter()
MAX_BYTES = 8 * 1024 * 1024


class ReportReceipt(BaseModel):
    task_id: str
    sha256: str | None


def validate_pdf(data: bytes) -> None:
    try:
        if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
            raise ValueError
        pdf = PdfReader(BytesIO(data), strict=True)
        if (
            pdf.is_encrypted
            or str(pdf.root_object["/Type"]) != "/Catalog"
            or pdf.get_num_pages() < 1
        ):
            raise ValueError
    except Exception as exc:
        raise AppError(
            status_code=422, code="invalid_pdf", message="Expected a readable, unencrypted PDF"
        ) from exc


def changed() -> AppError:
    return AppError(
        status_code=409,
        code="report_pdf_changed",
        message="Check the current report before replacing it",
    )


@router.get("/tasks/{task_id}/output/pdf/status")
async def report_status(task_id: str, request: Request) -> ReportReceipt:
    async with request.app.state.agent_repository.session_factory() as session:
        await WorkbenchRepository.root(session, task_id)
        sha = await session.scalar(
            select(TaskReportPDFRow.sha256).where(TaskReportPDFRow.task_id == task_id)
        )
    return ReportReceipt(task_id=task_id, sha256=sha)


@router.post("/tasks/{task_id}/output/pdf")
async def receive_report(
    task_id: str,
    request: Request,
    file: Annotated[UploadFile, File()],
    previous_sha256: Annotated[str | None, Form(pattern=r"^[a-f0-9]{64}$")] = None,
) -> ReportReceipt:
    current = await report_status(task_id, request)
    limit = min(MAX_BYTES, request.app.state.settings.document_max_bytes)
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise AppError(
            status_code=413, code="document_too_large", message="Report exceeds upload limit"
        )
    await run_in_threadpool(validate_pdf, data)
    sha = hashlib.sha256(data).hexdigest()
    receipt = ReportReceipt(task_id=task_id, sha256=sha)
    if current.sha256 == sha:
        return receipt
    if previous_sha256 != current.sha256:
        raise changed()
    async with request.app.state.agent_repository.session_factory() as session:
        await WorkbenchRepository.root(session, task_id)
        if previous_sha256:
            result = await session.scalar(
                update(TaskReportPDFRow)
                .where(
                    TaskReportPDFRow.task_id == task_id, TaskReportPDFRow.sha256 == previous_sha256
                )
                .values(sha256=sha, content=data)
                .returning(TaskReportPDFRow.sha256)
            )
            if result is None:
                if (
                    await session.scalar(
                        select(TaskReportPDFRow.sha256).where(TaskReportPDFRow.task_id == task_id)
                    )
                    == sha
                ):
                    return receipt
                raise changed()
        else:
            session.add(TaskReportPDFRow(task_id=task_id, sha256=sha, content=data))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            if (await report_status(task_id, request)).sha256 != sha:
                raise changed() from None
    return receipt


@router.get("/tasks/{task_id}/output/pdf", response_class=Response)
async def download_report(task_id: str, request: Request) -> Response:
    async with request.app.state.agent_repository.session_factory() as session:
        await WorkbenchRepository.root(session, task_id)
        row = await session.get(TaskReportPDFRow, task_id)
        if row is None:
            raise AppError(
                status_code=404, code="report_pdf_missing", message="No report PDF received"
            )
        return Response(
            row.content,
            media_type="application/pdf",
            headers={
                "Content-Disposition": 'attachment; filename="report.pdf"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Content-SHA256": row.sha256,
            },
        )
