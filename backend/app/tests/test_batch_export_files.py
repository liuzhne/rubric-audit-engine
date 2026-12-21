"""输出中心的批次文件：下载与预览（修复：「生成」从不产出文件）。

输出中心此前的「生成」只写一条 ExportEvent，历史显示「已生成」，用户却拿不到任何
文件——审计记录描述了一件没有发生的事。这里锁住修复后的几条口径：

- 一次下载请求 = 按当前结果生成文件 + 记一条事件 + 交出文件；失败记「失败」带原因。
- 文件只收当前结果里有有效结论的 run，重评留下的旧 run 不进文件。
- 成绩单要复核清零，服务端校验，不只靠按钮置灰；报告与结构化数据可在中间状态导出，
  但文件里写明未完成。
- 预览与下载同一份数据、同一角色门槛，但不写导出记录。
"""

from datetime import datetime
from datetime import timedelta
import io
import json
from types import SimpleNamespace
from urllib.parse import unquote

from openpyxl import load_workbook
from sqlalchemy import select

from backend.app.core.config import settings
from backend.app.db import models
from backend.app.services.batches import export_files
from backend.app.services.batches.results import select_current_results
from backend.app.services.spreadsheet import excel


T0 = datetime(2026, 12, 1, 8, 0, 0)


def _paper_run(session, batch, rubric, criterion, spec, index):
    paper = models.Paper(
        batch_id=batch.id,
        file_name=spec.get("file_name", "paper-%d.docx" % index),
        file_path="paper-%d.docx" % index,
        status="parsed",
        student_id=spec.get("student_id"),
        student_name=spec.get("student_name"),
        title=spec.get("title", "论文 %d" % index),
        created_at=T0 + timedelta(minutes=index),
    )
    session.add(paper)
    session.flush()

    def run(status, total, created_at, reason):
        scoring_run = models.ScoringRun(
            paper_id=paper.id,
            rubric_id=rubric.id,
            status=status,
            ai_total_score=total,
            final_total_score=total,
            grade="良好" if total is not None else None,
            created_at=created_at,
            finished_at=created_at,
        )
        session.add(scoring_run)
        session.flush()
        session.add(
            models.ScoreItem(
                scoring_run_id=scoring_run.id,
                criterion_id=criterion.id,
                max_score=25,
                ai_score=21,
                final_score=21,
                evidence_sufficient=True,
                reason=reason,
                deductions=[],
                deduction_items=[],
                evidence=[{"quote": "原文引文 %d" % index, "location": "第 %d 段" % index}],
                need_manual_review=bool(spec.get("need_review")),
            )
        )
        return scoring_run

    old = None
    if spec.get("old_run"):
        old = run("scored", 10, T0, "上一轮的旧结论")
    current = None
    if spec.get("status"):
        current = run(spec["status"], spec.get("total", 84), T0 + timedelta(hours=1), "本轮结论")
        if spec.get("blocking"):
            session.add(
                models.ManualReviewTask(
                    organization_id=batch.organization_id,
                    scoring_run_id=current.id,
                    criterion_code="C01",
                    trigger_code="provider_error",
                    trigger_message="该项结论尚不成立。",
                    status="open",
                )
            )
    return paper, current, old


def _seed(client, specs, *, name="2026 届毕业论文 · 批次/1"):
    with client.session_factory() as session:
        organization = models.Organization(name="导出测试组织 %s" % name)
        session.add(organization)
        session.flush()
        rubric = models.Rubric(name="毕业论文评分标准", version="v3", total_score=100)
        session.add(rubric)
        session.flush()
        criterion = models.RubricCriterion(
            rubric_id=rubric.id, code="C01", name="研究方法", max_score=25, weight=1
        )
        session.add(criterion)
        batch = models.GradingBatch(
            name=name,
            rubric_id=rubric.id,
            status="scored",
            organization_id=organization.id,
        )
        session.add(batch)
        session.flush()
        papers, runs, old_runs = [], [], []
        for index, spec in enumerate(specs):
            paper, current, old = _paper_run(session, batch, rubric, criterion, spec, index)
            papers.append(paper.id)
            runs.append(current.id if current else None)
            old_runs.append(old.id if old else None)
        session.commit()
        revision = select_current_results(session, batch).revision
        return SimpleNamespace(
            batch=batch.id, papers=papers, runs=runs, old_runs=old_runs, revision=revision
        )


REVIEWED = [
    {"student_id": "2020003", "student_name": "王五", "status": "reviewed", "total": 88},
    {"student_id": "2020001", "student_name": "张三", "status": "reviewed", "old_run": True},
]


