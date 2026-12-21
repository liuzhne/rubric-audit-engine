import logging
from typing import Literal
import uuid
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Response
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.api import guards
from backend.app.api.deps import CurrentPrincipal
from backend.app.api.deps import current_principal
from backend.app.api.deps import require_organization_role
from backend.app.db.models import Paper
from backend.app.db.models import ScoringRun
from backend.app.db.models import SpreadsheetWriteLog
from backend.app.db.session import get_db
from backend.app.schemas.export import BatchExportRequest
from backend.app.schemas.export import ExportLogRead
from backend.app.schemas.export import WriteSheetRequest
from backend.app.services.batches import export_files
from backend.app.services.dev_user import ensure_dev_user
from backend.app.services.report.generator import generate_report
from backend.app.services.report.json_export import build_run_export
from backend.app.services.spreadsheet.excel import export_batch_excel
from backend.app.services.spreadsheet.writer import SpreadsheetWriteError
from backend.app.services.spreadsheet.writer import write_run_to_sheet

router = APIRouter(tags=["exports"])
logger = logging.getLogger(__name__)

#: 输出中心能下载、能预览的三种批次文件。
BatchFileChannel = Literal["html_report", "xlsx", "json"]

#: 成绩数据（学号、姓名、逐项分数、原文引文）不进任何缓存。
NO_STORE = "private, no-store"


def _legacy_thesis_run(
    db: Session,
    run_id: str,
    principal: CurrentPrincipal,
) -> ScoringRun:
    run = guards.visible_run(db, run_id, principal)
    if run.submission_id is not None:
        raise HTTPException(
            status_code=400,
            detail="submission scoring runs must use /api/v2 export endpoints",
        )
    return run


@router.get("/export-logs", response_model=list[ExportLogRead])
def list_export_logs(
    batch_id: Optional[str] = None,
    run_id: Optional[str] = None,
    db: Session = Depends(get_db),
    principal: CurrentPrincipal = Depends(current_principal),
):
    # 导出是成绩数据离开系统的地方。组织归属只回答「是不是本组织的数据」，
    # 不回答「这个人该不该把它导出去」。
    require_organization_role(principal, "org_admin", "teacher")
    query = (
        select(SpreadsheetWriteLog)
        .join(ScoringRun)
        .order_by(SpreadsheetWriteLog.created_at.desc())
    )
    query = query.where(*guards.run_scope(principal))
    if run_id:
        query = query.where(SpreadsheetWriteLog.scoring_run_id == run_id)
    if batch_id:
        query = query.join(Paper).where(Paper.batch_id == batch_id)
    return db.scalars(query).all()


@router.get("/batches/{batch_id}/export.xlsx")
def export_batch(
    batch_id: str,
    db: Session = Depends(get_db),
    principal: CurrentPrincipal = Depends(current_principal),
):
    guards.visible_batch(db, batch_id, principal)
    # 导出是成绩数据离开系统的地方。组织归属只回答「是不是本组织的数据」，
    # 不回答「这个人该不该把它导出去」。
    require_organization_role(principal, "org_admin", "teacher")
    try:
        path = export_batch_excel(db, batch_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=path.name,
    )


@router.post("/scoring-runs/{run_id}/write-sheet", response_model=ExportLogRead)
def write_sheet(
    run_id: str,
    payload: WriteSheetRequest | None = None,
    db: Session = Depends(get_db),
    principal: CurrentPrincipal = Depends(current_principal),
):
    _legacy_thesis_run(db, run_id, principal)
    require_organization_role(principal, "org_admin", "teacher")
    try:
        target_id = payload.target_id if payload else None
        return write_run_to_sheet(db, run_id, target_id=target_id)
    except SpreadsheetWriteError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/scoring-runs/{run_id}/report")
