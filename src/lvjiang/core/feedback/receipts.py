"""本机反馈回执：提交成功后保存编号与 ticket，供「我的反馈」查阅与补传。

落在 ``config/session/feedback/receipts.json``，与草稿同目录，属于运行态，
不随云同步上传。界面只展示编号，不把 ticket 明文摊在列表上。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping

from loguru import logger

from ..json_files import formatted_json
from . import draft


def receipts_path():
    return draft.draft_dir() / "receipts.json"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def load_receipts() -> list[dict[str, Any]]:
    """读取本机回执；损坏或缺文件时返回空列表，不挡住打开「我的反馈」。"""
    try:
        data = json.loads(receipts_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        items = data.get("items")
    elif isinstance(data, list):
        items = data
    else:
        return []
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict) and item.get("id") and item.get("ticket"):
            out.append(item)
    return out


def save_receipt(
    *,
    feedback_id: str,
    ticket: str,
    title: str = "",
    kind: str = "",
    created_at: str = "",
) -> None:
    """写入或更新一条回执。写盘失败只记日志。"""
    if not feedback_id or not ticket:
        return
    items = load_receipts()
    record = {
        "id": feedback_id,
        "ticket": ticket,
        "title": title,
        "kind": kind,
        "created_at": created_at or _now(),
        "last_read_reply_id": "",
        "last_read_at": "",
    }
    updated = False
    for index, item in enumerate(items):
        if item.get("id") == feedback_id:
            record["last_read_reply_id"] = item.get("last_read_reply_id") or ""
            record["last_read_at"] = item.get("last_read_at") or ""
            if not title:
                record["title"] = item.get("title") or ""
            items[index] = record
            updated = True
            break
    if not updated:
        items.insert(0, record)
    _write(items)


def mark_local_read(feedback_id: str, reply_id: str = "") -> None:
    items = load_receipts()
    changed = False
    for item in items:
        if item.get("id") == feedback_id:
            item["last_read_reply_id"] = reply_id
            item["last_read_at"] = _now()
            changed = True
            break
    if changed:
        _write(items)


def ticket_for(feedback_id: str) -> str:
    for item in load_receipts():
        if item.get("id") == feedback_id:
            return str(item.get("ticket") or "")
    return ""


def receipt_payloads() -> list[dict[str, str]]:
    """发给服务端 list/unread 的凭据子集，不含标题等展示字段。"""
    return [{"id": item["id"], "ticket": item["ticket"]} for item in load_receipts()]


def _write(items: list[dict[str, Any]]) -> None:
    path = receipts_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(formatted_json({"items": items}), encoding="utf-8", newline="\n")
    except OSError as error:
        logger.warning("反馈回执保存失败：{}", error)


def apply_local_unread(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """用本机 last_read_reply_id 清掉已经看过、且没有更新回复的未读标记。"""
    last_read = {
        str(item.get("id") or ""): str(item.get("last_read_reply_id") or "")
        for item in load_receipts()
        if item.get("id")
    }
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        fid = str(entry.get("id") or "")
        latest = str(entry.get("latest_reply_id") or "")
        seen = last_read.get(fid) or ""
        if fid and seen and latest and seen == latest:
            entry["unread_replies"] = 0
        out.append(entry)
    return out


def adjust_unread(data: Mapping[str, Any] | None) -> dict[str, Any]:
    """把服务端未读结果与本机已读对齐，供启动检查和菜单角标使用。"""
    raw = data if isinstance(data, dict) else {}
    items = apply_local_unread(
        [item for item in (raw.get("items") or []) if isinstance(item, dict)])
    visible = [item for item in items if int(item.get("unread_replies") or 0) > 0]
    return {
        "count": sum(int(item.get("unread_replies") or 0) for item in visible),
        "items": visible,
    }