def _download(client, seeded, channel, revision=None):
    return client.post(
        "/api/batches/%s/exports/%s" % (seeded.batch, channel),
        json={"result_revision": revision or seeded.revision},
    )


def _events(client, batch_id):
    with client.session_factory() as session:
        return session.scalars(
            select(models.ExportEvent).where(models.ExportEvent.grading_batch_id == batch_id)
        ).all()


def _file_name(response):
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    return unquote(disposition.split("filename*=UTF-8''", 1)[1])


# ---------------------------------------------------------------- 下载


def test_transcript_download_is_a_real_workbook_of_current_results(client):
    seeded = _seed(client, REVIEWED)

    response = _download(client, seeded, "xlsx")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert response.headers["cache-control"] == "private, no-store"
    name = _file_name(response)
    assert name.endswith(".xlsx") and "成绩单" in name
    # 任务名里的斜杠不能变成路径。
    assert "/" not in name and name.startswith("2026 届毕业论文 · 批次_1_成绩单_")

    workbook = load_workbook(io.BytesIO(response.content))
    assert workbook.sheetnames == ["总分表", "评分明细表"]
    summary = list(workbook["总分表"].iter_rows(values_only=True))
    assert list(summary[0]) == excel.SUMMARY_HEADERS
    # 每份材料一行，只取当前结果；按学号排序。
    assert [row[1] for row in summary[1:]] == ["2020001", "2020003"]
    details = list(workbook["评分明细表"].iter_rows(values_only=True))
    assert all("上一轮的旧结论" not in str(row) for row in details)


def test_a_download_records_one_generated_event_and_no_legacy_run_logs(client):
    seeded = _seed(client, REVIEWED)

    assert _download(client, seeded, "xlsx").status_code == 200

    events = _events(client, seeded.batch)
    assert [(e.channel, e.scope, e.status) for e in events] == [("xlsx", "batch", "generated")]
    assert events[0].result_revision == seeded.revision
    assert events[0].actor_id == settings.DEFAULT_DEV_USER_ID
    assert events[0].error_message is None
    # 一次导出就是一条事件；再按 run 写旧日志，历史里同一次导出会显示成好几条。
    with client.session_factory() as session:
        assert session.scalars(select(models.SpreadsheetWriteLog)).all() == []

    history = client.get("/api/batches/%s/export-history" % seeded.batch).json()["entries"]
    assert history[0]["status"] == "generated"
    # 操作人显示名字，而不是一串用户 id。
    assert history[0]["actor_display"] == "本地开发用户"


def test_transcript_is_refused_until_review_is_complete(client):
    seeded = _seed(
        client,
        [
            {"student_id": "1", "status": "scored", "need_review": True},
            {"student_id": "2", "status": "scored", "blocking": True},
        ],
    )

    response = _download(client, seeded, "xlsx")

    assert response.status_code == 409
    assert "阻塞任务" in response.json()["detail"]
    assert "未经人工确认" in response.json()["detail"]
    assert _events(client, seeded.batch) == []


def test_a_stale_revision_is_a_conflict_and_leaves_no_record(client):
    seeded = _seed(client, REVIEWED)

    response = _download(client, seeded, "html_report", revision="0" * 64)

    assert response.status_code == 409
    assert "已更新" in response.json()["detail"]
    assert _events(client, seeded.batch) == []


def test_report_is_one_document_for_the_batch_and_says_it_is_unfinished(client):
    seeded = _seed(
        client,
        [
            {"student_id": "2020002", "student_name": "李四", "status": "scored", "need_review": True},
            {"student_id": "2020001", "student_name": "张三", "status": "reviewed", "old_run": True},
            {"student_id": "2020009", "student_name": "赵六", "status": "failed", "total": None},
            {"student_id": "2020010", "student_name": "钱七"},
        ],
    )

    response = _download(client, seeded, "html_report")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/html")
    assert _file_name(response).endswith(".html")
    html = response.content.decode("utf-8")
    assert "2026 届毕业论文 · 批次/1 · 评审报告" in html
    assert "复核尚未完成，本报告不作为正式成绩。" in html
    assert "仍有 1 项给分未经人工确认。" in html
    # 失败与未评的两份不收入，但写明有几份没收。
    assert "收入本报告：</strong>2 份材料（另有 2 份材料没有有效评分结果，未收入）" in html
    # 每份材料一节，按学号排；旧 run 的结论不出现。
    assert html.index("1 · 张三（2020001）") < html.index("2 · 李四（2020002）")
    assert "上一轮的旧结论" not in html
    assert "赵六" not in html
    assert [e.status for e in _events(client, seeded.batch)] == ["generated"]


