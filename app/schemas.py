"""Pydantic 请求模型。角度/秒数均使用 StrictInt，拒绝 12.5、"12" 之类。"""

from __future__ import annotations

from typing import List, Optional, Union

from pydantic import BaseModel, Field, StrictInt, StrictStr, model_validator


class StationIn(BaseModel):
    id: StrictStr = Field(min_length=1, max_length=64, description="测点编号，如 MG-W01")
    name: StrictStr = Field(default="", max_length=128)
    location: StrictStr = Field(default="", max_length=256)


class ReadingIn(BaseModel):
    """单条读数：测点 + UTC 秒 + 原始风向（0~359 整数，正北 0 顺时针）。"""

    station_id: StrictStr = Field(min_length=1, max_length=64)
    ts_utc: StrictInt = Field(ge=0, le=4_102_444_800, description="Unix UTC 秒")
    direction: StrictInt = Field(ge=0, le=359)


class ReadingItemIn(BaseModel):
    """批次内单条；station_id 可省略，由批次顶层 station_id 补齐。"""

    station_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=64)
    ts_utc: StrictInt = Field(ge=0, le=4_102_444_800)
    direction: StrictInt = Field(ge=0, le=359)


class ReportBatchIn(BaseModel):
    """报送批次。

    两种写法都支持：
    1) {"readings": [{"station_id": "S1", "ts_utc": ..., "direction": 12}, ...]}
    2) {"station_id": "S1", "readings": [{"ts_utc": ..., "direction": 12}, ...]}
    """

    station_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=64)
    readings: List[ReadingItemIn] = Field(min_length=1, max_length=20000)

    @model_validator(mode="after")
    def _ensure_station_present(self) -> "ReportBatchIn":
        if self.station_id is None and any(item.station_id is None for item in self.readings):
            raise ValueError("每条读数都需要 station_id，或在批次顶层提供 station_id")
        return self


class CorrectionItemIn(BaseModel):
    """一条偏角更正：指定测点的某个 UTC 小时 + 整数偏角（度，可负；计算时模 360）。"""

    station_id: StrictStr = Field(min_length=1, max_length=64)
    hour: Union[StrictInt, StrictStr] = Field(
        description="UTC 小时：整点起始 Unix 秒（整数）或 ISO 字符串，如 2026-11-15T08:00:00Z"
    )
    offset_deg: StrictInt = Field(description="整数偏角（度），未列出的测点/小时按 0")


class BackfillReadingIn(BaseModel):
    """补档批次内单条读数。

    与报送读数同一套严格规则：``ts_utc`` 为 UTC 秒整数，``direction`` 为 0~359
    原始风向整数。条目上的 ``station_id`` 可省略（以批次顶层 ``station_id`` 为准）；
    若携带则必须与批次测点一致——补档每批限一个测点。
    """

    station_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=64)
    ts_utc: StrictInt = Field(ge=0, le=4_102_444_800, description="Unix UTC 秒")
    direction: StrictInt = Field(ge=0, le=359, description="原始风向，正北 0，顺时针 0~359")


class BackfillBatchIn(BaseModel):
    """数据员补档批次（每批限一个测点）。

    兼容多种列表键与测点写法：
    1) ``{"station_id": "BF-01", "readings": [{"ts_utc":..,"direction":..}, ...]}``（推荐）；
    2) 顶层不给 station_id，每条读数都带相同 ``station_id``（与 /api/reports 同形）；
    3) 列表键也接受 ``items`` / ``records``（与更正批次/常见命名兼容）。

    业务约束在服务层“批内同秒去重之后”校验：去重后 8~200 条、至少 3 种原始风向；
    同秒同值去重、同秒异值整批 409；与前 24 小时历史片段序列完全同形时整批 409。
    """

    station_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=64)
    operator: StrictStr = Field(default="", max_length=64, description="数据员标识（可选，审计用）")
    note: StrictStr = Field(default="", max_length=500)
    readings: Optional[List[BackfillReadingIn]] = Field(default=None, min_length=1, max_length=2000)
    # 兼容别名：items / records 与 readings 同构；readings 优先。
    items: Optional[List[BackfillReadingIn]] = Field(default=None, min_length=1, max_length=2000)
    records: Optional[List[BackfillReadingIn]] = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def _resolve_readings_key(self) -> "BackfillBatchIn":
        if self.readings is None:
            for alt in (self.items, self.records):
                if alt:
                    self.readings = alt
                    break
        if self.readings is None:
            raise ValueError("补档批次必须包含 readings 列表（去重后需 8~200 条读数）")
        return self


class CorrectionBatchIn(BaseModel):
    operator: StrictStr = Field(default="", max_length=64, description="校准员标识（可选，审计用）")
    note: StrictStr = Field(default="", max_length=500)
    items: List[CorrectionItemIn] = Field(min_length=1, max_length=5000)


class AbortBatchIn(BaseModel):
    reason: StrictStr = Field(default="", max_length=500)
