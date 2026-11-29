"""Pydantic 请求/响应模型。"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

# 分钟粒度时间戳：yyyy-mm-ddTHH:MM
MINUTE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")
# 供 Query(pattern=...) 复用
MINUTE_PATTERN = MINUTE_RE.pattern

Source = Literal["realtime", "backfill"]


def check_minute(value: str) -> str:
    if not MINUTE_RE.match(value):
        raise ValueError("分钟时间戳格式必须为 yyyy-mm-ddTHH:MM，例如 2026-11-29T10:03")
    return value


# 兼容内部旧名
_check_minute = check_minute


class RealtimeIn(BaseModel):
    minute: str = Field(..., description="分钟时间戳 yyyy-mm-ddTHH:MM")
    gateway: str = Field(..., description="网关名称，如 gateway-a")
    request_count: int = Field(..., ge=0, description="该分钟请求总数")
    status_5xx: int = Field(..., ge=0, description="该分钟 5xx 数")

    @field_validator("minute")
    @classmethod
    def _v_minute(cls, v: str) -> str:
        return _check_minute(v)


class BackfillIn(BaseModel):
    start_minute: str
    end_minute: str = Field(..., description="结束分钟，含该分钟（闭区间）")

    @field_validator("start_minute", "end_minute")
    @classmethod
    def _v_minute(cls, v: str) -> str:
        return _check_minute(v)


class GatewayPoint(BaseModel):
    request_count: int
    status_5xx: int
    source: Source


class GapDetail(BaseModel):
    gateway: str
    reason: str


class MinutePoint(BaseModel):
    minute: str
    gateways: dict[str, GatewayPoint]
    gaps: list[GapDetail] = Field(
        default_factory=list, description="归档缺档明细（缺哪台、原因）"
    )
    total_requests: int | None = Field(
        None, description="两台合计；缺任一台归档留白时为 null"
    )
    total_5xx: int | None
    complete: bool = Field(..., description="两台网关数据是否齐全")
    missing_gateways: list[str] = Field(default_factory=list)


class QueryOut(BaseModel):
    start_minute: str
    end_minute: str
    points: list[MinutePoint]


class RealtimeOut(BaseModel):
    minute: str
    gateway: str
    request_count: int
    status_5xx: int
    source: Source
    action: Literal["inserted", "overwritten"]
    first_received_at: str = Field(
        ..., description="服务端首次收到该分钟实时汇总的 UTC 时间"
    )
    report_count: int = Field(
        ..., description="该分钟累计收到的实时汇总次数（重报只加计数）"
    )


class GraceIn(BaseModel):
    grace_seconds: int = Field(
        ...,
        ge=0,
        description="新的上报宽限秒数；截止时间=分钟结束+宽限。"
        "从下一整分钟开始生效，旧分钟沿用原约定。",
    )


class GraceSettingItem(BaseModel):
    grace_seconds: int
    effective_from_minute: str
    created_at: str


class GraceOut(BaseModel):
    grace_seconds: int = Field(..., description="当前生效的宽限秒数")
    effective_from_minute: str = Field(..., description="当前宽限生效的起始整分钟")
    next_effective: GraceSettingItem | None = Field(
        None, description="已登记、尚未到生效时间的下一档宽限（若有）"
    )
    monitoring_since_minute: str = Field(
        ..., description="首次启用、开始时效判定的整分钟"
    )
    settings: list[GraceSettingItem] = Field(
        ..., description="全部宽限版本（按生效分钟升序）"
    )


class TimelinessPoint(BaseModel):
    minute: str = Field(..., description="UTC 分钟 yyyy-mm-ddTHH:MM")
    gateway: str
    grace_seconds: int | None = Field(
        None, description="该分钟适用的宽限秒数；无记录分钟为 null"
    )
    deadline: str | None = Field(
        None, description="上报截止时间（分钟结束+宽限，UTC）；无记录为 null"
    )
    first_received_at: str | None = Field(
        None, description="服务端首次收到实时汇总的 UTC 时间；未收到为 null"
    )
    report_count: int | None = Field(
        None, description="该分钟实时汇总累计次数；无记录分钟为 null"
    )
    status: Literal["pending", "on_time", "late", "missing", "no_record"]
    status_label: str = Field(..., description="状态中文：待报/按时/迟报/缺报/无记录")


class TimelinessOut(BaseModel):
    gateway: str
    start_minute: str
    end_minute: str
    points: list[TimelinessPoint]


class JobOut(BaseModel):
    id: int
    start_minute: str
    end_minute: str
    status: Literal["running", "done", "failed"]
    filled_minutes: int
    skipped_minutes: int
    gap_minutes: int
    missing_detail: list[dict]
    error: str | None
    created_at: str
    finished_at: str | None
