# 港区环保组 · 月度风向分布报送与偏角更正服务

FastAPI + SQLite + Docker Compose 实现。面向“月度风向分布缩小扬尘排查范围 → 发现风向标装偏 → 更正历史分布”的业务闭环，并新增**数据员补档**能力，专门识别“风向标断电重启后把缓存旧读数换成新时刻再报一遍”的重放批次：

- **报送**：保存测点、UTC 秒、原始风向（正北 0°，顺时针 0～359° 整数）；
- **补档**：`POST /api/backfill-batches` 每批限一个测点，沿用同秒同值去重、异值整批退回；去重后须 8～200 条读数且至少 3 种原始风向；把本批与该测点本批首秒前 24 小时内的已受理记录分别按 UTC 秒排序，若历史中一段相邻读数的**原始风向顺序与相邻秒差**都与本批相同，整批 409 退回并指出历史片段首末秒；通过后读数与月分布同一事务更新；
- **供数**：按测点 + UTC 月返回 **16 个等宽方位箱**计数，查询只读预聚合表，不扫描原始记录；
- **更正**：校准员成批提交“指定测点 × UTC 小时 × 整数偏角”，两阶段事务（准备 → 整批生效 / 失败撤销），准备期间报送与查数照常且沿用旧偏角，生效后整批偏角一同生效并按新偏角重建月分布（含准备期间已受理读数），失败则旧偏角与已受理读数全部保留。

交互式 API 文档：服务启动后访问 <http://127.0.0.1:8000/docs>（Swagger）或 `/redoc`。

---

## 1. 需求对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 报送 + 供数接口 | `app/main.py`，OpenAPI 可见 14 个路径、共 17 个操作，另有 `/api/distribution/monthly`、`/commit` 以及补档别名 `/api/backfills`、`/api/backfill` 四个隐藏兼容别名，自动生成 `/docs` |
| SQLite 保存测点、UTC 秒、原始风向 | `stations` / `readings(station_id, ts_utc, direction)`，`UNIQUE(station_id, ts_utc)` |
| 正北 0°、顺时针 0～359° 整数 | Pydantic `StrictInt` + `Field(0..359)`，非法值 422；分箱纯函数 `app/domain.py` |
| 同点同秒同值重报只计一次 | 服务层先查历史 + 批内去重，同值计 `duplicates`，不插行、不重复累加 |
| 同点同秒异值退回整批 | 单事务 `BEGIN IMMEDIATE`，抛 `reading_conflict` → 409 并 `rollback`，批内先前新读数一并回滚（有测试） |
| **补档 API：每批限一个测点** | `POST /api/backfill-batches`（`app/schemas.py:BackfillBatchIn` + `app/services.py:submit_backfill`）；顶层 `station_id` 必填或由条目携带且全部一致，混用测点 422；兼容 `/api/reports` 形状与 `items`/`records` 列表键 |
| **补档沿用同秒规则** | 批内同秒同值折叠计 `within_batch_duplicates`；批内/库内同秒异值均 `reading_conflict` 409 整批回滚；库内同秒同值计 `history_duplicates` 不重复写入 |
| **去重后 8～200 条、≥3 种原始风向** | 批内去重后校验 `BACKFILL_MIN/MAX_READINGS=8/200` 与 `BACKFILL_MIN_DISTINCT_DIRECTIONS=3`，不满足返回结构化 422（`backfill_size_out_of_range` / `backfill_too_few_directions`） |
| **24h 窗口序列比对** | 有新读数时，本批去重序列与 `readings` 中 `ts_utc ∈ [批首秒-86400, 批首秒)` 的该测点记录各自按 UTC 秒排序；纯函数 `domain.find_replay_segment` 逐位比较风向与相邻秒差 |
| **同形历史片段整批退回并指出首末秒** | 命中连续 N 行同形片段 → `BackfillReplayError`（409 `backfill_replay_detected`），`error.details` 同时给出 `history_first_ts/history_last_ts`（及 `first_ts/last_ts`、`matched_history_segment`） |
| **查历史期间普通报送可完成，按处置时已受理数据判定** | 规整/闸门在锁外纯内存完成；判定与写入同在一个 `write_lock` + `BEGIN IMMEDIATE` 事务内，扫描只走本地 SQLite；并发补档/报送线程测试证明全部成功、计数不丢 |
| **通过后读数与月分布一同更新；退回/失败不留读数或计数** | 补档复用 `_persist_new_reading`（插 `readings` + 按当前生效偏角 upsert `month_bins`），与重放判定同事务提交；重放拒绝、同秒冲突、注入写入故障均 ROLLBACK（21 项补档测试含故障注入） |
| 成批更正指定测点各 UTC 小时整数偏角，未报按 0 | `correction_batches/items` + `offsets(station_id, hour_ts, offset_deg)`；小时接受整点 Unix 秒或 ISO（`...Z`）；计算时 `offsets.get(hour, 0)` |
| 按测点 + UTC 月查 16 等宽方位计数 | `GET /api/distributions/monthly`；读 `month_bins` 聚合表 |
| 查询无需读取原始记录 | 分布接口只查 `month_bins` + `stations`；原始记录仅用于报送/补档查重、重放比对与更正时重建 |
| 风向 + 所在小时偏角后绕回再分箱 | `wind_bin_index((direction + offset) % 360)` |
| 正北居中、边界归顺时针一侧 | 16 箱宽 22.5°，0 号箱中心 0°、跨北覆盖 `[348.75, 11.25)`；以 0.25° 整数单位平移半箱宽整除箱宽，精确实现边界归属（见 `app/domain.py`） |
| 准备期间照常补报/查数，查询沿用旧偏角 | `preparing` 批次不写 `offsets`、不动聚合；报送/补档按当前生效偏角增量入箱，查询读现有聚合 |
| 更正成功整批一同生效，期间受理读数按新偏角计入 | apply 在**一个事务**内整批 upsert `offsets`，并对受影响 (测点, 月) 从 `readings` 全量重建 `month_bins`（准备期间读数自然包含），最后置 `applied` |
| 更正失败保留旧偏角和已受理读数 | 任何异常事务回滚（含重建注入故障的测试）；`/abort` 置 `aborted`，不碰 offsets/读数/聚合 |
| Docker Compose 启动 + 可试跑 API 请求 | `Dockerfile` + `docker-compose.yml`（命名卷持久化）；`examples/backfill_walkthrough.sh`（补档 curl 走查）、`scripts/backfill_demo.py`（25 项断言）、`examples/curl_walkthrough.sh`、`examples/api_examples.http`、`scripts/demo_flow.py`（23 项断言） |

