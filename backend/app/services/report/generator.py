from html import escape

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm import selectinload

from backend.app.core.config import settings
from backend.app.db.models import ReviewLog
from backend.app.db.models import ScoreItem
from backend.app.db.models import ScoringRun
from backend.app.services.scoring.profiles.registry import LEGACY_PROFILE_KEY
from backend.app.services.scoring.profiles.registry import get_workbench_profile
from backend.app.services.scoring.profiles.thesis import ThesisProfile
from backend.app.services.storage.local import read_json


def generate_report(db: Session, run_id: str):
    run = db.scalar(
        select(ScoringRun)
        .where(ScoringRun.id == run_id)
        .options(
            selectinload(ScoringRun.paper),
            selectinload(ScoringRun.rubric),
            selectinload(ScoringRun.items),
            selectinload(ScoringRun.items).selectinload(ScoreItem.criterion),
        )
    )
    if run is None:
        raise ValueError("scoring run not found")
    if run.submission_id is not None:
        raise ValueError("submission scoring runs require run-export@2")

    artifact, labels = report_artifact(db, run)
    html = _render_html(artifact, labels=labels)
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    path = settings.reports_dir / ("scoring_report_%s.html" % run.id)  # 用已校验的 DB 值，杜绝路径穿越
    path.write_text(html, encoding="utf-8")
    return path


def report_artifact(db: Session, run):
    """一次评分的报告投影，以及它所属文档类型的标题与身份标签。

    单份报告与批次合订本都从这里取，两边写出来的每一节因此完全一样。
    """

    review_logs = db.scalars(select(ReviewLog).where(ReviewLog.scoring_run_id == run.id).order_by(ReviewLog.created_at)).all()
    # 标题与身份行按这次评分实际用的文档类型（旧评分没有记录，按论文）。
    profile = get_workbench_profile(run.business_profile_key or LEGACY_PROFILE_KEY)
    artifact = profile.build_artifact_projection(
        run=run,
        review_logs=review_logs,
        section_summaries=_section_summaries_for(run.paper),
        coherence_findings=_coherence_for(run),
        format_findings=getattr(run, "format_findings", None) or [],
    )
    return artifact, profile.report_labels


def _section_summaries_for(paper):
    if not getattr(paper, "parsed_text_path", None):
        return []
    try:
        from backend.app.services.document_parser.summary import section_summaries

        return section_summaries(read_json(paper.parsed_text_path))
    except Exception:
        return []


def _render_section_summary(summaries):
    if not summaries:
        return "<p class=\"muted\">（无章节摘要）</p>"
    rows = "\n".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (escape(s["title"]), s["paragraphs"], s["chars"])
        for s in summaries
    )
    return "<table><tr><th>章节</th><th>段落数</th><th>字符数</th></tr>%s</table>" % rows


#: 报告的版式。单份报告与批次合订本共用，合订本只在后面追加自己的几条。
_REPORT_STYLE = """    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 40px; line-height: 1.6; color: #1f2933; }
    h1, h2 { color: #102a43; }
    .meta { background: #f5f7fa; padding: 16px; border-radius: 8px; }
    .score { font-size: 24px; font-weight: 700; }
    .item { border-top: 1px solid #d9e2ec; padding: 18px 0; }
    table { border-collapse: collapse; width: 100%; margin-top: 12px; }
    th, td { border: 1px solid #d9e2ec; padding: 8px; text-align: left; vertical-align: top; }
    th { background: #f5f7fa; }
    blockquote { margin: 8px 0; padding: 8px 12px; background: #f8fafc; border-left: 4px solid #9fb3c8; }
    .note { color: #627d98; font-size: 13px; margin-top: 8px; }
"""

