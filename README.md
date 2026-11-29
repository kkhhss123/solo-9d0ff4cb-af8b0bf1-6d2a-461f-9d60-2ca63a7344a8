# 网关监控分钟汇总、归档回填与上报时效

监控汇总停跑后，值班员可用两台网关各自封存的访问日志，按分钟补齐监控曲线。
服务基于 **FastAPI + SQLite**，既接收实时分钟汇总，也支持按指定时段回填
缺失分钟的请求总数与 5xx 数；并按网关提供**每分钟上报时效**（待报/按时/
迟报/缺报/无记录），可查哪台网关曾迟报、哪些分钟至今没报。

## 目录结构

```
.
├── app/
│   ├── config.py        # 环境变量配置（DB 路径、归档根目录、网关名、默认宽限）
│   ├── db.py            # SQLite 访问层（WAL、实时 upsert、回填、时效、宽限版本）
│   ├── log_parser.py    # 每分钟归档日志解析（空文件算零、支持 .gz）
│   ├── backfill.py      # 后台回填线程
│   ├── timeliness.py    # 上报时效纯函数（截止时间、状态判定、宽限选取）
│   ├── schemas.py       # Pydantic 请求/响应模型
│   └── main.py          # FastAPI 路由，交互文档 /docs
├── scripts/
│   └── gen_sample_logs.py  # 生成本地样例归档（含空文件、缺档场景）
├── tests/               # pytest 自测（25 项）
├── data/
│   ├── archive/         # 归档根目录：网关/日期/access-<分钟>.log
│   └── db/              # SQLite 持久化目录
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

## 归档约定

* 每台网关一个子目录（默认 `gateway-a`、`gateway-b`，由 `GATEWAY_NAMES` 配置）。
* 每分钟一个封存文件：
  `data/archive/<网关>/<yyyy-mm-dd>/access-<yyyy-mm-dd>T<HH-MM>.log`
  （同名 `.log.gz` 也可识别）。
* 日志为 nginx combined 风格，每个非空行算 1 个请求；行内含 500–599
  状态码即计入 5xx。**空文件按 0 请求、0 个 5xx 处理。**
* **缺任一台网关的该分钟归档，整分钟留白**，不写入任何汇总，只在
  `gap_event` / 接口响应的 `gaps`、`missing_gateways` 中指出缺哪台及原因。

## 快速开始（Docker Compose）

```bash
# 1. 生成样例归档（可选）
python3 scripts/gen_sample_logs.py

# 2. 启动
docker compose up -d --build

# 3. 打开交互文档
#    http://localhost:8000/docs
```

compose 把 `./data/archive` 只读挂到容器 `/data/archive`，
`./data/db` 挂为可写以持久化 SQLite。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/realtime` | 写入一台网关一分钟的实时汇总（同时登记时效台账） |
| POST | `/api/v1/backfill` | 发起闭区间回填（后台线程，202 + 作业 id） |
| GET  | `/api/v1/backfill/{id}` | 查询回填作业状态与缺档明细 |
| GET  | `/api/v1/summary` | 按分钟查询曲线（每网关明细 + 两台合计） |
| POST | `/api/v1/grace` | 调整上报宽限秒数（下一整分钟生效） |
| GET  | `/api/v1/grace` | 查询当前宽限、下一档与全部宽限版本 |
| GET  | `/api/v1/timeliness` | 按网关 + UTC 分钟区间查每分钟上报时效 |
| GET  | `/healthz` | 健康检查 |

分钟时间戳统一为 `yyyy-mm-ddTHH:MM`（UTC）。

### 上报时效（timeliness）

`GET /api/v1/timeliness?gateway=gateway-a&start_minute=...&end_minute=...`
对区间内**每个分钟、每个网关**返回一行：

| 字段 | 含义 |
| --- | --- |
| `deadline` | 上报截止时间 = 分钟结束 + 该分钟适用宽限（UTC，带偏移） |
| `first_received_at` | 服务端**首次**成功收到实时汇总的时间；未收到为 `null` |
| `report_count` | 该分钟实时汇总累计次数（重报只加计数） |
| `status` / `status_label` | `pending` 待报 / `on_time` 按时 / `late` 迟报 / `missing` 缺报 / `no_record` 无记录 |
| `grace_seconds` | 该分钟实际适用的宽限秒数 |

