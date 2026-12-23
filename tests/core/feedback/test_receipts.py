"""本机反馈回执与草稿：共用 feedback.json 落盘，并兼容迁移旧 feedback/ 目录。"""
from __future__ import annotations

import json

from lvjiang.core.feedback import draft as feedback_draft
from lvjiang.core.feedback import receipts as feedback_receipts


def test_save_and_load_receipts_keep_ticket_for_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback_draft, "feedback_path", lambda: tmp_path / "feedback.json")
    feedback_receipts.save_receipt(
        feedback_id="F-20261203-aaaaaaaa", ticket="t" * 48, title="闪退")
    items = feedback_receipts.load_receipts()
    assert items[0]["id"] == "F-20261203-aaaaaaaa"
    assert items[0]["ticket"] == "t" * 48
    assert feedback_receipts.ticket_for("F-20261203-aaaaaaaa") == "t" * 48
    payloads = feedback_receipts.receipt_payloads()
    assert payloads == [{"id": "F-20261203-aaaaaaaa", "ticket": "t" * 48}]
    feedback_receipts.mark_local_read("F-20261203-aaaaaaaa", "reply-1")
    assert feedback_receipts.load_receipts()[0]["last_read_reply_id"] == "reply-1"


def test_corrupt_receipts_file_does_not_block_loading(tmp_path, monkeypatch):
    path = tmp_path / "feedback.json"
    monkeypatch.setattr(feedback_draft, "feedback_path", lambda: path)
    path.write_text("{not-json", encoding="utf-8")
    assert feedback_receipts.load_receipts() == []


def test_draft_and_receipts_coexist_in_feedback_json(tmp_path, monkeypatch):
    path = tmp_path / "feedback.json"
    monkeypatch.setattr(feedback_draft, "feedback_path", lambda: path)
    feedback_receipts.save_receipt(
        feedback_id="F-20261203-aaaaaaaa", ticket="t" * 48, title="闪退")
    feedback_draft.save_draft({"title": "未提交标题", "body": "内容"})
    assert feedback_draft.load_draft() == {"title": "未提交标题", "body": "内容"}
    assert len(feedback_receipts.load_receipts()) == 1

    feedback_draft.clear_draft()
    assert feedback_draft.load_draft() == {}
    assert len(feedback_receipts.load_receipts()) == 1


def test_legacy_feedback_dir_migrates_to_feedback_json(tmp_path, monkeypatch):
    target = tmp_path / "feedback.json"
    monkeypatch.setattr(feedback_draft, "feedback_path", lambda: target)
    legacy_dir = tmp_path / "feedback"
    legacy_dir.mkdir()
    (legacy_dir / "receipts.json").write_text(
        json.dumps({"items": [{"id": "F-20261202-11111111", "ticket": "k" * 48, "title": "旧回执"}]}),
        encoding="utf-8",
    )
    (legacy_dir / "draft.json").write_text(
        json.dumps({"title": "旧草稿"}),
        encoding="utf-8",
    )

    items = feedback_receipts.load_receipts()
    assert len(items) == 1
    assert items[0]["id"] == "F-20261202-11111111"
    assert feedback_draft.load_draft() == {"title": "旧草稿"}
    assert target.is_file()
    assert not legacy_dir.exists()


def test_adjust_unread_drops_locally_read_latest_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback_draft, "feedback_path", lambda: tmp_path / "feedback.json")
    feedback_receipts.save_receipt(
        feedback_id="F-20261203-aaaaaaaa", ticket="t" * 48, title="已看过")
    feedback_receipts.mark_local_read("F-20261203-aaaaaaaa", "reply-1")
    adjusted = feedback_receipts.adjust_unread({
        "count": 2,
        "items": [
            {"id": "F-20261203-aaaaaaaa", "unread_replies": 1, "latest_reply_id": "reply-1"},
            {"id": "F-20261203-bbbbbbbb", "unread_replies": 1, "latest_reply_id": "reply-2"},
        ],
    })
    assert adjusted["count"] == 1
    assert [item["id"] for item in adjusted["items"]] == ["F-20261203-bbbbbbbb"]


def test_adjust_unread_keeps_item_when_a_newer_reply_arrives(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback_draft, "feedback_path", lambda: tmp_path / "feedback.json")
    feedback_receipts.save_receipt(
        feedback_id="F-20261203-aaaaaaaa", ticket="t" * 48)
    feedback_receipts.mark_local_read("F-20261203-aaaaaaaa", "reply-1")
    adjusted = feedback_receipts.adjust_unread({
        "count": 1,
        "items": [
            {"id": "F-20261203-aaaaaaaa", "unread_replies": 1, "latest_reply_id": "reply-2"},
        ],
    })
    assert adjusted["count"] == 1
    assert adjusted["items"][0]["id"] == "F-20261203-aaaaaaaa"


def test_unread_my_feedback_consumes_local_last_read(tmp_path, monkeypatch):
    from lvjiang.core.feedback import client as feedback_client

    monkeypatch.setattr(feedback_draft, "feedback_path", lambda: tmp_path / "feedback.json")
    feedback_receipts.save_receipt(
        feedback_id="F-20261203-aaaaaaaa", ticket="t" * 48)
    feedback_receipts.mark_local_read("F-20261203-aaaaaaaa", "reply-1")

    def fake_post(path, payload, **kwargs):
        assert path == "/api/feedback/mine/unread"
        return {
            "count": 1,
            "items": [{
                "id": "F-20261203-aaaaaaaa",
                "unread_replies": 1,
                "latest_reply_id": "reply-1",
            }],
        }

    monkeypatch.setattr(feedback_client, "_post", fake_post)
    data = feedback_client.unread_my_feedback(token="")
    assert data["count"] == 0
    assert data["items"] == []