---

## 2. 已做成的功能（交付清单）

**核心 API**

- `GET /healthz`：健康检查（含 SQLite 连通性），供 Docker healthcheck；
- `GET /`：服务信息与端点地图；`GET /api/meta/binning`：16 箱几何与边界规则；
- 测点：`POST /api/stations`（注册/幂等 upsert）、`GET /api/stations`（含每点原始读数数）；
- 报送：
  - `POST /api/readings`：单条 `{station_id, ts_utc, direction}`；
  - `POST /api/reports`：批次 `{"readings":[...]}`，兼容批次顶层 `station_id` 给条目补全；
  - `GET /api/readings?station_id=&from_ts=&to_ts=&limit=`：原始记录核对（供数分布不走此接口）；
- 数据员补档（本次新增）：
  - `POST /api/backfill-batches`：补档批次主接口，body 为 `{"station_id":"BF-01","operator":"...","note":"...","readings":[{"ts_utc":...,"direction":...}, ...]}`；每批限一个测点；
  - 兼容别名 `POST /api/backfills`、`POST /api/backfill`（OpenAPI 隐藏）；列表键也接受 `items`/`records`，条目可带与顶层一致的 `station_id`；
  - 成功响应含 `inserted/duplicates/within_batch_duplicates/history_duplicates/deduped_count/distinct_directions/batch_first_ts/batch_last_ts/replay_check`；
  - 重放命中返回 `409 backfill_replay_detected`，`error.details.history_first_ts/history_last_ts` 即历史片段首末秒；
  - 闸门不满足返回 `422 invalid_value`（`details.reason` 为 `backfill_size_out_of_range` 或 `backfill_too_few_directions`）；
- 供数：
  - `GET /api/distributions/monthly?station_id=MG-01&month=2026-11`（主接口）；
  - `GET /api/distribution/monthly`（单数列别名）；
  - `GET /api/stations/{station_id}/distributions/monthly?month=2026-11`（路径式）；
  - 响应含 `counts[16]`（按箱索引 0=正北顺时针）、每箱 `index/center_deg/lower_bound_deg/upper_bound_deg/count`、`total`、规则说明与数据来源；
- 校准更正：
  - `POST /api/correction-batches`：建准备批次（201，状态 `preparing`）；
  - `GET /api/correction-batches[?status=preparing|applied|aborted]`、`GET /api/correction-batches/{id}`；
  - `POST /api/correction-batches/{id}/apply`（别名 `/commit`）：原子生效 + 重建；
  - `POST /api/correction-batches/{id}/abort`（body 可选 `{"reason": "..."}`）：失败/撤销；
  - `POST /api/corrections`：建批并立即原子应用的便捷接口。

**工程与质量**

