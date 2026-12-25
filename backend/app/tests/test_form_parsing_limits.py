"""表单解析的上限（CVE-2026-54283）。

FastAPI 先解析完整个表单，再执行鉴权依赖，所以未登录的人也能让服务端解析。旧版 Starlette
对 urlencoded 表单不设字段数上限：4 MB 的 ``a&a&…`` 要占几秒 CPU 才返回 401。上限由依赖
提供，这里守住锁文件不被降回去。
"""

import pytest


@pytest.mark.parametrize(
    "body",
    [b"a&" * 2000, b"a=" + b"x" * (2 * 1024 * 1024)],
    ids=["too-many-fields", "oversized-field"],
)
def test_oversized_urlencoded_form_is_rejected_while_parsing(client, body):
    response = client.post(
        "/api/papers/upload",
        content=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    # 没有上限时表单会被整个解析完，再因为缺少文件返回 422。
    assert response.status_code == 400, response.text
