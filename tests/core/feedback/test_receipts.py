"""本机反馈回执：提交凭据落盘，列表不依赖明文展示。"""
from __future__ import annotations

from lvjiang.core.feedback import draft as feedback_draft
from lvjiang.core.feedback import receipts as feedback_receipts


def test_save_and_load_receipts_keep_ticket_for_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path)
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
    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path)
    path = tmp_path / "receipts.json"
    path.write_text("{not-json", encoding="utf-8")
    assert feedback_receipts.load_receipts() == []


def test_adjust_unread_drops_locally_read_latest_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path)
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
    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path)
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

    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path)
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
