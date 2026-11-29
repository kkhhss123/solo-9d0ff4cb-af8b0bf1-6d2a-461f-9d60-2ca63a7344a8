"""端到端自测：实时写入、回填、缺档留白、实时优先、交错写入、重跑。"""

from __future__ import annotations

import threading
import time

from conftest import write_archive


def _wait_job(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/v1/backfill/{job_id}")
        assert r.status_code == 200
        if r.json()["status"] != "running":
            return r.json()
        time.sleep(0.02)
    raise AssertionError("backfill job timed out")


def _summary_map(client, start="2026-11-29T10:00", end="2026-11-29T10:09"):
    r = client.get("/api/v1/summary", params={"start_minute": start, "end_minute": end})
    assert r.status_code == 200
    return {p["minute"]: p for p in r.json()["points"]}


# ---------- 实时接口 ----------


def test_realtime_insert_and_overwrite(env_app):
    client = env_app["client"]
    payload = {
        "minute": "2026-11-29T10:00",
        "gateway": "gateway-a",
        "request_count": 10,
        "status_5xx": 1,
    }
    r = client.post("/api/v1/realtime", json=payload)
    assert r.status_code == 200 and r.json()["action"] == "inserted"

    payload.update(request_count=42, status_5xx=3)
    r = client.post("/api/v1/realtime", json=payload)
    body = r.json()
    assert body["action"] == "overwritten"
    assert body["request_count"] == 42 and body["status_5xx"] == 3

    points = _summary_map(client)
    p = points["2026-11-29T10:00"]
    assert p["gateways"]["gateway-a"]["request_count"] == 42
    assert p["gateways"]["gateway-a"]["source"] == "realtime"
    # 只来一台时该分钟不完整，合计置空
    assert p["complete"] is False
    assert p["total_requests"] is None
    assert p["missing_gateways"] == ["gateway-b"]


def test_realtime_validation(env_app):
    client = env_app["client"]
    r = client.post(
        "/api/v1/realtime",
        json={
            "minute": "2026-11-29 10:00",
            "gateway": "gateway-a",
            "request_count": 1,
            "status_5xx": 0,
        },
    )
    assert r.status_code == 422
    r = client.post(
        "/api/v1/realtime",
        json={
            "minute": "2026-11-29T10:00",
            "gateway": "gateway-a",
            "request_count": -1,
            "status_5xx": 0,
        },
    )
    assert r.status_code == 422


# ---------- 回填主流程 ----------


def test_backfill_fills_missing_minutes_and_gap(env_app):
    client = env_app["client"]
    archive = env_app["archive"]
    # 10:00 两台齐全；10:01 a 空文件；10:02 b 缺档
    write_archive(archive, "gateway-a", "2026-11-29T10:00", [200, 500])
    write_archive(archive, "gateway-b", "2026-11-29T10:00", [200, 201, 404])
    write_archive(archive, "gateway-a", "2026-11-29T10:01", [])
    write_archive(archive, "gateway-b", "2026-11-29T10:01", [200, 502])
    write_archive(archive, "gateway-a", "2026-11-29T10:02", [200])
    # gateway-b 10:02 故意不创建

    r = client.post(
        "/api/v1/backfill",
        json={"start_minute": "2026-11-29T10:00", "end_minute": "2026-11-29T10:02"},
    )
    assert r.status_code == 202
    job = _wait_job(client, r.json()["id"])

    assert job["status"] == "done"
    assert job["filled_minutes"] == 2  # 10:00、10:01
    assert job["gap_minutes"] == 1  # 10:02 留白
    assert job["missing_detail"] == [
        {
            "minute": "2026-11-29T10:02",
            "gateway": "gateway-b",
            "reason": "archive log missing",
        }
    ]

    points = _summary_map(client)
    p0 = points["2026-11-29T10:00"]
    assert p0["complete"] is True
    assert p0["total_requests"] == 5
    assert p0["total_5xx"] == 1
    assert p0["gateways"]["gateway-a"] == {
        "request_count": 2,
        "status_5xx": 1,
        "source": "backfill",
    }

    # 空文件算零
    p1 = points["2026-11-29T10:01"]
    assert p1["gateways"]["gateway-a"]["request_count"] == 0
    assert p1["gateways"]["gateway-a"]["status_5xx"] == 0
    assert p1["total_requests"] == 2 and p1["total_5xx"] == 1

    # 缺档：整分钟留白并指出缺哪台，明细与合计均为空
    p2 = points["2026-11-29T10:02"]
    assert p2["complete"] is False
    assert p2["missing_gateways"] == ["gateway-b"]
    assert p2["total_requests"] is None and p2["total_5xx"] is None
    assert p2["gateways"] == {}
    assert p2["gaps"] == [{"gateway": "gateway-b", "reason": "archive log missing"}]


def test_rerun_only_fills_still_empty_minutes(env_app):
    client = env_app["client"]
    archive = env_app["archive"]
    write_archive(archive, "gateway-a", "2026-11-29T10:00", [200])
    write_archive(archive, "gateway-b", "2026-11-29T10:00", [200])
    write_archive(archive, "gateway-a", "2026-11-29T10:01", [200, 200])
    write_archive(archive, "gateway-b", "2026-11-29T10:01", [200])

    body = {"start_minute": "2026-11-29T10:00", "end_minute": "2026-11-29T10:01"}
    job = _wait_job(client, client.post("/api/v1/backfill", json=body).json()["id"])
    assert job["filled_minutes"] == 2

    # 重跑：全部已占，不应再插入
    job2 = _wait_job(client, client.post("/api/v1/backfill", json=body).json()["id"])
    assert job2["filled_minutes"] == 0
    assert job2["skipped_minutes"] == 2

    points = _summary_map(client)
    assert points["2026-11-29T10:00"]["gateways"]["gateway-a"]["source"] == "backfill"


# ---------- 实时优先 ----------


def test_rerun_gap_event_dedup(env_app):
    """重跑仍缺归档的分钟：gap_event 不重复登记，作业报告照常列出。"""
    client = env_app["client"]
    # 10:00 两台都缺档
    body = {"start_minute": "2026-11-29T10:00", "end_minute": "2026-11-29T10:00"}
    job1 = _wait_job(client, client.post("/api/v1/backfill", json=body).json()["id"])
    assert job1["gap_minutes"] == 1 and len(job1["missing_detail"]) == 2

    job2 = _wait_job(client, client.post("/api/v1/backfill", json=body).json()["id"])
    assert job2["gap_minutes"] == 1 and len(job2["missing_detail"]) == 2

    db = env_app["db"]
    gap_count = db.get_conn().execute("SELECT COUNT(*) FROM gap_event").fetchone()[0]
    assert gap_count == 2  # 两台各一条，重跑未翻倍

    points = _summary_map(client)
    p = points["2026-11-29T10:00"]
    assert p["complete"] is False
    assert p["missing_gateways"] == ["gateway-a", "gateway-b"]
    assert p["gaps"] == [
        {"gateway": "gateway-a", "reason": "archive log missing"},
        {"gateway": "gateway-b", "reason": "archive log missing"},
    ]


def test_realtime_after_backfill_overwrites(env_app):
    """回填后才到的实时值，仍以实时值为准。"""
    client = env_app["client"]
    archive = env_app["archive"]
    write_archive(archive, "gateway-a", "2026-11-29T10:00", [200, 500])
    write_archive(archive, "gateway-b", "2026-11-29T10:00", [200])
    job = _wait_job(
        client,
        client.post(
            "/api/v1/backfill",
            json={"start_minute": "2026-11-29T10:00", "end_minute": "2026-11-29T10:00"},
        ).json()["id"],
    )
    assert job["filled_minutes"] == 1

    # 回填之后实时值才到
    r = client.post(
        "/api/v1/realtime",
        json={
            "minute": "2026-11-29T10:00",
            "gateway": "gateway-a",
            "request_count": 99,
            "status_5xx": 7,
        },
    )
    assert r.json()["action"] == "overwritten"

    points = _summary_map(client)
    gw_a = points["2026-11-29T10:00"]["gateways"]["gateway-a"]
    assert gw_a == {"request_count": 99, "status_5xx": 7, "source": "realtime"}
    # 另一台仍是回填值，合计按实时值重算
    p = points["2026-11-29T10:00"]
    assert p["total_requests"] == 100 and p["total_5xx"] == 7


def test_realtime_before_backfill_is_skipped(env_app):
    """实时值先到的分钟，回填必须跳过、不得覆盖。"""
    client = env_app["client"]
    archive = env_app["archive"]
    client.post(
        "/api/v1/realtime",
        json={
            "minute": "2026-11-29T10:00",
            "gateway": "gateway-a",
            "request_count": 8,
            "status_5xx": 0,
        },
    )
    client.post(
        "/api/v1/realtime",
        json={
            "minute": "2026-11-29T10:00",
            "gateway": "gateway-b",
            "request_count": 6,
            "status_5xx": 2,
        },
    )
    # 即便归档内容不同，也不能覆盖
    write_archive(archive, "gateway-a", "2026-11-29T10:00", [200, 200])
    write_archive(archive, "gateway-b", "2026-11-29T10:00", [200])

    job = _wait_job(
        client,
        client.post(
            "/api/v1/backfill",
            json={"start_minute": "2026-11-29T10:00", "end_minute": "2026-11-29T10:00"},
        ).json()["id"],
    )
    assert job["skipped_minutes"] == 1 and job["filled_minutes"] == 0

    p = _summary_map(client)["2026-11-29T10:00"]
    assert p["gateways"]["gateway-a"]["request_count"] == 8
    assert p["gateways"]["gateway-b"]["status_5xx"] == 2
    assert all(v["source"] == "realtime" for v in p["gateways"].values())


# ---------- 交错写入：回填进行中实时照写照查 ----------


def test_interleaved_writes_during_backfill(env_app, monkeypatch):
    """模拟回填扫描期间实时写入：实时接口不被阻塞，且实时分钟不被覆盖。"""
    client = env_app["client"]
    archive = env_app["archive"]
    backfill = env_app["backfill"]

    # 30 个分钟的齐全归档，制造一个足够长的回填窗口
    minutes = [f"2026-11-29T10:{m:02d}" for m in range(30)]
    for m in minutes:
        write_archive(archive, "gateway-a", m, [200, 500])
        write_archive(archive, "gateway-b", m, [200])

    realtime_errors: list[Exception] = []
    stop = threading.Event()

    def writer():
        # 回填启动后持续写实时值与查询，验证不阻塞、不报错
        i = 0
        while not stop.is_set():
            try:
                m = minutes[i % len(minutes)]
                client.post(
                    "/api/v1/realtime",
                    json={
                        "minute": m,
                        "gateway": "gateway-a",
                        "request_count": 100 + i,
                        "status_5xx": 0,
                    },
                )
                client.get(
                    "/api/v1/summary",
                    params={"start_minute": minutes[0], "end_minute": minutes[-1]},
                )
            except Exception as exc:  # noqa: BLE001
                realtime_errors.append(exc)
            i += 1
            time.sleep(0.002)

    # 给回填循环加打点，确认作业实际扫描了归档
    scanned = threading.Event()
    orig = backfill.resolve_archive

    def traced(root, gw, minute):
        scanned.set()
        return orig(root, gw, minute)

    monkeypatch.setattr(backfill, "resolve_archive", traced)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    r = client.post(
        "/api/v1/backfill", json={"start_minute": minutes[0], "end_minute": minutes[-1]}
    )
    job = _wait_job(client, r.json()["id"])
    stop.set()
    t.join(timeout=5)

    assert scanned.is_set()
    assert realtime_errors == []
    assert job["status"] == "done"
    assert job["filled_minutes"] + job["skipped_minutes"] == 30

    # 被实时写过的分钟保持实时值，回填值不得反盖
    points = _summary_map(client, minutes[0], minutes[-1])
    for m, p in points.items():
        gw_a = p["gateways"].get("gateway-a")
        if gw_a and gw_a["source"] == "realtime":
            assert gw_a["request_count"] >= 100


def test_concurrent_backfill_rejected(env_app):
    client = env_app["client"]

    release = threading.Event()

    def block(*_args, **_kwargs):
        release.wait(timeout=5)

    # 卡住第一个作业的归档解析，制造 running 窗口
    import app.backfill as bf

    orig = bf.resolve_archive
    bf.resolve_archive = block  # type: ignore[assignment]
    try:
        r1 = client.post(
            "/api/v1/backfill",
            json={"start_minute": "2026-11-29T10:00", "end_minute": "2026-11-29T10:00"},
        )
        assert r1.status_code == 202
        time.sleep(0.1)
        r2 = client.post(
            "/api/v1/backfill",
            json={"start_minute": "2026-11-29T10:00", "end_minute": "2026-11-29T10:00"},
        )
        assert r2.status_code == 409
    finally:
        bf.resolve_archive = orig  # type: ignore[assignment]
        release.set()

    job = _wait_job(client, r1.json()["id"])
    assert job["status"] in ("done", "failed")


def test_backfill_validation_and_404(env_app):
    client = env_app["client"]
    r = client.post(
        "/api/v1/backfill",
        json={"start_minute": "2026-11-29T10:05", "end_minute": "2026-11-29T10:00"},
    )
    assert r.status_code == 400
    assert client.get("/api/v1/backfill/9999").status_code == 404
    assert client.get("/healthz").json() == {"status": "ok"}
