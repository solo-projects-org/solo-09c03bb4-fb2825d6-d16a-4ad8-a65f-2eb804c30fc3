#!/usr/bin/env bash
# 港区风向 · 数据员补档 API —— 可直接试跑的 curl 走查（含断电重启重放识别场景）。
#
# 用法：
#   1) 启动服务：  docker compose up --build -d   （或本地 uvicorn）
#   2) 运行本脚本：bash examples/backfill_walkthrough.sh
#      可选：BASE_URL=http://127.0.0.1:8000 STATION=BF-DEMO bash examples/backfill_walkthrough.sh
#
# 场景（时间戳为 2026-12-01 的固定 UTC 秒，窗口判定只依赖批次首秒的相对位置，
# 因此脚本可在任意日期重复执行；同一库重复执行时首批种子/合法补档会按同秒同值去重）：
#   OLD  = 1796115600 (2026-12-01T09:00:00Z) 旧缓存片段首秒，12 条独特风向+秒差
#   NEW  = 1796126280 (2026-12-01T11:58:00Z) 重启后换的新时刻，同形序列 -> 期望 409
#   GOOD = 1796130000 (2026-12-01T13:00:00Z) 另一组模式的合法补档 -> 期望 200
#
# 带完整断言的可重复自测：python3 scripts/backfill_demo.py
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
STATION="${STATION:-BF-DEMO}"
MONTH="${MONTH:-2026-12}"
OLD="$(date -u -d '2026-12-01 09:00:00' +%s 2>/dev/null || echo 1796115600)"
NEW="$(date -u -d '2026-12-01 11:58:00' +%s 2>/dev/null || echo 1796126280)"
GOOD="$(date -u -d '2026-12-01 13:00:00' +%s 2>/dev/null || echo 1796130000)"
SPAN=127

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

pp() { if command -v python3 >/dev/null 2>&1; then python3 -m json.tool; else cat; fi; }
step() { printf '\n========================================\n▶ %s\n========================================\n' "$1"; }

# 用 python3 生成各请求体（风向/秒差序列与 tests、backfill_demo 完全一致）。
python3 - "$TMP_DIR" "$OLD" "$NEW" "$GOOD" "$STATION" <<'PY'
import json, sys
from pathlib import Path

tmp = Path(sys.argv[1])
old, new, good = int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
station = sys.argv[5]

DIRS = [0, 22, 45, 90, 135, 180, 225, 270, 315, 340, 11, 200]
GAPS = [10, 12, 8, 15, 10, 12, 20, 10, 8, 12, 10]
GOOD_DIRS = [30, 60, 120, 150, 210, 240, 300, 330, 45, 180]
GOOD_GAPS = [5, 7, 11, 6, 9, 13, 8, 10, 12]


def rows(base, dirs, gaps, with_station):
    out, ts = [], base
    for i, direction in enumerate(dirs):
        item = {"ts_utc": ts, "direction": direction}
        if with_station:
            item = {"station_id": station, **item}
        out.append(item)
        if i < len(gaps):
            ts += gaps[i]
    return out


def dump(name, body):
    (tmp / name).write_text(json.dumps(body, ensure_ascii=False))


dump("seed.json", {"readings": rows(old, DIRS, GAPS, True)})
dump("replay.json", {"station_id": station, "operator": "clerk-demo",
                     "note": "断电重启后缓存旧读数换时刻重报（应被识别退回）",
                     "readings": rows(new, DIRS, GAPS, False)})
changed_gaps = list(GAPS); changed_gaps[0] = 11
dump("gapfix.json", {"station_id": station,
                     "readings": rows(new + 5, DIRS, changed_gaps, False)})
dump("good.json", {"station_id": station, "operator": "clerk-demo",
                   "note": "真实补档：另一组风向/秒差模式",
                   "readings": rows(good, GOOD_DIRS, GOOD_GAPS, False)})
dump("good_dup.json", {"station_id": station,
                       "readings": rows(good, GOOD_DIRS, GOOD_GAPS, False)})
dump("bad7.json", {"station_id": station, "readings": [
    {"ts_utc": good + 2000 + i * 10, "direction": [0, 90, 180][i % 3]} for i in range(7)]})
dump("bad_dirs.json", {"station_id": station, "readings": [
    {"ts_utc": good + 3000 + i * 10, "direction": 0 if i % 2 == 0 else 11} for i in range(10)]})
dump("alias8.json", {"station_id": station, "items": [
    {"ts_utc": good + 10000 + i * 10, "direction": [0, 45, 135][i % 3]} for i in range(8)]})
print("请求体已生成于", tmp)
for name in ("seed.json", "replay.json", "good.json"):
    print(f"\n----- {name} -----")
    print((tmp / name).read_text())
PY

