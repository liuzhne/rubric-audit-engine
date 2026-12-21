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
- **从预览里下载，绑定预览那一版内容**：预览带回内容指纹，下载时带上它；之后有人
  改分、处理复核任务、追加复核意见、改材料信息，指纹对不上就返回冲突，要求重新
  预览，不交出一份和预览不一样的文件。
- **阻塞项总分不成立**：有未解决阻塞任务的材料，报告与结构化数据里的最终总分、等级
  都留空（计划 §5-F「保持空总分并标注未完成」），结构化数据另列出这些 run。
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
from backend.app.db.models import GradingBatch
from backend.app.db.models import ManualReviewTask
from backend.app.db.models import Paper
from backend.app.db.models import ReviewLog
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
    #: 加载实体之前取的内容指纹（按选中这组 run 时的结果版本算）；只有要指纹时才取。
    fingerprint: str | None = None


def _context(session, batch, *, fingerprint=False):
    selection = select_current_results(session, batch)
    valid_run_ids = tuple(
        run_id
        for paper_id, run_id in selection.runs.items()
        if selection.run_statuses.get(paper_id) in SCORED_STATUSES
    )
    # 指纹要在读预检、加载实体**之前**取：文件里的「是否完整」「未完成原因」来自
    # 预检，其余内容来自下面加载的实体。哪一步先读、指纹后取，两步之间的变化（确认
    # 一项给分、处理一个阻塞任务）就落在两次指纹都看不见的地方，文件会自相矛盾。
    # 结果版本用**选中这组 run 时**的那一版，不再现读：现读的话，选中之后落地的
    # 重评会被算进「之前」，生成后的复查也就看不出这批 run 已经被替换。
    before = (
        _content_fingerprint(session, batch.id, valid_run_ids, selection.revision)
        if fingerprint
        else None
    )
    precheck = build_export_precheck(session, batch)
    if precheck["result_revision"] != selection.revision:
        # 两次读取之间有人重评：这一刻的结果集合本身就不确定。
        raise ExportConflict("批次结果正在变化，请稍后重试。")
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


def _content_fingerprint(session, batch_id, run_ids, revision):
    """文件内容所依据的数据的摘要。

    覆盖评分之后在工作台里还会改动、又会写进文件的东西：结果版本；任务名称与状态；
    每份材料写进文件的身份信息（学号、姓名、题目、院系、专业、文件名；前五项
    ``PATCH /papers/{id}`` 改得动，导师不写进文件、不取）；各 run 的状态、总分与等级；各评分项的修订号、确认状态
    与最终分；各复核任务的状态（阻塞任务决定总分印不印、文件标不标未完成）；复核
    日志（整体复核可以只追加一条日志、不动分数，报告、结构化数据与成绩单都会写出
    复核意见与复核人）。

    ``revision`` 由调用方给：生成前用选中这组 run 时的版本，生成后用现读的版本
    （见 ``_current_fingerprint``），两者不同就说明中途有重评。

    只取列、不取实体：会话里已经加载过的对象不会因为再查一次而刷新，取实体会读到
    旧值，指纹也就失去意义。run、材料被删掉同样会让指纹变化（少了一行）。
    """

    run_ids = list(run_ids)
    parts = [revision]
    for row in session.execute(
        select(GradingBatch.name, GradingBatch.status).where(GradingBatch.id == batch_id)
    ):
        parts.append("batch:" + json.dumps(list(row), ensure_ascii=False))
    for row in session.execute(
        select(
            Paper.id,
            Paper.student_id,
            Paper.student_name,
            Paper.title,
            Paper.department,
            Paper.major,
            Paper.file_name,
        )
        .where(Paper.batch_id == batch_id)
        .order_by(Paper.id)
    ):
        # 姓名、题目里可能有分隔符，按 JSON 写，两份不同的信息不会拼成同一串。
        parts.append("paper:" + json.dumps(list(row), ensure_ascii=False))
    if run_ids:
        for row in session.execute(
            select(
                ScoringRun.id,
                ScoringRun.status,
                ScoringRun.final_total_score,
                ScoringRun.grade,
            )
            .where(ScoringRun.id.in_(run_ids))
            .order_by(ScoringRun.id)
        ):
            parts.append("run:%s:%s:%s:%s" % tuple(row))
        for row in session.execute(
            select(
                ScoreItem.id,
                ScoreItem.review_revision,
                ScoreItem.need_manual_review,
                ScoreItem.final_score,
            )
            .where(ScoreItem.scoring_run_id.in_(run_ids))
            .order_by(ScoreItem.id)
        ):
            parts.append("item:%s:%s:%s:%s" % tuple(row))
        for row in session.execute(
            select(ManualReviewTask.id, ManualReviewTask.status)
            .where(ManualReviewTask.scoring_run_id.in_(run_ids))
            .order_by(ManualReviewTask.id)
        ):
            parts.append("task:%s:%s" % tuple(row))
        # 复核日志只追加、不改写：取编号就够看出多了一条。
        for (log_id,) in session.execute(
            select(ReviewLog.id)
            .where(ReviewLog.scoring_run_id.in_(run_ids))
            .order_by(ReviewLog.id)
        ):
            parts.append("log:%s" % log_id)
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _current_fingerprint(session, batch, run_ids):
    """生成之后的复查：结果版本现读。选中之后有重评，这里就与生成前的指纹不同。"""

    return _content_fingerprint(
        session, batch.id, run_ids, select_current_results(session, batch).revision
    )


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
            status = BLOCKED_STATUS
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


