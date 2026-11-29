"""上报时效自测：截止时间、待报/按时/迟报/缺报/无记录、宽限切换、
重报计数、回填不影响时效、重启持久化与参数校验。

时间用可插拔的假 UTC 时钟（db._clock）驱动，保证结果确定、可复现。
"""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, datetime, timedelta

from conftest import write_archive

from app.timeliness import (
    LATE,
    MISSING,
    NO_RECORD,
    ON_TIME,
    PENDING,
    classify,
    deadline_for,
    grace_for_minute,
    parse_minute,
)

BASE = datetime(2026, 11, 29, 10, 0, 30, tzinfo=UTC)


class FakeClock:
    """固定/可推进的 UTC 时钟，替换 db._clock。"""

    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


def _t(client, gateway="gateway-a", start="2026-11-29T09:58", end="2026-11-29T10:10"):
    r = client.get(
        "/api/v1/timeliness",
        params={"gateway": gateway, "start_minute": start, "end_minute": end},
    )
    assert r.status_code == 200
    return {p["minute"]: p for p in r.json()["points"]}


def _post_rt(client, minute, gateway="gateway-a", **kw):
    body = {
        "minute": minute,
        "gateway": gateway,
        "request_count": kw.get("request_count", 1),
        "status_5xx": kw.get("status_5xx", 0),
    }
    r = client.post("/api/v1/realtime", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _reload_app_modules():
    """模拟进程重启：清掉 app 包后重新导入（环境变量仍指向同一个 DB）。"""
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    from app import backfill, config, db, main

    importlib.reload(config)
    importlib.reload(db)
    importlib.reload(backfill)
    importlib.reload(main)
    return main, db


def _bootstrap(db, grace=60):
    """清掉夹具按真实时钟写入的启用状态，再按当前假钟重新引导。"""
    db.reset_monitoring_for_tests()
    return db.bootstrap_monitoring(grace)


# ---------- 纯函数 ----------


def test_deadline_and_classify_pure():
    m = parse_minute("2026-11-29T10:00")
    # 截止时间 = 分钟结束 + 宽限
    assert deadline_for(m, 60) == parse_minute("2026-11-29T10:01") + timedelta(
        seconds=60
    )
    assert deadline_for(m, 0) == parse_minute("2026-11-29T10:01")

    deadline = deadline_for(m, 60)
    # 截止时刻（含）收到算按时；一秒之后算迟报
    assert classify(m, 60, deadline, deadline) == ON_TIME
    assert classify(m, 60, deadline + timedelta(seconds=1), deadline) == LATE
    # 未收到：截止前待报、截止时刻与之后缺报
    assert classify(m, 60, None, deadline - timedelta(seconds=1)) == PENDING
    assert classify(m, 60, None, deadline) == MISSING


def test_grace_for_minute_picks_latest_applicable():
    rows = [("2026-11-29T10:01", 60), ("2026-11-29T10:06", 30)]
    assert grace_for_minute(parse_minute("2026-11-29T10:05"), rows) == 60
    assert grace_for_minute(parse_minute("2026-11-29T10:06"), rows) == 30
    assert grace_for_minute(parse_minute("2026-11-29T10:30"), rows) == 30
    # 乱序输入结果一致
    assert (
        grace_for_minute(parse_minute("2026-11-29T10:06"), list(reversed(rows))) == 30
    )


# ---------- 首次启用：下一整分钟开始判定，之前无记录 ----------


def test_first_enable_starts_next_whole_minute(env_app, monkeypatch):
    db = env_app["db"]
    clock = FakeClock(BASE)  # 10:00:30
    monkeypatch.setattr(db, "_clock", clock)

    # env_app 的 TestClient 在假钟安装前已启动，手动补一次幂等引导
    _bootstrap(db)
    client = env_app["client"]

    grace = client.get("/api/v1/grace").json()
    assert grace["monitoring_since_minute"] == "2026-11-29T10:01"
    assert grace["grace_seconds"] == 60
    assert grace["effective_from_minute"] == "2026-11-29T10:01"

    points = _t(client)
    # 判定起点（下一整分钟 10:01）之前的分钟一律无记录
    for before in ("2026-11-29T09:58", "2026-11-29T09:59", "2026-11-29T10:00"):
        p = points[before]
        assert p["status"] == NO_RECORD and p["status_label"] == "无记录"
        assert p["deadline"] is None and p["grace_seconds"] is None
        assert p["first_received_at"] is None
    # 起点之后、尚未到截止的分钟为待报，截止时间带 UTC 偏移
    for after in ("2026-11-29T10:01", "2026-11-29T10:02", "2026-11-29T10:03"):
        assert points[after]["status"] == PENDING
        assert points[after]["status_label"] == "待报"
        assert points[after]["deadline"].endswith("+00:00")
    # 10:01 的截止时间 = 10:02:00 + 60s = 10:03:00（分钟结束加宽限）
    assert points["2026-11-29T10:01"]["deadline"] == "2026-11-29T10:03:00+00:00"
    assert points["2026-11-29T10:01"]["grace_seconds"] == 60


# ---------- 按时 / 迟报 / 缺报 全流程 ----------


def test_on_time_late_missing_flow(env_app, monkeypatch):
    db = env_app["db"]
    client = env_app["client"]
    clock = FakeClock(BASE)
    monkeypatch.setattr(db, "_clock", clock)
    _bootstrap(db)

    # 10:01 截止 10:03:00；10:00:40 收到 -> 按时
    clock.advance(seconds=10)  # 10:00:40
    out = _post_rt(client, "2026-11-29T10:01")
    assert out["first_received_at"] == "2026-11-29T10:00:40+00:00"
    assert out["report_count"] == 1

    clock.advance(seconds=90)  # 10:02:10
    points = _t(client)
    assert points["2026-11-29T10:01"]["status"] == ON_TIME
    # 10:02 截止 10:04:00，当前 10:02:10 -> 待报
    assert points["2026-11-29T10:02"]["status"] == PENDING

    # 10:02 在 10:04:05 才收到（截止 10:04:00）-> 迟报
    clock.advance(seconds=115)  # 10:04:05
    out = _post_rt(client, "2026-11-29T10:02")
    points = _t(client)
    p2 = points["2026-11-29T10:02"]
    assert p2["status"] == LATE and p2["status_label"] == "迟报"
    assert p2["first_received_at"] == "2026-11-29T10:04:05+00:00"

    # 10:03 从未上报：走到截止时刻 10:05:00 即缺报（截止时刻不算待报）
    clock.advance(seconds=55)  # 10:05:00
    points = _t(client)
    p3 = points["2026-11-29T10:03"]
    assert p3["status"] == MISSING and p3["status_label"] == "缺报"
    assert p3["first_received_at"] is None and p3["report_count"] == 0
    assert p3["deadline"] == "2026-11-29T10:05:00+00:00"


def test_rereport_only_increments_count(env_app, monkeypatch):
    db = env_app["db"]
    client = env_app["client"]
    clock = FakeClock(BASE)
    monkeypatch.setattr(db, "_clock", clock)
    _bootstrap(db)

    first = _post_rt(client, "2026-11-29T10:01", request_count=5)
    assert first["action"] == "inserted" and first["report_count"] == 1
    clock.advance(seconds=30)  # 10:01:00
    second = _post_rt(client, "2026-11-29T10:01", request_count=6)
    clock.advance(seconds=30)
    third = _post_rt(client, "2026-11-29T10:01", request_count=7)

    # 重报：minute_summary 被覆盖，但首次收到时间不变、计数累加
    assert second["action"] == "overwritten"
    assert third["report_count"] == 3
    points = _t(client)
    p = points["2026-11-29T10:01"]
    assert p["first_received_at"] == "2026-11-29T10:00:30+00:00"
    assert p["report_count"] == 3 and p["status"] == ON_TIME


# ---------- 宽限切换：下一整分钟生效，旧分钟沿用原约定 ----------


def test_grace_switch_effective_next_minute(env_app, monkeypatch):
    db = env_app["db"]
    client = env_app["client"]
    # 10:00:30 引导：判定起点 10:01，基线宽限 60 从 10:01 生效，
    # 使 10:01–10:05 这些旧分钟确实跑在旧约定之下
    clock = FakeClock(BASE)
    monkeypatch.setattr(db, "_clock", clock)
    _bootstrap(db)

    # 推进到 10:05:30 再调宽限：下一整分钟 10:06 生效，不覆盖基线
    clock.now = datetime(2026, 11, 29, 10, 5, 30, tzinfo=UTC)
    r = client.post("/api/v1/grace", json={"grace_seconds": 30})
    assert r.status_code == 200
    body = r.json()
    # 当前生效的仍是基线 60（10:01 起）；新宽限 30 挂在下一档 10:06
    assert body["effective_from_minute"] == "2026-11-29T10:01"
    assert body["grace_seconds"] == 60
    assert body["next_effective"] == {
        "grace_seconds": 30,
        "effective_from_minute": "2026-11-29T10:06",
        "created_at": body["next_effective"]["created_at"],
    }

    points = _t(client, start="2026-11-29T10:03", end="2026-11-29T10:07")
    # 旧分钟沿用旧宽限 60：10:03 截止 10:05:00（基线 10:01 生效，未被覆盖）
    assert points["2026-11-29T10:03"]["grace_seconds"] == 60
    assert points["2026-11-29T10:03"]["deadline"] == "2026-11-29T10:05:00+00:00"
    # 新分钟用新宽限 30：10:06 截止 = 10:07:00 + 30s
    assert points["2026-11-29T10:06"]["grace_seconds"] == 30
    assert points["2026-11-29T10:06"]["deadline"] == "2026-11-29T10:07:30+00:00"

    # 进入 10:06 后当前宽限切换为 30
    clock.advance(seconds=40)  # 10:06:10
    now_grace = client.get("/api/v1/grace").json()
    assert now_grace["grace_seconds"] == 30
    assert now_grace["next_effective"] is None
    assert len(now_grace["settings"]) == 2

    # 新宽限下的边界：10:06 截止 10:07:30，准点收到算按时
    clock.now = datetime(2026, 11, 29, 10, 7, 30, tzinfo=UTC)
    _post_rt(client, "2026-11-29T10:06")
    # 10:07 截止 10:08:30，晚一秒收到算迟报
    clock.now = datetime(2026, 11, 29, 10, 8, 31, tzinfo=UTC)
    _post_rt(client, "2026-11-29T10:07")
    points = _t(client, start="2026-11-29T10:06", end="2026-11-29T10:07")
    assert points["2026-11-29T10:06"]["status"] == ON_TIME
    assert points["2026-11-29T10:07"]["status"] == LATE


def test_old_minute_keeps_old_grace_after_switch(env_app, monkeypatch):
    """宽限改宽后，旧分钟的截止时间与迟报结论不被翻案。"""
    db = env_app["db"]
    client = env_app["client"]
    clock = FakeClock(BASE)
    monkeypatch.setattr(db, "_clock", clock)
    _bootstrap(db)

    # 10:01 在旧宽限 60 下迟报（截止 10:03:00，10:03:10 才到）
    clock.now = datetime(2026, 11, 29, 10, 3, 10, tzinfo=UTC)
    _post_rt(client, "2026-11-29T10:01")

    # 10:05 把宽限放宽到 300 秒，下一整分钟 10:06 生效
    clock.now = datetime(2026, 11, 29, 10, 5, 30, tzinfo=UTC)
    client.post("/api/v1/grace", json={"grace_seconds": 300})

    points = _t(client, start="2026-11-29T10:01", end="2026-11-29T10:06")
    old = points["2026-11-29T10:01"]
    assert old["grace_seconds"] == 60  # 旧分钟沿用原约定
    assert old["deadline"] == "2026-11-29T10:03:00+00:00"
    assert old["status"] == LATE  # 迟报结论不变
    new = points["2026-11-29T10:06"]
    assert new["grace_seconds"] == 300
    # 10:06 截止 = 分钟结束 10:07:00 + 300s = 10:12:00
    assert new["deadline"] == "2026-11-29T10:12:00+00:00"


def test_grace_readjust_same_minute_overwrites(env_app, monkeypatch):
    db = env_app["db"]
    client = env_app["client"]
    clock = FakeClock(BASE)
    monkeypatch.setattr(db, "_clock", clock)
    _bootstrap(db)

    client.post("/api/v1/grace", json={"grace_seconds": 30})
    clock.advance(seconds=15)  # 仍在同一分钟 10:00
    client.post("/api/v1/grace", json={"grace_seconds": 15})

    rows = db.list_grace_settings()
    upcoming = [r for r in rows if r["effective_from_minute"] == "2026-11-29T10:01"]
    assert len(upcoming) == 1 and upcoming[0]["grace_seconds"] == 15


# ---------- 回填不影响时效 ----------


def test_backfill_keeps_missing_status(env_app, monkeypatch):
    db = env_app["db"]
    client = env_app["client"]
    archive = env_app["archive"]
    clock = FakeClock(BASE)
    monkeypatch.setattr(db, "_clock", clock)
    _bootstrap(db)

    # 10:01 两台归档齐全，但全程没有实时汇总
    write_archive(archive, "gateway-a", "2026-11-29T10:01", [200, 500])
    write_archive(archive, "gateway-b", "2026-11-29T10:01", [200])

    # 时间推进到截止之后，先确认缺报
    clock.now = datetime(2026, 11, 29, 10, 3, 30, tzinfo=UTC)
    points = _t(client, start="2026-11-29T10:01", end="2026-11-29T10:01")
    assert points["2026-11-29T10:01"]["status"] == MISSING

    # 归档回填把曲线补齐
    r = client.post(
        "/api/v1/backfill",
        json={"start_minute": "2026-11-29T10:01", "end_minute": "2026-11-29T10:01"},
    )
    job_id = r.json()["id"]
    import time

    for _ in range(500):
        job = client.get(f"/api/v1/backfill/{job_id}").json()
        if job["status"] != "running":
            break
        time.sleep(0.02)
    assert job["status"] == "done" and job["filled_minutes"] == 1

    # 曲线有值了，但时效仍缺报：回填不写 realtime_report
    summary = client.get(
        "/api/v1/summary",
        params={"start_minute": "2026-11-29T10:01", "end_minute": "2026-11-29T10:01"},
    ).json()
    assert summary["points"][0]["complete"] is True
    points = _t(client, start="2026-11-29T10:01", end="2026-11-29T10:01")
    p = points["2026-11-29T10:01"]
    assert p["status"] == MISSING
    assert p["first_received_at"] is None and p["report_count"] == 0


# ---------- 重启：状态持久化，停机期间过截止的分钟显示缺报 ----------


def test_restart_persists_and_reveals_downtime_missing(env_app, monkeypatch):
    db = env_app["db"]
    client = env_app["client"]
    clock = FakeClock(BASE)
    monkeypatch.setattr(db, "_clock", clock)
    _bootstrap(db)

    # 停机前：10:01 按时上报；推进到 10:05:30 登记一档 10:06 生效的新宽限
    _post_rt(client, "2026-11-29T10:01")
    clock.now = datetime(2026, 11, 29, 10, 5, 30, tzinfo=UTC)
    client.post("/api/v1/grace", json={"grace_seconds": 30})
    before = _t(client)["2026-11-29T10:01"]
    assert before["status"] == ON_TIME

    # 模拟重启：同一 DB 文件重新引导（环境变量未变）
    main2, db2 = _reload_app_modules()
    clock2 = FakeClock(datetime(2026, 11, 29, 10, 9, 0, tzinfo=UTC))
    monkeypatch.setattr(db2, "_clock", clock2)

    from fastapi.testclient import TestClient

    with TestClient(main2.app) as client2:
        grace = client2.get("/api/v1/grace").json()
        # 判定起点、宽限版本都从 SQLite 恢复，未被重置
        assert grace["monitoring_since_minute"] == "2026-11-29T10:01"
        assert grace["grace_seconds"] == 30
        assert {
            s["effective_from_minute"]: s["grace_seconds"] for s in grace["settings"]
        } == {"2026-11-29T10:01": 60, "2026-11-29T10:06": 30}

        points = _t(client2, start="2026-11-29T10:01", end="2026-11-29T10:05")
        # 停机前的按时记录仍在，首次收到时间不变
        assert points["2026-11-29T10:01"]["status"] == ON_TIME
        assert (
            points["2026-11-29T10:01"]["first_received_at"]
            == "2026-11-29T10:00:30+00:00"
        )
        # 停机期间（10:02–10:04）已过截止且从未实时上报 -> 缺报
        for m in ("2026-11-29T10:02", "2026-11-29T10:03", "2026-11-29T10:04"):
            assert points[m]["status"] == MISSING, m
        # 10:05 截止 10:07:00（旧宽限 60），10:09 查同样已缺报
        assert points["2026-11-29T10:05"]["status"] == MISSING


# ---------- 参数校验 ----------


def test_timeliness_and_grace_validation(env_app, monkeypatch):
    db = env_app["db"]
    client = env_app["client"]
    monkeypatch.setattr(db, "_clock", FakeClock(BASE))
    _bootstrap(db)

    # 未知网关
    r = client.get(
        "/api/v1/timeliness",
        params={
            "gateway": "gateway-x",
            "start_minute": "2026-11-29T10:00",
            "end_minute": "2026-11-29T10:01",
        },
    )
    assert r.status_code == 400

    # 区间倒挂
    r = client.get(
        "/api/v1/timeliness",
        params={
            "gateway": "gateway-a",
            "start_minute": "2026-11-29T10:05",
            "end_minute": "2026-11-29T10:00",
        },
    )
    assert r.status_code == 400

    # 时间格式错误
    r = client.get(
        "/api/v1/timeliness",
        params={
            "gateway": "gateway-a",
            "start_minute": "2026-11-29 10:00",
            "end_minute": "2026-11-29T10:01",
        },
    )
    assert r.status_code == 422

    # 宽限负数 / 非整数
    assert client.post("/api/v1/grace", json={"grace_seconds": -1}).status_code == 422
    assert (
        client.post("/api/v1/grace", json={"grace_seconds": "30s"}).status_code == 422
    )

    # 正常调整返回 200
    assert client.post("/api/v1/grace", json={"grace_seconds": 0}).status_code == 200
