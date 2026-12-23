"""反馈草稿与本机存储：写了一半的反馈别丢，回执同文件持久化。

落 ``config/session/feedback.json``（运行态，不是配置）：包含 ``items``（回执列表）
与 ``draft``（未提交草稿，提交成功后清除）。首次访问时若旧目录
``config/session/feedback/{receipts.json,draft.json}`` 存在，自动迁移合并并清理旧目录。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from loguru import logger

from ..json_files import formatted_json


def feedback_path() -> Path:
    from ...constants import SESSION_CONFIG_DIR
    return SESSION_CONFIG_DIR / "feedback.json"


def _legacy_feedback_dir() -> Path:
    return feedback_path().parent / "feedback"


def _migrate_legacy_dir(target: Path) -> dict[str, Any] | None:
    legacy_dir = _legacy_feedback_dir()
    if not legacy_dir.is_dir():
        return None
    legacy_receipts = legacy_dir / "receipts.json"
    legacy_draft = legacy_dir / "draft.json"
    if not legacy_receipts.is_file() and not legacy_draft.is_file():
        return None

    merged: dict[str, Any] = {}
    if legacy_receipts.is_file():
        try:
            raw_r = json.loads(legacy_receipts.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_r = {}
        items = raw_r.get("items") if isinstance(raw_r, dict) else raw_r
        if isinstance(items, list) and items:
            merged["items"] = items

    if legacy_draft.is_file():
        try:
            raw_d = json.loads(legacy_draft.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_d = {}
        if isinstance(raw_d, dict) and raw_d:
            merged["draft"] = raw_d

    try:
        if merged:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(formatted_json(merged), encoding="utf-8", newline="\n")
        legacy_receipts.unlink(missing_ok=True)
        legacy_draft.unlink(missing_ok=True)
        if not any(legacy_dir.iterdir()):
            legacy_dir.rmdir()
    except OSError as error:
        logger.warning("旧版反馈目录迁移失败：{}", error)
    return merged


def load_feedback_store() -> dict[str, Any]:
    """读取 ``feedback.json``；缺失时自动迁移旧 ``feedback/`` 目录。"""
    path = feedback_path()
    if not path.is_file():
        migrated = _migrate_legacy_dir(path)
        return migrated if isinstance(migrated, dict) else {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_feedback_store(store: dict[str, Any]) -> None:
    """写入 ``feedback.json``；若内容全空则清理文件。"""
    path = feedback_path()
    cleaned: dict[str, Any] = {}
    items = store.get("items")
    if isinstance(items, list) and items:
        cleaned["items"] = items
    draft_data = store.get("draft")
    if isinstance(draft_data, dict) and draft_data:
        cleaned["draft"] = draft_data
    try:
        if not cleaned:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(formatted_json(cleaned), encoding="utf-8", newline="\n")
    except OSError as error:
        logger.warning("反馈数据保存失败：{}", error)


def load_draft() -> dict:
    """读取草稿；不存在或损坏时返回空 dict（损坏不该挡住打开对话框）。"""
    raw = load_feedback_store().get("draft")
    return dict(raw) if isinstance(raw, dict) else {}


def save_draft(data: dict) -> None:
    """保存草稿；写盘失败只记日志，不打断用户。"""
    if not data:
        clear_draft()
        return
    store = load_feedback_store()
    store["draft"] = dict(data)
    save_feedback_store(store)


def clear_draft() -> None:
    """删除草稿（提交成功或用户清空时）。"""
    store = load_feedback_store()
    if "draft" in store:
        store.pop("draft", None)
        save_feedback_store(store)
