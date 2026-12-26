"""设备端代理通道 — PC 经 adb forward 连接律匠 app 的 AgentServer

PC 原先控制手机只有 `adb shell input tap/swipe` 与 `adb exec-out screencap -p` 两条路：
input 命令是发完就返回（手势没落地就截图会截到旧画面）、swipe 表达不了"推到位停住"，
screencap 每帧要起一次 adb 子进程再 PNG 编解码。设备上的律匠 app 已经有无障碍
（takeScreenshot / dispatchGesture / performGlobalAction）与 Shizuku shell 两条通道，
本模块把它们借到 PC 端来用：

    AgentClient   线协议 + 连接管理（adb forward tcp:<port> localabstract:lvjiang-agent）
    AgentCapture  CaptureBackend：截图经代理（无障碍 RGBA 裸字节，或 Shizuku PNG）
    AgentInput    InputBackend：点击/拖拽/推住/按键经代理（无障碍手势优先）

线协议与 android/.../AgentServer.kt 一一对应（改一边必须同步改另一边）：
    请求：4 字节大端长度 + UTF-8 JSON {"op": ..., ...}
    响应：4 字节大端长度 + JSON 头；头里有 "bin": N 则紧跟 N 字节二进制负载
"""

from __future__ import annotations

import json
import random
import select
import socket
import struct
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

import numpy as np
from loguru import logger

from ...core.config import InputSimConfig
from ..config.models import AndroidRecoveryConfig
from ..input.base import InputBackend, InputBackendKind, InputTransportError
from ..input.capture_base import A11yScreenshotThrottle, CaptureBackend
from ..input.gesture_cancel import (
    is_gesture_cancelled_code,
    retry_budget,
    sample_retry_interval,
    wait_retry_gap,
)
from .device import AdbConnectionError, AdbDevice
from .input import _KEY_TO_ANDROID_KEYCODE, AdbInput
from .recovery import RecoveryAction

#: 设备端 LocalServerSocket 的 abstract 名（与 AgentServer.SOCKET_NAME 一致）
AGENT_SOCKET_NAME = "lvjiang-agent"
#: 律匠 app 包名，日志提示用
AGENT_PACKAGE = "com.lvjiang.app"
#: 协议版本：设备端返回不一致时拒绝使用（避免两端静默错位）
PROTOCOL_VERSION = 4

#: PC 本地转发端口范围（与 scrcpy 的 27183 错开）
_PORT_RANGE = (27300, 27399)
_FRAME = struct.Struct(">I")
#: JSON 头上限；二进制负载另算（整屏 RGBA 十几 MB）
_MAX_HEADER_BYTES = 1 << 20
_MAX_PAYLOAD_BYTES = 256 << 20


class AgentError(RuntimeError):
    """代理通道错误基类"""


class AgentTransportError(AgentError, InputTransportError):
    """socket 层失败（断线、超时、协议错位）——已尝试重连仍失败"""

    def __init__(self, message: str, *, request_sent: bool = False):
        super().__init__(message)
        self.request_sent = request_sent


LEASE_BUSY_ERROR_CODE = "lease_busy"


def _default_client_id() -> str:
    """为每条连接链生成唯一随机身份。

    绝不复用目录级 ``stable_instance_id()``：同目录下的 GUI 主实例、只读实例、
    CLI 无头服务或同进程多连接必须拥有彼此隔离的身份，否则设备端会按
    ``sameClientTakeover`` 误判为断线重连并强杀正在运行的连接。仅单连接自身的
    ``_reconnect`` 与 ``TargetHandle.rebind`` 显式继承原 ``client_id``。
    """
    return uuid.uuid4().hex


def _control_begin_params(client: Any) -> dict[str, Any]:
    """``control_begin`` 的身份参数。

    设备端只在这条指令上按 ``client_id`` 判断「同机重连接管」，所以身份只能是可选
    字段：没有该属性的实现（测试替身、第三方客户端）不带它，行为与旧版一致。
    """
    value = getattr(client, "client_id", "")
    params: dict[str, Any] = {"client_id": value} if isinstance(value, str) and value else {}
    params.update(_lease_params(client))
    return params


def _lease_params(client: Any) -> dict[str, Any]:
    """租约 token/epoch；旧设备端不认识时会被忽略。"""
    token = str(getattr(client, "_lease_token", "") or "")
    if not token:
        return {}
    params: dict[str, Any] = {"lease_token": token}
    epoch = int(getattr(client, "_lease_epoch", 0) or 0)
    if epoch:
        params["lease_epoch"] = epoch
    return params


class AgentOpError(AgentError):
    """设备端执行失败（ok=false），error 为设备端给的原因"""

    def __init__(self, message: str, retryable: bool = False, error_code: str = ""):
        super().__init__(message)
        self.retryable = retryable
        self.error_code = error_code


# ─── 线协议（纯函数，便于单测）────────────────────────────