def report(
    run_id: str,
    db: Session = Depends(get_db),
    principal: CurrentPrincipal = Depends(current_principal),
):
    _legacy_thesis_run(db, run_id, principal)
    # 导出是成绩数据离开系统的地方。组织归属只回答「是不是本组织的数据」，
    # 不回答「这个人该不该把它导出去」。
    require_organization_role(principal, "org_admin", "teacher")
    try:
        path = generate_report(db, run_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return FileResponse(path, media_type="text/html; charset=utf-8", filename=path.name)


@router.get("/scoring-runs/{run_id}/export.json")
def export_run_json(
    run_id: str,
    db: Session = Depends(get_db),
    principal: CurrentPrincipal = Depends(current_principal),
):
    """结构化 JSON 导出（运行/论文/逐项/扣分/证据/篇章·格式发现/复核），供下游二次处理。"""
    _legacy_thesis_run(db, run_id, principal)
    # 导出是成绩数据离开系统的地方。组织归属只回答「是不是本组织的数据」，
    # 不回答「这个人该不该把它导出去」。
    require_organization_role(principal, "org_admin", "teacher")
    try:
        return build_run_export(db, run_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/batches/{batch_id}/exports/{channel}/preview")
def preview_batch_export(
    batch_id: str,
    channel: BatchFileChannel,
    response: Response,
    db: Session = Depends(get_db),
    principal: CurrentPrincipal = Depends(current_principal),
):
    """输出中心的预览：与下载同一份数据。

    不写导出记录——数据没有离开系统；但与下载同一角色门槛，否则预览就成了绕开
    门槛拿到报告全文的路。
    """
    batch = guards.visible_batch(db, batch_id, principal)
    require_organization_role(principal, "org_admin", "teacher")
    try:
        payload = export_files.build_preview(db, batch, channel)
    except export_files.ExportBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except export_files.ExportConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    response.headers["Cache-Control"] = NO_STORE
    return payload


@router.post(
    "/batches/{batch_id}/exports/{channel}",
    response_class=Response,
    responses={
        200: {
            "description": "批次文件（HTML 评审报告 / 成绩单 xlsx / 结构化 JSON），作为附件下载。",
            "content": {
                "text/html": {},
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {},
                "application/json": {},
            },
        }
    },
)
def download_batch_export(
    batch_id: str,
    channel: BatchFileChannel,
    payload: BatchExportRequest,
    db: Session = Depends(get_db),
    principal: CurrentPrincipal = Depends(current_principal),
):
    """按当前结果生成批次文件并交给浏览器，同时记一条导出事件。

    一次请求完成生成、记录、交付三件事：文件产出了才记「已生成」，生成失败记
    「失败」并留排查编号。结果版本或预览指纹对不上、成绩单的复核门槛没过，返回
    409，不记录。
    """
    ensure_dev_user(db)
    batch = guards.visible_batch(db, batch_id, principal)
    # 导出是成绩数据离开系统的地方。组织归属只回答「是不是本组织的数据」，
    # 不回答「这个人该不该把它导出去」。
    require_organization_role(principal, "org_admin", "teacher")
    try:
        exported = export_files.build_file(
            db,
            batch,
            channel,
            expected_revision=payload.result_revision,
            expected_fingerprint=payload.content_fingerprint,
        )
    except export_files.ExportBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except export_files.ExportConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception:  # noqa: BLE001 - 任何生成失败都要留痕，再如实报错
        # 异常原文只进服务端日志。导出历史对能看到这个批次的人都可见（不要求导出
        # 角色），截断也不等于脱敏：路径、SQL、内部标识都可能出现在异常文本里。
        # 历史与响应里只留排查编号，维护者按编号在日志里找到同一条。
        reference = uuid.uuid4().hex[:12]
        logger.exception(
            "batch export failed: ref=%s batch=%s channel=%s", reference, batch.id, channel
        )
        db.rollback()
        export_files.record_event(
            db,
            batch,
            organization_id=principal.organization_id,
            actor_id=principal.user_id,
            channel=channel,
            revision=payload.result_revision,
            error="生成失败（服务端错误，排查编号 %s）" % reference,
        )
        raise HTTPException(
            status_code=500,
            detail="文件生成失败，已记入导出历史（排查编号 %s）。" % reference,
        )

    # 先落记录、后交文件：记录写不进去就不交文件，不留没有审计的导出。
    export_files.record_event(
        db,
        batch,
        organization_id=principal.organization_id,
        actor_id=principal.user_id,
        channel=channel,
        revision=exported.result_revision,
    )
    return Response(
        content=exported.content,
        media_type=exported.media_type,
        headers={
            "Content-Disposition": _attachment(exported.file_name, exported.fallback_name),
            "Cache-Control": NO_STORE,
        },
    )


def _attachment(file_name, fallback_name):
    """中文文件名走 RFC 5987 的 ``filename*``，老客户端退回 ASCII 的 ``filename``。"""

    return "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
        fallback_name,
        quote(file_name, safe=""),
    )
