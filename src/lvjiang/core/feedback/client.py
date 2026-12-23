"""反馈提交的 HTTP 通道：一次提交 + 逐张附件上传。

两段式是刻意的：10 张截图各 700KB，一次性 base64 会到 11MB，弱网必然超时，
而且失败一次就要重传全部。这里先提交正文与清单（几百字节），再逐张上传；
某张失败只记一条 failure，"代码里重试那张"就够了。

**服务端返回的正文永远不改变本地状态**：本模块只回结果对象或抛
:class:`FeedbackError`，不做任何自动清理存储的动作（与统计通道同理）。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import secrets
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

from loguru import logger

from ..account.transport import RETRY_DELAY_S, network_hint
from ..net.http import open_bytes, urlopen
from .limits import MAX_ATTACHMENT_BYTES, MAX_DIAGNOSTIC_BUNDLE_BYTES

#: 与账号服务同一个域，同一个 Worker。
SERVICE_BASE = "https://lvjiang.wyxj.net"
#: 自定义 UA：urllib 默认 UA 会被 Cloudflare Bot 防护在边缘 403。
USER_AGENT = "lvjiang-feedback-client"
#: 正文提交超时（用户在等结果，宁可早点失败给可行动的提示）。
SUBMIT_TIMEOUT_S = 15
#: 单个附件超时（上传体积大，弱网下放宽）。
ATTACH_TIMEOUT_S = 45
#: 诊断包直传超时（最大 64MB）。
PACKAGE_TIMEOUT_S = 180

_ERROR_MESSAGES = {
    "invalid_email": "邮箱格式不正确，填错了就没法回复你",
    "invalid_request": "提交内容不符合要求（标题最多 120 字，描述最多 6000 字）",
    "too_many_attempts": "提交过于频繁了，请稍后再试",
    "too_many_attachments": "附件数量超过上限（截图最多 10 张）",
    "attachment_too_large": "有附件超过大小上限，请减少截图张数或裁剪后重试",
    "not_found": "反馈编号不存在，可能已被删除",
    "unauthorized": "附件上传凭据已失效，请关闭对话框后重新提交",
    "service_unavailable": "反馈服务暂时不可用，请稍后再试",
    "r2_unavailable": "诊断包存储暂不可用，原包留在本机，截图和日志仍可提交；稍后可补传诊断包",
    "sha_mismatch": "诊断包与已声明的内容不一致，无法覆盖",
    "old_format": "这是旧格式诊断包，已不再支持上传",
    "invalid_package": "诊断包不是有效的新格式 ZIP（需要 meta.jsonl）",
    "package_expired": "诊断包已过期，无法下载",
    "use_package_api": "诊断包请走专用上传接口，不能当作普通附件提交",
    "seq_conflict": "该序号已被其他附件占用",
    "too_many_supplements": "这条反馈的补充说明已达上限",
    "already_claimed": "这条反馈已经归在另一个账号下",
    "stale_evidence": "证据已更新，请重新拉取后再提交决策",
    "already_decided": "该证据版本已经提交过决策",
    "outbound_blocked": "自动回复未通过出站检查",
    "status_forbidden": "不能把工单标为该状态",
    "confidence_too_low": "置信度不足，不能自动回复该结论",
}
#: 服务端明确说「这个凭据不行」以外的错误都不该被当成"内容有问题"。
_NETWORK_CODES = frozenset({"network", "service_unavailable", "rejected"})


class FeedbackError(Exception):
    """提交失败；``code`` 是服务端错误码或本地分类（network/rejected）。"""

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class OutgoingAttachment:
    """一个待上传的附件（``data`` 是**未压缩原文**）。"""

    name: str
    kind: str
    mime: str
    data: bytes

    @property
    def gzipped(self) -> bytes:
        return gzip.compress(self.data, compresslevel=6)


@dataclass(frozen=True)
class AttachmentFailure:
    """某个附件没上传成功；``seq`` 对应它在上传顺序里的位置（从 1 起）。"""

    seq: int
    name: str
    message: str


@dataclass(frozen=True)
class SubmitResult:
    """提交结果：正文一定已入库，附件可能部分失败。"""

    id: str
    ticket: str
    uploaded: int
    declared: int
    failures: tuple[AttachmentFailure, ...] = field(default=())

    @property
    def complete(self) -> bool:
        return not self.failures


def cached_access_token() -> str:
    """只读内存中已有的 access 令牌，绝不触发 ``/api/refresh``。

    启动期「检查未读反馈」与只读实例必须走本入口：
    1. 启动期主实例正在后台 ``restore()``，若网络读超时后反馈检查紧接着拿旧
       refresh 令牌再打一次 ``/api/refresh``，会直接撞出 ``invalid_credentials``
       把本地登录态清空；
    2. 只读实例严禁触发令牌轮换，否则会把同目录正在运行的主实例会话顶成 401。
    """
    try:
        from ..account import service
        return service.get_session().access_token or ""
    except Exception as error:  # noqa: BLE001 — 登录态只是附加信息
        logger.debug("反馈通道：读取缓存登录态失败，按匿名处理（{}）", error)
        return ""


def access_token() -> str:
    """当前登录态的 access 令牌；未登录或只读实例未恢复时返回空串（匿名提交用）。

    优先直接复用内存里已有的 ``access_token``；仅主实例在内存无令牌时才走
    ``AccountSession.refresh_token_for``（复用进程内刷新锁），只读实例绝不主动
    触发 ``/api/refresh`` 避免顶掉同目录主实例的会话。
    这里**不**抛错也不清本地登录态：拿不到令牌只说明「这次以匿名身份提交」。
    """
    try:
        from .. import access
        from ..account import service
        session = service.get_session()
        if session.access_token:
            return session.access_token
        if access.is_readonly():
            return ""
        return session.refresh_token_for("") or ""
    except Exception as error:  # noqa: BLE001 — 登录态只是附加信息
        logger.debug("反馈提交：取登录态失败，按匿名提交（{}）", error)
        return ""


def _post(route: str, payload: dict, *, token: str, timeout: float,
          retry: bool) -> dict:
    """发一次 JSON 请求；网络类失败按 ``retry`` 决定是否再试一次。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    attempts = 2 if retry else 1
    last: Exception | None = None
    for attempt in range(attempts):
        prepared = urlrequest.Request(SERVICE_BASE + route, data=body,
                                      headers=headers, method="POST")
        try:
            raw = open_bytes(prepared, timeout=timeout, max_bytes=1_000_001)
            return json.loads(raw.decode("utf-8"))
        except urlerror.HTTPError as exc:
            raise _http_error(exc) from None
        except (urlerror.URLError, TimeoutError, OSError, HTTPException, ValueError) as exc:
            last = exc
            if attempt + 1 < attempts:
                logger.warning("反馈通道连接失败（重试一次）：{}", exc)
                time.sleep(RETRY_DELAY_S)
    logger.warning("反馈通道连接失败（重试后仍失败）：{}", last)
    hint = network_hint(last) if isinstance(last, Exception) else "连不上反馈服务"
    raise FeedbackError(f"{hint}，请检查网络后重试", code="network") from None