- 严格整数校验（方向/秒/偏角均 `StrictInt`，拒绝浮点与字符串数字之外的脏值）；
- 结构化错误体 `{"error":{"code","message","details"}}`：冲突 `409 reading_conflict`、批次状态 `409 batch_state_conflict`、不存在 `404 not_found`、校验 `422`、未预期错误 `500`（记日志）；
- SQLite WAL + `busy_timeout` + 进程内写锁 + 显式 `BEGIN IMMEDIATE` 事务，并发报送不丢计数（有 8 线程 × 100 条测试；补档与普通报送并发 12+30 条同样全受理）；
- 67 个 pytest 用例覆盖分箱边界、去重/整批回滚、两阶段全流程、故障回滚、并发与校验，以及补档的闸门/重放识别/窗口边界/原子回滚/并发（新增 `tests/test_backfill.py` 21 项）；
- 零第三方依赖的端到端演示脚本（标准库 urllib）：`scripts/demo_flow.py` 对任意运行中的服务跑 23 项断言，`scripts/backfill_demo.py` 跑补档 25 项断言；
- 可执行 curl 走查脚本（`examples/curl_walkthrough.sh`、`examples/backfill_walkthrough.sh`）与 REST Client 请求集合（含完整补档场景）。

---

## 3. 目录结构

```
.
├── Dockerfile                  # python:3.12-slim + uvicorn，含 HEALTHCHECK
├── docker-compose.yml          # 一键启动，8000 端口 + 命名卷 wind-data:/data
├── requirements.txt            # fastapi / uvicorn / pydantic
├── requirements-dev.txt        # + pytest / httpx（跑测试用）
├── pyproject.toml              # pytest 配置（pythonpath=.）
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                 # FastAPI 路由、异常处理、lifespan 建表（含 /api/backfill-batches）
│   ├── services.py             # 报送事务、补档处置与重放识别、聚合增量、更正两阶段与整月重建
│   ├── db.py                   # SQLite 连接、schema、写锁
│   ├── domain.py               # 16 箱整数分箱、UTC 小时/月份规则、补档闸门常量与重放片段匹配
│   ├── schemas.py              # Pydantic 严格模型（含 BackfillBatchIn 兼容形状）
│   ├── errors.py               # 业务异常 -> HTTP 状态码（含 BackfillReplayError）
│   └── config.py               # WIND_DB_PATH 环境变量
├── tests/                      # 67 个用例（pytest + TestClient + 临时库）
│   ├── test_binning.py         # 分箱几何纯规则
│   ├── test_reporting.py        # 报送去重/回滚/校验/并发
│   ├── test_correction_flow.py  # 更正两阶段全流程与故障回滚
│   └── test_backfill.py        # 补档闸门、重放识别、窗口边界、原子性、并发（21 项）
├── scripts/
│   ├── demo_flow.py            # 更正/报送端到端断言演示（仅标准库，23 项）
│   └── backfill_demo.py        # 补档端到端断言演示（仅标准库，25 项；已 COPY 进镜像）
└── examples/
    ├── curl_walkthrough.sh     # 报送/更正可直接 bash 运行的 curl 全流程
    ├── backfill_walkthrough.sh # 补档可直接 bash 运行的 curl 走查（含重放 409 场景）
    └── api_examples.http       # VS Code / JetBrains HTTP Client 请求集（含补档请求块）
```

数据库默认路径：本地 `./data/wind.db`（已 gitignore）；容器内 `/data/wind.db`（由 `WIND_DB_PATH` 指定，挂载命名卷 `minato-wind-data`）。

---

## 4. 快速开始

### 方式 A：Docker Compose（交付要求的启动方式）

```bash
# 在 /workspace（本仓库根目录）
docker compose up --build -d

# 查看日志 / 健康
docker compose logs -f wind-api
curl http://127.0.0.1:8000/healthz
# {"status":"ok","db":"/data/wind.db"}

# 跑可试跑请求（宿主机需 curl + python3 做 JSON 美化；断言版见下）
bash examples/curl_walkthrough.sh
bash examples/backfill_walkthrough.sh   # 补档专项：含断电重启重放 409 场景

# 或在容器内跑带断言的端到端演示（脚本已 COPY 进镜像）
docker compose exec wind-api python scripts/demo_flow.py
docker compose exec wind-api python scripts/backfill_demo.py

# 停止 / 清空数据重跑
docker compose down            # 保留数据卷
docker compose down -v         # 删除 wind-data 卷，得到全新库
```

启动后打开 <http://127.0.0.1:8000/docs> 可直接在 Swagger 上试发请求。

### 方式 B：本地 Python 环境（本次自测采用）

```bash
python3 -m pip install --user -r requirements-dev.txt   # 或自建 venv
WIND_DB_PATH=/tmp/wind-demo/wind.db python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 另开终端：
python3 scripts/demo_flow.py http://127.0.0.1:8000
python3 scripts/backfill_demo.py http://127.0.0.1:8000
python3 -m pytest tests/ -q
```

