"""任务历史核心仓储与旧库迁移模块（零 Qt 依赖）。"""
from .repository import (
    CURRENT_SCHEMA_VERSION,
    SCHEMA,
    TaskHistoryRepository,
    default_db_path,
    migrate_legacy_history_db,
)

__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "SCHEMA",
    "TaskHistoryRepository",
    "default_db_path",
    "migrate_legacy_history_db",
]