def test_a_run_with_open_blocking_tasks_has_no_total_in_the_report(client):
    """阻塞项的结论还不成立：报告保持空总分并写明，不把旧总分当成绩印出来。"""

    seeded = _seed(
        client,
        [
            {"student_id": "2020001", "student_name": "张三", "status": "scored", "total": 77, "blocking": True},
            {"student_id": "2020002", "student_name": "李四", "status": "reviewed", "total": 88},
        ],
    )

    html = _download(client, seeded, "html_report").content.decode("utf-8")

    assert "有未解决的阻塞任务，总分未成立" in html
    assert "最终总分：— / AI 初评分：77.0" in html
    assert "最终总分：88.0" in html
    assert "77.0</td>" not in html


def test_structured_data_is_a_batch_document_of_run_exports(client):
    seeded = _seed(
        client,
        [
            {"student_id": "2020001", "student_name": "张三", "status": "reviewed"},
            {"student_id": "2020009", "student_name": "赵六", "status": "failed", "total": None},
        ],
    )

    response = _download(client, seeded, "json")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    document = json.loads(response.content)
    assert document["schema"] == export_files.BATCH_EXPORT_SCHEMA
    assert document["result_revision"] == seeded.revision
    assert document["run_count"] == 1
    assert [run["schema"] for run in document["runs"]] == ["paper-grading/run-export@1"]
    assert document["runs"][0]["run"]["id"] == seeded.runs[0]
    assert document["materials_without_results"] == [
        {
            "paper_id": seeded.papers[1],
            "file_name": "paper-1.docx",
            "student_id": "2020009",
            "student_name": "赵六",
            "run_status": "failed",
        }
    ]
    # 复核已清零，只是有一份没有结论：可以作为正式数据，但告警照写。
    assert document["complete"] is True
    assert document["warnings"] == ["1 份材料没有有效评分结果，将不计入成绩单。"]


def test_a_generation_failure_is_recorded_with_its_reason(client, monkeypatch):
    seeded = _seed(client, REVIEWED)

    def explode(*args, **kwargs):
        raise RuntimeError("模板渲染出错")

    monkeypatch.setattr(export_files, "_report_html", explode)

    response = _download(client, seeded, "html_report")

    assert response.status_code == 500
    assert "已记入导出历史" in response.json()["detail"]
    events = _events(client, seeded.batch)
    assert [(e.channel, e.status) for e in events] == [("html_report", "failed")]
    assert "RuntimeError" in events[0].error_message
    assert "模板渲染出错" in events[0].error_message


def test_results_changing_during_generation_yield_a_conflict_not_a_mixed_file(
    client, monkeypatch
):
    seeded = _seed(client, REVIEWED)
    fingerprints = iter(["before", "after"])
    monkeypatch.setattr(
        export_files, "_content_fingerprint", lambda session, batch, run_ids: next(fingerprints)
    )

    response = _download(client, seeded, "json")

    assert response.status_code == 409
    assert "有变化" in response.json()["detail"]
    assert _events(client, seeded.batch) == []


def test_the_fingerprint_moves_when_a_score_is_edited(client):
    """指纹必须看得见改分：改分不换 run，结果版本（revision）看不出来。"""

    seeded = _seed(client, REVIEWED)
    with client.session_factory() as session:
        batch = session.get(models.GradingBatch, seeded.batch)
        context = export_files._context(session, batch, fingerprint=True)
        before = context.fingerprint
        assert before == export_files._content_fingerprint(session, batch, context.run_ids)
        item = session.scalars(
            select(models.ScoreItem).where(models.ScoreItem.scoring_run_id == seeded.runs[0])
        ).one()
        item.review_revision = (item.review_revision or 1) + 1
        session.commit()
        assert select_current_results(session, batch).revision == seeded.revision
        assert export_files._content_fingerprint(session, batch, context.run_ids) != before


# ---------------------------------------------------------------- 预览


def test_preview_carries_the_same_content_and_writes_no_record(client):
    seeded = _seed(client, REVIEWED)

    report = client.get("/api/batches/%s/exports/html_report/preview" % seeded.batch)
    table = client.get("/api/batches/%s/exports/xlsx/preview" % seeded.batch)
    data = client.get("/api/batches/%s/exports/json/preview" % seeded.batch)

    for response in (report, table, data):
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        assert response.json()["result_revision"] == seeded.revision
    assert report.json()["kind"] == "html"
    assert "1 · 张三（2020001）" in report.json()["html"]
    assert report.json()["file_name"].endswith(".html")

    sheets = table.json()["sheets"]
    assert [sheet["title"] for sheet in sheets] == ["总分表", "评分明细表"]
    assert sheets[0]["headers"] == excel.SUMMARY_HEADERS
    assert [row[1] for row in sheets[0]["rows"]] == ["2020001", "2020003"]
    assert sheets[0]["total_rows"] == 2 and sheets[0]["truncated"] is False

    assert data.json()["kind"] == "json"
    assert data.json()["document"]["schema"] == export_files.BATCH_EXPORT_SCHEMA
    # 预览没有让数据离开系统，不记导出事件。
    assert _events(client, seeded.batch) == []


