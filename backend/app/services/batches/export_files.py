"""输出中心的批次文件：HTML 评审报告、成绩单、结构化数据。

修的是一个已上线的缺陷：输出中心的「生成」只写一条 ExportEvent，从来不产出文件——
历史里写着「已生成」，用户却什么也拿不到。审计记录描述了一件没有发生的事，比没有
记录更糟。现在一次下载请求同时完成三件事：按当前结果生成文件、记一条导出事件、
把文件交给浏览器；生成失败则记「失败」并写明原因。

口径：

- **结果集合与导出预检用同一个选择器**（``select_current_results``）：每份材料只取
  当前结果，重评留下的旧 run 不进文件。
- **只收入有有效结论的 run**（scored / reviewed）。没有结论的材料计数并写明，不编
  造分数。
- **成绩单要求复核清零**，与预检的 ``can_export_final`` 是同一个条件，服务端同样
  校验，不只靠按钮置灰。报告与结构化数据允许在中间状态导出，但会在文件里标注未完成。
- **生成期间结果有变化就整份作废**（计划 §5-F「期间状态变化返回冲突而不输出混合
  结果」）。生成前后各取一次内容指纹，不一致返回冲突，不交出半新半旧的文件。
- **文件与预览共用同一份数据**：预览看到的就是下载得到的。预览不记导出事件——数据
  没有离开系统——但与下载同一角色门槛，否则预览就成了绕开门槛拿报告的路。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
import hashlib
import io
import json
import re

from sqlalchemy import select

from backend.app.db.models import ExportEvent
from backend.app.db.models import ManualReviewTask
from backend.app.db.models import Paper
from backend.app.db.models import ScoreItem
from backend.app.db.models import ScoringRun
from backend.app.services.batches.exports import build_export_precheck
from backend.app.services.batches.results import SCORED_STATUSES
from backend.app.services.batches.results import select_current_results
from backend.app.services.batches.review_queue import OPEN_TASK_STATUSES
from backend.app.services.report.generator import render_batch_report
from backend.app.services.report.generator import report_artifact
from backend.app.services.report.json_export import build_run_export
from backend.app.services.spreadsheet.excel import batch_profile
from backend.app.services.spreadsheet.excel import batch_sheet_data
from backend.app.services.spreadsheet.excel import build_batch_workbook
from backend.app.services.spreadsheet.excel import load_runs_for_export


#: 产出文件的通道。Sheets 是写到外部表格，不产出文件，不在这里。
FILE_CHANNELS = ("html_report", "xlsx", "json")

#: 正式成绩类通道：要求复核清零（与预检 can_export_final 同一条件）。
FINAL_CHANNELS = frozenset({"xlsx"})

#: 批次结构化数据的格式标识；每个 run 仍是既有的 ``paper-grading/run-export@1``。
BATCH_EXPORT_SCHEMA = "paper-grading/batch-export@1"

#: 成绩单预览每张表最多带回的行数。超出部分在预览里写明，完整内容以下载为准。
PREVIEW_ROW_LIMIT = 500

#: 文件里的时间写北京时间：用户都在国内，UTC 会让「几点导出的」对不上。
#: 用固定偏移而不是 zoneinfo——精简镜像里不一定装了时区库。
BEIJING = timezone(timedelta(hours=8))

_CHANNEL_FILES = {
    "html_report": ("评审报告", "report", "html", "text/html; charset=utf-8"),
    "xlsx": (
        "成绩单",
        "scores",
        "xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    "json": ("结构化数据", "data", "json", "application/json"),
}


class ExportBlocked(Exception):
    """成绩单的门槛没过：复核未清零。"""

    def __init__(self, reasons):
        self.reasons = list(reasons)
        super().__init__(" ".join(self.reasons))


class ExportConflict(Exception):
    """调用方看到的结果已经过时，或生成期间结果变了。"""


@dataclass(frozen=True)
class BatchExportFile:
    channel: str
    #: 给用户看的文件名，可以含中文。
    file_name: str
    #: 纯 ASCII 的备用文件名（Content-Disposition 的 ``filename=``）。
    fallback_name: str
    media_type: str
    content: bytes
    result_revision: str


@dataclass(frozen=True)
class _Context:
    batch: object
    selection: object
    precheck: dict
    runs: list
    missing_paper_ids: tuple
    #: 收入文件的 run（选择器给出的顺序）；指纹前后两次都按这一组取。
    run_ids: tuple = ()
    #: 加载实体之前取的内容指纹；只有生成文件时才取。
    fingerprint: str | None = None


def _context(session, batch, *, fingerprint=False):
    selection = select_current_results(session, batch)
    precheck = build_export_precheck(session, batch)
    if precheck["result_revision"] != selection.revision:
        # 两次读取之间有人重评：这一刻的结果集合本身就不确定。
        raise ExportConflict("批次结果正在变化，请稍后重试。")
    valid_run_ids = tuple(
        run_id
        for paper_id, run_id in selection.runs.items()
        if selection.run_statuses.get(paper_id) in SCORED_STATUSES
    )
    # 指纹要在加载实体**之前**取：文件内容来自下面加载的实体，加载之后才取，
    # 两步之间的改分就落在两次指纹都看不见的地方。
    before = _content_fingerprint(session, batch, valid_run_ids) if fingerprint else None
    runs = load_runs_for_export(session, list(valid_run_ids))
    runs.sort(key=_paper_order)
    missing = tuple(
        paper_id
        for paper_id in selection.paper_ids
        if selection.run_statuses.get(paper_id) not in SCORED_STATUSES
    )
    return _Context(batch, selection, precheck, runs, missing, valid_run_ids, before)


def _paper_order(run):
    """有学号的按学号排在前面，没有学号的（通用文档）按文件名；最后用 id 定死顺序。"""

    paper = run.paper
    return (
        0 if paper.student_id else 1,
        paper.student_id or "",
        paper.file_name or "",
        paper.created_at or datetime.min,
        paper.id,
    )


def _require_gate(channel, context):
    if channel in FINAL_CHANNELS and not context.precheck["can_export_final"]:
        raise ExportBlocked(item["message"] for item in context.precheck["blocking"])


def _content_fingerprint(session, batch, run_ids):
    """决定文件内容的那几样东西的摘要：结果集合、各 run 的状态与总分、各评分项的修订号。

    只取列、不取实体：会话里已经加载过的对象不会因为再查一次而刷新，取实体会读到
    旧值，指纹也就失去意义。run 被删掉同样会让指纹变化（少了一行）。
    """

    run_ids = list(run_ids)
    parts = [select_current_results(session, batch).revision]
    if run_ids:
        for row in session.execute(
            select(ScoringRun.id, ScoringRun.status, ScoringRun.final_total_score)
            .where(ScoringRun.id.in_(run_ids))
            .order_by(ScoringRun.id)
        ):
            parts.append("run:%s:%s:%s" % tuple(row))
        for row in session.execute(
            select(ScoreItem.id, ScoreItem.review_revision)
            .where(ScoreItem.scoring_run_id.in_(run_ids))
            .order_by(ScoreItem.id)
        ):
            parts.append("item:%s:%s" % tuple(row))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 三种内容


def _open_blocking_run_ids(session, run_ids):
    if not run_ids:
        return set()
    return set(
        session.scalars(
            select(ManualReviewTask.scoring_run_id).where(
                ManualReviewTask.scoring_run_id.in_(run_ids),
                ManualReviewTask.status.in_(OPEN_TASK_STATUSES),
            )
        ).all()
    )


def _incomplete_reasons(context):
    if context.precheck["can_export_final"]:
        return []
    return [item["message"] for item in context.precheck["blocking"]]


def _report_html(session, context, now):
    blocked = _open_blocking_run_ids(session, [run.id for run in context.runs])
    entries = []
    for run in context.runs:
        artifact, labels = report_artifact(session, run)
        if run.id in blocked:
            # 计划 §5-F：审计导出在中间状态可用，但「保持空总分并标注未完成」。阻塞项的
            # 结论还不成立，把旧总分印出来，读者会把它当成这份材料的成绩。
            status = "有未解决的阻塞任务，总分未成立"
            artifact = dict(
                artifact, scores=dict(artifact["scores"], final_total=None, grade="")
            )
        elif run.status == "reviewed":
            status = "已复核"
        else:
            status = "待复核"
        entries.append({"artifact": artifact, "labels": labels, "status": status})
    profile = batch_profile(context.batch)
    return render_batch_report(
        batch_name=context.batch.name,
        generated_at="%s（北京时间）" % now.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M"),
        revision=context.selection.revision[:12],
        identity_columns=list(profile.spreadsheet_detail_identity),
        entries=entries,
        missing_count=len(context.missing_paper_ids),
        incomplete_reasons=_incomplete_reasons(context),
    )


def _missing_materials(session, context):
    if not context.missing_paper_ids:
        return []
    papers = {
        paper.id: paper
        for paper in session.scalars(
            select(Paper).where(Paper.id.in_(context.missing_paper_ids))
        ).all()
    }
    result = []
    for paper_id in context.missing_paper_ids:
        paper = papers.get(paper_id)
        result.append(
            {
                "paper_id": paper_id,
                "file_name": getattr(paper, "file_name", None),
                "student_id": getattr(paper, "student_id", None),
                "student_name": getattr(paper, "student_name", None),
                # failed 表示最近一次评分失败；None 表示本轮还没有结论。
                "run_status": context.selection.run_statuses.get(paper_id),
            }
        )
    return result


def _json_document(session, context, now):
    precheck = context.precheck
    return {
        "schema": BATCH_EXPORT_SCHEMA,
        "batch": {
            "id": context.batch.id,
            "name": context.batch.name,
            "status": context.batch.status,
        },
        "result_revision": context.selection.revision,
        "generated_at": now.isoformat(),
        # 报告与结构化数据允许在复核未完成时导出，但必须说清楚它还不是正式成绩。
        "complete": bool(precheck["can_export_final"]),
        "incomplete_reasons": _incomplete_reasons(context),
        "warnings": [item["message"] for item in precheck["warnings"]],
        "run_count": len(context.runs),
        "runs": [build_run_export(session, run.id) for run in context.runs],
        "materials_without_results": _missing_materials(session, context),
    }


def _cell(value):
    """预览单元格：与工作簿写出的值一致，只把时间写成表格里看到的样子。"""

    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _preview_sheet(sheet):
    rows = sheet["rows"]
    return {
        "title": sheet["title"],
        "headers": sheet["headers"],
        "rows": [[_cell(value) for value in row] for row in rows[:PREVIEW_ROW_LIMIT]],
        "total_rows": len(rows),
        "truncated": len(rows) > PREVIEW_ROW_LIMIT,
    }


# ---------------------------------------------------------------- 对外入口


def _safe_name(text):
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', "_", text or "").strip(" ._")
    return cleaned[:80] or "评分任务"


def _file_names(batch, channel, now):
    label, ascii_label, extension, _ = _CHANNEL_FILES[channel]
    stamp = now.astimezone(BEIJING).strftime("%Y%m%d-%H%M")
    return (
        "%s_%s_%s.%s" % (_safe_name(batch.name), label, stamp, extension),
        "batch-%s-%s-%s.%s" % (batch.id[:8], ascii_label, stamp, extension),
    )


def _now(now):
    return now or datetime.now(timezone.utc)


def build_preview(session, batch, channel, *, now=None):
    """预览内容。不写导出事件，不要求调用方给出结果版本：读到哪一版就返回哪一版。"""

    if channel not in FILE_CHANNELS:
        raise ValueError("unsupported export channel: %s" % channel)
    now = _now(now)
    context = _context(session, batch)
    _require_gate(channel, context)
    file_name, _ = _file_names(batch, channel, now)
    payload = {
        "channel": channel,
        "file_name": file_name,
        "result_revision": context.selection.revision,
        "complete": bool(context.precheck["can_export_final"]),
        "run_count": len(context.runs),
        "missing_count": len(context.missing_paper_ids),
    }
    if channel == "html_report":
        payload.update(kind="html", html=_report_html(session, context, now))
    elif channel == "xlsx":
        sheets = batch_sheet_data(session, batch, context.runs)
        payload.update(
            kind="table",
            sheets=[_preview_sheet(sheets["summary"]), _preview_sheet(sheets["detail"])],
        )
    else:
        payload.update(kind="json", document=_json_document(session, context, now))
    return payload


def build_file(session, batch, channel, *, expected_revision, now=None):
    """生成要交给用户的文件。

    ``expected_revision`` 是调用方在预检里看到的结果版本：对不上说明它看的是旧结果，
    返回冲突而不是按新结果悄悄导出一份它没看过的成绩。
    """

    if channel not in FILE_CHANNELS:
        raise ValueError("unsupported export channel: %s" % channel)
    now = _now(now)
    context = _context(session, batch, fingerprint=True)
    if context.selection.revision != expected_revision:
        raise ExportConflict("批次结果已更新，请刷新后重试。")
    _require_gate(channel, context)

    if channel == "html_report":
        content = _report_html(session, context, now).encode("utf-8")
    elif channel == "xlsx":
        workbook = build_batch_workbook(batch_sheet_data(session, batch, context.runs))
        buffer = io.BytesIO()
        workbook.save(buffer)
        content = buffer.getvalue()
    else:
        content = json.dumps(
            _json_document(session, context, now), ensure_ascii=False, indent=2
        ).encode("utf-8")
    if _content_fingerprint(session, batch, context.run_ids) != context.fingerprint:
        raise ExportConflict("生成期间评分结果有变化，未交出文件，请重试。")

    file_name, fallback_name = _file_names(batch, channel, now)
    return BatchExportFile(
        channel=channel,
        file_name=file_name,
        fallback_name=fallback_name,
        media_type=_CHANNEL_FILES[channel][3],
        content=content,
        result_revision=context.selection.revision,
    )


def record_event(session, batch, *, organization_id, actor_id, channel, revision, error=None):
    """记一条批次级导出事件。成功写「已生成」，失败写「失败」并带原因。

    「已生成」就是字面意思：文件已经产出并交给了响应。浏览器有没有真的存下来，服务端
    无从知道，所以没有「已下载」。
    """

    event = ExportEvent(
        organization_id=organization_id,
        grading_batch_id=batch.id,
        channel=channel,
        scope="batch",
        result_revision=revision,
        status="failed" if error else "generated",
        error_message=error,
        actor_id=actor_id,
    )
    session.add(event)
    session.commit()
    return event


__all__ = [
    "BATCH_EXPORT_SCHEMA",
    "BatchExportFile",
    "ExportBlocked",
    "ExportConflict",
    "FILE_CHANNELS",
    "FINAL_CHANNELS",
    "PREVIEW_ROW_LIMIT",
    "build_file",
    "build_preview",
    "record_event",
]
