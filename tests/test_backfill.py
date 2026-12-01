"""数据员补档 API 测试（POST /api/backfill-batches 及别名）。

覆盖需求：
- 每批限一个测点；请求形状兼容（顶层 station_id / 条目携带 / readings|items|records）；
- 沿用同秒同值去重、同秒异值整批退回（批内 + 历史）；
- 批内去重后须 8~200 条读数且至少 3 种原始风向；
- 有新读数时，本批与该测点本批首秒前 24h 内已受理记录分别按 UTC 秒排序；
- 历史中存在风向顺序 + 相邻秒差完全相同的连续片段 -> 409 并指出历史片段首末秒；
- 风向或秒差不同、片段在 24h 窗口外 -> 照常受理；
- 通过后读数与月分布同一事务更新；退回/写入失败不留新读数或计数；
- 补档与普通报送并发不丢数据。
"""

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import db, services
from app.domain import find_replay_segment
from app.main import app
from app.schemas import BackfillBatchIn, BackfillReadingIn, ReadingItemIn, ReportBatchIn

MONTH = "2026-12"
T = int(datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc).timestamp())  # 固定基准时刻（月中，避免 24h 窗口用例跨月）

# 一个 12 条、11 个秒差的“缓存片段”：风向种类充足、秒差有辨识度。
PATTERN_DIRS = [0, 22, 45, 90, 135, 180, 225, 270, 315, 340, 11, 200]
PATTERN_GAPS = [10, 12, 8, 15, 10, 12, 20, 10, 8, 12, 10]
PATTERN_SPAN = sum(PATTERN_GAPS)  # 127


def pattern_payload(base_ts: int, dirs=None, gaps=None, station: str = "BF-01"):
    """按给定基准秒与 (风向序列, 相邻秒差) 生成报送/补档用的读数 dict 列表。"""
    dirs = PATTERN_DIRS if dirs is None else dirs
    gaps = PATTERN_GAPS if gaps is None else gaps
    assert len(gaps) == len(dirs) - 1
    readings = []
    ts = base_ts
    for i, direction in enumerate(dirs):
        readings.append({"station_id": station, "ts_utc": ts, "direction": direction})
        if i < len(gaps):
            ts += gaps[i]
    return readings


def backfill_body(station: str, readings: list[dict], **extra) -> dict:
    body = {"station_id": station, "readings": readings}
    body.update(extra)
    return body


def dist_total(client, station: str, month: str = MONTH) -> int:
    r = client.get(f"/api/distributions/monthly?station_id={station}&month={month}")
    assert r.status_code == 200, r.text
    return r.json()["total"]


def raw_count(client, station: str) -> int:
    r = client.get("/api/readings", params={"station_id": station, "limit": 1})
    assert r.status_code == 200
    return r.json()["total_matching"]


# --------------------------------------------------------------------------- #
# 纯函数：重放片段匹配
# --------------------------------------------------------------------------- #

def test_find_replay_segment_exact_match_returns_endpoints():
    b_rows = [(r["ts_utc"], r["direction"]) for r in pattern_payload(T + 1000)]
    h_rows = [(r["ts_utc"], r["direction"]) for r in pattern_payload(T)]
    seg = find_replay_segment(b_rows, h_rows)
    assert seg is not None
    assert seg["first_ts"] == T
    assert seg["last_ts"] == T + PATTERN_SPAN
    assert seg["reading_count"] == 12


def test_find_replay_segment_finds_embedded_segment():
    target = pattern_payload(T + 5000)
    history = []
    # 前缀 4 条（不同模式）
    history += pattern_payload(T - 3000, dirs=[10, 20, 30, 40], gaps=[5, 6, 7])
    # 目标片段（时间上接在前缀之后即可，这里直接放 T+5000 也在同一窗口序列里）
    history += target
    # 后缀 3 条
    history += pattern_payload(T + 9000, dirs=[7, 8, 9], gaps=[3, 4])
    history.sort(key=lambda row: row["ts_utc"])
    h_rows = [(r["ts_utc"], r["direction"]) for r in history]
    b_rows = [(r["ts_utc"], r["direction"]) for r in pattern_payload(T + 20000)]
    seg = find_replay_segment(b_rows, h_rows)
    assert seg is not None
    assert seg["first_ts"] == T + 5000
    assert seg["last_ts"] == T + 5000 + PATTERN_SPAN
    assert seg["window_start_index"] == 4