def _http_error(exc: urlerror.HTTPError) -> FeedbackError:
    """把 HTTP 错误翻成可行动的中文；只有服务端给的错误码才引用其含义。"""
    code = ""
    try:
        details = json.loads(exc.read(65_536).decode("utf-8"))
        if isinstance(details, dict) and isinstance(details.get("error"), str):
            code = details["error"]
    except (ValueError, UnicodeDecodeError, OSError):
        pass
    if code and code in _ERROR_MESSAGES:
        return FeedbackError(_ERROR_MESSAGES[code], code=code)
    if exc.code >= 500:
        return FeedbackError(_ERROR_MESSAGES["service_unavailable"],
                             code=code or "service_unavailable")
    if code:
        return FeedbackError(f"反馈提交失败（{code}）", code=code)
    return FeedbackError(f"反馈服务拒绝了请求（HTTP {exc.code}），请稍后重试",
                         code="rejected")


def _manifest(attachments: Sequence[OutgoingAttachment]) -> list[dict]:
    """只发元数据：服务端据此知道「应该收到几张」，缺口在控制台直接可见。"""
    return [{
        "seq": index,
        "name": item.name,
        "kind": item.kind,
        "mime": item.mime,
        "size": len(item.data),
        "sha256": hashlib.sha256(item.data).hexdigest(),
    } for index, item in enumerate(attachments, start=1)]


