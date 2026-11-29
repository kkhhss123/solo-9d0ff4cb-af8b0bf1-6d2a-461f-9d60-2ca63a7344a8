"""Pydantic 请求/响应模型。"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

# 分钟粒度时间戳：yyyy-mm-ddTHH:MM
MINUTE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")

Source = Literal["realtime", "backfill"]


def _check_minute(value: str) -> str:
    if not MINUTE_RE.match(value):
        raise ValueError("分钟时间戳格式必须为 yyyy-mm-ddTHH:MM，例如 2026-11-29T10:03")
    return value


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
