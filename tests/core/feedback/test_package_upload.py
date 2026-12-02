"""客户端诊断包上传协议：本地 HTTP + 内存对象存储，不连真实 R2。"""
from __future__ import annotations

import hashlib
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import pytest

from lvjiang.core.feedback import client as feedback_client
from lvjiang.core.feedback.client import OutgoingAttachment


def _new_format_zip(package_type: str = "task_dump") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("meta.jsonl", json.dumps({
            "record": "session", "package_type": package_type,
        }) + "\n")
        zf.writestr("frames/0001.webp", b"RIFF....WEBP")
    return buf.getvalue()


class _Store:
    def __init__(self) -> None:
        self.tickets: dict[str, dict] = {}
        self.objects: dict[str, bytes] = {}
        self.attachments: dict[tuple[str, int], dict] = {}
        self.submissions: dict[str, dict] = {}
        self.r2 = True
        self.submit_calls = 0
        self.put_authorization = ""


def _handler(store: _Store):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A003
            return

        def _json(self, payload: dict, status: int = 200) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            body = self._read_json()
            if path == "/api/feedback/submit":
                store.submit_calls += 1
                key = body.get("submission_key") or ""
                if key and key in store.submissions:
                    prev = store.submissions[key]
                    self._json({**prev, "idempotent": True})
                    return
                fid = f"F-20260101-00{store.submit_calls:06d}"
                ticket = f"ticket-{store.submit_calls:02d}" + "ab" * 20
                record = {"id": fid, "ticket": ticket,
                          "declared": len(body.get("attachments") or []),
                          "received": 0}
                store.tickets[fid] = {**record, "key": key}
                if key:
                    store.submissions[key] = record
                self._json(record)
                return
            if path == "/api/feedback/attach":
                fid, ticket, seq = body["id"], body["ticket"], int(body["seq"])
                if store.tickets[fid]["ticket"] != ticket:
                    self._json({"error": "unauthorized"}, 401)
                    return
                store.attachments[(fid, seq)] = body
                self._json({"stored": True, "received": len(store.attachments),
                            "declared": store.tickets[fid]["declared"]})
                return
            if path == "/api/feedback/package/init":
                if not store.r2:
                    self._json({"error": "r2_unavailable"}, 503)
                    return
                fid, ticket = body["id"], body.get("ticket") or ""
                record = store.tickets[fid]
                bearer = self.headers.get("authorization") or ""
                ticket_ok = bool(ticket) and record["ticket"] == ticket
                bearer_ok = bool(record.get("owner_token")) and bearer == f"Bearer {record['owner_token']}"
                if not ticket_ok and not bearer_ok:
                    self._json({"error": "unauthorized"}, 401)
                    return
                seq = int(body["seq"])
                existing = store.attachments.get((fid, seq))
                if existing and existing.get("sha256") == body["sha256"] and existing.get("r2_key"):
                    self._json({"already_complete": True, "seq": seq, "received": 1,
                                "declared": store.tickets[fid]["declared"]})
                    return
                if existing and existing.get("sha256") != body["sha256"] and existing.get("r2_key"):
                    self._json({"error": "sha_mismatch"}, 409)
                    return
                self._json({
                    "already_complete": False,
                    "seq": seq,
                    "put_url": "/api/feedback/package/upload",
                    "put_method": "PUT",
                    "put_headers": {
                        "content-type": "application/zip",
                        "x-feedback-id": fid,
                        **({"x-feedback-ticket": ticket} if ticket else {}),
                        "x-feedback-seq": str(seq),
                        "x-feedback-sha256": body["sha256"],
                    },
                    "object_key": f"feedback/{fid}/packages/{seq}/{body['sha256']}.zip",
                    "expires_in": 3600,
                })
                return
            if path == "/api/feedback/package/complete":
                fid, ticket, seq = body["id"], body["ticket"], int(body["seq"])
                key = f"feedback/{fid}/packages/{seq}/{body['sha256']}.zip"
                if key not in store.objects:
                    self._json({"error": "not_found"}, 404)
                    return
                data = store.objects[key]
                if hashlib.sha256(data).hexdigest() != body["sha256"] or len(data) != body["size"]:
                    self._json({"error": "sha_mismatch"}, 409)
                    return
                store.attachments[(fid, seq)] = {
                    "kind": "diagnostic_bundle", "sha256": body["sha256"],
                    "size": body["size"], "r2_key": key,
                }
                self._json({"stored": True, "received": len(store.attachments),
                            "declared": store.tickets[fid]["declared"],
                            "package_type": body.get("package_type") or ""})
                return
            self._json({"error": "not_found"}, 404)

        def do_PUT(self) -> None:  # noqa: N802
            if urlparse(self.path).path != "/api/feedback/package/upload":
                self._json({"error": "not_found"}, 404)
                return
            if not store.r2:
                self._json({"error": "r2_unavailable"}, 503)
                return
            length = int(self.headers.get("content-length") or 0)
            data = self.rfile.read(length)
            fid = self.headers.get("x-feedback-id")
            ticket = self.headers.get("x-feedback-ticket")
            seq = self.headers.get("x-feedback-seq")
            expected = self.headers.get("x-feedback-sha256")
            record = store.tickets.get(fid, {})
            bearer = self.headers.get("authorization") or ""
            store.put_authorization = bearer
            ticket_ok = bool(ticket) and record.get("ticket") == ticket
            bearer_ok = bool(record.get("owner_token")) and bearer == f"Bearer {record['owner_token']}"
            if not ticket_ok and not bearer_ok:
                self._json({"error": "unauthorized"}, 401)
                return
            digest = hashlib.sha256(data).hexdigest()
            if digest != expected:
                self._json({"error": "sha_mismatch"}, 400)
                return
            key = f"feedback/{fid}/packages/{seq}/{digest}.zip"
            store.objects[key] = data
            self._json({"stored": True, "sha256": digest, "size": len(data), "object_key": key})

    return Handler


