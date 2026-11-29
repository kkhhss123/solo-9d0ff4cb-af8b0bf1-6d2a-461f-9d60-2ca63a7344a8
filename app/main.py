"""网关分钟监控汇总服务。

* POST /api/v1/realtime       接收实时分钟汇总
* POST /api/v1/backfill       发起指定时段回填（后台线程）
* GET  /api/v1/backfill/{id}  查询回填作业状态
* GET  /api/v1/summary        按时段查询监控曲线数据
* GET  /healthz               健康检查

交互文档：/docs（Swagger UI）
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from . import db
from .backfill import start_backfill
from .schemas import BackfillIn, JobOut, QueryOut, RealtimeIn, RealtimeOut


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 提前建库建表、开启 WAL
    db.get_conn()
    yield


app = FastAPI(
    title="网关监控分钟汇总与归档回填",
    version="1.0.0",
    description="实时分钟汇总入库 + 归档日志回填缺失分钟，实时值优先。",
    lifespan=lifespan,
)


@app.get("/healthz", tags=["meta"])
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/v1/realtime", response_model=RealtimeOut, tags=["realtime"])
def write_realtime(payload: RealtimeIn) -> RealtimeOut:
    """接收一台网关一分钟的实时汇总。

    同一分钟重复写入（包括该分钟已被回填补齐）时，实时值一律覆盖，
    source 标记为 realtime。
    """
    action = db.upsert_realtime(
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
        action=action,
    )


@app.post("/api/v1/backfill", response_model=JobOut, status_code=202,
          tags=["backfill"])
def create_backfill(payload: BackfillIn) -> JobOut:
    """按闭区间 [start_minute, end_minute] 回填缺失分钟。

    回填在后台线程扫描归档，期间实时写入与查询不受影响；
    同一时刻只允许一个回填作业。
    """
    if payload.end_minute < payload.start_minute:
        raise HTTPException(400, "end_minute 不能早于 start_minute")
    if db.has_running_job():
        raise HTTPException(409, "已有回填作业在运行，请等待其结束")
    job_id = start_backfill(payload.start_minute, payload.end_minute)
    job = db.get_job(job_id)
    assert job is not None
    return JobOut(**job)


@app.get("/api/v1/backfill/{job_id}", response_model=JobOut,
         tags=["backfill"])
def get_backfill(job_id: int) -> JobOut:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404, "回填作业不存在")
    return JobOut(**job)


@app.get("/api/v1/summary", response_model=QueryOut, tags=["query"])
def get_summary(
    start_minute: str = Query(..., description="起始分钟 yyyy-mm-ddTHH:MM"),
    end_minute: str = Query(..., description="结束分钟（含）"),
) -> QueryOut:
    if end_minute < start_minute:
        raise HTTPException(400, "end_minute 不能早于 start_minute")
    points = db.query_summary(start_minute, end_minute)
    return QueryOut(
        start_minute=start_minute, end_minute=end_minute, points=points
    )