def upload_attachments(
    feedback_id: str,
    ticket: str,
    attachments: Sequence[OutgoingAttachment],
    *,
    token: str = "",
    on_progress: Callable[[int, int, str], None] | None = None,
    progress_offset: int = 0,
    progress_total: int | None = None,
    emit_done: bool = True,
) -> tuple[int, tuple[AttachmentFailure, ...]]:
    """逐张上传附件，返回 ``(成功张数, 失败清单)``。

    可重复调用：``seq`` 由附件在序列里的位置决定，服务端按
    ``(feedback_id, seq)`` UPSERT，所以「重试失败的那几张」用同一份序列再跑一遍
    就是幂等的，不会堆出重复行。
    """
    failures: list[AttachmentFailure] = []
    uploaded = 0
    total = len(attachments) if progress_total is None else progress_total
    for seq, item in enumerate(attachments, start=1):
        if on_progress is not None:
            on_progress(progress_offset + uploaded, total, item.name)
        blob = item.gzipped
        if len(blob) > MAX_ATTACHMENT_BYTES:
            failures.append(AttachmentFailure(
                seq=seq, name=item.name,
                message=f"{item.name} 压缩后仍有 {len(blob) // 1024} KB，超过单件上限"))
            continue
        try:
            _post("/api/feedback/attach", {
                "id": feedback_id,
                "ticket": ticket,
                "seq": seq,
                "name": item.name,
                "kind": item.kind,
                "mime": item.mime,
                "size": len(item.data),
                "sha256": hashlib.sha256(item.data).hexdigest(),
                "gzipped": 1,
                "payload_base64": base64.b64encode(blob).decode("ascii"),
            }, token=token, timeout=ATTACH_TIMEOUT_S, retry=False)
            uploaded += 1
        except FeedbackError as error:
            logger.info("反馈附件上传失败（{}）：{}", item.name, error)
            failures.append(AttachmentFailure(seq=seq, name=item.name, message=str(error)))
    if on_progress is not None and emit_done:
        on_progress(progress_offset + uploaded, total, "")
    return uploaded, tuple(failures)


def new_submission_key() -> str:
    """一次性高熵幂等键：同一键重试 submit 不会再建票。"""
    return secrets.token_hex(16)


def _package_bytes(package: Path | bytes) -> bytes:
    if isinstance(package, (bytes, bytearray, memoryview)):
        data = bytes(package)
    else:
        data = Path(package).read_bytes()
    if not data:
        raise FeedbackError("诊断包是空文件，无法上传", code="invalid_package")
    if len(data) > MAX_DIAGNOSTIC_BUNDLE_BYTES:
        raise FeedbackError(
            f"诊断包有 {len(data) / 1_000_000:.1f} MB，超过 64MB 上限",
            code="attachment_too_large")
    return data


def _package_url(put_url: str) -> str:
    if put_url.startswith("https://") or put_url.startswith("http://"):
        return put_url
    if put_url.startswith("/"):
        return SERVICE_BASE + put_url
    return SERVICE_BASE + "/" + put_url


def _put_bytes(url: str, data: bytes, *, headers: dict[str, str],
               timeout: float) -> dict:
    """把 ZIP 字节 PUT 到一次性上传 URL；响应可以是 JSON 或空 2xx。"""
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **headers}
    prepared = urlrequest.Request(url, data=data, headers=req_headers, method="PUT")
    try:
        with urlopen(prepared, timeout=timeout) as response:
            raw = response.read(1_000_001).decode("utf-8")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
    except urlerror.HTTPError as exc:
        raise _http_error(exc) from None
    except (urlerror.URLError, TimeoutError, OSError, HTTPException, ValueError) as exc:
        hint = network_hint(exc) if isinstance(exc, Exception) else "连不上反馈服务"
        raise FeedbackError(f"{hint}，请检查网络后重试", code="network") from None


def _same_service(url: str) -> bool:
    """相对路径和本服务绝对地址才附带登录令牌；第三方预签名 URL 不能加 Authorization。"""
    if url.startswith("/"):
        return True
    base = SERVICE_BASE.rstrip("/")
    return url == base or url.startswith(base + "/")


