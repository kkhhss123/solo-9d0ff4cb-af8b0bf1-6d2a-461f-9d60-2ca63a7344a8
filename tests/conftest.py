"""测试夹具：隔离的临时数据库与归档目录，使用 FastAPI TestClient。"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def env_app(tmp_path, monkeypatch):
    """每个测试一套独立的 DB / 归档目录，并重新加载 app 模块。"""
    db_path = tmp_path / "db" / "gateway.db"
    archive = tmp_path / "archive"
    db_path.parent.mkdir()
    archive.mkdir()
    monkeypatch.setenv("GATEWAY_DB_PATH", str(db_path))
    monkeypatch.setenv("GATEWAY_ARCHIVE_ROOT", str(archive))
    monkeypatch.setenv("GATEWAY_NAMES", "gateway-a,gateway-b")

    # 清掉已导入的 app 包，使配置与连接重新初始化
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]

    from app import config
    importlib.reload(config)
    from app import db
    importlib.reload(db)
    from app import backfill
    importlib.reload(backfill)
    from app import main
    importlib.reload(main)

    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        yield {
            "client": client,
            "db": db,
            "backfill": backfill,
            "archive": archive,
            "config": config,
        }


LOG_LINE = (
    '10.0.0.{ip} - - [29/Nov/2026:10:{mm}:{ss} +0000] '
    '"GET /v1/x HTTP/1.1" {status} 128 "-" "curl/8.4.0"\n'
)


def write_archive(archive: Path, gateway: str, minute: str,
                  statuses: list[int] | None) -> Path:
    """写某网关某分钟归档；statuses=None 表示不创建文件（缺档），[] 表示空文件。"""
    date_part, time_part = minute.split("T")
    folder = archive / gateway / date_part
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"access-{date_part}T{time_part.replace(':', '-')}.log"
    if statuses is None:
        return path  # 不创建
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(LOG_LINE.format(ip=i + 1, mm=time_part[3:],
                                     ss=f"{i:02d}", status=status) for i, status in enumerate(statuses))
    return path