def test_find_replay_segment_rejects_gap_or_direction_difference():
    base_b = pattern_payload(T + 1000)
    h_rows = [(r["ts_utc"], r["direction"]) for r in pattern_payload(T)]
    # 秒差改一个：第一档 10 -> 11
    changed_gaps = list(PATTERN_GAPS)
    changed_gaps[0] = 11
    b_gap = [(r["ts_utc"], r["direction"]) for r in pattern_payload(
        T + 1000, gaps=changed_gaps)]
    assert find_replay_segment(b_gap, h_rows) is None
    # 风向改一个
    changed_dirs = list(PATTERN_DIRS)
    changed_dirs[3] = 91
    b_dir = [(r["ts_utc"], r["direction"]) for r in pattern_payload(
        T + 1000, dirs=changed_dirs)]
    assert find_replay_segment(b_dir, h_rows) is None
    # 历史比本批短
    assert find_replay_segment(b_gap, h_rows[:5]) is None


# --------------------------------------------------------------------------- #
# 闸门：数量 / 风向种类 / 单测点
# --------------------------------------------------------------------------- #

def test_backfill_requires_8_to_200_after_dedup(client):
    client.post("/api/stations", json={"id": "BF-GATE"})
    # 7 条、3 种风向 -> 422
    seven = pattern_payload(T, dirs=[0, 90, 180, 270, 0, 90, 180], gaps=[5] * 6,
                           station="BF-GATE")
    r = client.post("/api/backfill-batches", json=backfill_body("BF-GATE", seven))
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "invalid_value"
    assert r.json()["error"]["details"]["reason"] == "backfill_size_out_of_range"
    assert r.json()["error"]["details"]["deduped_count"] == 7

    # 201 条唯一 -> 422
    too_many = [{"ts_utc": T + i * 60, "direction": [0, 90, 180][i % 3]}
                for i in range(201)]
    r = client.post("/api/backfill-batches", json=backfill_body("BF-GATE", too_many))
    assert r.status_code == 422
    assert r.json()["error"]["details"]["deduped_count"] == 201

    # 恰好 8 条、3 种风向 -> 200
    eight = [{"ts_utc": T + 1000 + i * 30, "direction": [0, 90, 180][i % 3]}
             for i in range(8)]
    r = client.post("/api/backfill-batches", json=backfill_body("BF-GATE", eight))
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 8

    # 恰好 200 条、4 种风向 -> 200
    two_hundred = [{"ts_utc": T + 20000 + i * 45, "direction": [0, 90, 180, 270][i % 4]}
                   for i in range(200)]
    r = client.post("/api/backfill-batches", json=backfill_body("BF-GATE", two_hundred))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deduped_count"] == 200 and body["inserted"] == 200


def test_backfill_requires_at_least_3_distinct_directions(client):
    client.post("/api/stations", json={"id": "BF-DIR"})
    only_two = [{"ts_utc": T + i * 20, "direction": 0 if i % 2 == 0 else 11}
                for i in range(10)]
    r = client.post("/api/backfill-batches", json=backfill_body("BF-DIR", only_two))
    assert r.status_code == 422, r.text
    assert r.json()["error"]["details"]["reason"] == "backfill_too_few_directions"
    assert r.json()["error"]["details"]["distinct_directions"] == 2
    # 被拒批次不留读数
    assert raw_count(client, "BF-DIR") == 0


