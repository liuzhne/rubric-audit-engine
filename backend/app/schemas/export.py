from datetime import datetime
from typing import Optional

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field


class ExportLogRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    scoring_run_id: str
    target_type: str
    target_id: Optional[str] = None
    status: str
    response: Optional[dict] = None
    error_message: Optional[str] = None
    created_at: datetime


class WriteSheetRequest(BaseModel):
    target_id: Optional[str] = None


class BatchExportRequest(BaseModel):
    """输出中心下载一份批次文件。

    ``result_revision`` 是调用方在导出预检里看到的结果版本。对不上说明它看的是旧
    结果，服务端返回冲突，不按新结果悄悄导出一份它没看过的成绩。

    ``content_fingerprint`` 只在从预览里下载时带：预览返回的内容指纹。结果版本只管
    「每份材料取哪个 run」，同一个 run 上改分、处理复核任务都不会让它变；指纹对不上
    说明内容在预览之后变了，服务端返回冲突，要求重新预览。
    """

    result_revision: str = Field(min_length=16)
    content_fingerprint: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{64}$")