# post_file <path> <body-file>：设置全局 STATUS / BODY
post_file() {
  local path="$1" file="$2"
  local raw
  raw="$(curl -sS -w '\n__HTTP_STATUS__%{http_code}' -X POST "${BASE_URL}${path}" \
        -H 'Content-Type: application/json' --data-binary "@${file}")"
  STATUS="$(printf '%s' "$raw" | sed -n 's/^__HTTP_STATUS__//p')"
  BODY="$(printf '%s' "$raw" | sed '/^__HTTP_STATUS__/d')"
}

field() { python3 -c 'import sys,json; print(json.load(sys.stdin)'"$1"')' 2>/dev/null || true; }

expect_status() {
  local expected="$1" label="$2"
  if [ "$STATUS" = "$expected" ]; then
    printf '✅ %-46s HTTP %s\n' "$label" "$STATUS"
  else
    printf '❌ %-46s HTTP %s（期望 %s）\n' "$label" "$STATUS" "$expected"
    echo "$BODY" | pp
    exit 1
  fi
}

step "0. 健康检查"
curl -sS "${BASE_URL}/healthz" | pp

step "1. 注册补档演示测点 ${STATION}（幂等）"
curl -sS -X POST "${BASE_URL}/api/stations" -H 'Content-Type: application/json' \
  -d "{\"id\":\"${STATION}\",\"name\":\"补档演示测点\",\"location\":\"港区\"}" | pp
echo

step "2. 普通报送受理旧缓存片段（12 条，OLD=${OLD}..$((OLD + SPAN))）"
post_file "/api/reports" "${TMP_DIR}/seed.json"
echo "$BODY" | pp
expect_status 200 "旧片段报送受理"

step "3. 补档闸门：去重后仅 7 条 -> 422 backfill_size_out_of_range"
post_file "/api/backfill-batches" "${TMP_DIR}/bad7.json"
echo "$BODY" | pp
expect_status 422 "7 条低于 8 条下限被拒"

step "4. 补档闸门：10 条但仅 2 种风向 -> 422 backfill_too_few_directions"
post_file "/api/backfill-batches" "${TMP_DIR}/bad_dirs.json"
echo "$BODY" | pp
expect_status 422 "风向种类不足 3 种被拒"

step "5. 核心场景：同形重放补档（NEW=${NEW}）-> 409 并指出历史片段首末秒"
post_file "/api/backfill-batches" "${TMP_DIR}/replay.json"
echo "$BODY" | pp
expect_status 409 "重放批次整批退回"
CODE="$(printf '%s' "$BODY" | field "['error']['code']")"
HF="$(printf '%s' "$BODY" | field "['error']['details']['history_first_ts']")"
HL="$(printf '%s' "$BODY" | field "['error']['details']['history_last_ts']")"
if [ "$CODE" = "backfill_replay_detected" ] && [ "$HF" = "$OLD" ] && [ "$HL" = "$((OLD + SPAN))" ]; then
  printf '✅ 错误码=%s；历史片段首秒=%s 末秒=%s（与旧片段一致）\n' "$CODE" "$HF" "$HL"
else
  printf '❌ 重放详情不符合预期：code=%s first=%s last=%s，期望 code=backfill_replay_detected first=%s last=%s\n' \
    "$CODE" "$HF" "$HL" "$OLD" "$((OLD + SPAN))"
  exit 1
fi

step "6. 退回后核查：重放新时刻区间无读数、测点读数总数仍为 12（或重跑时的已受理数）"
curl -sS "${BASE_URL}/api/readings?station_id=${STATION}&from_ts=${NEW}&to_ts=$((NEW + SPAN))" \
  | python3 -m json.tool

step "7. 对照：风向相同但相邻秒差改变 -> 200 受理"
post_file "/api/backfill-batches" "${TMP_DIR}/gapfix.json"
echo "$BODY" | pp
expect_status 200 "秒差不同的批次受理"

step "8. 合法补档：另一组模式 10 条（GOOD=${GOOD}）-> 200，读数与月分布一同更新"
post_file "/api/backfill-batches" "${TMP_DIR}/good.json"
echo "$BODY" | pp
expect_status 200 "合法补档受理"
curl -sS "${BASE_URL}/api/distributions/monthly?station_id=${STATION}&month=${MONTH}" | pp

step "9. 同秒同值重发合法补档 -> 200 且去重（inserted=0, duplicates=10；首次运行 inserted=10）"
post_file "/api/backfill-batches" "${TMP_DIR}/good_dup.json"
echo "$BODY" | pp
expect_status 200 "同值重报去重"

step "10. 别名路径 /api/backfills + items 键（8 条）-> 200"
post_file "/api/backfills" "${TMP_DIR}/alias8.json"
echo "$BODY" | pp
expect_status 200 "别名路径与 items 键可用"

step "11. 测点原始读数核对"
curl -sS "${BASE_URL}/api/readings?station_id=${STATION}&limit=50" | pp

echo
echo "============================================================"
echo "补档 curl 走查完成。带断言的可重复自测（每次用独立测点）："
echo "  python3 scripts/backfill_demo.py ${BASE_URL}"
echo "容器内：docker compose exec wind-api python scripts/backfill_demo.py"
echo "============================================================"
