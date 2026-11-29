"""日志解析器单元测试：空文件算零、5xx 统计、缺档识别、gz 支持。"""

from __future__ import annotations

import gzip

from conftest import write_archive

from app.log_parser import parse_archive, resolve_archive


def test_empty_file_counts_zero(env_app):
    archive = env_app["archive"]
    path = write_archive(archive, "gateway-a", "2026-11-29T10:00", [])
    assert parse_archive(path) == (0, 0)


def test_counts_total_and_5xx(env_app):
    archive = env_app["archive"]
    path = write_archive(
        archive,
        "gateway-a",
        "2026-11-29T10:00",
        [200, 201, 500, 502, 503, 404, 301],
    )
    total, five = parse_archive(path)
    assert total == 7
    assert five == 3


def test_missing_archive_resolves_none(env_app):
    archive = env_app["archive"]
    write_archive(archive, "gateway-a", "2026-11-29T10:00", [200])
    assert resolve_archive(archive, "gateway-a", "2026-11-29T10:00") is not None
    assert resolve_archive(archive, "gateway-b", "2026-11-29T10:00") is None


def test_gzip_archive(env_app, tmp_path):
    gz_path = tmp_path / "access-2026-11-29T10-00.log.gz"
    line = (
        "10.0.0.1 - - [29/Nov/2026:10:00:01 +0000] "
        '"GET /v1/x HTTP/1.1" 500 128 "-" "curl/8.4.0"\n'
    )
    with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
        fh.write(line)
    assert parse_archive(gz_path) == (1, 1)