_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>{page_title}</title>
  <style>
{style}  </style>
</head>
<body>
{body}</body>
</html>
"""

_REPORT_BODY = """  <h1>{heading}</h1>
  <div class="meta">
    <div><strong>{title_label}：</strong>{title}</div>
    <div><strong>{owner_label}：</strong>{owner}</div>
    <div><strong>评分标准：</strong>{rubric} / {version}</div>
    <div class="score">最终总分：{final_total} / AI 初评分：{ai_total} / 等级：{grade}</div>
    <div><strong>需要复核：</strong>{need_review}</div>
    <div class="note">说明：本系统为"粗档辅助评分 + 人工复核"——AI 给出档位大方向（约九成落在教师评分相邻一档内），教师据证据定终分；不作为可信排名依据。标"需要复核"或近档边界处务必人工核定。</div>
  </div>
  <h2>评分明细</h2>
  {items}
  <h2>章节数字摘要</h2>
  {summary}
  <h2>篇章一致性发现</h2>
  {coherence}
  <h2>格式问题</h2>
  {format}
  <h2>人工复核记录</h2>
  {reviews}
"""


def _render_html(artifact, labels=ThesisProfile.report_labels):
    return _PAGE.format(
        page_title=escape(labels["page_title"]),
        style=_REPORT_STYLE,
        body=_render_report_body(artifact, labels),
    )


def _score_text(value):
    """分数为空（总分尚未成立、该项被阻塞）时写「—」，不把 Python 的 None 印进报告。"""

    return "—" if value is None else value


def _owner_text(paper):
    if "file_name" in paper:
        return paper["file_name"] or ""
    return "%s（%s）" % (paper["student_name"] or "", paper["student_id"] or "")


def _render_report_body(artifact, labels, heading=None):
    """一份材料的报告正文（不含页面外壳）。

    ``heading`` 只给合订本用：合订本里每一节的标题换成「序号 · 谁的哪份材料」，
    读者翻到哪一页都知道在看谁；单份报告保持原来的标题。
    """

    paper = artifact["paper"]
    rubric = artifact["rubric"]
    scores = artifact["scores"]
    return _REPORT_BODY.format(
        heading=escape(labels["heading"] if heading is None else heading),
        title_label=escape(labels["title"]),
        owner_label=escape(labels["owner"]),
        title=escape(paper["title"] or ""),
        owner=escape(_owner_text(paper)),
        rubric=escape(rubric["name"]),
        version=escape(rubric["version"]),
        final_total=_score_text(scores["final_total"]),
        ai_total=_score_text(scores["ai_total"]),
        grade=escape(scores["grade"]),
        need_review="是" if scores["need_manual_review"] else "否",
        items="\n".join(_render_item(item) for item in artifact["items"]),
        summary=_render_section_summary(artifact["section_summaries"]),
        coherence=_render_coherence(artifact["coherence_findings"]),
        format=_render_format(artifact["format_findings"]),
        reviews=_render_review_logs(artifact["review_logs"]),
    )


def _render_item(item):
    evidence = "".join(
        "<blockquote>%s<br><small>%s</small></blockquote>"
        % (escape(e.get("quote", "")), escape(e.get("location", "")))
        for e in item["evidence"]
    )
    deductions = "；".join(item["deductions"])
    return """
<section class="item">
  <h3>{name}: {final_score}/{max_score}</h3>
  <p><strong>AI 得分：</strong>{ai_score}；<strong>置信度：</strong>{confidence}</p>
  <p><strong>评分说明：</strong>{reason}</p>
  <p><strong>扣分原因：</strong>{deductions}</p>
  <p><strong>修改建议：</strong>{suggestion}</p>
  <div><strong>原文依据：</strong>{evidence}</div>
