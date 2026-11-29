"""生成两台网关的本地样例访问日志（每分钟一个封存文件）。

目录布局：
  data/archive/gateway-a/2026-11-29/access-2026-11-29T10-00.log
  data/archive/gateway-b/2026-11-29/access-2026-11-29T10-00.log

覆盖场景：
  10:00  两台均有日志（含 5xx）
  10:01  gateway-a 空文件（算零），gateway-b 有日志
  10:02  两台均有日志
  10:03  gateway-b 缺档（留白并指出缺哪台）
  10:04  两台均有日志
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE = ROOT / "data" / "archive"
DAY = "2026-11-29"


def line(minute: int, second: int, status: int, path: str) -> str:
    return (
        f'10.0.0.{second % 250 + 1} - - [{DAY[8:10]}/Nov/2026:10:{minute:02d}:{second:02d} +0000] '
        f'"GET {path} HTTP/1.1" {status} {128 + second} "-" '
        f'"curl/8.4.0"\n'
    )


def write_log(gateway: str, minute: int, rows: list[tuple[int, int, str]]) -> None:
    folder = ARCHIVE / gateway / DAY
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"access-{DAY}T10-{minute:02d}.log"
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(line(minute, second, status, req_path) for second, status, req_path in rows)
    print(f"wrote {path.relative_to(ROOT)} ({len(rows)} lines)")


def write_empty(gateway: str, minute: int) -> None:
    folder = ARCHIVE / gateway / DAY
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"access-{DAY}T10-{minute:02d}.log"
    path.write_text("", encoding="utf-8")
    print(f"wrote {path.relative_to(ROOT)} (empty)")


def main() -> None:
    # 10:00：a 有 4 条（1 个 5xx），b 有 3 条（0 个 5xx）
    write_log("gateway-a", 0, [
        (1, 200, "/v1/users"), (15, 200, "/v1/orders"),
        (33, 500, "/v1/pay"), (50, 204, "/v1/health"),
    ])
    write_log("gateway-b", 0, [
        (4, 200, "/v1/users"), (22, 301, "/old"), (47, 404, "/missing"),
    ])

    # 10:01：a 空文件算零，b 有 2 条（1 个 502）
    write_empty("gateway-a", 1)
    write_log("gateway-b", 1, [
        (9, 200, "/v1/users"), (40, 502, "/v1/upstream"),
    ])

    # 10:02：两台都有，a 5 条（2 个 5xx），b 6 条（1 个 503）
    write_log("gateway-a", 2, [
        (2, 200, "/a"), (11, 503, "/a"), (20, 200, "/a"),
        (38, 500, "/a"), (55, 200, "/a"),
    ])
    write_log("gateway-b", 2, [
        (3, 200, "/b"), (12, 200, "/b"), (25, 200, "/b"),
        (33, 503, "/b"), (44, 200, "/b"), (58, 429, "/b"),
    ])

    # 10:03：gateway-b 故意缺档；gateway-a 正常 2 条
    write_log("gateway-a", 3, [
        (7, 200, "/v1/x"), (29, 200, "/v1/y"),
    ])
    missing = ARCHIVE / "gateway-b" / DAY / f"access-{DAY}T10-03.log"
    print(f"MISSING (by design): {missing.relative_to(ROOT)}")

    # 10:04：两台都有，各 3 条，无 5xx
    write_log("gateway-a", 4, [
        (5, 200, "/p"), (18, 200, "/p"), (41, 304, "/p"),
    ])
    write_log("gateway-b", 4, [
        (6, 200, "/q"), (19, 200, "/q"), (42, 304, "/q"),
    ])


if __name__ == "__main__":
    main()