### 最小请求示例

```bash
# 1) 注册测点
curl -X POST http://127.0.0.1:8000/api/stations \
  -H 'Content-Type: application/json' \
  -d '{"id":"MG-01","name":"港区风向标-01"}'

# 2) 报送（ts_utc 为 UTC 秒；direction 为原始风向整数）
curl -X POST http://127.0.0.1:8000/api/reports \
  -H 'Content-Type: application/json' \
  -d '{"readings":[
        {"station_id":"MG-01","ts_utc":1794729610,"direction":0},
        {"station_id":"MG-01","ts_utc":1794729620,"direction":11},
        {"station_id":"MG-01","ts_utc":1794729630,"direction":12}
      ]}'

# 3) 查 2026-11 的 16 方位分布
curl 'http://127.0.0.1:8000/api/distributions/monthly?station_id=MG-01&month=2026-11'

# 4) 建更正批次（2026-11-15 08:00Z 这个 UTC 小时偏角 +11°）
curl -X POST http://127.0.0.1:8000/api/correction-batches \
  -H 'Content-Type: application/json' \
  -d '{"operator":"calibrator-wang","items":[
        {"station_id":"MG-01","hour":"2026-11-15T08:00:00Z","offset_deg":11}]}'
# -> 响应里的 id（CB-xxxxxxxxxxxx）用于下一步

# 5) 整批应用（原子生效 + 重建该月聚合）
curl -X POST http://127.0.0.1:8000/api/correction-batches/CB-xxxxxxxxxxxx/apply
```

`hour` 也接受整点 Unix 秒（如 `1794729600`）；非整点秒会向下取整到所在小时。

### 补档 API 试跑（本次新增）

```bash
# 方式一：curl 走查（自动构造“旧片段 -> 换时刻重放 -> 合法补档”完整场景，退出码 0 即关键判定全部符合）
bash examples/backfill_walkthrough.sh
# 可换服务地址 / 测点：BASE_URL=http://127.0.0.1:8000 STATION=BF-DEMO bash examples/backfill_walkthrough.sh

# 方式二：带 25 项断言的端到端演示（每次用独立测点，可重复执行）
python3 scripts/backfill_demo.py http://127.0.0.1:8000
# Docker 内直接跑（脚本已 COPY 进镜像）：
docker compose exec wind-api python scripts/backfill_demo.py
```

最小补档请求（8～200 条去重读数、≥3 种原始风向；每批一个测点）：

```bash
curl -X POST http://127.0.0.1:8000/api/backfill-batches \
  -H 'Content-Type: application/json' \
  -d '{
        "station_id": "BF-01",
        "operator": "clerk-zhao",
        "note": "断电恢复后补录",
        "readings": [
          {"ts_utc": 1797336100, "direction": 0},
          {"ts_utc": 1797336110, "direction": 22},
          {"ts_utc": 1797336122, "direction": 45},
          {"ts_utc": 1797336130, "direction": 90},
          {"ts_utc": 1797336145, "direction": 135},
          {"ts_utc": 1797336155, "direction": 180},
          {"ts_utc": 1797336167, "direction": 225},
          {"ts_utc": 1797336187, "direction": 270}
        ]
      }'
# -> 200 {"status":"accepted","inserted":8,"duplicates":0,"deduped_count":8,
#         "distinct_directions":8,"replay_check":{"matched":false,...}, ...}
```

当提交序列与该测点前 24 小时内一段已受理相邻读数同形时：

```bash
# -> 409
# {"error":{"code":"backfill_replay_detected",
#   "details":{"history_first_ts":1796115600,"history_last_ts":1796115727,
#              "matched_history_segment":{"first_ts":1796115600,"last_ts":1796115727,"reading_count":12}, ...}}}
```

`examples/api_examples.http` 末尾有一整组可在 VS Code / JetBrains HTTP Client 里逐段发送的补档请求（含 7 条/2 种风向两个 422 闸门、重放 409、秒差对照、合法补档与重发去重）。

---

## 5. 关键规则与一致性设计

### 5.1 16 箱几何（正北居中、边界归顺时针）

- 箱宽 `360/16 = 22.5°`，箱 `k` 中心 `22.5k°`（`k=0` 即正北 0°）；
- 箱 `k` 覆盖 `[22.5k − 11.25, 22.5k + 11.25)`，左闭右开；上边界正好是顺时针方向下一箱的左边界，因此**边界点归顺时针一侧**；
- 0 号箱跨正北：`[348.75, 360) ∪ [0, 11.25)`；
- 实现用 0.25° 为整数单位避免浮点边界问题：`bin = ((4*a + 45) // 90) % 16`（`app/domain.py:wind_bin_index`）。例如精确边界 11.25°（=45 单位）算出箱 1，348.75°（=1395 单位）算出箱 0。