def test_backfill_one_station_per_batch_and_shape_aliases(client):
    # 顶层测点与条目测点不一致 -> 422
    mixed = [{"station_id": "BF-A", "ts_utc": T + i * 10,
              "direction": [0, 90, 180][i % 3]} for i in range(8)]
    r = client.post("/api/backfill-batches",
                    json={"station_id": "BF-B", "readings": mixed})
    assert r.status_code == 422, r.text
    assert r.json()["error"]["details"]["item_station_id"] == "BF-A"

    # 完全不给测点 -> 422
    no_station = [{"ts_utc": T + i * 10, "direction": [0, 90, 180][i % 3]}
                  for i in range(8)]
    r = client.post("/api/backfill-batches", json={"readings": no_station})
    assert r.status_code == 422

    # 兼容 /api/reports 同形：无顶层 station，每条带相同 station_id
    shape = [{"station_id": "BF-SHAPE", "ts_utc": T + 5000 + i * 10,
              "direction": [0, 90, 180][i % 3]} for i in range(8)]
    r = client.post("/api/backfill-batches", json={"readings": shape})
    assert r.status_code == 200, r.text
    assert r.json()["station_id"] == "BF-SHAPE"

    # items / records 列表键别名 + 路径别名 /api/backfills
    items_body = {"station_id": "BF-ALIAS", "items": [
        {"ts_utc": T + 6000 + i * 10, "direction": [0, 45, 135][i % 3]} for i in range(8)]}
    r = client.post("/api/backfills", json=items_body)
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 8

    records_body = {"station_id": "BF-ALIAS2", "records": [
        {"ts_utc": T + 7000 + i * 10, "direction": [10, 50, 200][i % 3]} for i in range(8)]}
    r = client.post("/api/backfill", json=records_body)
    assert r.status_code == 200, r.text
    assert r.json()["station_id"] == "BF-ALIAS2"


# --------------------------------------------------------------------------- #
# 去重与冲突（沿用报送规则）
# --------------------------------------------------------------------------- #

