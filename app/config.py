"""运行期配置，全部来自环境变量，带默认值。"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return int(raw)


@dataclass(frozen=True)
class Settings:
    # SQLite 数据库文件路径
    db_path: str = os.getenv("GATEWAY_DB_PATH", "/data/db/gateway.db")
    # 归档访问日志根目录，其下每个网关一个子目录
    archive_root: str = os.getenv("GATEWAY_ARCHIVE_ROOT", "/data/archive")
    # 参与汇总的两台网关，名称即归档根目录下的子目录名
    gateways: tuple[str, ...] = tuple(
        os.getenv("GATEWAY_NAMES", "gateway-a,gateway-b").split(",")
    )
    # 上报宽限默认秒数：截止时间 = 分钟结束 + 宽限；可由 /api/v1/grace 调整
    default_grace_seconds: int = _int_env("GATEWAY_GRACE_SECONDS", 60)


settings = Settings()
