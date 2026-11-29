"""上报时效判定的纯函数工具（UTC、分钟粒度，无副作用，便于单测）。

口径（与需求逐条对应）：

* 截止时间 = 分钟结束（下一分钟起点）+ 宽限秒数；
* 首次启用（首次启动）只从下一整分钟开始判定，更早的分钟标为无记录；
* 宽限调整从下一整分钟生效，旧分钟沿用调整前的约定；
* 只认成功入库的实时汇总：同分钟重报只累加计数，首次收到时间不变；
* 归档回填不参与时效：已过截止仍未实时上报的分钟继续显示缺报。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

MINUTE_FMT = "%Y-%m-%dT%H:%M"
# 对外展示/落库统一用带时区偏移的 ISO 字符串（UTC）。
# 用 isoformat/fromisoformat 而非 strftime("%z")：后者在部分平台输出
# 不带冒号的 +0000，isoformat 稳定输出带冒号的 +00:00。

# 时效状态（中文口径见 main.py 接口描述）
NO_RECORD = "no_record"  # 无记录：启用判定之前的分钟
PENDING = "pending"  # 待报：还没到截止时间
ON_TIME = "on_time"  # 按时：截止时间（含）前收到实时汇总
LATE = "late"  # 迟报：截止时间之后才收到
MISSING = "missing"  # 缺报：已过截止仍未收到实时汇总

STATUS_LABELS = {
    NO_RECORD: "无记录",
    PENDING: "待报",
    ON_TIME: "按时",
    LATE: "迟报",
    MISSING: "缺报",
}


def utcnow() -> datetime:
    """当前 UTC 时间（带 tzinfo）。"""
    return datetime.now(UTC)


def floor_minute(dt: datetime) -> datetime:
    """向下取整到整分钟（秒、微秒清零），保留 UTC 时区。"""
    return dt.replace(second=0, microsecond=0)


def next_minute(dt: datetime) -> datetime:
    """dt 之后的下一整分钟。"""
    return floor_minute(dt) + timedelta(minutes=1)


def parse_minute(text: str) -> datetime:
    """yyyy-mm-ddTHH:MM -> UTC aware datetime。"""
    return datetime.strptime(text, MINUTE_FMT).replace(tzinfo=UTC)


def format_minute(dt: datetime) -> str:
    return dt.strftime(MINUTE_FMT)


def format_stamp(dt: datetime) -> str:
    """带 +00:00 偏移的 ISO 时间串。"""
    return dt.isoformat()


def parse_stamp(text: str) -> datetime:
    """解析 format_stamp 的产物，得到 UTC aware datetime。"""
    return datetime.fromisoformat(text)


def iter_minutes(start_minute: str, end_minute: str):
    """闭区间按分钟迭代，产出 yyyy-mm-ddTHH:MM 字符串。"""
    start = parse_minute(start_minute)
    end = parse_minute(end_minute)
    if end < start:
        raise ValueError("end_minute 不能早于 start_minute")
    cur = start
    while cur <= end:
        yield format_minute(cur)
        cur += timedelta(minutes=1)


def deadline_for(minute: datetime, grace_seconds: int) -> datetime:
    """截止时间 = 分钟结束（= 下一分钟起点）+ 宽限秒数。"""
    return minute + timedelta(minutes=1, seconds=grace_seconds)


def grace_for_minute(minute: datetime, grace_rows: list[tuple[str, int]]) -> int:
    """按生效分钟取该分钟适用的宽限秒数。

    grace_rows: [(effective_from_minute 文本, grace_seconds), ...]，
    可为乱序；取 effective_from <= minute 的最新一条（即最大生效分钟）。
    分钟字符串固定宽度，字典序与时间序一致。
    """
    minute_text = format_minute(minute)
    chosen: int | None = None
    chosen_from: str | None = None
    for effective_from, grace in grace_rows:
        if effective_from <= minute_text and (
            chosen_from is None or effective_from > chosen_from
        ):
            chosen_from = effective_from
            chosen = grace
    if chosen is None:  # 理论上不会发生：启用时已写入基线宽限
        raise ValueError(f"分钟 {minute_text} 没有适用的宽限配置")
    return chosen


def classify(
    minute: datetime,
    grace_seconds: int,
    first_received: datetime | None,
    now: datetime,
) -> str:
    """单网关单分钟时效状态判定。

    调用方需先处理“启用判定之前的分钟”（no_record）；本函数只处理
    monitoring_since 之后的分钟。
    """
    if first_received is not None:
        deadline = deadline_for(minute, grace_seconds)
        # 截止时间（含）之前收到算按时，之后算迟报
        return ON_TIME if first_received <= deadline else LATE
    # 尚未收到实时汇总：截止时间未到 -> 待报，已过 -> 缺报
    deadline = deadline_for(minute, grace_seconds)
    return PENDING if now < deadline else MISSING
