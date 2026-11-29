"""SQLite 访问层。

进程内只保留一个连接，用一把锁串行化写操作；开启 WAL，使后台回填
线程写库时，实时接口的查询仍可正常进行。

时效相关表：
* realtime_report —— 每个 (minute, gateway) 只认第一条成功入库的实时
  汇总（首次服务端收到时间），同分钟重报仅累加 report_count；
* grace_setting   —— 宽限配置版本，按 effective_from_minute 生效；
* service_state   —— 单行表，记录首次启用开始判定的整分钟。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from typing import Any

from .config import settings
from .timeliness import (
    format_minute,
    format_stamp,
    next_minute,
    utcnow,
)

# 所有写操作串行化；WAL 下读不阻塞写、写不阻塞读
_write_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def _clock() -> datetime:
    """UTC 时钟接缝：测试可 monkeypatch db._clock 固定/推进时间。"""
    return utcnow()


def _now() -> str:
    """本地审计时间戳（作业/记录的 created_at 等，秒精度）。"""
    return _clock().replace(microsecond=0).isoformat()


def _now_stamp() -> str:
    """时效判定用的 UTC 时间戳（带 +00:00 偏移，秒精度）。"""
    return format_stamp(_clock().replace(microsecond=0))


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

-- 实时汇总时效台账：只被 POST /realtime 写入，回填永不写此表
CREATE TABLE IF NOT EXISTS realtime_report (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    minute              TEXT NOT NULL,      -- ISO yyyy-mm-ddTHH:MM
    gateway             TEXT NOT NULL,
    first_received_at   TEXT NOT NULL,      -- 服务端首次收到（UTC, ISO+偏移）
    report_count        INTEGER NOT NULL DEFAULT 1, -- 同分钟重报计数
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE(minute, gateway)
);

-- 宽限配置版本：每行从 effective_from_minute 这一整分钟起生效
CREATE TABLE IF NOT EXISTS grace_setting (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    grace_seconds               INTEGER NOT NULL CHECK (grace_seconds >= 0),
    effective_from_minute       TEXT NOT NULL UNIQUE,
    created_at                  TEXT NOT NULL
);

-- 单行服务状态：首次启用从哪个整分钟开始判定
CREATE TABLE IF NOT EXISTS service_state (
    id                          INTEGER PRIMARY KEY CHECK (id = 1),
    monitoring_since_minute     TEXT NOT NULL,
    created_at                  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_summary_minute ON minute_summary(minute);
CREATE INDEX IF NOT EXISTS idx_gap_minute ON gap_event(minute);
CREATE INDEX IF NOT EXISTS idx_report_minute_gw
    ON realtime_report(minute, gateway);
"""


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
) -> dict[str, Any]:
    """实时分钟汇总写入，并登记时效台账。

    minute_summary：同一 (minute, gateway) 已存在（实时或回填）时实时值
    一律覆盖，source 置为 realtime —— 即“同一分钟以实时值为准，即使实时
    值在回填后才写入”。

    realtime_report：只认第一条成功入库的实时汇总，记录服务端首次收到
    时间；同分钟重报只累加 report_count，首次收到时间保持不变。回填不
    写此表，因此归档补齐后已过截止仍未实时上报的分钟继续算缺报。

    两张表在同一把写锁内更新，保证一次请求的原子性。
    返回 action（inserted/overwritten）、first_received_at、report_count。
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
            action = "inserted"
        else:
            conn.execute(
                "UPDATE minute_summary SET request_count=?, status_5xx=?,"
                " source='realtime', updated_at=? WHERE minute=? AND gateway=?",
                (request_count, status_5xx, now, minute, gateway),
            )
            action = "overwritten"

        received_stamp = _now_stamp()
        report_row = conn.execute(
            "SELECT first_received_at, report_count FROM realtime_report"
            " WHERE minute=? AND gateway=?",
            (minute, gateway),
        ).fetchone()
        if report_row is None:
            conn.execute(
                "INSERT INTO realtime_report(minute, gateway,"
                " first_received_at, report_count, created_at, updated_at)"
                " VALUES (?,?,?, 1, ?, ?)",
                (minute, gateway, received_stamp, now, now),
            )
            first_received_at = received_stamp
            report_count = 1
        else:
            conn.execute(
                "UPDATE realtime_report SET report_count=report_count+1,"
                " updated_at=? WHERE minute=? AND gateway=?",
                (now, minute, gateway),
            )
            first_received_at = report_row["first_received_at"]
            report_count = report_row["report_count"] + 1

    return {
        "action": action,
        "first_received_at": first_received_at,
        "report_count": report_count,
    }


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
    row = conn.execute("SELECT * FROM backfill_job WHERE id=?", (job_id,)).fetchone()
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
            {"minute": g["minute"], "gateways": {}, "gaps": [], "has_data": False},
        )
        bucket["gaps"].append({"gateway": g["gateway"], "reason": g["reason"]})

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
            total_5xx = sum(v["status_5xx"] for v in bucket["gateways"].values())
        else:
            total_requests = None
            total_5xx = None
        points.append(
            {
                "minute": minute,
                "gateways": bucket["gateways"],
                "gaps": bucket["gaps"],
                "total_requests": total_requests,
                "total_5xx": total_5xx,
                "complete": complete,
                "missing_gateways": missing,
            }
        )

    return points


def get_existing_minutes(start_minute: str, end_minute: str) -> set[str]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT DISTINCT minute FROM minute_summary WHERE minute>=? AND minute<=?",
        (start_minute, end_minute),
    ).fetchall()
    return {r["minute"] for r in rows}


# ---------- 时效：首次启用、宽限版本、时效查询 ----------


def bootstrap_monitoring(
    default_grace_seconds: int, now: datetime | None = None
) -> dict[str, Any]:
    """首次启用：从“下一整分钟”开始判定，并写入基线宽限。

    幂等：service_state 已有行时直接返回既有配置，重启不会重置判定起点，
    也不会改动既有宽限历史（重启后仍能查出停机期间已过截止的缺报）。
    """
    conn = get_conn()
    with _write_lock:
        state = conn.execute(
            "SELECT monitoring_since_minute FROM service_state WHERE id=1"
        ).fetchone()
        if state is not None:
            since = state["monitoring_since_minute"]
        else:
            clock_now = now if now is not None else _clock()
            since = format_minute(next_minute(clock_now))
            conn.execute(
                "INSERT INTO service_state(id, monitoring_since_minute,"
                " created_at) VALUES (1, ?, ?)",
                (since, _now()),
            )
        # 基线宽限：与判定起点同一分钟生效；已存在则保留
        baseline = conn.execute(
            "SELECT grace_seconds FROM grace_setting WHERE effective_from_minute=?",
            (since,),
        ).fetchone()
        if baseline is None:
            conn.execute(
                "INSERT INTO grace_setting(grace_seconds,"
                " effective_from_minute, created_at) VALUES (?,?,?)",
                (default_grace_seconds, since, _now()),
            )
    return get_monitoring_state()


def get_monitoring_state() -> dict[str, Any]:
    conn = get_conn()
    state = conn.execute(
        "SELECT monitoring_since_minute FROM service_state WHERE id=1"
    ).fetchone()
    if state is None:
        return {"monitoring_since_minute": None}
    return {"monitoring_since_minute": state["monitoring_since_minute"]}


def list_grace_settings() -> list[dict[str, Any]]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT grace_seconds, effective_from_minute, created_at"
        " FROM grace_setting ORDER BY effective_from_minute"
    ).fetchall()
    return [dict(r) for r in rows]


def current_grace(now: datetime | None = None) -> dict[str, Any]:
    """当前生效的宽限（effective_from <= 当前整分钟的最新一条）。"""
    conn = get_conn()
    clock_now = now if now is not None else _clock()
    current_minute = format_minute(clock_now.replace(second=0, microsecond=0))
    row = conn.execute(
        "SELECT grace_seconds, effective_from_minute, created_at"
        " FROM grace_setting WHERE effective_from_minute<=?"
        " ORDER BY effective_from_minute DESC LIMIT 1",
        (current_minute,),
    ).fetchone()
    if row is None:
        # 尚未到首个生效分钟（启动后的当前分钟内）：回退到最早一条基线
        row = conn.execute(
            "SELECT grace_seconds, effective_from_minute, created_at"
            " FROM grace_setting ORDER BY effective_from_minute LIMIT 1"
        ).fetchone()
    return dict(row) if row is not None else {}


def adjust_grace(grace_seconds: int, now: datetime | None = None) -> dict[str, Any]:
    """调整宽限，从下一整分钟开始生效；当前分钟及历史分钟沿用原约定。

    同一整分钟内重复调整：后到的配置覆盖该生效分钟的配置（同分钟重设）。
    """
    conn = get_conn()
    clock_now = now if now is not None else _clock()
    effective_from = format_minute(next_minute(clock_now))
    with _write_lock:
        existing = conn.execute(
            "SELECT id FROM grace_setting WHERE effective_from_minute=?",
            (effective_from,),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO grace_setting(grace_seconds,"
                " effective_from_minute, created_at) VALUES (?,?,?)",
                (grace_seconds, effective_from, _now()),
            )
        else:
            conn.execute(
                "UPDATE grace_setting SET grace_seconds=?, created_at=?"
                " WHERE effective_from_minute=?",
                (grace_seconds, _now(), effective_from),
            )
    return {
        "grace_seconds": grace_seconds,
        "effective_from_minute": effective_from,
    }


def reset_monitoring_for_tests() -> None:
    """测试辅助：清空启用状态与宽限版本，便于在假钟下重新引导。"""
    conn = get_conn()
    with _write_lock:
        conn.execute("DELETE FROM service_state")
        conn.execute("DELETE FROM grace_setting")


def query_timeliness(
    gateway: str, start_minute: str, end_minute: str
) -> list[dict[str, Any]]:
    """按网关 + UTC 分钟闭区间返回每分钟时效明细。

    每行含：minute、deadline（分钟结束+该分钟适用宽限）、
    first_received_at（首次收到实时汇总时间，未收到为 null）、
    report_count（重报计数）、status、status_label、grace_seconds。
    状态在查询时按当前时间实时计算，因此重启后待报会自然变为缺报。
    """
    # 延迟导入，避免模块加载期的循环依赖
    from .timeliness import (
        NO_RECORD,
        STATUS_LABELS,
        classify,
        deadline_for,
        format_stamp,
        grace_for_minute,
        iter_minutes,
        parse_minute,
        parse_stamp,
    )

    conn = get_conn()
    now = _clock()
    state = get_monitoring_state()
    since_text = state["monitoring_since_minute"]

    grace_rows = [
        (r["effective_from_minute"], r["grace_seconds"])
        for r in conn.execute(
            "SELECT effective_from_minute, grace_seconds FROM grace_setting"
        ).fetchall()
    ]
    report_rows = conn.execute(
        "SELECT minute, first_received_at, report_count"
        " FROM realtime_report WHERE gateway=? AND minute>=? AND minute<=?",
        (gateway, start_minute, end_minute),
    ).fetchall()
    reports = {
        r["minute"]: (r["first_received_at"], r["report_count"]) for r in report_rows
    }

    points: list[dict[str, Any]] = []
    for minute_text in iter_minutes(start_minute, end_minute):
        minute_dt = parse_minute(minute_text)
        if since_text is not None and minute_text < since_text:
            # 首次启用之前的分钟：不做时效判定，标为无记录
            points.append(
                {
                    "minute": minute_text,
                    "gateway": gateway,
                    "grace_seconds": None,
                    "deadline": None,
                    "first_received_at": None,
                    "report_count": None,
                    "status": NO_RECORD,
                    "status_label": STATUS_LABELS[NO_RECORD],
                }
            )
            continue

        grace_seconds = grace_for_minute(minute_dt, grace_rows)
        deadline = deadline_for(minute_dt, grace_seconds)
        report = reports.get(minute_text)
        if report is None:
            first_received = None
            first_received_at = None
            report_count = 0
        else:
            first_received_at, report_count = report
            first_received = parse_stamp(first_received_at)
        status = classify(minute_dt, grace_seconds, first_received, now)
        points.append(
            {
                "minute": minute_text,
                "gateway": gateway,
                "grace_seconds": grace_seconds,
                "deadline": format_stamp(deadline),
                "first_received_at": first_received_at,
                "report_count": report_count,
                "status": status,
                "status_label": STATUS_LABELS[status],
            }
        )
    return points