def upload_diagnostic_package(
    feedback_id: str,
    ticket: str,
    package: Path | bytes,
    *,
    seq: int,
    name: str = "diagnostic_bundle.zip",
    package_type: str = "",
    token: str | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    progress_offset: int = 0,
    progress_total: int | None = None,
) -> None:
    """按 init → PUT → complete 上传一个新格式诊断包（不走 attach）。"""
    auth = token if token is not None else access_token()
    data = _package_bytes(package)
    digest = hashlib.sha256(data).hexdigest()
    total = 1 if progress_total is None else progress_total
    if on_progress is not None:
        on_progress(progress_offset, total, name)
    init_body: dict = {
        "id": feedback_id,
        "ticket": ticket,
        "seq": seq,
        "sha256": digest,
        "size": len(data),
        "name": name,
    }
    if package_type:
        init_body["package_type"] = package_type
    init = _post("/api/feedback/package/init", init_body, token=auth,
                 timeout=SUBMIT_TIMEOUT_S, retry=True)
    if init.get("already_complete"):
        if on_progress is not None:
            on_progress(progress_offset + 1, total, "")
        return
    headers = dict(init.get("put_headers") or {})
    if ticket and "x-feedback-ticket" not in headers:
        headers["x-feedback-ticket"] = ticket
    put_url = _package_url(str(init.get("put_url") or "/api/feedback/package/upload"))
    if auth and _same_service(put_url) and not any(
        key.lower() == "authorization" for key in headers
    ):
        headers["Authorization"] = f"Bearer {auth}"
    _put_bytes(put_url, data, headers=headers, timeout=PACKAGE_TIMEOUT_S)
    _post("/api/feedback/package/complete", {
        "id": feedback_id,
        "ticket": ticket,
        "seq": int(init.get("seq") or seq),
        "sha256": digest,
        "size": len(data),
        "name": name,
        "package_type": package_type,
    }, token=auth, timeout=SUBMIT_TIMEOUT_S, retry=True)
    if on_progress is not None:
        on_progress(progress_offset + 1, total, "")


