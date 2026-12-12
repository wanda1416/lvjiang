"""传输层标识应用，并区分服务授权拒绝与边缘层 403。"""
import io
import json
from urllib.error import HTTPError

import pytest

from lvjiang.core.config import content_service


class _Response:
    def __init__(self, body: bytes):
        self._stream = io.BytesIO(body)

    def read(self, amt: int | None = None) -> bytes:
        return self._stream.read(-1 if amt is None else amt)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_identifies_application_and_distinguishes_edge_from_authorization_error(monkeypatch):
    response = b'{"accepted":true}'

    def fake_urlopen(request, *, timeout, follow_redirects=True):
        assert request.get_header("User-agent")
        assert not request.get_header("User-agent").startswith("Python-urllib")
        # 内容服务必须禁用重定向跟随（原 NoRedirect 的语义）。
        assert follow_redirects is False
        if response.startswith(b'{"accepted"'):
            return _Response(response)
        raise HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(response))

    monkeypatch.setattr(content_service, "urlopen", fake_urlopen)
    assert content_service.request_json("https://service.example.invalid", "/v1/key", {}) == {"accepted": True}
    response = b'error code: 1010'
    with pytest.raises(content_service.ServiceError) as edge:
        content_service.request_json("https://service.example.invalid", "/v1/key", {})
    assert edge.value.status == 403 and edge.value.code == ""
    response = json.dumps({"error": "forbidden", "reason": "license_disabled"}).encode("utf-8")
    with pytest.raises(content_service.ServiceError) as denial:
        content_service.request_json("https://service.example.invalid", "/v1/key", {})
    assert denial.value.code == "forbidden"
    assert denial.value.reason == "license_disabled"
