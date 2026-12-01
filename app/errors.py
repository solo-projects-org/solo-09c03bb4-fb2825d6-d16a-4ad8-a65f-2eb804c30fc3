"""业务异常与 HTTP 状态码映射。"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    status_code: int = 400
    code: str = "bad_request"

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"


class ReadingConflictError(ConflictError):
    """同点同秒但风向不同：整批退回。"""

    code = "reading_conflict"


class BackfillReplayError(ConflictError):
    """补档批次与 24 小时内一段已受理历史的“风向顺序+相邻秒差”完全一致。

    典型成因：风向标断电重启后，把缓存里的旧读数换成新时刻又报了一遍。
    整批退回，并在 details 中指出命中历史片段的首末秒。
    """

    code = "backfill_replay_detected"


class BatchStateConflictError(ConflictError):
    """更正批次状态不允许当前操作（如重复应用、已应用后撤销）。"""

    code = "batch_state_conflict"


class ValidationDomainError(AppError):
    status_code = 422
    code = "invalid_value"