def submit_feedback(
    *,
    kind: str,
    title: str,
    body: str,
    email: str,
    fields: dict | None = None,
    env: dict | None = None,
    attachments: Iterable[OutgoingAttachment] = (),
    package: Path | bytes | None = None,
    package_name: str = "diagnostic_bundle.zip",
    package_type: str = "",
    submission_key: str = "",
    on_progress: Callable[[int, int, str], None] | None = None,
    token: str | None = None,
) -> SubmitResult:
    """提交一条反馈：正文先落库，附件随后逐张上传；诊断包走 R2 协议。

    Args:
        kind: 分类 key（见 ``kinds.FEEDBACK_KINDS``）。
        title: 标题（≤120 字）。
        body: 描述正文（≤6000 字）。
        email: **必填**，用于补充通知；回复也可在「我的反馈」中查看。
        fields: 类型专属字段（复现步骤等），全部可选。
        env: 环境快照，见 :func:`payload.collect_environment`。
        attachments: 截图 / 日志等 D1 附件，顺序即 seq。
        package: 可选的本地新格式诊断包（路径或已读字节），声明为
            ``kind=diagnostic_bundle`` 后走 init/PUT/complete。
        package_name: 诊断包展示名。
        package_type: ``memory_export`` / ``task_dump`` / ``live_dump``。
        submission_key: 一次性幂等键；缺省自动生成（仅本次调用内复用）。
        on_progress: ``(已上传, 总数, 当前名称)`` 回调，供 UI 更新进度。
        token: 指定 access 令牌；缺省自动取当前登录态（取不到即匿名）。

    Raises:
        FeedbackError: 正文没能入库（附件失败不算，见 ``result.failures``）。
    """
    items = list(attachments)
    manifest = _manifest(items)
    package_seq = 0
    if package is not None:
        data = _package_bytes(package)
        package_seq = len(items) + 1
        manifest.append({
            "seq": package_seq,
            "name": package_name,
            "kind": "diagnostic_bundle",
            "mime": "application/zip",
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
        package = data
    payload = {
        "kind": kind,
        "title": title,
        "body": body,
        "email": email,
        "fields": fields or {},
        "env": env or {},
        "attachments": manifest,
        "submission_key": submission_key or new_submission_key(),
    }
    auth = token if token is not None else access_token()
    created = _post("/api/feedback/submit", payload, token=auth,
                    timeout=SUBMIT_TIMEOUT_S, retry=True)
    feedback_id = str(created.get("id") or "")
    ticket = str(created.get("ticket") or "")
    if not feedback_id or not ticket:
        raise FeedbackError("反馈服务响应不完整，请稍后重试", code="service_unavailable")
    declared = len(manifest)
    uploaded, failures = upload_attachments(
        feedback_id, ticket, items, token=auth, on_progress=on_progress,
        progress_total=declared, emit_done=(package is None),
    )
    if package is not None and package_seq:
        try:
            upload_diagnostic_package(
                feedback_id, ticket, package, seq=package_seq,
                name=package_name, package_type=package_type, token=auth,
                on_progress=on_progress, progress_offset=len(items),
                progress_total=declared)
            uploaded += 1
        except FeedbackError as error:
            logger.info("反馈诊断包上传失败：{}", error)
            failures = (*failures, AttachmentFailure(
                seq=package_seq, name=package_name, message=str(error)))
            if on_progress is not None:
                on_progress(uploaded, declared, "")
    return SubmitResult(id=feedback_id, ticket=ticket, uploaded=uploaded,
                        declared=declared, failures=failures)


def list_my_feedback(*, receipts: list[dict] | None = None, token: str | None = None) -> list[dict]:
    """列出当前账号及本机回执对应的工单；列表不带回 ticket。"""
    payload: dict = {}
    if receipts:
        payload["receipts"] = receipts
    auth = token if token is not None else access_token()
    data = _post("/api/feedback/mine/list", payload, token=auth,
                 timeout=SUBMIT_TIMEOUT_S, retry=True)
    items = data.get("items")
    if not isinstance(items, list):
        return []
    from . import receipts as feedback_receipts
    return feedback_receipts.apply_local_unread(
        [item for item in items if isinstance(item, dict)])


def get_my_feedback(feedback_id: str, *, ticket: str = "", token: str | None = None) -> dict:
    """读取一条自己的工单详情；必须提供 ticket 或登录且为提交账号。"""
    payload = {"id": feedback_id}
    if ticket:
        payload["ticket"] = ticket
    auth = token if token is not None else access_token()
    return _post("/api/feedback/mine/get", payload, token=auth,
                 timeout=SUBMIT_TIMEOUT_S, retry=True)


def unread_my_feedback(*, receipts: list[dict] | None = None, token: str | None = None) -> dict:
    """启动检查用的未读官方回复计数。失败由调用方静默跳过。"""
    payload: dict = {}
    if receipts:
        payload["receipts"] = receipts
    auth = token if token is not None else cached_access_token()
    data = _post("/api/feedback/mine/unread", payload, token=auth,
                 timeout=SUBMIT_TIMEOUT_S, retry=True)
    from . import receipts as feedback_receipts
    return feedback_receipts.adjust_unread(data if isinstance(data, dict) else {})


def mark_my_feedback_read(feedback_id: str, *, ticket: str = "",
                          reply_ids: list[str] | None = None,
                          token: str | None = None) -> dict:
    payload: dict = {"id": feedback_id}
    if ticket:
        payload["ticket"] = ticket
    if reply_ids:
        payload["reply_ids"] = reply_ids
    auth = token if token is not None else access_token()
    return _post("/api/feedback/mine/mark_read", payload, token=auth,
                 timeout=SUBMIT_TIMEOUT_S, retry=True)


def add_my_supplement(feedback_id: str, body: str, *, ticket: str = "",
                      token: str | None = None) -> dict:
    payload = {"id": feedback_id, "body": body}
    if ticket:
        payload["ticket"] = ticket
    auth = token if token is not None else access_token()
    return _post("/api/feedback/mine/supplement", payload, token=auth,
                 timeout=SUBMIT_TIMEOUT_S, retry=True)


def claim_my_feedback(feedback_id: str, ticket: str, *, token: str | None = None) -> dict:
    auth = token if token is not None else access_token()
    return _post("/api/feedback/mine/claim", {"id": feedback_id, "ticket": ticket},
                 token=auth, timeout=SUBMIT_TIMEOUT_S, retry=True)