判定口径：

* **截止时间** = 分钟结束（下一分钟起点）+ 宽限秒数；截止时刻（含）前
  收到算按时，之后算迟报。
* **宽限调整从下一整分钟生效**：宽限按版本保存（`grace_setting`，
  `effective_from_minute`），每个历史分钟永远沿用它当时适用的那档，
  事后改宽限不会翻案旧分钟的截止时间与迟报结论。
* **只认成功入库的实时汇总**：首次收到时间落 `realtime_report`，同分钟
  重报只累加 `report_count`、首次时间不变；归档回填**不写**该表，所以
  曲线补齐后，已过截止仍未实时上报的分钟继续显示**缺报**。
* **首次启用从下一整分钟开始判定**：服务第一次启动时把下一整分钟记为
  `monitoring_since_minute`，更早的分钟一律标 `no_record`（无记录）。
* **重启可追溯停机缺报**：状态在查询时按当前时间实时计算，起点、宽限
  版本、首次收到时间都持久化在 SQLite；重启后停机期间已过截止且未上报
  的分钟照样显示缺报。

### 在 /docs 的典型操作顺序

1. `GET /api/v1/grace` 看判定起点 `monitoring_since_minute` 与当前宽限；
2. `POST /api/v1/grace`，body `{"grace_seconds": 30}` 调宽限，看
   `next_effective` 的下一整分钟生效时间；
3. `POST /api/v1/realtime` 提交若干分钟实时汇总（含一次重报）；
4. `GET /api/v1/timeliness?gateway=gateway-a&start_minute=...&end_minute=...`
   看待报/按时/迟报/缺报与每分钟截止时间、首次收到时间；
5. `POST /api/v1/backfill` 补齐曲线，再查 timeliness 确认缺报状态不变；
6. （可选）`GET /api/v1/summary` 对照监控曲线。

## 关键语义（与需求逐条对应）

1. **实时与回填并存**：回填在后台线程扫描归档，SQLite 开启 WAL，
   扫描期间实时接口照常写入、查询不被阻塞。
2. **实时值优先**：`(minute, gateway)` 唯一约束。实时写入用 upsert，
   即使该分钟已被回填补齐，后到的实时值也会覆盖并把 `source` 置为
   `realtime`；回填写入用 `INSERT OR IGNORE`，永不覆盖已有值（含实时值）。
3. **重跑只补空缺**：回填逐分钟先查是否已有任一网关数据，有则整体跳过，
   作业计数体现在 `skipped_minutes`。
4. **空日志算零**：解析器对空文件返回 `(0, 0)`。
5. **缺档留白并指出缺哪台**：任一网关归档缺失则整分钟不写汇总，
   登记 `gap_event`，查询响应中 `complete=false`、`missing_gateways`
   列出缺档网关、合计字段为 `null`。
6. **同一时刻只允许一个回填作业**：已有 running 作业时返回 409。
7. **上报时效五态**：待报（截止前未收）、按时（截止含之前收）、迟报
   （截止后收）、缺报（过截止仍未收）、无记录（启用判定起点之前）。
8. **宽限版本化、下一整分钟生效**：每次调整新增/更新一档
   `effective_from_minute = 下一整分钟` 的配置；分钟按 `effective_from
   <= 该分钟` 的最新一档取宽限，旧分钟口径不变。
9. **回填与时效解耦**：回填只写 `minute_summary`，不写
   `realtime_report`，因此回填永不改变时效状态。
10. **重启持久化**：判定起点、宽限版本、首次收到时间均落 SQLite，
    状态查询时现算，重启后停机期间的缺报仍可查。