</section>
""".format(
        name=escape(item["criterion_name"]),
        final_score=_score_text(item["final_score"]),
        max_score=_score_text(item["max_score"]),
        ai_score=_score_text(item["ai_score"]),
        confidence=_score_text(item["confidence"]),
        reason=escape(item["reason"]),
        deductions=escape(deductions),
        suggestion=escape(item["suggestion"]),
        evidence=evidence,
    )


def _coherence_for(run):
    # 评分运行已合并存档（确定性+语义）；旧运行回退到解析期的确定性发现。
    if getattr(run, "coherence_findings", None):
        return run.coherence_findings
    return _load_coherence(run.paper)


def _load_coherence(paper):
    if not getattr(paper, "parsed_text_path", None):
        return []
    try:
        parsed = read_json(paper.parsed_text_path)
        return parsed.get("coherence_findings", []) or []
    except Exception:
        return []


def _render_coherence(findings):
    if not findings:
        return "<p>未发现确定性一致性问题（图表引用、编号制引文-参考文献核对通过）。</p>"
    rows = []
    for finding in findings:
        rows.append(
            "<tr><td>{severity}</td><td>{kind}</td><td>{message}</td><td>{deduct}</td></tr>".format(
                severity=escape(str(finding.get("severity", ""))),
                kind=escape(str(finding.get("kind", ""))),
                message=escape(str(finding.get("message", ""))),
                deduct=escape(_deduct_note(finding)),
            )
        )
    return (
        "<table><thead><tr><th>级别</th><th>类型</th><th>说明</th><th>计入扣分</th></tr></thead>"
        "<tbody>{rows}</tbody></table>".format(rows="\n".join(rows))
    )


def _deduct_note(finding):
    by = finding.get("deducted_by")
    if not by:
        return ""
    points = finding.get("deducted_points")
    return "−%s（%s）" % (points, by) if points is not None else "已计入（%s）" % by


def _render_format(findings):
    if not findings:
        return "<p>未发现格式问题（或模板未规定格式 / 非 docx 提交无法判定）。</p>"
    rows = []
    for finding in findings:
        rows.append(
            "<tr><td>{severity}</td><td>{field}</td><td>{message}</td><td>{deduct}</td></tr>".format(
                severity=escape(str(finding.get("severity", ""))),
                field=escape(str(finding.get("field", ""))),
                message=escape(str(finding.get("message", ""))),
                deduct=escape(_deduct_note(finding)),
            )
        )
    return (
        "<table><thead><tr><th>级别</th><th>项</th><th>说明</th><th>计入扣分</th></tr></thead>"
        "<tbody>{rows}</tbody></table>".format(rows="\n".join(rows))
    )


def _render_review_logs(review_logs):
    if not review_logs:
        return "<p>暂无人工复核记录。</p>"

    rows = []
    for log in review_logs:
        review_type = "整体验收复核" if log["score_item_id"] is None else "单项分数调整"
        rows.append(
            """
<tr>
  <td>{created_at}</td>
  <td>{review_type}</td>
  <td>{item_name}</td>
  <td>{before_score}</td>
  <td>{after_score}</td>
  <td>{reviewer}</td>
  <td>{reason}</td>
</tr>
""".format(
                created_at=escape(log["created_at"]),
                review_type=escape(review_type),
                item_name=escape(log["item_name"]),
                before_score=log["before_score"] if log["before_score"] is not None else "",
                after_score=log["after_score"] if log["after_score"] is not None else "",
                reviewer=escape(log["reviewer_id"]),
                reason=escape(log["reason"]),
            )
        )

    return """
<table>
  <thead>
    <tr>
      <th>时间</th>
      <th>类型</th>
      <th>评分项</th>
      <th>修改前</th>
      <th>修改后</th>
      <th>复核人</th>
      <th>复核说明</th>
    </tr>
  </thead>
  <tbody>
    {rows}
  </tbody>
