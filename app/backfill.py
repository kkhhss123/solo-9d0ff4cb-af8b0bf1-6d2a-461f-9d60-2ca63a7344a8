"""后台回填线程：按分钟扫描两台网关的归档日志，补齐空缺分钟。"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta

from . import db
from .config import settings
from .log_parser import parse_archive, resolve_archive


def iter_minutes(start_minute: str, end_minute: str):
    """闭区间按分钟迭代，时间戳格式 yyyy-mm-ddTHH:MM。"""
    start = datetime.strptime(start_minute, "%Y-%m-%dT%H:%M")
    end = datetime.strptime(end_minute, "%Y-%m-%dT%H:%M")
    if end < start:
        raise ValueError("end_minute 不能早于 start_minute")
    cur = start
    while cur <= end:
        yield cur.strftime("%Y-%m-%dT%H:%M")
        cur += timedelta(minutes=1)


def run_backfill(job_id: int, start_minute: str, end_minute: str) -> None:
    """在后台线程中执行；实时接口在此期间照常写入和查询。"""
    result = {
        "status": "done",
        "filled_minutes": 0,
        "skipped_minutes": 0,
        "gap_minutes": 0,
        "missing_detail": [],
        "error": None,
    }
    try:
        for minute in iter_minutes(start_minute, end_minute):
            # 重跑只补仍空缺的分钟：任一网关已有该分钟数据即整体跳过
            if db.get_existing_minutes(minute, minute):
                result["skipped_minutes"] += 1
                continue

            # 该分钟两台网关各自的归档都必须在，缺任一份即留白
            missing = []
            files = {}
            for gw in settings.gateways:
                path = resolve_archive(settings.archive_root, gw, minute)
                if path is None:
                    missing.append(gw)
                else:
                    files[gw] = path

            if missing:
                result["gap_minutes"] += 1
                for gw in missing:
                    # gap_event 表按 (minute, gateway) 去重，支持重跑；
                    # 本次作业报告仍如实列出每个缺档
                    db.record_gap(minute, gw, "archive log missing", job_id)
                    result["missing_detail"].append(
                        {
                            "minute": minute,
                            "gateway": gw,
                            "reason": "archive log missing",
                        }
                    )
                continue

            # 空日志算零；逐网关插入，INSERT OR IGNORE 不覆盖并发实时值
            inserted_any = False
            for gw, path in files.items():
                total, five_xx = parse_archive(path)
                if db.insert_backfill_if_absent(minute, gw, total, five_xx):
                    inserted_any = True
            if inserted_any:
                result["filled_minutes"] += 1
            else:
                # 扫描期间实时值先到，本分钟已被占用
                result["skipped_minutes"] += 1
    except Exception as exc:  # noqa: BLE001 - 作业级兜底，错误落库
        result["status"] = "failed"
        result["error"] = repr(exc)
    finally:
        db.finish_job(job_id, result)


def start_backfill(start_minute: str, end_minute: str) -> int:
    job_id = db.create_job(start_minute, end_minute)
    thread = threading.Thread(
        target=run_backfill,
        args=(job_id, start_minute, end_minute),
        name=f"backfill-{job_id}",
        daemon=True,
    )
    thread.start()
    return job_id