#: 阻塞项的说明：报告的状态列与结构化数据共用一句话。
BLOCKED_STATUS = "有未解决的阻塞任务，总分未成立"


def _json_runs(session, context):
    """每个 run 仍是 ``run-export@1``；有未解决阻塞任务的，最终总分与等级置空。

    与报告同一条口径（计划 §5-F）：阻塞项的结论还不成立，把库里的旧总分原样写进
    文件，下游会把它当成这份材料的成绩。AI 初评分照旧保留，它本来就标明是初评。
    单份导出（``build_run_export``）不动，它没有批次的复核口径。
    """

    blocked = _open_blocking_run_ids(session, [run.id for run in context.runs])
    entries = []
    for run in context.runs:
        entry = build_run_export(session, run.id)
        if run.id in blocked:
            entry["run"] = dict(entry["run"], final_total_score=None, grade=None)
        entries.append(entry)
    withheld = [run.id for run in context.runs if run.id in blocked]
    return entries, withheld


def _json_document(session, context, now):
    precheck = context.precheck
    runs, withheld = _json_runs(session, context)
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
        "runs": runs,
        # 总分未成立（有未解决阻塞任务）的 run：它们的 final_total_score、grade 已置空。
        "totals_withheld_run_ids": withheld,
        "totals_withheld_reason": BLOCKED_STATUS if withheld else None,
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
    """预览内容。不写导出事件，不要求调用方给出结果版本：读到哪一版就返回哪一版。

    带回 ``content_fingerprint``：从预览里下载时交回来，服务端据此确认要交出的文件
    与用户看过的预览是同一版内容。
    """

    if channel not in FILE_CHANNELS:
        raise ValueError("unsupported export channel: %s" % channel)
    now = _now(now)
    context = _context(session, batch, fingerprint=True)
    _require_gate(channel, context)
    file_name, _ = _file_names(batch, channel, now)
    payload = {
        "channel": channel,
        "file_name": file_name,
        "result_revision": context.selection.revision,
        "content_fingerprint": context.fingerprint,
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
    # 预览也不给半新半旧的内容：带回去的指纹要能准确代表这里显示的东西。
    if _current_fingerprint(session, batch, context.run_ids) != context.fingerprint:
        raise ExportConflict("生成预览期间评分结果有变化，请重试。")
    return payload


def build_file(session, batch, channel, *, expected_revision, expected_fingerprint=None, now=None):
    """生成要交给用户的文件。

    ``expected_revision`` 是调用方在预检里看到的结果版本：对不上说明它看的是旧结果，
    返回冲突而不是按新结果悄悄导出一份它没看过的成绩。

    ``expected_fingerprint`` 是从预览里下载时带回的预览指纹：结果版本只管「每份材料
    取哪个 run」，同一个 run 上改了分、处理了复核任务，版本不变——只有指纹看得出来。
    对不上就返回冲突，要求重新预览。从列表直接下载不带它，按当前内容生成。
    """

    if channel not in FILE_CHANNELS:
        raise ValueError("unsupported export channel: %s" % channel)
    now = _now(now)
    context = _context(session, batch, fingerprint=True)
    if context.selection.revision != expected_revision:
        raise ExportConflict("批次结果已更新，请刷新后重试。")
    if expected_fingerprint is not None and expected_fingerprint != context.fingerprint:
        raise ExportConflict("预览之后评分结果有变化，请重新预览后再下载。")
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
    if _current_fingerprint(session, batch, context.run_ids) != context.fingerprint:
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
    "BLOCKED_STATUS",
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
