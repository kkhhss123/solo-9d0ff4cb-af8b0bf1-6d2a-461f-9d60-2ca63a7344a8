"""运行期配置，全部来自环境变量，带默认值。"""
from __future__ import annotations

import os
from dataclasses import dataclass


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


settings = Settings()
