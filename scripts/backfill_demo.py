#!/usr/bin/env python3
"""数据员补档 API —— 端到端可试跑/断言脚本（仅用 Python 标准库）。

对一个正在运行的服务完整走一遍补档场景并做断言：
  1. 注册本次运行专用测点（时间戳锚定当月 15 日 12:00Z，保证所有夹具在同一 UTC 月）；
  2. 先按普通报送受理一段 12 条的“旧缓存片段”（独特风向序列 + 相邻秒差）；
  3. 校验补档闸门：7 条 / 仅 2 种风向 -> 422；
  4. 模拟断电重启：把同一风向序列与秒差整体平移到新时刻后补档 ->
     409 backfill_replay_detected，且响应指出历史片段首末秒；整批不留读数；
  5. 秒差改变 / 风向改变的批次 -> 正常受理，读数与月分布一同更新；
  6. 同秒同值重报 -> 去重；别名路径 /api/backfills 可用。

用法：
    python3 scripts/backfill_demo.py [BASE_URL]
默认 BASE_URL 取环境变量 BASE_URL，否则 http://127.0.0.1:8000
退出码 0 = 全部断言通过。

建议先启动服务：
    docker compose up --build -d
    docker compose exec wind-api python scripts/backfill_demo.py
或本地：
    WIND_DB_PATH=/tmp/wind-backfill.db python3 -m uvicorn app.main:app --port 8000
    python3 scripts/backfill_demo.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")

# 与 tests/test_backfill.py 相同的辨识度片段：12 个风向、11 个相邻秒差（跨度 127s）。
DIRS = [0, 22, 45, 90, 135, 180, 225, 270, 315, 340, 11, 200]
GAPS = [10, 12, 8, 15, 10, 12, 20, 10, 8, 12, 10]
SPAN = sum(GAPS)

# 合法的“真实补档”片段：10 条、4 种风向、另一组秒差。
GOOD_DIRS = [30, 60, 120, 150, 210, 240, 300, 330, 45, 180]
GOOD_GAPS = [5, 7, 11, 6, 9, 13, 8, 10, 12]
GOOD_SPAN = sum(GOOD_GAPS)

PASS_COUNT = 0


class DemoFailure(RuntimeError):
    pass


def call(method: str, path: str, body=None, expect_status: int | None = None):
    url = BASE_URL.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, method=method,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    except URLError as exc:
        raise DemoFailure(f"无法连接 {url}: {exc.reason}。请先启动服务（docker compose up 或 uvicorn）。") from exc
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = raw
    if expect_status is not None and status != expect_status:
        raise DemoFailure(
            f"{method} {path} 期望 HTTP {expect_status}，实际 {status}:\n{str(raw)[:800]}"
        )
    return status, payload


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS_COUNT
    if condition:
        PASS_COUNT += 1
        print(f"  ✅ PASS  {name}")
    else:
        print(f"  ❌ FAIL  {name}  {detail}")
        raise DemoFailure(name)


def build_rows(base_ts: int, dirs: list[int], gaps: list[int], station: str) -> list[dict]:
    rows = []
    ts = base_ts
    for i, direction in enumerate(dirs):
        rows.append({"station_id": station, "ts_utc": ts, "direction": direction})
        if i < len(gaps):
            ts += gaps[i]
    return rows


def raw_total(station: str) -> int:
    _, payload = call("GET", f"/api/readings?station_id={station}&limit=1")
    return payload["total_matching"]


def dist_total(station: str, month: str) -> int:
    _, payload = call("GET", f"/api/distributions/monthly?station_id={station}&month={month}")
    return payload["total"]


def main() -> int:
    print(f"=== 港区风向 · 数据员补档端到端演示  BASE_URL={BASE_URL} ===")

    # 锚定当月 15 日 12:00Z（纯相对时刻，与真实墙钟无关；所有夹具都在同一 UTC 月）。
    now = datetime.now(timezone.utc)
    anchor = datetime(now.year, now.month, 15, 12, 0, 0, tzinfo=timezone.utc)
    A = int(anchor.timestamp())
    month = anchor.strftime("%Y-%m")

    station = f"BF-DEMO-{int(time.time())}"
    old_base = A - 3 * 3600      # 旧缓存片段：锚点前 3 小时受理
    replay_base = A - 120        # 断电重启后换成的新时刻：锚点前 2 分钟
    gapfix_base = A - 90         # 秒差不同的对照批次
    good_base = A + 3600         # 合法补档：锚点后 1 小时

    print(f"  测点={station}  UTC月={month}")
    print(f"  旧片段首秒={old_base} 末秒={old_base + SPAN}；重放批首秒={replay_base}")

    # 0) 健康检查
    status, health = call("GET", "/healthz", expect_status=200)
    check("健康检查 /healthz", health.get("status") == "ok", str(health))

    # 1) 注册本次专用测点
    call("POST", "/api/stations",
         {"id": station, "name": "补档演示测点", "location": "演示港区"},
         expect_status=201)
    check("注册补档演示测点", True)

    # 2) 普通报送受理“旧缓存片段”12 条
    old_rows = build_rows(old_base, DIRS, GAPS, station)
    _, seeded = call("POST", "/api/reports", {"readings": old_rows}, expect_status=200)
    check("旧片段 12 条经普通报送受理", seeded["inserted"] == 12, str(seeded))
    check("旧片段原始读数总数=12", raw_total(station) == 12)
    check("旧片段月分布 total=12", dist_total(station, month) == 12)

    # 3a) 闸门：去重后 7 条 -> 422
    seven = [{"station_id": station, "ts_utc": A + 1000 + i * 10,
              "direction": [0, 90, 180][i % 3]} for i in range(7)]
    status, body = call("POST", "/api/backfill-batches",
                        {"station_id": station, "readings": seven}, expect_status=422)
    check("7 条补档被 422 拒绝（8~200 条下限）",
          body["error"]["code"] == "invalid_value"
          and body["error"]["details"]["reason"] == "backfill_size_out_of_range",
          str(body))

    # 3b) 闸门：10 条但只有 2 种风向 -> 422
    two_dirs = [{"station_id": station, "ts_utc": A + 2000 + i * 10,
                 "direction": 0 if i % 2 == 0 else 11} for i in range(10)]
    _, body = call("POST", "/api/backfill-batches",
                   {"station_id": station, "readings": two_dirs}, expect_status=422)
    check("仅 2 种原始风向被 422 拒绝（至少 3 种）",
          body["error"]["details"]["reason"] == "backfill_too_few_directions", str(body))
    check("闸门拒绝不留读数", raw_total(station) == 12)

    # 4) 核心：同形重放补档 -> 409 并指出历史片段首末秒
    replay_rows = build_rows(replay_base, DIRS, GAPS, station)
    status, replay = call("POST", "/api/backfill-batches", {
        "station_id": station,
        "operator": "clerk-demo",
        "note": "断电重启后缓存旧读数换时刻重报（演示应被识别）",
        "readings": replay_rows,
    }, expect_status=409)
    err = replay.get("error", {})
    details = err.get("details", {})
    check("重放补档返回 409 backfill_replay_detected",
          err.get("code") == "backfill_replay_detected", str(replay))
    check("退回响应指出历史片段首秒",
          details.get("history_first_ts") == old_base
          and details.get("first_ts") == old_base, str(details))
    check("退回响应指出历史片段末秒",
          details.get("history_last_ts") == old_base + SPAN
          and details.get("last_ts") == old_base + SPAN, str(details))
    check("命中片段条数=12 且窗口=86400 秒",
          details.get("matched_history_segment", {}).get("reading_count") == 12
          and details.get("window_seconds") == 86400, str(details))
    # 整批不留下新读数/计数
    probe_path = (f"/api/readings?station_id={station}&from_ts={replay_base}"
                  f"&to_ts={replay_base + SPAN}")
    _, probe = call("GET", probe_path)
    check("重放批次新时刻区间 0 条读数（整批回滚）",
          probe["total_matching"] == 0, str(probe))
    check("退回后原始读数总数仍为 12", raw_total(station) == 12)
    check("退回后月分布 total 仍为 12", dist_total(station, month) == 12)
    print(f"     ↳ 命中历史片段：[{details.get('history_first_ts')}, "
          f"{details.get('history_last_ts')}]")

    # 5a) 风向顺序相同但相邻秒差不同 -> 受理
    changed_gaps = list(GAPS)
    changed_gaps[0] = 11
    gap_rows = build_rows(gapfix_base, DIRS, changed_gaps, station)
    _, ok_gap = call("POST", "/api/backfill-batches",
                     {"station_id": station, "readings": gap_rows}, expect_status=200)
    check("秒差不同的批次受理（inserted=12）", ok_gap["inserted"] == 12
          and ok_gap["replay_check"]["matched"] is False, str(ok_gap))
    check("受理后原始读数总数=24", raw_total(station) == 24)
    check("受理后月分布 total=24（读数与计数一同更新）",
          dist_total(station, month) == 24)

    # 5b) 合法补档：全新模式 10 条 -> 受理
    good_rows = build_rows(good_base, GOOD_DIRS, GOOD_GAPS, station)
    _, ok_good = call("POST", "/api/backfill-batches", {
        "station_id": station, "operator": "clerk-demo",
        "readings": good_rows,
    }, expect_status=200)
    check("合法补档 10 条受理", ok_good["inserted"] == 10
          and ok_good["deduped_count"] == 10
          and ok_good["distinct_directions"] == 10, str(ok_good))
    check("合法补档后原始读数总数=34", raw_total(station) == 34)
    dist = call("GET", f"/api/distributions/monthly?station_id={station}&month={month}")[1]
    check("合法补档后月分布 total=34 且 counts 求和一致",
          dist["total"] == 34 and sum(dist["counts"]) == 34, str(dist.get("counts")))

    # 6) 同秒同值原样重发 -> 全部去重，不重复计数
    _, dup = call("POST", "/api/backfill-batches",
                  {"station_id": station, "readings": good_rows}, expect_status=200)
    check("补档同秒同值重报去重（inserted=0, duplicates=10）",
          dup["inserted"] == 0 and dup["duplicates"] == 10
          and dup["replay_check"]["performed"] is False, str(dup))
    check("去重重发后月分布 total 仍为 34", dist_total(station, month) == 34)

    # 7) 别名路径 /api/backfills + items 键，8 条 -> 200
    alias_rows = [{"ts_utc": A + 50000 + i * 10,
                   "direction": [0, 45, 135][i % 3]} for i in range(8)]
    _, alias = call("POST", "/api/backfills",
                    {"station_id": station, "items": alias_rows}, expect_status=200)
    check("别名 /api/backfills 与 items 列表键可用（inserted=8）",
          alias["inserted"] == 8, str(alias))
    check("最终原始读数总数=42", raw_total(station) == 42)

    print(f"\n=== 补档演示全部 {PASS_COUNT} 项断言通过 ✅  服务: {BASE_URL} ===")
    print("交互式文档: " + BASE_URL + "/docs （标签：补档）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DemoFailure as exc:
        print(f"\n❌ 补档演示失败: {exc}", file=sys.stderr)
        sys.exit(1)