def test_transcript_preview_follows_the_same_gate(client):
    seeded = _seed(client, [{"student_id": "1", "status": "scored", "need_review": True}])

    blocked = client.get("/api/batches/%s/exports/xlsx/preview" % seeded.batch)
    report = client.get("/api/batches/%s/exports/html_report/preview" % seeded.batch)

    assert blocked.status_code == 409
    assert "未经人工确认" in blocked.json()["detail"]
    assert report.status_code == 200


def test_transcript_preview_is_capped_and_says_so(client, monkeypatch):
    monkeypatch.setattr(export_files, "PREVIEW_ROW_LIMIT", 1)
    seeded = _seed(client, REVIEWED)

    sheets = client.get("/api/batches/%s/exports/xlsx/preview" % seeded.batch).json()["sheets"]

    assert len(sheets[0]["rows"]) == 1
    assert sheets[0]["total_rows"] == 2 and sheets[0]["truncated"] is True


def test_unknown_channels_are_rejected(client):
    seeded = _seed(client, REVIEWED)

    assert _download(client, seeded, "sheets").status_code == 422
    assert client.get("/api/batches/%s/exports/pdf/preview" % seeded.batch).status_code == 422


# ---------------------------------------------------------------- 角色与可见性


ADMIN_PASSWORD = "bootstrap-admin-password"


def _enable_auth(monkeypatch):
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setattr(settings, "AUTH_SECRET", "e" * 48)
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "invite_only")
    monkeypatch.setattr(settings, "AUTH_COOKIE_SECURE", False)


def _login_admin(client):
    client.post("/api/auth/logout")
    response = client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 204
    return client.get("/api/organizations").json()[0]["id"]


def _member(client, username, role):
    organization_id = _login_admin(client)
    email = "%s@example.test" % username
    invitation = client.post(
        "/api/organizations/%s/members" % organization_id,
        json={"email": email, "role": role},
    )
    assert invitation.status_code == 201, invitation.text
    registered = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": email,
            "display_name": username,
            "password": "%s correct password" % username,
            "invitation_token": invitation.json()["invitation_token"],
        },
    )
    assert registered.status_code == 201, registered.text
    with client.session_factory() as session:
        user_id = session.scalar(select(models.User.id).where(models.User.username == username))
    return organization_id, user_id


def _login(client, username, organization_id):
    client.post("/api/auth/logout")
    assert client.post(
        "/api/auth/login",
        json={"username": username, "password": "%s correct password" % username},
    ).status_code == 204
    assert client.post(
        "/api/auth/organization-context", json={"organization_id": organization_id}
    ).status_code == 200


def test_members_can_neither_preview_nor_download(client, monkeypatch):
    """预览不记事件，但内容就是报告全文：不能成为绕开导出门槛的路。"""

    _enable_auth(monkeypatch)
    organization_id, viewer_id = _member(client, "viewer", "member")
    seeded = _seed(client, REVIEWED)
    with client.session_factory() as session:
        # 个人隔离下成员只看得到自己的任务：先让他看得到，再验证看得到也导不出。
        batch = session.get(models.GradingBatch, seeded.batch)
        batch.organization_id = organization_id
        batch.owner_id = viewer_id
        session.commit()

    _login(client, "viewer", organization_id)

    assert client.get("/api/batches/%s/export-precheck" % seeded.batch).status_code == 200
    assert (
        client.get("/api/batches/%s/exports/html_report/preview" % seeded.batch).status_code
        == 403
    )
    assert _download(client, seeded, "html_report").status_code == 403
    assert _events(client, seeded.batch) == []


def test_other_organizations_get_404(client, monkeypatch):
    _enable_auth(monkeypatch)
    organization_id, _ = _member(client, "teacher-a", "teacher")
    seeded = _seed(client, REVIEWED)  # 批次属于另一个组织

    _login(client, "teacher-a", organization_id)

    assert client.get("/api/batches/%s/exports/json/preview" % seeded.batch).status_code == 404
    assert _download(client, seeded, "json").status_code == 404
