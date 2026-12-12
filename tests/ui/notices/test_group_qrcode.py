"""首次打开扫码窗口自动异步获取，已有缓存时不自动联网。"""
from lvjiang.core.qrcode import cache as qr_cache
from lvjiang.core.qrcode import group as group_qrcode
from lvjiang.ui.async_ops import AsyncTaskScope
from lvjiang.ui.notices.feedback_dialog import GroupQrDialog


def test_dialog_starts_download_only_without_cache(qapp, tmp_path, monkeypatch):
    temp = tmp_path / "temp"
    monkeypatch.setattr(qr_cache, "temp_cache_directory", lambda: temp)
    monkeypatch.setattr("lvjiang.constants.SESSION_CONFIG_DIR", tmp_path / "session")
    started = []
    monkeypatch.setattr(
        AsyncTaskScope,
        "run",
        lambda self, fn, **kwargs: started.append(kwargs.get("key")) or 1,
    )
    dialog = GroupQrDialog()
    assert len(started) == 1
    dialog._on_refresh_error("无法访问 URL，请检查网络")
    assert dialog._status_label.text() == "无法访问 URL，请检查网络"
    dialog.close()
    temp.mkdir(parents=True, exist_ok=True)
    (temp / group_qrcode.FILENAME).write_bytes(b"cached")
    cached = GroupQrDialog()
    assert len(started) == 1
    cached.close()