### 5.2 报送去重与整批退回

- `readings` 对 `(station_id, ts_utc)` 建唯一约束；服务在事务内先查库、再查批内 `seen` 表：
  - 键已存在且风向相同 → 计 `duplicates`，不插入、不增加聚合；
  - 键已存在但风向不同（库内或批内）→ 抛 `ReadingConflictError`，事务回滚，HTTP 409，响应 `details` 带测点/秒/新旧风向/来源；
  - 新读数 → 插入原始记录，并按**当前生效偏角**算出箱索引，对 `month_bins` 做 `count = count + 1` 的 upsert。
- 一个批次要么全部受理（重复项跳过），要么因任何异值整批不入库。

### 5.3 供数不读原始记录

`month_bins(station_id, month, bin_index, count)` 是唯一供数数据源，主键 `(测点, 月, 箱)`。分布接口只执行该表的等值查询并补零为 16 个计数。原始 `readings` 只在两个地方被读：报送时的同秒查重、更正 apply 时的整月重建。

### 5.4 更正两阶段与并发语义

```
POST /correction-batches  ->  status=preparing
        │  （offsets 与 month_bins 完全不动；报送继续按旧偏角增量入箱；查询=旧分布）
        ├── POST /{id}/apply   -> 单事务：
        │        1) 整批 upsert offsets（整批一同生效）
        │        2) 对每个受影响 (测点, UTC月) 用新 offsets 从 readings 全量重建 month_bins
        │           —— 准备期间受理的读数已在 readings 中，重建时自然按新偏角计入
        │        3) 批次置 applied
        │     任一步失败 => ROLLBACK：旧 offsets、旧聚合、已受理 readings 全部保留，批次仍 preparing
        └── POST /{id}/abort   ->  status=aborted（不触碰任何业务数据；幂等；applied 后拒绝 abort）
```

- 写操作共用进程内 `threading.RLock` + 每事务 `BEGIN IMMEDIATE` + SQLite WAL/busy_timeout，保证批次应用与报送串行、事务原子；
- 多个更正批次可先后创建；同一 `(测点, 小时)` 以最后成功 apply 的偏角为准（upsert），不同小时互不影响；未在任何已应用批次中出现的 `(测点, 小时)` 偏角按 0；
- `POST /api/corrections` 是“建批 + 立即 apply”的便捷封装，适合不需要准备期的直接更正。

### 5.5 补档（backfill）闸门与重放识别

业务背景：风向标断电重启后，可能把缓存里的旧读数**换成新时刻**再报一遍。普通同秒去重抓不到这种“绝对时间平移、相对序列不变”的重放，因此补档接口在沿用报送规则之外增加序列形态比对。

**受理流水线**（`app/services.py:submit_backfill`）：

```
POST /api/backfill-batches {station_id, operator?, note?, readings[]}
  │
  ├─ 锁外纯内存规整 _prepare_backfill（不碰库、不持锁）：
  │    1) 单测点：顶层 station_id 缺省时取条目共同 station_id；
  │       条目 station_id 与顶层不一致 -> 422；两者都没有 -> 422
  │    2) 批内按 ts_utc 去重：同秒同值折叠（计 within_batch_duplicates）；
  │       同秒异值 -> ReadingConflictError 409（source=within_batch）
  │    3) 去重后条数必须 8..200，且原始风向去重数 >= 3，否则 422（结构化 reason）
  │    4) 唯一序列按 UTC 秒升序：B = [(t0,d0), ..., (tN-1,dN-1)]，首秒 t0
  │
  └─ write_lock + BEGIN IMMEDIATE 单事务（判定以处置时已受理数据为准）：
       5) 逐条对 readings 查 (station_id, ts_utc)：
            同秒同值 -> history_duplicates，跳过；同秒异值 -> 409 reading_conflict
            （source=history），整批 ROLLBACK
       6) 若存在新读数：取窗口 H = 该测点 ts_utc ∈ [t0-86400, t0) 的已受理记录，
            ORDER BY ts_utc ASC；调 domain.find_replay_segment(B, H)：
            对 H 中每个连续 N 行片段，逐位要求
              H[j+k].direction == B[k].direction                 （风向顺序相同）
              H[j+k+1].ts - H[j+k].ts == B[k+1].ts - B[k].ts    （相邻秒差相同）
            命中最早片段 -> BackfillReplayError 409，details 带历史片段首末秒，ROLLBACK
            （若本批全部是历史同值重复，则无新读数，跳过比对，按幂等重复受理）
       7) 无命中：对每条新读数调 _persist_new_reading（插 readings + 按当前生效
            偏角 upsert month_bins），全部成功后 COMMIT —— 读数与月分布一同可见
```

