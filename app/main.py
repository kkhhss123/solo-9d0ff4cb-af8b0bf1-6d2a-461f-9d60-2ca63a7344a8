"""网关分钟监控汇总服务。

* POST /api/v1/realtime       接收实时分钟汇总（登记时效台账）
* POST /api/v1/backfill       发起指定时段回填（后台线程）
* GET  /api/v1/backfill/{id}  查询回填作业状态
* GET  /api/v1/summary        按时段查询监控曲线数据
* POST /api/v1/grace          调整上报宽限（下一整分钟生效）
* GET  /api/v1/grace          查询当前宽限与全部版本
* GET  /api/v1/timeliness     按网关、UTC 分钟区间查询每分钟上报时效
* GET  /healthz               健康检查

交互文档：/docs（Swagger UI）
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from . import db
from .backfill import start_backfill
from .config import settings
from .schemas import (
    MINUTE_PATTERN,
    BackfillIn,
    GraceIn,
    GraceOut,
    GraceSettingItem,
    JobOut,
    QueryOut,
    RealtimeIn,
    RealtimeOut,
    TimelinessOut,
)
from .timeliness import floor_minute, format_minute


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 提前建库建表、开启 WAL；首次启用登记判定起点与基线宽限（幂等）
    db.get_conn()
    db.bootstrap_monitoring(settings.default_grace_seconds)
    yield


app = FastAPI(
    title="网关监控分钟汇总与归档回填",
    version="1.1.0",
    description=(
        "实时分钟汇总入库 + 归档日志回填缺失分钟，实时值优先；"
        "并按网关提供每分钟上报时效（待报/按时/迟报/缺报/无记录）。"
    ),
    lifespan=lifespan,
)


@app.get("/healthz", tags=["meta"])
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/v1/realtime", response_model=RealtimeOut, tags=["realtime"])
def write_realtime(payload: RealtimeIn) -> RealtimeOut:
    """接收一台网关一分钟的实时汇总。

    同一分钟重复写入（包括该分钟已被回填补齐）时，实时值一律覆盖，
    source 标记为 realtime；时效台账只认首次成功入库的时间，重报只
    累加 report_count。
    """
    result = db.upsert_realtime(
        payload.minute,
        payload.gateway,
        payload.request_count,
        payload.status_5xx,
    )
    return RealtimeOut(
        minute=payload.minute,
        gateway=payload.gateway,
        request_count=payload.request_count,
        status_5xx=payload.status_5xx,
        source="realtime",
        action=result["action"],
        first_received_at=result["first_received_at"],
        report_count=result["report_count"],
    )


@app.post("/api/v1/backfill", response_model=JobOut, status_code=202, tags=["backfill"])
def create_backfill(payload: BackfillIn) -> JobOut:
    """按闭区间 [start_minute, end_minute] 回填缺失分钟。

    回填在后台线程扫描归档，期间实时写入与查询不受影响；
    同一时刻只允许一个回填作业。回填只补曲线，不登记实时时效，
    已过截止仍未实时上报的分钟在时效接口中继续显示缺报。
    """
    if payload.end_minute < payload.start_minute:
        raise HTTPException(400, "end_minute 不能早于 start_minute")
    if db.has_running_job():
        raise HTTPException(409, "已有回填作业在运行，请等待其结束")
    job_id = start_backfill(payload.start_minute, payload.end_minute)
    job = db.get_job(job_id)
    assert job is not None
    return JobOut(**job)


@app.get("/api/v1/backfill/{job_id}", response_model=JobOut, tags=["backfill"])
def get_backfill(job_id: int) -> JobOut:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404, "回填作业不存在")
    return JobOut(**job)


@app.get("/api/v1/summary", response_model=QueryOut, tags=["query"])
def get_summary(
    start_minute: str = Query(
        ..., pattern=MINUTE_PATTERN, description="起始分钟 yyyy-mm-ddTHH:MM"
    ),
    end_minute: str = Query(..., pattern=MINUTE_PATTERN, description="结束分钟（含）"),
) -> QueryOut:
    if end_minute < start_minute:
        raise HTTPException(400, "end_minute 不能早于 start_minute")
    points = db.query_summary(start_minute, end_minute)
    return QueryOut(start_minute=start_minute, end_minute=end_minute, points=points)


# ---------- 上报宽限 ----------


@app.post("/api/v1/grace", response_model=GraceOut, tags=["timeliness"])
def adjust_grace(payload: GraceIn) -> GraceOut:
    """调整上报宽限秒数，从下一整分钟开始生效。

    截止时间 = 分钟结束 + 宽限。当前分钟与历史分钟沿用调整前的约定，
    新宽限只对下一整分钟及以后的分钟生效。
    """
    db.adjust_grace(payload.grace_seconds)
    return _build_grace_out()


@app.get("/api/v1/grace", response_model=GraceOut, tags=["timeliness"])
def get_grace() -> GraceOut:
    """查询当前生效宽限、尚未生效的下一档，以及全部宽限版本。"""
    return _build_grace_out()


def _build_grace_out() -> GraceOut:
    state = db.get_monitoring_state()
    settings_rows = [GraceSettingItem(**row) for row in db.list_grace_settings()]
    current = db.current_grace()
    if not current:
        raise HTTPException(500, "宽限配置尚未初始化")
    # 统一走 db._clock 时钟接缝，保证与判定、落库时间一致（也便于测试）
    current_minute = format_minute(floor_minute(db._clock()))
    next_row = next(
        (row for row in settings_rows if row.effective_from_minute > current_minute),
        None,
    )
    return GraceOut(
        grace_seconds=current["grace_seconds"],
        effective_from_minute=current["effective_from_minute"],
        next_effective=next_row,
        monitoring_since_minute=state["monitoring_since_minute"],
        settings=settings_rows,
    )


# ---------- 上报时效 ----------


@app.get("/api/v1/timeliness", response_model=TimelinessOut, tags=["timeliness"])
def get_timeliness(
    gateway: str = Query(..., description="网关名称，如 gateway-a"),
    start_minute: str = Query(
        ..., pattern=MINUTE_PATTERN, description="起始分钟 yyyy-mm-ddTHH:MM（UTC）"
    ),
    end_minute: str = Query(
        ..., pattern=MINUTE_PATTERN, description="结束分钟（含，UTC）"
    ),
) -> TimelinessOut:
    """按网关和 UTC 分钟区间返回每分钟上报时效。

    每行给出上报截止时间（分钟结束+该分钟适用宽限）、服务端首次收到
    实时汇总的时间，以及状态：

    * 待报 pending —— 尚未到截止时间、暂未收到实时汇总；
    * 按时 on_time —— 截止时间（含）前收到实时汇总；
    * 迟报 late   —— 截止时间之后才收到；
    * 缺报 missing —— 已过截止仍未收到实时汇总（归档回填不改此状态）；
    * 无记录 no_record —— 首次启用判定起点之前的分钟。

    只认成功入库的实时汇总；同分钟重报只累加计数，首次收到时间不变。
    状态在查询时按当前时间计算，重启后停机期间已过截止的分钟会显示缺报。
    """
    if gateway not in settings.gateways:
        raise HTTPException(
            400,
            f"未知网关 {gateway}；已配置网关：{', '.join(settings.gateways)}",
        )
    if end_minute < start_minute:
        raise HTTPException(400, "end_minute 不能早于 start_minute")
    points = db.query_timeliness(gateway, start_minute, end_minute)
    return TimelinessOut(
        gateway=gateway,
        start_minute=start_minute,
        end_minute=end_minute,
        points=points,
    )