</table>
""".format(rows="\n".join(rows))


#: 合订本在单份报告的版式之后追加的几条：每份材料另起一页，打印出来一份一叠。
_BATCH_STYLE = """    .warning { background: #fff7e6; border: 1px solid #f0c36d; color: #7a4f01; padding: 12px 16px; border-radius: 8px; margin: 16px 0; }
    .warning p { margin: 4px 0; }
    .overview td.num, .overview th.num { text-align: right; white-space: nowrap; }
    .paper { break-before: page; page-break-before: always; margin-top: 56px; }
    @media print { body { margin: 16mm; } .paper { margin-top: 0; } a { color: inherit; text-decoration: none; } }
"""

_BATCH_BODY = """  <h1>{title}</h1>
  <div class="meta">
    <div><strong>评分标准：</strong>{rubrics}</div>
    <div><strong>收入本报告：</strong>{count} 份材料{missing}</div>
    <div><strong>生成时间：</strong>{generated_at}</div>
    <div><strong>结果版本：</strong><code>{revision}</code></div>
  </div>
{warning}  <h2>总览</h2>
  <table class="overview">
    <thead><tr><th class="num">序号</th>{identity_headers}<th class="num">最终总分</th><th>等级</th><th>状态</th></tr></thead>
    <tbody>
{rows}
    </tbody>
  </table>
{sections}"""


def render_batch_report(
    *,
    batch_name,
    generated_at,
    revision,
    identity_columns,
    entries,
    missing_count,
    incomplete_reasons,
):
    """批次合订本：总览表 + 逐份报告。

    ``entries`` 每项是 ``{"artifact", "labels", "status"}``，顺序即序号。
    ``incomplete_reasons`` 非空时在开头写明复核尚未完成——审计导出允许在中间
    状态生成，但不能让读者把它当成正式成绩。
    """

    rubrics = []
    for entry in entries:
        rubric = entry["artifact"]["rubric"]
        text = "%s / %s" % (rubric["name"], rubric["version"])
        if text not in rubrics:
            rubrics.append(text)

    warning = ""
    if incomplete_reasons:
        warning = (
            '  <div class="warning">\n'
            "    <p><strong>复核尚未完成，本报告不作为正式成绩。</strong></p>\n"
            + "".join("    <p>%s</p>\n" % escape(reason) for reason in incomplete_reasons)
            + "  </div>\n"
        )

    rows = []
    sections = []
    for index, entry in enumerate(entries, start=1):
        artifact = entry["artifact"]
        paper = artifact["paper"]
        scores = artifact["scores"]
        anchor = "paper-%d" % index
        identity = "".join(
            "<td>%s</td>" % escape(str(paper.get(key) or "")) for _, key in identity_columns
        )
        rows.append(
            '      <tr><td class="num"><a href="#%s">%d</a></td>%s<td class="num">%s</td><td>%s</td><td>%s</td></tr>'
            % (
                anchor,
                index,
                identity,
                escape(str(_score_text(scores["final_total"]))),
                escape(scores["grade"] or ""),
                escape(entry["status"]),
            )
        )
        sections.append(
            '  <section class="paper" id="%s">\n%s  </section>\n'
            % (
                anchor,
                _render_report_body(
                    artifact,
                    entry["labels"],
                    heading="%d · %s" % (index, _owner_text(paper) or paper.get("title") or ""),
                ),
            )
        )

    body = _BATCH_BODY.format(
        title=escape("%s · 评审报告" % batch_name),
        rubrics=escape("；".join(rubrics) or "—"),
        count=len(entries),
        missing=(
            "（另有 %d 份材料没有有效评分结果，未收入）" % missing_count
            if missing_count
            else ""
        ),
        generated_at=escape(generated_at),
        revision=escape(revision),
        warning=warning,
        identity_headers="".join(
            "<th>%s</th>" % escape(header) for header, _ in identity_columns
        ),
        rows="\n".join(rows)
        or '      <tr><td colspan="%d">没有可收入的评分结果。</td></tr>' % (len(identity_columns) + 4),
        sections="".join(sections),
    )
    return _PAGE.format(
        page_title=escape("%s · 评审报告" % batch_name),
        style=_REPORT_STYLE + _BATCH_STYLE,
        body=body,
    )