def test_backfill_within_batch_same_second_same_value_dedup(client):
    client.post("/api/stations", json={"id": "BF-DEDUP"})
    base = [{"ts_utc": T + 3000 + i * 15, "direction": PATTERN_DIRS[i % 12]}
            for i in range(8)]  # 8 条唯一、多种风向
    raw = list(base)
    raw.append(dict(base[0]))          # 完全重复行
    raw.append(dict(base[3]))          # 完全重复行
    r = client.post("/api/backfill-batches",
                    json=backfill_body("BF-DEDUP", raw, operator="clerk-zhao"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["batch_items"] == 10
    assert body["deduped_count"] == 8
    assert body["within_batch_duplicates"] == 2
    assert body["inserted"] == 8
    assert body["duplicates"] == 2
    assert raw_count(client, "BF-DEDUP") == 8
    assert dist_total(client, "BF-DEDUP") == 8


def test_backfill_history_same_value_counts_duplicate_and_skips_replay(client):
    client.post("/api/stations", json={"id": "BF-HDUP"})
    rows = pattern_payload(T + 8000, dirs=PATTERN_DIRS[:8], gaps=PATTERN_GAPS[:7],
                           station="BF-HDUP")
    r = client.post("/api/reports", json={"readings": rows})
    assert r.status_code == 200, r.text and r.json()["inserted"] == 8

    # 同一批秒/值原样补档：全部是历史同值重复 -> inserted=0，不做重放判定
    r = client.post("/api/backfill-batches", json=backfill_body("BF-HDUP", rows))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["inserted"] == 0
    assert body["history_duplicates"] == 8
    assert body["duplicates"] == 8
    assert body["replay_check"]["performed"] is False
    assert raw_count(client, "BF-HDUP") == 8
    assert dist_total(client, "BF-HDUP") == 8


def test_backfill_history_conflict_rejects_whole_batch_and_rolls_back(client):
    client.post("/api/stations", json={"id": "BF-CONF"})
    conflict_ts = T + 12000
    r = client.post("/api/readings", json={
        "station_id": "BF-CONF", "ts_utc": conflict_ts, "direction": 100})
    assert r.status_code == 200

    batch = [{"ts_utc": conflict_ts, "direction": 200}]  # 同秒异值
    batch += [{"ts_utc": conflict_ts + 100 + i * 20,
               "direction": [0, 90, 180][i % 3]} for i in range(7)]  # 夹带 7 条新读数
    r = client.post("/api/backfill-batches", json=backfill_body("BF-CONF", batch))
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "reading_conflict"
    assert err["details"]["source"] == "history"
    assert err["details"]["existing_direction"] == 100
    assert err["details"]["incoming_direction"] == 200

    # 整批回滚：夹带的新读数一条都不能落库；分布仍只有最初 1 条
    probe = client.get("/api/readings", params={
        "station_id": "BF-CONF", "from_ts": conflict_ts + 100,
        "to_ts": conflict_ts + 100 + 120})
    assert probe.json()["total_matching"] == 0
    assert raw_count(client, "BF-CONF") == 1
    assert dist_total(client, "BF-CONF") == 1


def test_backfill_within_batch_conflict_rolls_back(client):
    client.post("/api/stations", json={"id": "BF-WCONF"})
    batch = [
        {"ts_utc": T + 13000, "direction": 10},
        {"ts_utc": T + 13000, "direction": 20},   # 批内同秒异值
    ]
    batch += [{"ts_utc": T + 13100 + i * 10,
               "direction": [0, 45, 200][i % 3]} for i in range(7)]
    r = client.post("/api/backfill-batches", json=backfill_body("BF-WCONF", batch))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "reading_conflict"
    assert r.json()["error"]["details"]["source"] == "within_batch"
    assert raw_count(client, "BF-WCONF") == 0
    assert dist_total(client, "BF-WCONF") == 0


# --------------------------------------------------------------------------- #
# 核心：断电重启换时刻重放识别
# --------------------------------------------------------------------------- #

def _seed_old_segment(client, station: str, old_base: int):
    rows = pattern_payload(old_base, station=station)
    r = client.post("/api/reports", json={"readings": rows})
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 12
    return rows


def test_replayed_cache_segment_is_rejected_with_history_endpoints(client):
    station = "BF-REPLAY"
    client.post("/api/stations", json={"id": station})
    old_base = T - 3 * 3600          # 旧缓存片段受理时刻（3 小时前）
    new_base = T - 120               # 重启后换的新时刻（约 2 分钟前）
    _seed_old_segment(client, station, old_base)

    replay = pattern_payload(new_base, station=station)  # 风向/秒差完全相同，仅整体平移
    r = client.post("/api/backfill-batches",
                    json=backfill_body(station, replay, operator="clerk-li"))
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "backfill_replay_detected"
    d = err["details"]
    # 明确指出历史片段的首末秒（主字段与别名都应可用）
    assert d["history_first_ts"] == old_base
    assert d["history_last_ts"] == old_base + PATTERN_SPAN
    assert d["first_ts"] == old_base
    assert d["last_ts"] == old_base + PATTERN_SPAN
    assert d["matched_history_segment"]["first_ts"] == old_base
    assert d["matched_history_segment"]["last_ts"] == old_base + PATTERN_SPAN
    assert d["batch_first_ts"] == new_base
    assert d["batch_reading_count"] == 12
    assert d["window_seconds"] == 86400

    # 整批退回：新时刻的 12 条一条都没写，读数总数与月分布仍是历史片段 12 条
    probe = client.get("/api/readings", params={
        "station_id": station, "from_ts": new_base, "to_ts": new_base + PATTERN_SPAN})
    assert probe.json()["total_matching"] == 0
    assert raw_count(client, station) == 12
    dist = client.get(f"/api/distributions/monthly?station_id={station}&month={MONTH}").json()
    assert dist["total"] == 12


def test_replay_match_works_when_segment_embedded_in_history(client):
    station = "BF-EMBED"
    client.post("/api/stations", json={"id": station})
    old_base = T - 2 * 3600
    new_base = T - 60
    # 构造一段更长的历史：前缀 4 条 + 目标片段 12 条 + 后缀 3 条，全部在窗口内
    prefix = pattern_payload(old_base - 900, dirs=[10, 20, 30, 40], gaps=[5, 6, 7],
                             station=station)
    target = pattern_payload(old_base, station=station)
    suffix = pattern_payload(old_base + PATTERN_SPAN + 300, dirs=[7, 8, 9], gaps=[3, 4],
                             station=station)
    history_rows = prefix + target + suffix
    r = client.post("/api/reports", json={"readings": history_rows})
    assert r.status_code == 200, r.text and r.json()["inserted"] == 19

    replay = pattern_payload(new_base, station=station)
    r = client.post("/api/backfill-batches", json=backfill_body(station, replay))
    assert r.status_code == 409, r.text
    d = r.json()["error"]["details"]
    assert d["history_first_ts"] == old_base
    assert d["history_last_ts"] == old_base + PATTERN_SPAN
    assert raw_count(client, station) == 19


def test_same_directions_but_different_gaps_is_accepted(client):
    station = "BF-GAPDIFF"
    client.post("/api/stations", json={"id": station})
    old_base = T - 3 * 3600
    new_base = T - 120
    _seed_old_segment(client, station, old_base)

    changed_gaps = list(PATTERN_GAPS)
    changed_gaps[0] = 11  # 相邻秒差不再与历史相同
    batch = pattern_payload(new_base, gaps=changed_gaps, station=station)
    r = client.post("/api/backfill-batches", json=backfill_body(station, batch))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["inserted"] == 12
    assert body["replay_check"]["matched"] is False
    assert raw_count(client, station) == 24
    assert dist_total(client, station) == 24


def test_different_direction_sequence_is_accepted(client):
    station = "BF-DIRDIFF"
    client.post("/api/stations", json={"id": station})
    old_base = T - 3 * 3600
    new_base = T - 120
    _seed_old_segment(client, station, old_base)

    changed_dirs = list(PATTERN_DIRS)
    changed_dirs[5] = 199  # 风向顺序改变
    batch = pattern_payload(new_base, dirs=changed_dirs, station=station)
    r = client.post("/api/backfill-batches", json=backfill_body(station, batch))
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 12
    assert dist_total(client, station) == 24


def test_segment_outside_24h_window_is_not_detected(client):
    station = "BF-WINDOW"
    client.post("/api/stations", json={"id": station})
    new_base = T - 120
    # 旧片段整体落在“本批首秒前 24h”窗口之外（最早一条早于 window 下界）
    old_base = new_base - 86400 - 200
    _seed_old_segment(client, station, old_base)

    replay = pattern_payload(new_base, station=station)
    r = client.post("/api/backfill-batches", json=backfill_body(station, replay))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["inserted"] == 12
    assert body["replay_check"]["history_scanned"] == 0
    assert body["replay_check"]["matched"] is False
    assert dist_total(client, station) == 24


def test_segment_exactly_at_24h_lower_boundary_is_detected(client):
    station = "BF-EDGE"
    client.post("/api/stations", json={"id": station})
    new_base = T - 120
    old_base = new_base - 86400  # 片段首秒恰在窗口下界（含）
    _seed_old_segment(client, station, old_base)

    replay = pattern_payload(new_base, station=station)
    r = client.post("/api/backfill-batches", json=backfill_body(station, replay))
    assert r.status_code == 409, r.text
    d = r.json()["error"]["details"]
    assert d["history_first_ts"] == old_base
    assert d["history_last_ts"] == old_base + PATTERN_SPAN


def test_replay_check_uses_data_accepted_at_disposition(client):
    """处置事务内判定：历史在补档处置前已受理即可命中（这里直接验证同库已受理数据）。"""
    station = "BF-DISPOSE"
    client.post("/api/stations", json={"id": station})
    old_base = T - 5 * 3600
    new_base = T - 30
    _seed_old_segment(client, station, old_base)
    r = client.post("/api/backfill-batches",
                    json=backfill_body(station, pattern_payload(new_base, station=station)))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "backfill_replay_detected"


# --------------------------------------------------------------------------- #
# 通过后读数与月分布一同更新（含已生效偏角口径）
# --------------------------------------------------------------------------- #

def test_accepted_backfill_updates_readings_and_month_bins_atomically(client):
    station = "BF-OK"
    client.post("/api/stations", json={"id": station, "name": "补档测试点"})
    batch = [{"ts_utc": T + 40000 + i * 25,
              "direction": [0, 45, 180, 270][i % 4]} for i in range(10)]
    r = client.post("/api/backfill-batches",
                    json=backfill_body(station, batch, operator="clerk-wang",
                                       note="断电后补录"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "accepted"
    assert body["inserted"] == 10 and body["duplicates"] == 0

    raw = client.get("/api/readings", params={"station_id": station, "limit": 50}).json()
    assert raw["total_matching"] == 10
    dist = client.get(f"/api/distributions/monthly?station_id={station}&month={MONTH}").json()
    assert dist["total"] == 10
    assert sum(dist["counts"]) == 10
    # 每个方向按旧偏角 0 落箱：0->bin0, 45->bin2, 180->bin8, 270->bin12
    assert dist["counts"][0] == 3   # i%4==0: i=0,4,8
    assert dist["counts"][2] == 3   # 45
    assert dist["counts"][8] == 2   # 180: i=2,6
    assert dist["counts"][12] == 2  # 270: i=3,7


def test_backfill_uses_current_effective_offset_for_binning(client):
    station = "BF-OFF"
    assert client.post("/api/stations", json={"id": station}).status_code == 201
    hour_ts = (T // 3600) * 3600
    # 先应用 +22° 偏角（该小时）
    r = client.post("/api/corrections", json={
        "operator": "calibrator",
        "items": [{"station_id": station, "hour": hour_ts, "offset_deg": 22}]})
    assert r.status_code == 201, r.text

    # 8 条读数方向只取 0/1/2，加 +22 后为 22/23/24，全部落入 1 号箱 [11.25,33.75)
    batch = [{"ts_utc": hour_ts + 60 + i * 10, "direction": i % 3} for i in range(8)]
    r = client.post("/api/backfill-batches", json=backfill_body(station, batch))
    assert r.status_code == 200, r.text
    dist = client.get(f"/api/distributions/monthly?station_id={station}&month={MONTH}").json()
    assert dist["total"] == 8
    assert dist["counts"][1] == 8
    assert sum(dist["counts"]) == 8


def test_backfill_write_failure_rolls_back_all_readings_and_counts(client, monkeypatch):
    station = "BF-FAIL"
    client.post("/api/stations", json={"id": station})
    batch = [{"ts_utc": T + 60000 + i * 10,
              "direction": [0, 90, 200][i % 3]} for i in range(10)]

    original = services._persist_new_reading
    calls = {"n": 0}

    def flaky_persist(conn, station_id, ts_utc, direction, now):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("injected backfill write failure")
        return original(conn, station_id, ts_utc, direction, now)

    monkeypatch.setattr(services, "_persist_new_reading", flaky_persist)
    with TestClient(app, raise_server_exceptions=False) as failing_client:
        r = failing_client.post("/api/backfill-batches",
                                json=backfill_body(station, batch))
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"

    # 事务回滚：第一批已“写入”的第一条也消失，月分布为 0
    assert raw_count(client, station) == 0
    dist = client.get(f"/api/distributions/monthly?station_id={station}&month={MONTH}").json()
    assert dist["total"] == 0 and sum(dist["counts"]) == 0

    # 故障排除后同一批可成功受理
    monkeypatch.undo()
    r = client.post("/api/backfill-batches", json=backfill_body(station, batch))
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 10
    assert raw_count(client, station) == 10
    assert dist_total(client, station) == 10


# --------------------------------------------------------------------------- #
# 并发：补档处置期间普通报送仍可完成且不丢计数
# --------------------------------------------------------------------------- #

def test_backfill_and_concurrent_reports_all_accepted(client):
    station = "BF-CONC"
    client.post("/api/stations", json={"id": station})
    # 预置 60 条历史（秒差 5），让重放扫描有实际数据
    seed_dirs = [i % 360 for i in range(60)]
    seed_gaps = [5] * 59
    seed = pattern_payload(T, dirs=seed_dirs, gaps=seed_gaps, station=station)
    r = client.post("/api/reports", json={"readings": seed})
    assert r.status_code == 200 and r.json()["inserted"] == 60

    # 补档批次：12 条全新时刻、独特模式（与预置历史不同形）
    bf_rows = pattern_payload(T + 100000, station=station)
    bf_readings = [BackfillReadingIn(ts_utc=row["ts_utc"], direction=row["direction"])
                   for row in bf_rows]
    bf_batch = BackfillBatchIn(station_id=station, readings=bf_readings)

    errors: list[Exception] = []

    def run_backfill():
        try:
            return services.submit_backfill(bf_batch)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
            raise

    def run_report(i: int):
        batch = ReportBatchIn(readings=[ReadingItemIn(
            station_id=station, ts_utc=T + 20000 + i, direction=i % 360)])
        return services.submit_report(batch)

    with ThreadPoolExecutor(max_workers=8) as pool:
        bf_future = pool.submit(run_backfill)
        report_results = list(pool.map(run_report, range(30)))
        bf_result = bf_future.result(timeout=30)

    assert errors == []
    assert bf_result["inserted"] == 12
    assert sum(r["inserted"] for r in report_results) == 30

    expected_total = 60 + 12 + 30
    assert raw_count(client, station) == expected_total
    assert dist_total(client, station) == expected_total