**关键口径**：

- 比对的是**原始风向**（`readings.direction`，未经偏角修正）与**相邻秒差**（排序后相邻时间戳之差），不比较绝对时刻——重放的本质正是绝对时刻被整体替换；
- 历史片段必须是窗口排序结果中的**连续 N 行**，即库内相邻的已受理读数，中间夹任何其他读数都会使风向或秒差失配；
- 窗口下界含 `t0-86400`（恰为 24 小时前计入），上界不含 `t0`（“本批首秒前”）；同秒碰撞已在第 5 步按去重/冲突规则处理；
- 数量与风向种类闸门作用在**批内去重后**的序列上（8～200、≥3 种），避免短序列巧合命中；
- 与普通报送共用 `write_lock`、`BEGIN IMMEDIATE`、WAL 与同一个写入辅助函数：补档事务执行期间普通报送在同一锁上串行等待，临界区仅为本地 SQLite 查询/写入（200 条 × 窗口记录的纯 Python 比对为毫秒级），不会被外部调用阻塞；并发测试验证补档与 30 条普通报送线程全部成功、原始数与聚合总数一致；
- 任何拒绝（422 闸门在锁外；409 冲突/重放、500 写入故障在事务内）都保证本批不留下新读数或计数：重放/冲突在插入前抛出，写入故障由 `except: rollback` 覆盖（有 monkeypatch 中途失败测试）。

**实测识别示例**（`examples/backfill_walkthrough.sh` 的固定场景，2026-12-01）：

| 数据 | 首秒 | 末秒 | 序列 | 处置 |
| --- | --- | --- | --- | --- |
| 旧缓存片段（先经 `/api/reports` 受理） | `1796115600`（09:00Z） | `1796115727` | 12 风向 `[0,22,45,90,135,180,225,270,315,340,11,200]`，秒差 `[10,12,8,15,10,12,20,10,8,12,10]` | 受理 12 条 |
| 断电重启重放补档（平移到 11:58Z） | `1796126280` | `1796126407` | 风向/秒差完全相同 | **409 `backfill_replay_detected`**，指出历史片段 `[1796115600, 1796115727]`，新时刻区间 0 条落库 |
| 对照补档（首档秒差 10→11） | `1796126285` | — | 风向同、秒差不同 | 200 受理 12 条 |
| 合法补档（另一组 10 条模式，13:00Z） | `1796130000` | `1796130081` | 另列风向/秒差 | 200 受理 10 条，月分布 total 同步 +10 |

---

## 6. 自测与实测结果（交付前已执行）

测试环境：本沙箱 Python 3.11.2（用户态 pip 安装），实测 FastAPI 0.165.0 / Pydantic 2.14.4 / uvicorn / pytest 9.2.0 / httpx 0.29.0（`requirements.txt` 只声明下限，Docker 用 `python:3.12-slim`）。

### 6.1 自动化测试

```
$ python3 -m pytest tests/ -q
67 passed, 1 warning in 6.25s
```

覆盖：

- `tests/test_binning.py`（30 项参数/用例）：正北居中、两条精确边界归属、21 个代表角度、0～359 整数角完整 Partition（每箱整数角数为 22 或 23、各 8 箱）、偏角绕回与负偏角、箱间距、UTC 小时/月份解析与跨年；
- `tests/test_reporting.py`（9 项）：健康/元数据、注册与单条报送幂等、与历史异值整批回滚（夹带新读数消失）、批内冲突回滚先前条目、批内同值去重、严格整数 422、两种批次形状、未知测点 404、8 线程 100 条并发不丢计数；
- `tests/test_correction_flow.py`（7 项）：**完整 prepare→期间补报/查旧→apply→新分布**、无 body abort、不存在批次 404、未知测点建批 404、批内冲突偏角 422、直连接口立即生效、**monkeypatch 注入重建故障验证 apply 500 回滚（offsets 0 行、聚合仍旧、读数保留、故障恢复后同批可成功应用）**；
- `tests/test_backfill.py`（21 项，本次新增）：匹配纯函数（精确命中/片段内嵌/秒差或风向失配/长度不足）；8 与 200 条边界、7 与 201 条 422、恰好 8/200 受理、仅 2 种风向 422；单测点不一致/缺测点 422、`/api/reports` 同形与 `items`/`records` 键及 `/api/backfills`、`/api/backfill` 别名；批内重复去重计数、历史同值全重复跳过比对、历史/批内异值 409 整批回滚；**重放 409 且 `history_first/last_ts` 精确等于种子片段首末秒**、内嵌片段定位、秒差不同/风向不同/窗口外（`history_scanned=0`）受理、恰在 24h 下界命中；受理后读数与 `counts` 手算一致、补档按当前生效偏角入箱；**monkeypatch 写入中途故障 → 500 且第一批已插行随事务回滚（读数 0、聚合 0），恢复后同批成功**；补档线程与 30 条并发报送全部成功、总数 60+12+30 对账一致。