@pytest.fixture()
def package_server(monkeypatch):
    store = _Store()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(store))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    monkeypatch.setattr(feedback_client, "SERVICE_BASE", f"http://{host}:{port}")
    monkeypatch.setattr(feedback_client, "access_token", lambda: "")
    try:
        yield store
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_submit_uploads_screenshots_then_diagnostic_bundle(package_server, tmp_path):
    zip_bytes = _new_format_zip("live_dump")
    zip_path = tmp_path / "pack.zip"
    zip_path.write_bytes(zip_bytes)
    shot = OutgoingAttachment(name="a.png", kind="screenshot", mime="image/png", data=b"pngdata")
    result = feedback_client.submit_feedback(
        kind="bug", title="标题", body="描述正文要够长", email="user@example.com",
        attachments=[shot], package=zip_path, package_type="live_dump",
        submission_key="k" * 16,
    )
    assert result.id.startswith("F-")
    assert result.complete
    assert result.declared == 2
    assert result.uploaded == 2
    store = package_server
    assert len(store.objects) == 1
    key = next(iter(store.objects))
    assert store.objects[key] == zip_bytes
    assert (result.id, 1) in store.attachments
    assert store.attachments[(result.id, 2)]["kind"] == "diagnostic_bundle"


def test_submission_key_avoids_duplicate_tickets(package_server, tmp_path):
    zip_bytes = _new_format_zip()
    key = "idempotent-key-0001"
    first = feedback_client.submit_feedback(
        kind="bug", title="标题", body="描述正文要够长", email="user@example.com",
        package=zip_bytes, submission_key=key,
    )
    second = feedback_client.submit_feedback(
        kind="bug", title="另一个标题", body="描述正文要够长", email="user@example.com",
        package=zip_bytes, submission_key=key,
    )
    assert first.id == second.id
    assert first.ticket == second.ticket
    assert package_server.submit_calls == 2
    assert len(package_server.submissions) == 1


def test_r2_unavailable_fails_package_but_keeps_ticket_and_screenshots(package_server):
    package_server.r2 = False
    shot = OutgoingAttachment(name="a.png", kind="screenshot", mime="image/png", data=b"pngdata")
    result = feedback_client.submit_feedback(
        kind="bug", title="标题", body="描述正文要够长", email="user@example.com",
        attachments=[shot], package=_new_format_zip(),
    )
    assert result.id.startswith("F-")
    assert not result.complete
    assert result.uploaded == 1
    assert result.declared == 2
    assert result.failures[0].name == "diagnostic_bundle.zip"
    assert "诊断包存储暂不可用" in result.failures[0].message
    assert package_server.objects == {}


def test_package_retry_completes_after_init_already_stored(package_server):
    zip_bytes = _new_format_zip()
    result = feedback_client.submit_feedback(
        kind="bug", title="标题", body="描述正文要够长", email="user@example.com",
        package=zip_bytes, package_name="diag.zip", package_type="task_dump",
    )
    assert result.complete
    # 再次 complete / already_complete 路径
    feedback_client.upload_diagnostic_package(
        result.id, result.ticket, zip_bytes, seq=1, name="diag.zip",
        package_type="task_dump")
    assert len(package_server.objects) == 1


def test_logged_in_upload_without_local_ticket_sends_bearer(package_server, monkeypatch):
    created = feedback_client.submit_feedback(
        kind="bug", title="标题", body="描述正文要够长", email="user@example.com",
    )
    package_server.tickets[created.id]["owner_token"] = "session-token"
    monkeypatch.setattr(feedback_client, "access_token", lambda: "session-token")
    feedback_client.upload_diagnostic_package(
        created.id, "", _new_format_zip(), seq=1, name="diag.zip", package_type="task_dump")
    assert package_server.put_authorization == "Bearer session-token"
    assert len(package_server.objects) == 1
