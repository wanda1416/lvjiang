"""二维码缓存：落在 config/session/_cache，客户端目录不可写时退回系统临时目录。"""
from urllib.error import URLError

import pytest

from lvjiang.core.qrcode import cache as qr_cache
from lvjiang.core.qrcode import group as group_qrcode


@pytest.fixture
def caches(tmp_path, monkeypatch):
    """把两个候选位置都指到 tmp_path：_cache 为主、系统临时目录兜底。"""
    temp = tmp_path / "temp"
    session = tmp_path / "session"
    monkeypatch.setattr(qr_cache, "temp_cache_directory", lambda: temp)
    monkeypatch.setattr("lvjiang.constants.SESSION_CONFIG_DIR", session)
    return temp, session


def test_missing_cache_downloads_once_then_works_offline(caches, monkeypatch):
    temp, session = caches
    calls = []
    def download():
        calls.append(True)
        return b"image"
    monkeypatch.setattr(group_qrcode, "fetch_qrcode_bytes", download)
    assert group_qrcode.load_qrcode_bytes() == b"image"
    assert (session / "_cache" / group_qrcode.FILENAME).read_bytes() == b"image"
    # 首选位置可写时不该再用兜底目录。
    assert not temp.exists()
    monkeypatch.setattr(group_qrcode, "fetch_qrcode_bytes", lambda: pytest.fail("已有缓存不应联网"))
    assert group_qrcode.load_qrcode_bytes() == b"image"
    assert len(calls) == 1


def test_unwritable_client_cache_falls_back_to_temp(caches, monkeypatch):
    temp, session = caches
    # session 被占成文件，_cache 目录必然创建失败——模拟只读/受限的客户端目录。
    session.write_bytes(b"blocker")
    monkeypatch.setattr(group_qrcode, "fetch_qrcode_bytes", lambda: b"image")
    assert group_qrcode.load_qrcode_bytes() == b"image"
    assert (temp / group_qrcode.FILENAME).read_bytes() == b"image"
    monkeypatch.setattr(group_qrcode, "fetch_qrcode_bytes", lambda: pytest.fail("已有缓存不应联网"))
    assert group_qrcode.load_qrcode_bytes() == b"image"


def test_network_failure_identifies_url_and_does_not_create_cache(caches, monkeypatch):
    temp, session = caches
    def unavailable(*_args, **_kwargs):
        raise URLError("offline")
    monkeypatch.setattr("lvjiang.core.qrcode.image.urlopen", unavailable)
    with pytest.raises(group_qrcode.QrCodeError, match="请检查网络") as failure:
        group_qrcode.load_qrcode_bytes()
    assert group_qrcode.QRCODE_URL in str(failure.value)
    assert not (temp / group_qrcode.FILENAME).exists()
    assert not (session / "_cache" / group_qrcode.FILENAME).exists()