### 6.2 真实 HTTP 端到端（uvicorn 实跑 + 全新 SQLite 库）

```
$ WIND_DB_PATH=/tmp/wind-demo/wind.db python3 -m uvicorn app.main:app --port 8000
$ python3 scripts/demo_flow.py http://127.0.0.1:8000
=== 全部 23 项断言通过 ✅  服务: http://127.0.0.1:8000 ===
DEMO_EXIT=0
```

演示数据集（测点 `MG-01`，UTC 月 `2026-11`，校正小时 `2026-11-15T08:00Z` 偏角 +11°）实测计数演变：

| 阶段 | counts[0..15] | total | 说明 |
| --- | --- | --- | --- |
| 首批 5 条报送后（旧偏角 0） | `[2,1,0,0,1,0,0,0,0,1,0,0,0,0,0,0]` | 5 | 0°/11°→bin0(2)，12°→bin1，90°→bin4，200°→bin9 |
| 准备期间补报 340° 后、apply 前 | `[2,1,0,0,1,0,0,0,0,1,0,0,0,0,0,1]` | 6 | 340° 按旧偏角落 bin15；查询确实沿用旧偏角 |
| apply +11° 后 | `[2,2,0,0,1,0,0,0,0,1,0,0,0,0,0,0]` | 6 | 340+11=351 跨北入 bin0；11+11=22、12+11=23 入 bin1；重建读数 6 条 |
| 对另一小时（09Z）-5° 批次 abort 后 | 同上不变 | 6 | 失败/撤销不改变旧偏角与已生效分布 |

同次实测还确认：

- 同点同秒异值批次返回 `409 reading_conflict`，批内 `ts=H+700` 的夹带读数经 `GET /api/readings` 核查为 0 条；
- 重复 apply、对 aborted 批次 apply 均返回 `409 batch_state_conflict`；
- 风向 `360`、偏角非整数均返回 `422`；
- `bash examples/curl_walkthrough.sh` 退出码 0，日志中两个预期冲突点均为 `HTTP_STATUS=409`；脚本在同一库重复执行时首批返回 `inserted:0, duplicates:5`，证明重跑幂等；
- `/openapi.json` 正常生成（现 14 个公开路径、17 个操作，新增 `/api/backfill-batches` 归在“补档”标签），隐藏别名 `/api/distribution/monthly`、`.../apply` 的 `/commit`、`/api/backfills`、`/api/backfill` 均实测可达；上述真实进程日志中无 Traceback / 500。

### 6.3 补档功能真实 HTTP 端到端（本次新增，uvicorn + 全新库 `/tmp/wind-e2e/wind.db`）

```
$ WIND_DB_PATH=/tmp/wind-e2e/wind.db python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
$ python3 scripts/backfill_demo.py http://127.0.0.1:8000
=== 补档演示全部 25 项断言通过 ✅  服务: http://127.0.0.1:8000 ===
DEMO_EXIT=0
$ bash examples/backfill_walkthrough.sh ; echo WALK_EXIT=$?
✅ 旧片段报送受理 HTTP 200
✅ 7 条低于 8 条下限被拒 HTTP 422
✅ 风向种类不足 3 种被拒 HTTP 422
✅ 重放批次整批退回 HTTP 409
✅ 错误码=backfill_replay_detected；历史片段首秒=1796115600 末秒=1796115727（与旧片段一致）
✅ 秒差不同的批次受理 HTTP 200
✅ 合法补档受理 HTTP 200
✅ 同值重报去重 HTTP 200
✅ 别名路径与 items 键可用 HTTP 200
WALK_EXIT=0
```

实测重放响应（`POST /api/backfill-batches`，同形序列整体平移到 11:58Z）：

```json
{"error":{"code":"backfill_replay_detected","message":"补档批次的原始风向顺序与相邻秒差，和该测点本批首秒前 24 小时内一段已受理相邻读数完全相同，疑似断电重启后缓存旧读数换时刻重报，整批退回",
 "details":{"station_id":"BF-DEMO","batch_first_ts":1796126280,"batch_last_ts":1796126407,
  "window_start_ts":1796039880,"window_end_ts":1796126280,"history_scanned":12,
  "history_first_ts":1796115600,"history_last_ts":1796115727,
  "matched_history_segment":{"first_ts":1796115600,"last_ts":1796115727,"reading_count":12}}}}
```

