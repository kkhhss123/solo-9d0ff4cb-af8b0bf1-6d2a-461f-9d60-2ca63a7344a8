"""SQLite 访问层。

进程内只保留一个连接，用一把锁串行化写操作；开启 WAL，使后台回填
线程写库时，实时接口的查询仍可正常进行。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from typing import Any

from .config import settings

# 所有写操作串行化；WAL 下读不阻塞写、写不阻塞读
_write_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS minute_summary (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    minute          TEXT NOT NULL,          -- ISO yyyy-mm-ddTHH:MM
    gateway         TEXT NOT NULL,
    request_count   INTEGER NOT NULL,
    status_5xx      INTEGER NOT NULL,
    source          TEXT NOT NULL,          -- realtime | backfill
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE(minute, gateway)
);

CREATE TABLE IF NOT EXISTS gap_event (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    minute          TEXT NOT NULL,
    gateway         TEXT NOT NULL,          -- 缺失的网关
    reason          TEXT NOT NULL,
    job_id          INTEGER,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS backfill_job (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    start_minute    TEXT NOT NULL,
    end_minute      TEXT NOT NULL,
    status          TEXT NOT NULL,          -- running | done | failed
    filled_minutes  INTEGER NOT NULL DEFAULT 0,
    skipped_minutes INTEGER NOT NULL DEFAULT 0,  -- 已有实时/回填值
    gap_minutes     INTEGER NOT NULL DEFAULT 0,  -- 缺归档被留白的分钟
    missing_detail  TEXT NOT NULL DEFAULT '[]',
    error           TEXT,
    created_at      TEXT NOT NULL,
    finished_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_summary_minute ON minute_summary(minute);
CREATE INDEX IF NOT EXISTS idx_gap_minute ON gap_event(minute);
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        conn = sqlite3.connect(
            settings.db_path, check_same_thread=False, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.executescript(SCHEMA)
        _conn = conn
    return _conn


# ---------- 实时写入 ----------

def upsert_realtime(
    minute: str, gateway: str, request_count: int, status_5xx: int
) -> str:
    """实时分钟汇总写入。

    同一 (minute, gateway) 已存在（无论是实时还是回填写入）时，实时值
    一律覆盖，并把 source 标记为 realtime —— 即“同一分钟以实时值为准，
    即使实时值在回填后才写入”。
    返回写入动作：inserted / overwritten。
    """
    conn = get_conn()
    now = _now()
    with _write_lock:
        row = conn.execute(
            "SELECT source FROM minute_summary WHERE minute=? AND gateway=?",
            (minute, gateway),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO minute_summary(minute, gateway, request_count,"
                " status_5xx, source, created_at, updated_at)"
                " VALUES (?,?,?,?, 'realtime', ?, ?)",
                (minute, gateway, request_count, status_5xx, now, now),
            )
            return "inserted"
        conn.execute(
            "UPDATE minute_summary SET request_count=?, status_5xx=?,"
            " source='realtime', updated_at=? WHERE minute=? AND gateway=?",
            (request_count, status_5xx, now, minute, gateway),
        )
        return "overwritten"


# ---------- 回填写入 ----------

def insert_backfill_if_absent(
    minute: str, gateway: str, request_count: int, status_5xx: int
) -> bool:
    """仅在该 (minute, gateway) 尚无记录时插入回填值。

    用 INSERT OR IGNORE 保证与实时写入并发时也不会覆盖实时值。
    返回 True 表示本次确实插入。
    """
    conn = get_conn()
    now = _now()
    with _write_lock:
        cur = conn.execute(
            "INSERT OR IGNORE INTO minute_summary(minute, gateway,"
            " request_count, status_5xx, source, created_at, updated_at)"
            " VALUES (?,?,?,?, 'backfill', ?, ?)",
            (minute, gateway, request_count, status_5xx, now, now),
        )
        return cur.rowcount == 1


def record_gap(minute: str, gateway: str, reason: str, job_id: int | None) -> bool:
    """登记一次缺档；同一 (minute, gateway) 已登记过则跳过（重跑去重）。

    返回 True 表示本次新登记。
    """
    conn = get_conn()
    with _write_lock:
        cur = conn.execute(
            "INSERT INTO gap_event(minute, gateway, reason, job_id, created_at)"
            " SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS ("
            " SELECT 1 FROM gap_event WHERE minute=? AND gateway=?)",
            (minute, gateway, reason, job_id, _now(), minute, gateway),
        )
        return cur.rowcount == 1


# ---------- 作业表 ----------

def create_job(start_minute: str, end_minute: str) -> int:
    conn = get_conn()
    with _write_lock:
        cur = conn.execute(
            "INSERT INTO backfill_job(start_minute, end_minute, status,"
            " created_at) VALUES (?,?, 'running', ?)",
            (start_minute, end_minute, _now()),
        )
        return int(cur.lastrowid)


def finish_job(job_id: int, result: dict[str, Any]) -> None:
    conn = get_conn()
    with _write_lock:
        conn.execute(
            "UPDATE backfill_job SET status=?, filled_minutes=?,"
            " skipped_minutes=?, gap_minutes=?, missing_detail=?,"
            " error=?, finished_at=? WHERE id=?",
            (
                result["status"],
                result["filled_minutes"],
                result["skipped_minutes"],
                result["gap_minutes"],
                json.dumps(result["missing_detail"], ensure_ascii=False),
                result.get("error"),
                _now(),
                job_id,
            ),
        )


def get_job(job_id: int) -> dict[str, Any] | None:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM backfill_job WHERE id=?", (job_id,)
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["missing_detail"] = json.loads(data["missing_detail"])
    return data


def has_running_job() -> bool:
    conn = get_conn()
    row = conn.execute(
        "SELECT 1 FROM backfill_job WHERE status='running' LIMIT 1"
    ).fetchone()
    return row is not None


# ---------- 查询 ----------

def query_summary(start_minute: str, end_minute: str) -> list[dict[str, Any]]:
    """按分钟返回每网关明细和两台合计；缺数据的分钟也保留空白行。

    完整度口径：
    * 有数据行的分钟：配置中的网关任一缺值即不完整，合计置空；
    * 纯缺档留白分钟（回填发现归档缺失、整分钟未写入）：只列出
      gap_event 登记的缺档网关，并保留缺档原因。
    """
    conn = get_conn()
    rows = conn.execute(
        "SELECT minute, gateway, request_count, status_5xx, source"
        " FROM minute_summary WHERE minute>=? AND minute<=?"
        " ORDER BY minute, gateway",
        (start_minute, end_minute),
    ).fetchall()
    gaps = conn.execute(
        "SELECT minute, gateway, reason FROM gap_event"
        " WHERE minute>=? AND minute<=? ORDER BY minute, gateway",
        (start_minute, end_minute),
    ).fetchall()

    by_minute: dict[str, dict[str, Any]] = {}
    for r in rows:
        bucket = by_minute.setdefault(
            r["minute"],
            {
                "minute": r["minute"],
                "gateways": {},
                "gaps": [],
                "has_data": False,
            },
        )
        bucket["gateways"][r["gateway"]] = {
            "request_count": r["request_count"],
            "status_5xx": r["status_5xx"],
            "source": r["source"],
        }
        bucket["has_data"] = True

    for g in gaps:
        bucket = by_minute.setdefault(
            g["minute"],
            {"minute": g["minute"], "gateways": {}, "gaps": [],
             "has_data": False},
        )
        bucket["gaps"].append(
            {"gateway": g["gateway"], "reason": g["reason"]}
        )

    points: list[dict[str, Any]] = []
    for minute in sorted(by_minute):
        bucket = by_minute[minute]
        gap_gateways = sorted({g["gateway"] for g in bucket["gaps"]})
        if bucket["has_data"]:
            # 数据分钟：配置网关里没有值的即视为缺失
            missing = sorted(
                gw for gw in settings.gateways if gw not in bucket["gateways"]
            )
        else:
            # 纯留白分钟：只指出登记过缺档的网关
            missing = gap_gateways
        complete = not missing
        if complete:
            total_requests = sum(
                v["request_count"] for v in bucket["gateways"].values()
            )
            total_5xx = sum(
                v["status_5xx"] for v in bucket["gateways"].values()
            )
        else:
            total_requests = None
            total_5xx = None
        points.append({
            "minute": minute,
            "gateways": bucket["gateways"],
            "gaps": bucket["gaps"],
            "total_requests": total_requests,
            "total_5xx": total_5xx,
            "complete": complete,
            "missing_gateways": missing,
        })

    return points


def get_existing_minutes(start_minute: str, end_minute: str) -> set[str]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT DISTINCT minute FROM minute_summary WHERE minute>=? AND minute<=?",
        (start_minute, end_minute),
    ).fetchall()
    return {r["minute"] for r in rows}