## 本地开发（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 若 ensurepip 不可用
# 按环境引导 pip 后：
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/gen_sample_logs.py
GATEWAY_DB_PATH=$PWD/data/db/gateway.db \
GATEWAY_ARCHIVE_ROOT=$PWD/data/archive \
GATEWAY_NAMES=gateway-a,gateway-b \
GATEWAY_GRACE_SECONDS=60 \
.venv/bin/python -m uvicorn app.main:app --reload --port 8000
```

`GATEWAY_GRACE_SECONDS` 为首次启用的基线宽限秒数（默认 60），之后以
`POST /api/v1/grace` 的调整为准。

## 自测

```bash
.venv/bin/python -m pytest tests/ -v
```

覆盖：解析器（空文件/5xx/gz/缺档）、实时插入与覆盖、参数校验、
回填补齐、缺档留白、重跑跳过、实时先到/后到两种优先级、
回填进行中的交错实时写入、并发作业 409、作业 404，以及上报时效
（截止时间纯函数、首次启用无记录、按时/迟报/缺报/待报、重报只加计数、
宽限下一整分钟切换且旧分钟不翻案、回填不影响时效、重启持久化、参数校验）。

## 实测结果（本环境，2026-11-29）

> 本沙箱无 Docker 守护进程，`docker compose` 仅做了 YAML/字段校验，
> 实际运行用与容器完全相同的环境变量在本地 uvicorn（真实 HTTP）验证。

### 自动化：25 项 pytest 全部通过，ruff 无告警、格式无差异

```
25 passed in 2.5s
All checks passed!
12 files already formatted
```

### HTTP 端到端（隔离运行库，真实 uvicorn + urllib，脚本见 .bootstrap/）

1. **首次启用**：启动即把下一整分钟记为判定起点，基线宽限
   `GATEWAY_GRACE_SECONDS=60`；起点之前的分钟查 timeliness 为
   `no_record`（deadline/grace 均为 null）。
2. **按时 + 重报**：某分钟连续 POST 三次实时汇总，`report_count=1→3`、
   `action=inserted→overwritten`，但 `first_received_at` 始终是第一次的
   时间；该分钟状态 `on_time`，截止时间 = 分钟结束 + 适用宽限。
3. **宽限切换**：`POST /grace {"grace_seconds":10}` 返回
   `next_effective.effective_from_minute` = 下一整分钟；旧分钟仍按原宽限
   计算截止时间，新分钟起用新宽限（pytest 中确定性验证旧分钟不翻案）。
4. **迟报**：等到某分钟截止时间之后再 POST，timeliness 状态为 `late`，
   实测 `deadline=...:10`、`first_received_at=...:11`。
5. **缺报**：全程不提交的分钟，过截止后状态由 `pending` 变 `missing`，
   `first_received_at=null, report_count=0`。
6. **回填不翻案**：对缺报分钟发起 backfill（受理 202），曲线可被补齐，
   但 timeliness 仍为 `missing`——回填不写实时台账。
7. **重启持久化**：杀掉进程并用同一 SQLite 重新启动后，判定起点不变、
   宽限历史（60/10 多档）恢复、按时记录的首次收到时间保留，停机期间
   已过截止的分钟仍可查出 `missing`（只读专项脚本全部 PASS）。
8. **边界**：分钟格式错误 → 422；区间倒挂 → 400；未知网关 → 400；
   宽限负数/非整数 → 422；`/docs`、`/openapi.json`、`/healthz` 均 200，
   OpenAPI 含 `GET/POST /grace` 与 `GET /timeliness`。

## 未完成事项 / 已知限制

* 本环境无 Docker，未实际执行 `docker compose up`；Dockerfile/compose
  已通过配置静态校验，逻辑与本地运行路径一致，需在有 Docker 的环境复验。
* 时效按服务端 UTC 墙钟判定，依赖机器时钟准确；未做时钟回拨的特殊保护
  （回拨可能让已变缺报的分钟短暂回到待报，时钟恢复后自动纠正）。
* 回填在单进程后台线程内执行、SQLite 单文件；多实例水平部署时
  “同一时刻一个作业”的 409 约束只在单进程内生效，跨进程需改用
  数据库行锁/作业租约。
* 日志解析按 nginx combined 风格、以“非空行=1 请求”为口径；若生产
  日志格式不同，需要在 `app/log_parser.py` 增补对应解析器。
* 归档路径规则固定为 `<网关>/<日期>/access-<日期>T<时分>.log`；
  其他封存命名需要调整 `archive_path()`。