def encode_request(op: str, **params: Any) -> bytes:
    """打包一条请求帧"""
    body = json.dumps({"op": op, **params}, ensure_ascii=False).encode("utf-8")
    return _FRAME.pack(len(body)) + body


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        try:
            chunk = sock.recv(min(remaining, 1 << 20))
        except (ConnectionResetError, ConnectionAbortedError) as e:
            raise AgentTransportError("连接被设备端关闭") from e
        if not chunk:
            raise AgentTransportError("连接被设备端关闭")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_response(sock: socket.socket) -> tuple[dict, bytes]:
    """读一条响应帧，返回 (JSON 头, 二进制负载)；无负载时为 b\"\" """
    (header_len,) = _FRAME.unpack(_recv_exact(sock, _FRAME.size))
    if header_len <= 0 or header_len > _MAX_HEADER_BYTES:
        raise AgentTransportError(f"响应头长度非法: {header_len}")
    try:
        header = json.loads(_recv_exact(sock, header_len).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise AgentTransportError(f"响应头不是合法 JSON: {e}") from e
    if not isinstance(header, dict):
        raise AgentTransportError("响应头不是 JSON 对象")
    payload = b""
    bin_len = header.get("bin", 0)
    if bin_len:
        if not isinstance(bin_len, int) or bin_len < 0 or bin_len > _MAX_PAYLOAD_BYTES:
            raise AgentTransportError(f"负载长度非法: {bin_len!r}")
        payload = _recv_exact(sock, bin_len)
    return header, payload


# ─── 客户端 ──────────────────────────────────────────────

class AgentClient:
    """与设备端 AgentServer 的单连接客户端（线程安全，调用串行）

    连接流程：挑一个本地端口做 adb forward → TCP 连 127.0.0.1:<port> → ping 校验协议版本。
    传输失败按执行策略完整重建连接；已发送的输入不自动重放。
    """

    def __init__(self, device: AdbDevice, socket_name: str = AGENT_SOCKET_NAME,
                 timeout: float = 15.0, *, client_id: str | None = None):
        self._device = device
        self._socket_name = socket_name
        self._timeout = timeout
        self._client_id = client_id or _default_client_id()
        self._sock: socket.socket | None = None
        self._port: int | None = None
        self._lock = threading.RLock()
        self._status: dict = {}
        self._owns_execution = False
        self._lease_token = ""
        self._lease_epoch = 0
        self._lease_ttl_ms = 0
        self._heartbeat_interval_ms = 0
        self._heartbeat: _LeaseHeartbeat | None = None
        self._last_connect_error: str = ""
        #: 心跳判定租约失效时回调 ``(reason, holder)``；由 AgentInput 注册。
        self.on_lease_lost: Callable[[str, dict], None] | None = None

    @property
    def device(self) -> AdbDevice:
        return self._device

    @property
    def recovery(self) -> AndroidRecoveryConfig:
        return self._device.recovery

    @recovery.setter
    def recovery(self, policy: AndroidRecoveryConfig) -> None:
        self._device.recovery = policy

    @property
    def timeout(self) -> float:
        """单次请求的默认等待时长（秒）。"""
        return self._timeout

    @property
    def connected(self) -> bool:
        return self._sock is not None

    @property
    def client_id(self) -> str:
        """本客户端身份；同连接链重连时设备端据此把执行租约接管给新连接。"""
        return self._client_id

    def adopt_client_id(self, client_id: str) -> None:
        """在热重连租约交接时继承旧连接的 ``client_id``。"""
        value = str(client_id or "").strip()
        if not value:
            return
        with self._lock:
            self._client_id = value

    @property
    def status(self) -> dict:
        """最近一次 ping/status 返回的设备端状态（a11y / shizuku 可用性等）"""
        return dict(self._status)

    @property
    def lease_token(self) -> str:
        """当前执行租约 token；设备端据此拒绝已过期/已被接管的旧连接。"""
        return self._lease_token

    @property
    def lease_epoch(self) -> int:
        return self._lease_epoch

    def _apply_lease(self, header: dict) -> None:
        """记录 control_begin 返回的租约身份，并启动独立心跳通道。"""
        token = str(header.get("lease_token") or "").strip()
        if not token:
            return
        with self._lock:
            self._lease_token = token
            try:
                self._lease_epoch = int(header.get("lease_epoch") or 0)
            except (TypeError, ValueError):
                self._lease_epoch = 0
            try:
                self._lease_ttl_ms = int(header.get("lease_ttl_ms") or 0)
            except (TypeError, ValueError):
                self._lease_ttl_ms = 0
            try:
                self._heartbeat_interval_ms = int(
                    header.get("heartbeat_interval_ms") or 0)
            except (TypeError, ValueError):
                self._heartbeat_interval_ms = 0
        self._start_heartbeat()

    def _clear_lease(self) -> None:
        self._stop_heartbeat()
        with self._lock:
            self._lease_token = ""
            self._lease_epoch = 0
            self._lease_ttl_ms = 0
            self._heartbeat_interval_ms = 0
            self._owns_execution = False

    def _start_heartbeat(self) -> None:
        if not self._lease_token or self._lease_ttl_ms <= 0:
            return
        interval = self._heartbeat_interval_ms / 1000.0
        if interval <= 0:
            interval = max(1.0, self._lease_ttl_ms / 3000.0)
        self._stop_heartbeat()
        beat = _LeaseHeartbeat(
            self,
            token=self._lease_token,
            epoch=self._lease_epoch,
            interval=interval,
        )
        self._heartbeat = beat
        if not beat.start():
            logger.warning("[Agent] 心跳通道未建立，执行租约将按设备端 TTL 过期")

    def _stop_heartbeat(self) -> None:
        beat = self._heartbeat
        self._heartbeat = None
        if beat is not None:
            beat.stop()

    @property
    def a11y_ready(self) -> bool:
        return bool(self._status.get("a11y"))

    @property
    def shell_ready(self) -> bool:
        return bool(self._status.get("shizuku_granted"))

    @property
    def max_strokes(self) -> int | None:
        """本机同时可注入的手势笔划上限；未连接或未上报时为 None。

        它决定一条输入时间线能写几路并发触点。AOSP 为 10，厂商 ROM 可能不同，
        所以只能问设备，不能假定。
        """
        value = self._status.get("max_strokes")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def app_version(self) -> str:
        """设备端 app 版本；未连接或未上报时为空串。"""
        return str(self._status.get("app") or "")

    @property
    def protocol_version(self) -> int | None:
        value = self._status.get("protocol")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def calib_identity(self) -> bool:
        """设备端屏幕映射是否恒等（未连接时默认恒等）"""
        return bool(self._status.get("calib_identity", True))

    def describe(self) -> str:
        """供 UI 标签/日志用的一句话通道描述"""
        if not self.connected:
            return "未连接"
        parts = ["无障碍" if self.a11y_ready else "无障碍未开"]
        if self.shell_ready:
            parts.append("Shizuku")
        if not self.calib_identity:
            parts.append("已标定")
        return "设备端代理(" + "/".join(parts) + ")"

    # ─── 屏幕映射标定（截图坐标 → 输入坐标，设备端 ScreenMap / CalibOverlay）──

    def calib_get(self) -> dict:
        """当前朝向分辨率的映射参数：{key, screen{w,h,rotation}, calib{sx,ox,sy,oy}, identity, stored}"""
        header, _ = self.call("calib_get")
        return header

    def calib_set(self, sx: float = 1.0, ox: float = 0.0, sy: float = 1.0, oy: float = 0.0) -> dict:
        """保存逐轴仿射 input% = shot% * s + o；全恒等等价于 calib_clear"""
        header, _ = self.call("calib_set", sx=float(sx), ox=float(ox), sy=float(sy), oy=float(oy))
        return header

    def calib_clear(self) -> dict:
        header, _ = self.call("calib_clear")
        return header

    def calib_mark(self, x: int, y: int, tap: bool = False, via: str = "auto") -> dict:
        """在 (x, y) 经映射后的落点画准星（需悬浮窗权限）；tap=True 时同点再点一下。返回含 px{x,y}"""
        header, _ = self.call("calib_mark", x=int(x), y=int(y), tap=bool(tap), via=via)
        return header

    def calib_hide(self) -> None:
        self.call("calib_hide")

    def set_float_icon(self, hidden: bool = True) -> bool:
        """动态显隐设备端悬浮球（截图 / 标定前藏起来）。返回悬浮服务是否在运行"""
        header, _ = self.call("float_icon", hidden=bool(hidden))
        return bool(header.get("running"))

    # ─── 连接管理 ─────────────────────────────────────────

    def connect(self, connect_timeout: float = 3.0) -> bool:
        """建立可执行业务的连接；协议或输入通道不可用时返回 False。

        ADB 子进程本身启动失败、超时等基础设施异常仍可能抛出，由调用方按自己的
        失败边界处理；只有已经得到明确握手结果的业务拒绝在这里转换为 False。
        """
        with self._lock:
            if not self.connect_diagnostic(connect_timeout):
                return False
            header = self.status
            if header.get("protocol") != PROTOCOL_VERSION:
                logger.error(
                    f"[Agent] 协议版本不匹配: 设备端 {header.get('protocol')} / "
                    f"PC {PROTOCOL_VERSION}，请升级手机上的律匠 app")
                self._last_connect_error = (
                    f"协议版本不匹配: 设备端 {header.get('protocol')} / PC {PROTOCOL_VERSION}"
                )
                self.close()
                return False
            if not self.a11y_ready and not self.shell_ready:
                logger.warning(
                    "[Agent] app 已连接，但无障碍服务未开启且 Shizuku 未授权，"
                    "设备端没有可用输入通道"
                )
                self._last_connect_error = "手机端无障碍服务未开启且 Shizuku 未授权"
                self.close()
                return False
            self._last_connect_error = ""
            logger.info(
                f"[Agent] 已连接设备端代理 app={header.get('app')} "
                f"a11y={header.get('a11y')} "
                f"shizuku_granted={header.get('shizuku_granted')}")
            return True

    def connect_diagnostic(self, connect_timeout: float = 3.0) -> bool:
        """只完成转发与握手并保留原始状态，不校验业务可执行性。

        体检必须看得到“协议不匹配”和“输入通道未开启”本身；严格连接若先把
        这些状态拒绝并清空，诊断页面就只能误报成笼统的“未连接”。
        """
        with self._lock:
            self.close()
            self._last_connect_error = ""
            port = self._setup_forward()
            if port is None:
                return False
            self._port = port
            if not self._open_socket(connect_timeout):
                self._cleanup_forward()
                return False
            try:
                header, _ = self._roundtrip("ping")
            except AgentError as e:
                logger.warning(f"[Agent] 握手失败: {e}")
                self._last_connect_error = f"握手失败: {e}（请确认手机端律匠代理正在运行）"
                self.close()
                return False
            self._status = header
            return True

    def close(self) -> None:
        self._stop_heartbeat()
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
            self._cleanup_forward()
            self._status = {}
            self._owns_execution = False

    def release_execution(self, timeout: float = 2.0) -> None:
        """单次不重试释放执行占用；失败时直接关连接以释放手机租约，绝不触发重连。"""
        with self._lock:
            if not self._owns_execution:
                return
            try:
                if self._sock is not None:
                    header, _ = self._roundtrip(
                        "control_end", timeout=timeout,
                        **_lease_params(self))
                    if not header.get("ok"):
                        raise AgentOpError(str(
                            header.get("error") or header.get("message") or "设备端未说明原因"))
            except (AgentError, AdbConnectionError, OSError) as exc:
                logger.warning(f"PC 控制释放失败，关闭代理连接: {exc}")
                self.close()
            finally:
                self._clear_lease()

    def _drop_socket(self) -> None:
        """在已持锁时仅关闭并置空 TCP 连接，保留握手状态且不触发恢复。"""
        if self._sock is not None:
            close = getattr(self._sock, "close", None)
            if callable(close):
                try:
                    close()
                except OSError:
                    pass
            self._sock = None

    def probe_execution_busy(self, timeout: float = 1.5) -> str:
        """单次短超时探测设备是否拒绝交出执行占用；不重试、不改状态、不触发恢复。"""
        with self._lock:
            if self._owns_execution:
                return ""
            if self._sock is None or self._status.get("offline_protocol") not in (1, 2, 3, 4):
                return ""
            try:
                header, _ = self._roundtrip(
                    "control_begin", timeout=timeout,
                    **_control_begin_params(self))
            except (AgentTransportError, OSError, struct.error) as exc:
                logger.warning(f"设备执行占用探测通信异常，交执行路径处理: {exc}")
                self._drop_socket()
                return ""
            if not header.get("ok"):
                return str(header.get("error") or header.get("message") or "设备端未说明原因")
            end_params = _lease_params(self)
            lease_token = str(header.get("lease_token") or "")
            if lease_token:
                end_params = {"lease_token": lease_token}
                lease_epoch = int(header.get("lease_epoch") or 0)
                if lease_epoch:
                    end_params["lease_epoch"] = lease_epoch
            try:
                self._roundtrip("control_end", timeout=timeout, **end_params)
            except (AgentTransportError, OSError, struct.error) as exc:
                logger.warning(f"设备执行占用探测释放失败: {exc}")
                self._drop_socket()
            return ""

    def _setup_forward(self) -> int | None:
        ports = list(range(_PORT_RANGE[0], _PORT_RANGE[1] + 1))
        random.shuffle(ports)
        reconnected_adb = False
        for port in ports[:5]:
            if self._device.forward(f"tcp:{port}", f"localabstract:{self._socket_name}"):
                return port
            if getattr(self._device, "last_forward_disconnected", False):
                if not reconnected_adb:
                    reconnected_adb = True
                    logger.warning("[Agent] adb forward 因设备未连接失败，尝试先恢复 ADB 连接")
                    try:
                        if self._device._reconnect_once():
                            if self._device.forward(f"tcp:{port}", f"localabstract:{self._socket_name}"):
                                return port
                            continue
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        logger.debug(f"[Agent] 恢复 ADB 连接失败: {exc}")
                logger.error("[Agent] adb forward 失败：ADB 设备未连接或离线")
                self._last_connect_error = "adb forward 失败：ADB 设备未连接或离线"
                return None
        logger.error("[Agent] adb forward 失败（本地端口被占？）")
        self._last_connect_error = "adb forward 失败（本地端口被占？）"
        return None

    def _cleanup_forward(self) -> None:
        if self._port is not None:
            self._device.remove_forward(f"tcp:{self._port}")
            self._port = None

    def _open_socket(self, connect_timeout: float) -> bool:
        assert self._port is not None
        try:
            sock = socket.create_connection(("127.0.0.1", self._port), timeout=connect_timeout)
        except OSError as e:
            logger.warning(f"[Agent] 连不上设备端代理（{e}）：请确认手机已安装律匠 app 并开启无障碍服务")
            self._last_connect_error = f"连不上设备端代理（{e}）"
            return False
        # forward 目标不存在时 adb 不会在 connect 阶段报错，而是建好连接后立刻关掉；
        # 这种"假连接"由随后的 ping 握手识别（读到 EOF → 传输错误 → connect 返回 False）
        sock.settimeout(connect_timeout)
        self._sock = sock
        return True

    def _reconnect(self) -> bool:
        # 完整重建转发与握手，已 close 或代理进程退出也能恢复。
        #
        # connect() 会先 close()，把 _owns_execution 清零；因此必须先记下重连前
        # 是否持租约——持过就必须重新 control_begin。漏掉这一步，重连后的 controlOps
        # 会被设备端以「设备已被另一条 PC 执行连接占用」拒绝，而 _call 的补租约只在
        # _execution_pending 时生效（只有换目标才置位），纯传输重连就永远救不回来。
        owns_execution = self._owns_execution
        if not self.connect(3.0):
            return False
        if owns_execution:
            header, _ = self._roundtrip(
                "control_begin", **_control_begin_params(self))
            if not header.get("ok"):
                raise AgentOpError(
                    str(header.get("error") or "无法恢复设备执行占用"),
                    retryable=bool(header.get("retryable")),
                    error_code=str(header.get("error_code") or ""),
                )
            # 重新持租约：漏掉这一句，结束运行时的 control_end 不会发出，
            # 设备端租约要留到连接断开才释放。
            self._owns_execution = True
            self._apply_lease(header)
        return True

    def _retry_connection(self) -> bool:
        return self._device.recovery_coordinator.retry(
            "Agent", self._reconnect, self.recovery.agent_attempts,
            (AgentTransportError, OSError, subprocess.TimeoutExpired))

    # ─── 调用 ─────────────────────────────────────────────

    @staticmethod
    def _ensure_socket_alive_before_send(sock: socket.socket, op: str) -> None:
        """发送前零开销检测空闲连接是否已被远端关闭/重置。

        Agent 协议是严格一问一答，空闲 socket 不应有未读数据或 EOF/RST。
        若此时已可读且 peek 到 EOF 或抛出 OSError（如 adb server 被重启后的
        WinError 10054），即可确认请求尚未发出（request_sent=False），交由调用方
        直接无感重连并重发，避免误判为“动作可能已执行”而弹出人工确认框。
        """
        fileno = getattr(sock, "fileno", None)
        if not callable(fileno):
            return
        try:
            fd = fileno()
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(fd, int) or fd < 0:
            return
        try:
            readable, _, errored = select.select([sock], [], [sock], 0)
        except (OSError, ValueError, TypeError):
            return
        if not readable and not errored:
            return
        try:
            peek = sock.recv(1, socket.MSG_PEEK)
        except (ConnectionResetError, ConnectionAbortedError) as e:
            raise AgentTransportError(f"{op}: 连接被设备端关闭", request_sent=False) from e
        except OSError as e:
            raise AgentTransportError(f"{op}: {e}", request_sent=False) from e
        if peek == b"":
            raise AgentTransportError(f"{op}: 代理连接已关闭", request_sent=False)

    def _roundtrip(self, op: str, timeout: float | None = None, **params: Any) -> tuple[dict, bytes]:
        sock = self._sock
        if sock is None:
            raise AgentTransportError("代理未连接")
        sock.settimeout(timeout if timeout is not None else self._timeout)
        self._ensure_socket_alive_before_send(sock, op)
        payload = encode_request(op, **params)
        try:
            sock.sendall(payload)
        except (ConnectionResetError, ConnectionAbortedError) as e:
            raise AgentTransportError(f"{op}: 连接被设备端关闭", request_sent=False) from e
        except OSError as e:
            raise AgentTransportError(f"{op}: {e}", request_sent=False) from e
        try:
            return read_response(sock)
        except (AgentTransportError, OSError, struct.error) as e:
            raise AgentTransportError(f"{op}: {e}", request_sent=True) from e

    def call(self, op: str, timeout: float | None = None, **params: Any) -> tuple[dict, bytes]:
        """恢复连接后只自动重试读取或明确未发送的请求，避免重复输入。"""
        with self._lock:
            try:
                header, payload = self._roundtrip(op, timeout, **params)
            except AgentTransportError as first:
                self._device.recovery_coordinator.recovering = True
                logger.warning(f"[Agent] 传输失败，尝试重连: {first}")
                if not self._retry_connection():
                    if self._last_connect_error:
                        raise AgentTransportError(
                            self._last_connect_error,
                            request_sent=first.request_sent,
                        ) from first
                    raise
                if first.request_sent and op not in {"ping", "status", "screenshot", "calib_get"}:
                    raise
                header, payload = self._roundtrip(op, timeout, **params)
            if not header.get("ok"):
                raise AgentOpError(
                    str(header.get("error") or header.get("message") or "设备端未说明原因"),
                    retryable=bool(header.get("retryable")),
                    error_code=str(header.get("error_code") or ""),
                )
            if op == "control_begin":
                self._apply_lease(header)
            elif op == "control_end":
                self._clear_lease()
            self._device.recovery_coordinator.succeeded()
            return header, payload

    def refresh_status(self) -> dict:
        header, _ = self.call("status")
        self._status = header
        return dict(header)


class _LeaseHeartbeat:
    """独立心跳通道：不占用主连接的 ``_lock``，长手势期间也能续租。"""

    def __init__(self, owner: AgentClient, *, token: str, epoch: int, interval: float):
        self._owner = owner
        self._token = token
        self._epoch = epoch
        self._interval = max(1.0, float(interval))
        self._stop = threading.Event()
        self._client = AgentClient(owner.device, client_id=owner.client_id)
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        self._thread = threading.Thread(
            target=self._run, name="lvjiang-agent-heartbeat", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        self._client.close()

    def _run(self) -> None:
        try:
            if not self._client.connect(3.0):
                logger.warning("[Agent] 心跳通道连接失败，执行租约将按设备端 TTL 过期")
                return
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Agent] 心跳通道连接失败: {exc}")
            return
        failures = 0
        while not self._stop.wait(self._interval):
            try:
                header, _ = self._client.call(
                    "control_heartbeat",
                    timeout=min(3.0, max(1.0, self._interval)),
                    client_id=self._client.client_id,
                    lease_token=self._token,
                    lease_epoch=self._epoch,
                )
            except Exception as exc:  # noqa: BLE001
                failures += 1
                logger.warning(f"[Agent] 执行租约心跳失败 {failures}/2: {exc}")
                if failures >= 2:
                    self._notify("heartbeat_timeout", {})
                    return
                continue
            failures = 0
            if not header.get("lease_valid", True):
                reason = str(header.get("reason") or "lease_lost")
                holder = {
                    key: header.get(key)
                    for key in ("holder_client_id", "lease_epoch", "lease_ttl_ms")
                    if key in header
                }
                self._notify(reason, holder)
                return

    def _notify(self, reason: str, holder: dict) -> None:
        logger.warning(f"[Agent] 执行租约失效: {reason}")
        callback = self._owner.on_lease_lost
        if callback is None:
            return
        try:
            callback(reason, holder)
        except Exception:  # noqa: BLE001
            logger.exception("[Agent] 处理执行租约失效回调失败")


def connect_agent(device: AdbDevice) -> AgentClient | None:
    """严格业务连接：明确拒绝返回 None，ADB 等基础设施异常仍会抛出。"""
    client = AgentClient(device)
    return client if client.connect() else None


def connect_agent_diagnostic(device: AdbDevice) -> AgentClient | None:
    """诊断连接：握手成功即返回客户端，由体检解释原始状态。"""
    client = AgentClient(device)
    return client if client.connect_diagnostic() else None


# ─── 截图后端 ─────────────────────────────────────────────

class AgentCapture(A11yScreenshotThrottle, CaptureBackend):
    """经设备端代理截图

    via="auto"：无障碍可用走 takeScreenshot（RGBA 裸字节，免 PNG 编解码），否则 Shizuku screencap。

    打的是设备端同一个无障碍服务连接，因此和设备端直连后端共用同一份请求节拍：
    发请求前先补齐框架要求的最小间隔，设备端标 retryable 的失败仍退避重试。
    实际走哪条通道由设备端决定并回在响应头里，走 screencap 的帧不限频。
    """

    _RETRY_DELAY = 0.4
    _MAX_ATTEMPTS = 3

    def __init__(self, client: AgentClient, via: str = "auto"):
        self._client = client
        self._via = via
        self._size: tuple[int, int] | None = None
        self._init_throttle(throttled=via != "shell")

    @property
    def client(self) -> AgentClient:
        return self._client

    def start(self) -> bool:
        return self.capture() is not None

    def stop(self) -> None:
        """客户端由连接流程统一持有并关闭，这里不动它"""

    def capture(self, timeout: float = 10.0) -> np.ndarray | None:
        for attempt in range(1, self._MAX_ATTEMPTS + 1):
            self._pace()
            try:
                header, payload = self._request_frame(timeout)
            except AgentOpError as e:
                if e.retryable and attempt < self._MAX_ATTEMPTS:
                    logger.debug(f"[Agent] 截图失败（{e}），{self._RETRY_DELAY}s 后重试 {attempt}/{self._MAX_ATTEMPTS - 1}")
                    time.sleep(self._RETRY_DELAY)
                    continue
                logger.error(f"[Agent] 截图失败: {e}")
                return None
            except AgentError as e:
                logger.error(f"[Agent] 截图失败: {e}")
                return None
            self._set_throttled(header.get("via") != "shell")
            img = decode_frame(header, payload)
            if img is None:
                return None
            h, w = img.shape[:2]
            self._size = (w, h)
            return img
        return None

    def _request_frame(self, timeout: float) -> tuple[dict, bytes]:
        while True:
            self._client.device.recovery_coordinator.check_stop()
            try:
                return self._client.call("screenshot", timeout=timeout + 5.0,
                                         via=self._via, timeout_ms=int(timeout * 1000))
            except AgentTransportError as error:
                # 截图可安全重试；不把断线当作空 OCR，也不改变用户选定的截图方式。
                self._client.device.recovery_coordinator.after_agent_failure(
                    error, "代理截图", uncertain=False, fallback_supported=False)

    def get_capture_size(self) -> tuple[int, int]:
        if self._size is None and self.capture() is None:
            return self._client.device.get_resolution()
        return self._size or (0, 0)


def decode_frame(header: dict, payload: bytes) -> np.ndarray | None:
    """把代理返回的帧解成 BGR numpy；格式不对返回 None（已记日志）"""
    import cv2

    fmt = header.get("fmt")
    if fmt == "rgba":
        w, h = int(header.get("w", 0)), int(header.get("h", 0))
        if w <= 0 or h <= 0 or len(payload) != w * h * 4:
            logger.error(f"[Agent] RGBA 帧尺寸不对: {len(payload)} != {w}x{h}x4")
            return None
        rgba = np.frombuffer(payload, dtype=np.uint8).reshape(h, w, 4)
        return cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGR)
    if fmt == "png":
        img = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            logger.error(f"[Agent] PNG 解码失败（{len(payload)} 字节）")
        return img
    logger.error(f"[Agent] 未知帧格式: {fmt!r}")
    return None