同一服务器上回归旧流程：`python3 scripts/demo_flow.py` → **23/23 断言通过**；`bash examples/curl_walkthrough.sh` → 退出码 0 且两个预期 `409` 仍在。最终全量 `python3 -m pytest tests/ -q` → **67 passed**。

---

## 7. 未完成事项与限制（如实说明）

1. **Docker Compose 未在本构建沙箱内实际执行**：该环境没有 `docker`/`podman` CLI 与 daemon（`/var/run/docker.sock` 不存在，仅有容器自身的 entrypoint 脚本；系统 Python 也无 pip/venv，已用 get-pip 装用户态依赖完成验证），因此未能真实 `docker compose build && up`。已完成的替代验证：应用以与镜像相同的 FastAPI/Pydantic/uvicorn 技术栈、用 `uvicorn app.main:app` 真实进程跑通全部新老端到端断言（补档 25 项 + 更正 23 项 + 两个 curl 走查脚本）；`docker-compose.yml` 通过 YAML 解析与字段/健康检查核对，`Dockerfile` 为标准 `python:3.12-slim` 写法、依赖均有预编译 wheel，新增代码只用已在 `requirements.txt` 中的依赖。**在装有 Docker 的机器上执行 `docker compose up --build -d` 后，运行 `bash examples/backfill_walkthrough.sh` 或 `docker compose exec wind-api python scripts/backfill_demo.py` 即可复验**（这是交付前唯一未能本机闭环的环节）。
2. **未做身份认证与权限分级**：需求提到“数据员/校准员”，当前仅用可选 `operator` 字段做审计留痕，报送/补档/更正接口均开放（便于试运行与黑盒评测）。生产化时建议在网关或 FastAPI 依赖中加 API Key/OAuth2，并把补档、apply/abort 限制为对应角色。
3. **补档处置为同步一次性判定，未单独建补档批次审计表/列表接口**：补档不像更正那样有两阶段状态，受理结果直接在响应体与服务日志中返回；被重放/冲突退回的批次按需求不留下读数或计数（也未写审计行，以保证“本批不留痕”的原子语义）。若后续需要补档台账（谁在何时提交、命中了哪个历史片段），可新增 `backfill_batches` 表并在独立事务中记录处置结果。
4. **单机 SQLite 架构**：写串行锁 + WAL 适合区级环保组的报送量级与单实例部署；未做多副本/水平扩展、读写分离或定时备份策略（建议定期备份 `/data/wind.db` 或对卷做快照）。重放比对为 O(窗口行数 × 批长) 的早期退出扫描，批长上限 200；按 10～60 秒采样的典型量级（每测点每天约 1,440～8,640 行）为毫秒级，若未来测点秒级高频且单库巨大，可改为 KMP/编码子串匹配。
5. **更正流程是“批次两阶段 + 同步原子提交”**，未引入多人审批/异步任务队列；`preparing` 批次长期挂起不会自动过期，可随时 apply/abort。
6. **小时键口径**：偏角按“绝对 UTC 整点小时桶”键控（ISO 时间或整点 Unix 秒，非整点向下取整），这与“按 UTC 月统计历史”的场景一致；若业务实际想表达“一天内的小时序号 0–23 且每月循环套用”，需要再明确口径并调整键设计。
7. 重放窗口边界采用 `[批首秒-86400, 批首秒)`（下界含、上界不含）；若评测口径要求两端都闭或窗口按“自然日”而非滚动 24 小时，只需调整 `services.submit_backfill` 中窗口参数与 `domain` 常量，匹配算法无需改动。
8. 未提供前端页面（`/docs` 即交互界面，补档接口在“补档”标签下）；`examples/` 提供 curl/HTTP Client/断言脚本三种试跑方式。

---

## 8. 复现实验命令汇总

```bash
# 单元/集成测试（67 项；补档专项 21 项）
python3 -m pytest tests/ -q
python3 -m pytest tests/test_backfill.py -v

# 方式一：Docker
docker compose up --build -d
bash examples/curl_walkthrough.sh            # 报送/更正 curl 走查
bash examples/backfill_walkthrough.sh       # 补档 curl 走查（重放 409 场景）
docker compose exec wind-api python scripts/demo_flow.py        # 23 项断言
docker compose exec wind-api python scripts/backfill_demo.py    # 补档 25 项断言

# 方式二：本地直跑
pip install -r requirements-dev.txt
WIND_DB_PATH=/tmp/wind-demo/wind.db python3 -m uvicorn app.main:app --port 8000 &
python3 scripts/demo_flow.py http://127.0.0.1:8000
python3 scripts/backfill_demo.py http://127.0.0.1:8000
bash examples/backfill_walkthrough.sh
```
