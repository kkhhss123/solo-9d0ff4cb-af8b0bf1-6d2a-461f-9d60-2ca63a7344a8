"""网关访问日志解析。

日志按“每分钟一个文件”封存，文件名形如
``access-2026-11-29T10-03.log``（同目录下允许带 ``.gz`` 压缩版本）。

样例采用常见的 nginx combined 格式：

    10.0.0.1 - - [29/Nov/2026:10:03:12 +0000] "GET /v1/x HTTP/1.1" 200 512 ...

统计口径：
* 每个非空行算 1 个请求（空文件 => 请求数 0、5xx 0）；
* 行末/引号后的 3 位状态码中，500-599 计入 5xx；
* 无法解析出状态码的行仍计入请求总数，只是不计 5xx。
"""

from __future__ import annotations

import gzip
import re
from pathlib import Path

# 抓取独立的 3 位 5xx 状态码（前后不能还有数字）
_STATUS_RE = re.compile(r"(?<!\d)(5\d{2})(?!\d)")


def archive_path(root: str | Path, gateway: str, minute: str) -> Path:
    """分钟 -> 归档文件路径（目录 网关/日期/，文件名含分钟）。"""
    date_part, time_part = minute.split("T")
    stamp = f"{date_part}T{time_part.replace(':', '-')}"
    base = Path(root) / gateway / date_part
    return base / f"access-{stamp}.log"


def resolve_archive(root: str | Path, gateway: str, minute: str) -> Path | None:
    """找到该分钟的归档文件（支持 .log / .log.gz），找不到返回 None。"""
    plain = archive_path(root, gateway, minute)
    if plain.is_file():
        return plain
    gz = plain.with_name(plain.name + ".gz")
    if gz.is_file():
        return gz
    return None


def _open_lines(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


def parse_archive(path: Path) -> tuple[int, int]:
    """解析单个归档文件，返回 (请求总数, 5xx 数)。空文件 => (0, 0)。"""
    total = 0
    five_xx = 0
    with _open_lines(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            total += 1
            # 只要该行含独立的 5xx 状态码即计入；畸形行无状态码则不计 5xx
            if _STATUS_RE.search(line):
                five_xx += 1
    return total, five_xx