# ─── 输入后端 ─────────────────────────────────────────────

class AgentInput(InputBackend):
    """经设备端代理注入手势（替代 adb shell input）

    与 AdbInput 的公开面完全一致，差别只在落地方式：
    - 点击/拖拽走无障碍 dispatchGesture，回调后才返回，紧接着截图不会截到旧画面
    - drag hold 走两段 stroke 真正"推到位停住"（input swipe 只能匀速滑完全程）
    - ESC → 系统 BACK、HOME → 系统 HOME（performGlobalAction）；其它键只有 Shizuku 在时能发
    无障碍没开但 Shizuku 已授权时，设备端自动改走 `input` 命令，行为退化到与 AdbInput 相同。
    """

    kind = InputBackendKind.AGENT
    _ADB_OPERATIONS = frozenset({"tap", "long_press", "swipe", "hold_move", "key"})

    def __init__(self, client: AgentClient, input_sim: InputSimConfig | None = None):
        self._inject_input_sim(self, input_sim)
        self._client = client
        self.background_mode = True
        self.target_hwnd = None
        self._adb: AdbInput | None = None
        self._using_adb = False
        self._execution_pending = False
        self._execution_run_active: Callable[[], bool] | None = None
        self._execution_handoff_ready: threading.Event | None = None
        self._target_handle: Any = None
        self._execution_depth: int = 0
        self._execution_lock = threading.Lock()
        self._client.on_lease_lost = self._on_lease_lost

    def _on_lease_lost(self, reason: str, holder: dict) -> None:
        """心跳判定租约失效：下一次输入前重新走 control_begin，而不是直接报连接未建立。"""
        with self._client._lock:
            self._client._owns_execution = False
            self._client._lease_token = ""
            self._client._lease_epoch = 0
        if self._execution_depth <= 0:
            return
        self.mark_execution_pending(lambda: self._execution_depth > 0)
        logger.warning("[Agent] 执行租约已被回收，下一次输入前重新申请: {}", reason)

    def configure_recovery(self, policy: AndroidRecoveryConfig) -> None:
        """宿主启动一次执行链时调用；批量内的脚本不重新读取设置。"""
        self._client.recovery = policy
        self._using_adb = False
        self.kind = InputBackendKind.AGENT

    def probe_execution_busy(self, timeout: float = 1.5) -> str:
        if self._using_adb:
            return ""
        return self._client.probe_execution_busy(timeout=timeout)

    def mark_execution_pending(
        self,
        run_active: Callable[[], bool] | None = None,
        *,
        ready_event: threading.Event | None = None,
    ) -> None:
        """标记运行中重连后的新通道待补取执行占用，绝不阻塞主线程。"""
        with self._client._lock:
            self._execution_pending = True
            self._execution_run_active = run_active
            self._execution_handoff_ready = ready_event

    def bind_target_handle(self, handle: Any) -> None:
        """绑定所属 TargetHandle，热替换后在重试循环内解析到当前最新输入后端。"""
        self._target_handle = handle

    def _resolve_active_input(self) -> Any:
        """若所属 TargetHandle 已切到新输入后端，直接返回最新一代；否则返回 self。"""
        handle = self._target_handle
        if handle is None:
            return self
        try:
            current = handle.binding().input_ctrl
        except Exception:  # noqa: BLE001
            return self
        if current is None or current is self:
            return self
        return current

    def _delegate_to_adb_backend(self, backend: Any, op: str, **params: Any) -> None:
        """热替换从 Agent 切到非 Agent 输入后端（如 AdbInput）时的动作委派。"""
        if op == "control_begin":
            return
        if op in {"tap", "long_press"}:
            backend.click_screen(
                params["x"], params["y"], pre_delay=(0, 0),
                post_delay=(0, 0), random_offset=False,
                hold=params.get("duration_ms", 50) / 1000 if op == "long_press" else None)
        elif op in {"swipe", "hold_move"}:
            move = params.get("move_ms", params.get("duration_ms", 100)) / 1000
            hold = params.get("hold_ms", 0) / 1000
            backend.drag_screen(
                params["x1"], params["y1"], params["x2"], params["y2"],
                duration=move, hold=hold, pre_delay=(0, 0), post_delay=(0, 0))
        elif op == "key":
            code = params.get("keycode")
            if code is None:
                code = {"BACK": 4, "HOME": 3}[params["name"]]
            backend.device.shell("input", "keyevent", str(code))
        else:
            raise AgentTransportError("已切换为 ADB 输入，不支持代理专有手势")

    def ensure_execution_owned(self) -> None:
        """在确认旧连接已释放且运行仍活动时，为重连后的新代理通道幂等补取 control_begin。

        补取失败时不静默清掉 ``_execution_pending``，由调用方（``_call`` 重试循环）
        走可恢复通道重试，避免无租约直接下发 ``tap`` 触发致命错误。
        """
        if not self._execution_pending or self._using_adb:
            return
        ready = self._execution_handoff_ready
        if ready is not None and not ready.is_set():
            deadline = time.monotonic() + 2.0
            while not ready.is_set():
                if self.stop_check and self.stop_check():
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                ready.wait(timeout=min(0.05, remaining))
        with self._client._lock:
            if not self._execution_pending or self._using_adb:
                self._execution_handoff_ready = None
                return
            run_active = self._execution_run_active
            if run_active is not None and not run_active():
                self._execution_pending = False
                self._execution_run_active = None
                self._execution_handoff_ready = None
                return
            if self._client._owns_execution:
                self._execution_pending = False
                self._execution_handoff_ready = None
                return
            if self._client.status.get("offline_protocol") not in (1, 2, 3, 4):
                self._execution_pending = False
                self._execution_handoff_ready = None
                return
            if self._client._sock is None:
                raise AgentTransportError("运行中重连补取执行占用失败: 代理未连接")
            try:
                header, _ = self._client._roundtrip(
                    "control_begin", timeout=2.0,
                    **_control_begin_params(self._client))
            except (AgentTransportError, AdbConnectionError, OSError) as exc:
                logger.warning(f"[Agent] 运行中重连补取执行占用失败: {exc}")
                raise AgentTransportError(f"运行中重连补取执行占用失败: {exc}") from exc
            if header.get("ok"):
                self._client._owns_execution = True
                self._client._apply_lease(header)
                self._execution_pending = False
                self._execution_handoff_ready = None
                return
            reason = str(header.get("error") or header.get("message") or "设备端未说明原因")
            error_code = str(header.get("error_code") or "")
            retryable = bool(header.get("retryable")) or error_code == LEASE_BUSY_ERROR_CODE
            logger.warning(f"[Agent] 运行中重连补取执行占用被拒: {reason}")
            raise AgentOpError(reason, retryable=retryable, error_code=error_code)

    def _takeover_execution_lease(self, timeout: float = 2.0) -> bool:
        """租约被占时按 ``client_id`` 尝试接管；成功即重新持有租约。

        设备端只对 ``control_begin`` 做「同机重连接管」，``controlOps`` 一律拒绝，
        所以被拒后必须先补一次 ``control_begin``：否则重发原 op 只会再被拒一次，
        纯传输重连（没有换目标、``_execution_pending`` 未置位）就永远走不出这个循环。
        """
        with self._client._lock:
            if self._using_adb or self._client._sock is None:
                return False
            try:
                header, _ = self._client._roundtrip(
                    "control_begin", timeout=timeout,
                    **_control_begin_params(self._client))
            except (AgentError, AdbConnectionError, OSError) as exc:
                logger.warning(f"[Agent] 接管执行租约失败: {exc}")
                return False
            if not header.get("ok"):
                reason = str(
                    header.get("error") or header.get("message") or "设备端未说明原因")
                logger.warning(f"[Agent] 接管执行租约被拒: {reason}")
                return False
            self._client._owns_execution = True
            self._client._apply_lease(header)
            return True

    def begin_execution(self) -> None:
        if self._using_adb:
            return
        with self._execution_lock:
            if self._execution_depth > 0:
                self._execution_depth += 1
                return
            if self._client.status.get("offline_protocol") in (1, 2, 3, 4):
                self._call(
                    "control_begin", "取得执行占用",
                    **_control_begin_params(self._client))
                self._client._owns_execution = not self._using_adb
            self._execution_depth = 1

    def end_execution(self) -> None:
        with self._execution_lock:
            if self._execution_depth > 1:
                self._execution_depth -= 1
                return
            self._execution_depth = 0
            self._execution_pending = False
            self._execution_run_active = None
            self._execution_handoff_ready = None
            try:
                self._client.release_execution()
            except (AgentError, AdbConnectionError) as exc:
                # 关闭连接也会释放手机的控制租约；不能遮蔽工作流原始异常。
                logger.warning(f"PC 控制释放失败，关闭代理连接: {exc}")
                self._client.close()

    @property
    def client(self) -> AgentClient:
        return self._client

    #: 手势 RPC 超时 = 手势自身时长 + 这段余量。默认 15s 超时对
    #: ``click ... hold 20`` 这类长手势不够；避免手势尚未结束便因超时
    #: 进入结果不确定的恢复确认流程。
    _GESTURE_TIMEOUT_MARGIN = 5.0

    def _call(self, op: str, what: str, *, gesture_ms: int = 0,
              **params: Any) -> None:
        """下发输入；失败必须传播，不能让工作流误以为动作已经执行。

        ``gesture_ms`` 为手势在设备端阻塞的总时长，用来把 RPC 超时撑到
        手势结束之后。

        短点击被系统取消时先按 ``step_interval`` 原地重试。重试耗尽、或失败
        原因不是「手势被系统取消」，仍把错误抛出。
        """
        timeout = None
        if gesture_ms > 0:
            timeout = max(
                self._client.timeout,
                gesture_ms / 1000 + self._GESTURE_TIMEOUT_MARGIN,
            )
        lease_busy_retries = 0
        cancel_attempts = 0
        while True:
            if self.stop_check and self.stop_check():
                raise AgentTransportError("输入恢复已停止")
            active = self._resolve_active_input()
            if active is not self:
                if isinstance(active, AgentInput):
                    active._call(op, what, gesture_ms=gesture_ms, **params)
                else:
                    self._delegate_to_adb_backend(active, op, **params)
                # 若本次调用此前在旧设备上进入了恢复等待，重连热替换到新后端并
                # 执行成功后必须收口旧设备的恢复协调器；新设备的 recovering 仍为
                # False，不在这里通知会导致宿主状态栏和顶部横幅永远卡在等待态。
                self._client.device.recovery_coordinator.succeeded()
                return
            if self._using_adb:
                self._call_adb(op, **params)
                self._client.device.recovery_coordinator.succeeded()
                return
            try:
                if op != "control_begin":
                    self.ensure_execution_owned()
                self._client.call(op, timeout=timeout, **params)
                return
            except AgentTransportError as error:
                logger.warning("[Agent] {}未完成：{}", what, error)
                device = self._client.device
                action = device.recovery_coordinator.after_agent_failure(
                    error, what, uncertain=error.request_sent and op != "control_begin",
                    fallback_supported=(op in self._ADB_OPERATIONS or op == "control_begin"))
                if action is RecoveryAction.FALLBACK:
                    self._using_adb = True
                    self.kind = InputBackendKind.ADB
                    self._client.close()
                    self._client._owns_execution = False
                    logger.warning("[输入] 代理恢复失败，已降级为 ADB；本次运行使用 ADB 输入")
            except AgentOpError as error:
                if error.error_code == LEASE_BUSY_ERROR_CODE:
                    # 租约占用属另一活跃任务持有设备：启动期 control_begin 直接拒绝，
                    # 绝不降级成 adb shell input 强插；运行中手势先检查热重连换绑与
                    # 同链 client_id 接管，仍占不到时交恢复状态机等待人工确认（禁 ADB 降级）。
                    if self._resolve_active_input() is not self:
                        continue
                    if op == "control_begin":
                        logger.warning("[Agent] {}", error)
                        raise
                    if self._takeover_execution_lease():
                        lease_busy_retries = 0
                        continue
                    if lease_busy_retries < 3:
                        lease_busy_retries += 1
                        logger.warning(
                            "[Agent] {}遇租约占用，第 {}/3 次短暂重试：{}",
                            what, lease_busy_retries, error,
                        )
                        time.sleep(0.35)
                        continue
                    lease_busy_retries = 0
                    device = self._client.device
                    device.recovery_coordinator.after_agent_failure(
                        AgentTransportError(str(error), request_sent=False),
                        what, uncertain=False,
                        fallback_supported=False,
                    )
                    continue
                budget = retry_budget(self._client.recovery)
                if (
                    op == "tap"
                    and is_gesture_cancelled_code(error.error_code)
                    and cancel_attempts < budget
                ):
                    cancel_attempts += 1
                    seconds = sample_retry_interval(
                        self._client.recovery.gesture_cancel_interval,
                        getattr(self, "_delay_params", None),
                    )
                    logger.warning(
                        "[Agent] {}被系统取消，{:.2f}s 后重试 {}/{}",
                        what, seconds, cancel_attempts, budget,
                    )
                    if not wait_retry_gap(
                        seconds,
                        stop_check=self.stop_check,
                        pause_check=getattr(self, "_pause_check", None),
                    ):
                        return
                    continue
                logger.warning("[Agent] {}", error)
                raise

    def _call_adb(self, op: str, **params: Any) -> None:
        """复用 ADB 输入实现，不再次随机坐标或等待。并发手势不得降级。"""
        if self._adb is None:
            self._adb = AdbInput(self._client.device)
        if op == "control_begin":
            return
        if op in {"tap", "long_press"}:
            self._adb.click_screen(params["x"], params["y"], pre_delay=(0, 0),
                                   post_delay=(0, 0), random_offset=False,
                                   hold=params.get("duration_ms", 50) / 1000 if op == "long_press" else None)
        elif op in {"swipe", "hold_move"}:
            move = params.get("move_ms", params.get("duration_ms", 100)) / 1000
            hold = params.get("hold_ms", 0) / 1000
            self._adb.drag_screen(params["x1"], params["y1"], params["x2"], params["y2"],
                                  duration=move, hold=hold, pre_delay=(0, 0), post_delay=(0, 0))
        elif op == "key":
            code = params.get("keycode")
            if code is None:
                code = {"BACK": 4, "HOME": 3}[params["name"]]
            self._client.device.shell("input", "keyevent", str(code))
        else:
            # 降级后遇到代理专有能力，等待恢复代理而不是顺序模拟并发输入。
            self._client.device.wait_for_connection_recovery(
                AgentTransportError("ADB 不支持并发或多指手势"), "请恢复手机代理后确认继续")
            self._using_adb = False
            self.kind = InputBackendKind.AGENT
            self._call(op, "设备端手势", **params)

    # ─── 点击 ─────────────────────────────────────────────

    def click_screen(self, screen_x: int, screen_y: int, poi_name: str = "",
                     *, pre_delay=None, post_delay=None, button: str = "left",
                     hold: float | None = None,
                     random_offset: bool = True):
        """触屏没有鼠标键概念，非 left 时按普通点击处理并记警告。"""
        if button != "left":
            logger.warning(f"[Agent] 设备端手势不支持 {button} 键，按普通点击处理")
        radius = self.click_random_offset if random_offset else 0
        sx = screen_x + random.randint(-radius, radius)
        sy = screen_y + random.randint(-radius, radius)
        _pre = pre_delay if pre_delay is not None else self.before_click_wait
        time.sleep(random.uniform(*_pre))
        label = f"({poi_name})" if poi_name else ""
        if hold is None:
            logger.debug(f"[Agent] 点击 {label}: ({sx},{sy})")
            self._call("tap", "点击", x=int(sx), y=int(sy))
        else:
            duration_ms = max(1, int(hold * 1000))
            logger.debug(
                f"[Agent] 长按 {label}: ({sx},{sy}) {duration_ms}ms")
            self._call(
                "long_press", "长按", x=int(sx), y=int(sy),
                duration_ms=duration_ms, gesture_ms=duration_ms,
            )
        _post = post_delay if post_delay is not None else self.after_click_wait
        time.sleep(random.uniform(*_post))

    def place_screen(self, screen_x: int, screen_y: int, poi_name: str = ""):
        logger.warning("[Agent] place 指令无效：设备端手势不支持鼠标放置")

    def move_screen(
        self, screen_x: int, screen_y: int, poi_name: str = "",
        duration: float | None = None,
    ):
        logger.warning("[Agent] move 指令无效：设备端手势不支持鼠标移动")

    def move_relative(
        self, delta_x: int, delta_y: int, poi_name: str = "",
        duration: float | None = None,
    ):
        logger.warning("[Agent] move by 指令无效：设备端手势不支持鼠标移动")

    def scroll_screen(self, screen_x: int, screen_y: int, direction: str = "down",
                      amount: int = 1, poi_name: str = "", *, interval: float | None = None):
        """与 AdbInput 同一套换算：每格 100px 的短距离滑动模拟滚轮。
        单次连续 swipe，interval 参数在此后端被忽略。"""
        dist = 100 * amount
        end_y = screen_y - dist if direction == "up" else screen_y + dist
        label = f"({poi_name})" if poi_name else ""
        logger.debug(f"[Agent] 滚轮 {label}: {direction} x{amount} @ ({screen_x}, {screen_y})")
        self._call("swipe", "滚动", x1=int(screen_x), y1=int(screen_y),
                   x2=int(screen_x), y2=int(end_y), duration_ms=100)

    # ─── 拖拽 ─────────────────────────────────────────────

    def drag_screen(self, from_x: int, from_y: int, to_x: int, to_y: int, poi_name: str = "",
                    duration: float | tuple[float, float] | None = None, hold: float | None = None,
                    *, pre_delay=None, post_delay=None):
        if duration is None:
            move_dur = random.uniform(*self.mouse_move_duration)
        elif isinstance(duration, tuple):
            move_dur = random.uniform(*duration)
        else:
            move_dur = float(duration)
        move_ms = int(move_dur * 1000)
        hold_ms = int(float(hold) * 1000) if hold and hold > 0 else 0

        _pre = pre_delay if pre_delay is not None else self.before_click_wait
        time.sleep(random.uniform(*_pre))
        hold_info = f" + hold {hold_ms}ms" if hold_ms else ""
        logger.debug(f"[Agent] 拖拽 {poi_name}: ({from_x},{from_y})->({to_x},{to_y}) {move_ms}ms{hold_info}")
        coords = dict(x1=int(from_x), y1=int(from_y), x2=int(to_x), y2=int(to_y))
        if hold_ms > 0:
            self._call("hold_move", "推住", move_ms=move_ms, hold_ms=hold_ms,
                       gesture_ms=move_ms + hold_ms, **coords)
        else:
            self._call("swipe", "拖拽", duration_ms=move_ms,
                       gesture_ms=move_ms, **coords)
        _post = post_delay if post_delay is not None else self.after_click_wait
        time.sleep(random.uniform(*_post))

    # ─── 输入时间线 ───────────────────────────────────────
    #: 只落地触点类步骤。安卓侧 keyevent 是一次性的，`press hold/down/up` 在任何
    #: Android 路径都不可能真正保持，所以按键类步骤这里明确不支持而不是假装能跑。
    timeline_kinds = frozenset({"touch"})

    def run_timeline(self, steps) -> None:
        """整块编译成一次多 stroke 手势下发。

        为什么必须是**一次**：多 stroke 同属一个 GestureDescription 才是真并发；
        拆成多次 dispatch 就变回顺序执行，而调用方看到的仍是"并发已生效"。
        """
        from ..input.timeline import describe_timeline, validate_timeline
        self.check_timeline_kinds(steps)
        validate_timeline(steps, touch=True)
        strokes = [
            {
                "start_ms": int(round(step.offset * 1000)),
                "move_ms": int(round(step.move * 1000)),
                "hold_ms": int(round(step.hold * 1000)),
                "points": [[int(step.x1), int(step.y1)],
                           [int(step.x2), int(step.y2)]],
            }
            for step in steps
        ]
        span_ms = int(round(max(step.end for step in steps) * 1000))
        logger.debug(f"[Agent] 时间线 {describe_timeline(steps)}")
        self._call("gesture", "时间线", strokes=strokes,
                   gesture_ms=span_ms)

    # ─── 键盘 ─────────────────────────────────────────────

    _GLOBAL_KEYS = {"ESC": "BACK", "HOME": "HOME"}

    def key_down(self, key: str) -> None:
        """ESC/HOME 走系统全局动作；其余键按 keycode 发（需要 Shizuku）"""
        upper = key.strip().upper()
        if upper in self._GLOBAL_KEYS:
            logger.debug(f"[Agent] key: {upper} → {self._GLOBAL_KEYS[upper]}")
            self._call("key", f"按键 {upper}", name=self._GLOBAL_KEYS[upper])
            return
        code = _KEY_TO_ANDROID_KEYCODE.get(upper)
        if code is None:
            raise ValueError(f"未知按键名: {key!r}，无对应 Android keycode")
        logger.debug(f"[Agent] key: {upper} → keycode {code}")
        self._call("key", f"按键 {upper}", keycode=code)

    def key_up(self, key: str) -> None:
        """keyevent / 全局动作都是一次性的，抬起无事可做"""
