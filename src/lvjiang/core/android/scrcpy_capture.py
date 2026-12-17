"""AndroidStreamCapture — 基于 scrcpy 4.1 server 协议的推送式截图后端

与 AdbCapture（拉取式，每次 capture() 触发 adb screencap）不同，
本后端采用推送式模型：

- 在设备上启动 scrcpy 4.1 server（app_process 加载 scrcpy-server.jar）
- 通过 adb forward + TCP socket 连接 server
- 后台线程持续读取 H.264 视频流 → PyAV 增量解码 → 原子更新 _latest_frame
- capture() 直接返回最新帧副本（~0ms，无 IO）
- 提供 on_frame 回调供 UI 订阅，实现预览区实时视频流

scrcpy 4.1 协议要点（已通过源码 + 实测验证）：
- server 参数：4.1 scid=<8位hex> log_level=info audio=false max_size=N max_fps=N
               control=false tunnel_forward=true cleanup=false
- socket 名：scrcpy_<scid:08x>（localabstract）
- tunnel_forward=true：server 用 LocalServerSocket 监听，client 通过 adb forward 连接
- forward 连接时 server 先发 1 字节 dummy byte（0x00）用于检测连接错误
- 协议头：1 字节 dummy → 64 字节设备名（UTF-8, 零填充）→ 4 字节 codec ID → 12 字节 session packet
- 后续 packet：方向/尺寸变化时可再次发送无 payload 的 session packet；
  media packet 为 12 字节帧头（flags + PTS + size）+ H.264 payload
"""

import hashlib
import os
import random
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Protocol, cast

import numpy as np
from loguru import logger

from ...i18n import tr
from ..input.capture_base import CaptureBackend
from ..paths import data_directory
from ..platforms import (
    SUBPROCESS_NO_WINDOW,
    SUBPROCESS_TEXT,
)
from .device import AdbDevice, adb_subprocess_env_kwargs
from .recovery import ChannelFaultError

# scrcpy server 与内置 adb 一起分发，避免为单个文件保留独立目录。
_JAR_RELATIVE = Path("adb") / "scrcpy-server.jar"
# 设备端 jar 路径
_REMOTE_JAR_PATH = "/data/local/tmp/scrcpy-server.jar"
# scrcpy 4.1 协议：forward 连接先发 1 字节 dummy byte
_DUMMY_BYTE_SIZE = 1
# scrcpy 4.1 协议：设备名固定 64 字节
_DEVICE_META_SIZE = 64
# server 版本（必须与 jar 匹配）
_SERVER_VERSION = "4.1"
# 省流模式默认参数：首个任务启动预留 10s 自动建流，停任务空闲 60s 自动断开
ON_DEMAND_CONNECT_TIMEOUT = 10.0
ON_DEMAND_IDLE_DISCONNECT_SECONDS = 60.0

# ── media packet 头与帧时延观测 ─────────────────────────
# scrcpy server/Streamer.java 的位定义：
#   bit63 = session 包、bit62 = codec config、bit61 = 关键帧，
#   低 61 位是设备端 MediaCodec 的 PTS（微秒）。
# PTS 是设备的单调时钟，不能直接和本机 wall clock 比；滞后只能用
# 「本机时间增量 - PTS 增量」求，这样天然覆盖内核 socket、adb forward
# 与解码队列里的全部积压。
_PTS_MASK = (1 << 61) - 1
_FLAG_CONFIG = 1 << 62
_FLAG_KEY_FRAME = 1 << 61
#: H.264 IDR slice 的 NAL 单元类型，仅用于交叉验证 bit61 的关键帧语义。
_H264_NAL_IDR = 5
#: media packet 声明 payload 的合理上限。2800x1260 的关键帧远小于 1MB，
#: 超过该值只可能是把裸字节读成了长度，缓冲已与包边界失步。
_MAX_MEDIA_PAYLOAD = 4 * 1024 * 1024
#: 滞后基线：帧率连续稳定后才开采样窗，取低分位并冻结。
_LAG_BASELINE_SAMPLES = 150
_LAG_BASELINE_PERCENTILE = 0.1
_BASELINE_STABLE_SECONDS = 3
_BASELINE_RATE_MIN_FPS = 1.0
_BASELINE_RATE_MAX_RATIO = 1.5
#: 压测摘要：每秒 debug，每 10 秒 info 给阈值分析看分布。
_METRICS_SUMMARY_SECONDS = 10.0

#: 流式截图滞后指标（压测/诊断用）。默认关闭，正常任务不输出也不采样。
_STREAM_METRICS_ENV = "LVJIANG_STREAM_METRICS"


def _stream_metrics_enabled() -> bool:
    return os.environ.get(_STREAM_METRICS_ENV, "").strip().lower() in {
        "1", "true", "yes", "on"}


# ── 画面流故障归因 ──────────────────────────────────────
# 日志与界面文案共用同一套固定取值，避免事后只有自由文本无法统计。
FAULT_SOCKET_EOF = "socket_eof"    # 通道断开：socket EOF / 读异常
FAULT_RX_IDLE = "rx_idle"          # 连接无响应：亮屏却长时间收不到任何字节
FAULT_SERVER_GONE = "server_gone"  # 设备端采集进程已退出
FAULT_STALL = "stall"              # 编码器停摆：字节在流、画面不再更新
FAULT_DECODE = "decode"            # 收到的数据无法解码
_FAULT_LABELS = {
    FAULT_SOCKET_EOF: "连接断开",
    FAULT_RX_IDLE: "连接无响应",
    FAULT_SERVER_GONE: "采集进程退出",
    FAULT_STALL: "画面采集停摆",
    FAULT_DECODE: "画面无法解码",
}


class ScrcpyProtocolError(RuntimeError):
    """server 发来的字节不符合本客户端实现的 scrcpy 协议。

    与「server 还没起来」不同：协议不符重试多少次都是同样的结果，
    只可能是设备上的 scrcpy-server 版本与 _SERVER_VERSION 对不上。
    必须立刻中止并把原因原样告诉用户，不能退化成通用的连接失败。
    """


class _OversizePacketError(RuntimeError):
    """media packet 声明的长度超过合理上限：缓冲已与包边界失步。

    这种数据不能按字节截断（会从包里切开），只能整段丢弃并重建解码器。
    """

    def __init__(self, size: int):
        super().__init__(f"media packet payload 声明为 {size} 字节")
        self.size = size


def _first_slice_nal_type(payload: bytes) -> int | None:
    """返回 Annex-B payload 前几个 NAL 中第一个 slice 类型（1=P, 5=IDR）。

    关键帧包可能先带 SEI/SPS，因此不能只看第一个 NAL；只在前 4 个 NAL、
    前 128 字节里找，避免把压缩数据里的随机字节当成起始码。
    """
    pos = 0
    limit = min(len(payload), 128)
    for _ in range(4):
        idx = payload.find(b"\x00\x00\x01", pos, limit)
        if idx < 0 or idx + 3 >= len(payload):
            return None
        nal_type = payload[idx + 3] & 0x1F
        if nal_type in (1, _H264_NAL_IDR):
            return nal_type
        pos = idx + 3
    return None


class _VideoDecoder(Protocol):
    def parse(self, data: bytes) -> list[Any]: ...
    def decode(self, packet: Any = None) -> list[Any]: ...


class AndroidStreamCapture(CaptureBackend):
    """基于 scrcpy 4.1 server 协议的截图后端

    后台线程持续解码 H.264 帧，capture() 零延迟返回最新帧。
    通过 set_on_frame() 订阅帧回调，可驱动 UI 实时预览。
    """

    def __init__(
        self,
        device: AdbDevice,
        max_size: int = 0,
        max_fps: int = 15,
        jar_path: str | Path | None = None,
        *,
        on_demand: bool = False,
        connect_timeout: float = ON_DEMAND_CONNECT_TIMEOUT,
        idle_disconnect_seconds: float = ON_DEMAND_IDLE_DISCONNECT_SECONDS,
    ):
        """
        Args:
            device: AdbDevice 实例
            max_size: 输出画面较长边的上限像素，0 表示不限制（使用设备原始分辨率，默认）
                      注意：工作流坐标与 input tap 共享同一坐标系，截图必须保持原始分辨率
            max_fps: 帧率上限，默认 15
            jar_path: scrcpy-server.jar 路径；None 则使用项目 data/adb/ 下默认路径
        """
        self._device = device
        self._max_size = max_size
        self._max_fps = max_fps

        if jar_path is not None:
            self._jar_local = Path(jar_path)
        else:
            # 资源根统一由公共目录入口定位，
            # 免得这里自己数 __file__ 的层级（目录一挪就错）
            self._jar_local = data_directory() / _JAR_RELATIVE

        self._scid: int = 0
        self._socket_name: str = ""
        self._video_port: int | None = None
        self._server_proc: subprocess.Popen | None = None
        self._stderr_thread: threading.Thread | None = None
        self._server_stderr_tail: list[str] = []
        self._sock: socket.socket | None = None
        self._decoder: "_VideoDecoder | None" = None
        self._latest_frame: np.ndarray | None = None
        self._frame_lock = threading.Lock()
        self._decoder_lock = threading.Lock()  # 保护 decoder.parse/decode 的线程安全
        self._on_frame_callback = None
        self._running = False
        self._decode_thread: threading.Thread | None = None
        self._stuck_decode_thread: threading.Thread | None = None
        self._size: tuple[int, int] | None = None
        self._session_size: tuple[int, int] | None = None
        self._ready_event = threading.Event()
        self._transitioning = True
        self._generation = 0
        self._frame_sequence = 0
        self._pending_session = True
        self._codec_config = b""
        self._last_error = ""

        # ── 健康观测 ────────────────────────────────────────
        # 判定规则（真机实测依据：亮屏静止仍有 ≥2 帧/秒、最长帧间隔 2.03s；
        # 息屏与编码器停摆都是 0 帧 0 字节，只能靠设备显示状态区分）：
        #   通道断开 = EOF / 读异常             → 立刻，0 误判
        #   连接无响应 = 亮屏且 3s 内零字节      → 半开连接（EOF 不会来）
        #   采集停摆 = 亮屏且 5s 内无新帧        → 编码器/虚拟显示卡死
        # 息屏（mWakefulness=Asleep）期间不判故障，那是挂机常态。
        self._rx_bytes = 0
        self._last_rx_at = 0.0
        self._last_frame_at = 0.0
        self._decode_errors = 0
        self._consecutive_decode_errors = 0
        self._decode_thread_error: str | None = None
        self._fault = ""
        self._fault_detail = ""
        self._fault_notified = False
        self._user_stop = False
        self._on_stream_lost = None
        self._stream_recovery = None
        self._target_handle: Any = None
        self._recover_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._stop_epoch = 0
        #: 按策略暂停（如空闲停流）期间不该有帧，看门狗必须豁免
        self.paused_by_policy = threading.Event()
        self._on_demand = bool(on_demand)
        self._connect_timeout = max(1.0, float(connect_timeout))
        self._idle_disconnect_seconds = max(1.0, float(idle_disconnect_seconds))
        self._on_demand_lock = threading.RLock()
        self._fallback_capture: CaptureBackend | None = None
        self._fallback_reason = ""
        if self._on_demand:
            self.paused_by_policy.set()

        # ── 帧时延观测（只记录，不参与取帧决策）──────────────
        # 锚点 = (首个 media 包 PTS, 收到它时的本机单调秒)。之后的滞后
        # 全部用增量差求，不需要和设备的单调时钟做绝对对齐。
        # 默认关闭，只有设置 LVJIANG_STREAM_METRICS=1 的压测/诊断进程才采样和输出。
        self._metrics_enabled = _stream_metrics_enabled()
        self._metrics_lock = threading.Lock()
        self._pts_anchor: tuple[int, float] | None = None
        self._last_pts: int | None = None
        self._lag_current: float | None = None
        self._lag_decoded: float | None = None
        self._lag_min: float | None = None
        self._lag_max_interval: float | None = None
        self._lag_baseline: float | None = None
        self._lag_samples: list[float] = []
        self._baseline_window_open = False
        self._baseline_rate_window: list[float] = []
        self._lag_interval_samples: list[float] = []
        self._metrics_summary_at = time.monotonic()
        self._recv_frames = 0
        self._decoded_frames = 0
        self._published_frames = 0
        #: pts_flags 高 3 位分布：索引即 (flags >> 61) & 0x7。
        self._flag_hist = [0] * 8
        self._idr_seen = 0
        self._idr_with_flag = 0
        self._flag_without_idr = 0
        self._key_flag_state = 0  # 0=待确认, 1=bit61 确认为关键帧, -1=不符
        self._key_flag_warned = False
        self._oversize_packets = 0
        self._oversize_warned_at = 0.0
        self._metrics_at = time.monotonic()
        self._metrics_recv = 0
        self._metrics_decoded = 0
        self._metrics_published = 0

    @property
    def last_error(self) -> str:
        """最近一次 start() 失败的具体原因，供上层直接展示给用户。"""
        return self._last_error

    @property
    def max_fps(self) -> int:
        """帧率上限（供录屏等外部消费方读取）"""
        return self._max_fps

    @property
    def on_demand(self) -> bool:
        """是否为省流按需模式（连接时不自动建流，任务运行时按需建流）。"""
        return bool(self._on_demand)

    @property
    def idle_disconnect_seconds(self) -> float:
        """省流模式任务停止后自动断流的空闲阈值（秒）。"""
        return float(
            self._idle_disconnect_seconds
        )

    @property
    def is_streaming(self) -> bool:
        """后台解码线程当前是否正在推流。"""
        thread = self._decode_thread
        return bool(
            self._running
            and thread is not None
            and thread.is_alive()
        )

    @property
    def is_standby(self) -> bool:
        """省流模式当前是否处于未建流待机状态（尚无实时画面帧，方向未知）。"""
        return bool(
            self._on_demand
            and not self.is_streaming
            and self._fallback_capture is None
        )

    @property
    def is_degraded(self) -> bool:
        """省流模式建流失败后是否已自动降级到单帧截图。"""
        return self._fallback_capture is not None

    @property
    def degraded_reason(self) -> str:
        """降级到单帧截图的原因说明；未降级时为空串。"""
        return str(self._fallback_reason or "")

    def set_initial_size(self, width: int, height: int) -> None:
        """省流待机连接期预填已知设备分辨率，避免 get_capture_size() 阻塞等待。"""
        if width > 0 and height > 0:
            self._size = (int(width), int(height))

    def check_prerequisites(self) -> tuple[bool, str]:
        """轻量前置检查（不建流、不推包）：校验 PyAV 与 scrcpy-server.jar 是否就绪。"""
        try:
            import av  # noqa: F401
        except ImportError:
            reason = tr("未安装 PyAV，无法解码视频流（请安装 av 依赖）")
            self._last_error = reason
            return False, reason
        if not self._jar_local.exists():
            reason = tr("找不到 scrcpy-server.jar：{path}").format(path=self._jar_local)
            self._last_error = reason
            return False, reason
        return True, ""

    def ensure_stream_for_task(
        self, timeout: float | None = None,
    ) -> tuple[bool, str]:
        """省流模式任务启动前按需建流；超时或不可用时自动降级为单帧截图。

        Returns:
            (available, degraded_reason):
            - ``(True, "")``: scrcpy 流已就绪（新建立或复用了未断开的流）。
            - ``(True, reason)``: scrcpy 不可用，已自动降级为单帧截图（AdbCapture）。
            - ``(False, reason)``: scrcpy 与单帧截图均不可用。
        """
        lock = self._on_demand_lock
        if lock is None:
            lock = threading.RLock()
            self._on_demand_lock = lock
        with lock:
            if self.is_healthy:
                self.paused_by_policy.clear()
                return True, ""
            budget = (
                self._connect_timeout if timeout is None
                else max(1.0, float(timeout))
            )
            self._user_stop = False
            logger.info(
                f"[AndroidStream] 省流模式按需建流（预留 {budget:.0f}s）")
            if self.start(timeout=budget):
                self.paused_by_policy.clear()
                self._fallback_capture = None
                self._fallback_reason = ""
                return True, ""

            reason = self._last_error or tr("scrcpy 视频流不可用")
            from .adb_capture import AdbCapture
            fallback = AdbCapture(device=self._device)
            if fallback.start():
                self._fallback_capture = fallback
                self._fallback_reason = reason
                self.paused_by_policy.set()
                logger.warning(
                    f"[AndroidStream] 省流模式建流失败（{reason}），已自动降级为单帧截图")
                return True, reason

            logger.error(
                f"[AndroidStream] 省流模式建流失败且单帧截图降级不可用：{reason}")
            return False, reason

    def enter_standby(self) -> None:
        """省流模式空闲超过阈值后主动断流进入待机，不触发断连告警。"""
        lock = self._on_demand_lock
        if lock is None:
            lock = threading.RLock()
            self._on_demand_lock = lock
        with lock:
            fallback = self._fallback_capture
            if fallback is not None:
                try:
                    fallback.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._fallback_capture = None
                self._fallback_reason = ""
            if self.is_streaming or self._sock is not None or self._server_proc is not None:
                self.stop()
            else:
                self._user_stop = True
                self._running = False
            with self._frame_lock:
                self._latest_frame = None
            self.paused_by_policy.set()
            logger.info("[AndroidStream] 省流模式已断开视频流，进入待机")

    @property
    def generation(self) -> int:
        """成功解码的画面 session 代次；方向/尺寸切换后递增。"""
        return self._generation

    @property
    def frame_sequence(self) -> int:
        """每发布一个新解码帧递增，等待方可据此排除冻结的旧帧。"""
        return self._frame_sequence

    @property
    def lag_seconds(self) -> float | None:
        """最近解码帧相对设备采集时刻的滞后（秒，含固定管线延迟）。

        观测用。后续做取帧门控时必须用它，而不是 ``_last_frame_at``：
        后者只在「发布」时前进，不发布期间会被误判成编码器停摆。
        """
        with self._metrics_lock:
            return self._lag_decoded

    @property
    def lag_excess_seconds(self) -> float | None:
        """扣掉健康基线后的可行动滞后（秒）；基线未建立时返回原始滞后。"""
        with self._metrics_lock:
            lag = self._lag_decoded
            baseline = self._lag_baseline
        if lag is None:
            return None
        if baseline is None:
            return lag
        return max(0.0, lag - baseline)

    @property
    def is_transitioning(self) -> bool:
        """scrcpy 已通知尺寸变化、但新画面尚未成功解码。"""
        return self._transitioning

    @property
    def is_healthy(self) -> bool:
        """画面通道当前是否可用（解码线程在跑且没有未处理的故障）。"""
        if self._fault:
            return False
        thread = self._decode_thread
        return thread is not None and thread.is_alive()

    @property
    def last_fault(self) -> str:
        """故障归因 key（``FAULT_*``）；空串表示健康。"""
        return self._fault

    @property
    def last_fault_detail(self) -> str:
        """可直接展示的故障说明。"""
        return self._fault_detail

    @property
    def fault_label(self) -> str:
        return tr(_FAULT_LABELS.get(self._fault, "画面异常"))

    def set_on_stream_lost(self, callback) -> None:
        """订阅「画面流故障」回调：``callback(kind, detail)``。

        在解码线程或看门狗线程里触发，宿主必须自己转到 UI 线程。
        """
        self._on_stream_lost = callback

    def set_stream_recovery(self, hook) -> None:
        """安装恢复钩子：``hook(stream)`` 阻塞到恢复成功，放弃时抛异常。

        由宿主接到 ``AndroidRecovery.recover_stream``（重试阶梯 + 无限等待人工），
        后端本身不关心重试次数和人工确认长什么样。
        """
        self._stream_recovery = hook

    def bind_target_handle(self, handle: Any) -> None:
        """绑定所属 TargetHandle，热替换后在恢复循环与取帧边界解析最新截图后端。"""
        self._target_handle = handle

    def resolve_active_capture(self) -> Any:
        """若所属 TargetHandle 已切到新截图后端，返回最新一代；否则返回 self。"""
        handle = self._target_handle
        if handle is None:
            return self
        try:
            current = handle.binding().capture
        except Exception:  # noqa: BLE001
            return self
        if current is None or current is self:
            return self
        return current

    def clear_fault(self) -> None:
        """恢复成功后清掉故障标记（由恢复钩子在 restart 成功时调用）。"""
        self._fault = ""
        self._fault_detail = ""
        self._fault_notified = False
        self._consecutive_decode_errors = 0
        self._last_frame_at = time.monotonic()
        self._last_rx_at = time.monotonic()

    def _declare_fault(self, kind: str, detail: str) -> None:
        """登记一次故障并通知宿主（只通知一次，避免重复弹窗）。"""
        if self._fault or self._user_stop:
            return
        self._fault = kind
        self._fault_detail = detail
        logger.error(f"[AndroidStream] 画面流故障（{kind}）：{detail}")
        if self._fault_notified:
            return
        self._fault_notified = True
        callback = self._on_stream_lost
        if callback is None:
            return
        try:
            callback(kind, detail)
        except Exception as exc:  # noqa: BLE001 - 通知失败不能影响解码线程
            logger.debug(f"[AndroidStream] 故障通知异常: {exc}")

    def _ensure_channel_healthy_resolved(self) -> Any:
        """确认通道可用并返回当前活跃的截图后端（避免调用方重复解析句柄）。"""
        active = self.resolve_active_capture()
        if active is not self:
            ensure = getattr(active, "ensure_channel_healthy", None)
            if callable(ensure):
                ensure()
            return active
        if self._on_demand:
            fallback = self._fallback_capture
            if fallback is not None:
                return fallback
            if not self.is_healthy and self.paused_by_policy.is_set():
                ok, _reason = self.ensure_stream_for_task()
                fallback = self._fallback_capture
                if fallback is not None:
                    return fallback
                if ok and self.is_healthy:
                    return self
                raise ChannelFaultError(
                    self._last_error or self._fault_detail or tr("画面流不可用"))
        if self.is_healthy:
            return self
        self._recover_channel()
        active = self.resolve_active_capture()
        if active is not self:
            ensure = getattr(active, "ensure_channel_healthy", None)
            if callable(ensure):
                ensure()
            return active
        if not self.is_healthy:
            raise ChannelFaultError(
                self._fault_detail or tr("画面流不可用"))
        return self

    def ensure_channel_healthy(self) -> None:
        """动作前的通道闸门：不健康就阻塞等待恢复；恢复无望时抛 ChannelFaultError。"""
        self._ensure_channel_healthy_resolved()

    def capture_blocking(self, timeout: float = 5.0) -> np.ndarray | None:
        """运行期取帧：通道故障时先阻塞等待恢复，再返回最新帧。

        与 :meth:`capture`（永远返回最后一帧，UI 预览/截屏用）不同，这条路径
        在拿不到画面时宁可阻塞或抛错，绝不把「断流后的冻结帧」交给识别。
        注意：它目前只防通道故障，不防解码积压造成的滞后；滞后值见
        ``lag_seconds`` / ``lag_excess_seconds``（目前只记录，不改变取帧）。
        """
        active = self._ensure_channel_healthy_resolved()
        if active is not self:
            blocking = getattr(active, "capture_blocking", None)
            if callable(blocking):
                return blocking(timeout=timeout)
            return active.capture(timeout=timeout)
        # 观测：后续门控必须看「最新已解码帧」的 lag（lag_seconds），不能看
        # _last_frame_at——不发布期间它不前进，会把滞后误判成编码器停摆。
        if self._metrics_enabled:
            lag = self.lag_seconds
            excess = self.lag_excess_seconds
            logger.debug(
                "[AndroidStream] 取帧观测 "
                f"lag={'-' if lag is None else f'{lag * 1000:.0f}ms'} "
                f"excess={'-' if excess is None else f'{excess * 1000:.0f}ms'}")
        frame = self.capture(timeout=timeout)
        if frame is not None:
            return frame
        # 刚恢复时会话可能还没出首帧，按剩余预算短等一次
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            time.sleep(0.02)
            frame = self.capture(timeout=timeout)
            if frame is not None:
                return frame
        self._declare_fault(FAULT_STALL, tr("等待新画面超时"))
        raise ChannelFaultError(self._fault_detail or tr("等待新画面超时"))

    def _recover_channel(self) -> None:
        """单飞调用恢复钩子：同目标多个线程同时等恢复时只跑一条恢复链。"""
        with self._recover_lock:
            if self.is_healthy:
                return
            hook = self._stream_recovery
            if hook is None:
                raise ChannelFaultError(self._fault_detail or tr("画面流不可用"))
            hook(self)

    def _stop_interrupted(self, expected_epoch: int) -> bool:
        return bool(self._user_stop or self._stop_epoch != expected_epoch)

    def restart(self) -> bool:
        """重建整个会话（停 → 起）。_lifecycle_lock 仅串行化并发 restart()，不阻断外部 stop()。"""
        with self._lifecycle_lock:
            logger.info("[AndroidStream] 重建视频流会话")
            self.stop()
            expected_epoch = self._stop_epoch
            self._user_stop = False
            time.sleep(0.2)
            if self._stop_interrupted(expected_epoch):
                return False
            if not self.start(_expected_epoch=expected_epoch):
                return False
            self.clear_fault()
            return True

    def _fail(self, reason: str) -> None:
        """记录可展示的具体失败原因。

        上层只会说「截图后端不可用」；不提亮真实原因（协议不符、息屏无帧、
        server 启动失败）时，用户只能自己去翻日志，而日志里往往也只有一行。
        """
        self._last_error = reason
        logger.error(f"[AndroidStream] {reason}")

    # ─── 生命周期 ─────────────────────────────────────────

    def start(
        self,
        *,
        _expected_epoch: int | None = None,
        timeout: float | None = None,
    ) -> bool:
        """推送 jar → 启动 server → 建立连接 → 读协议头 → 启动解码线程 → 等待首帧"""
        total_deadline = (
            time.monotonic() + max(1.0, float(timeout))
            if timeout is not None else None
        )
        try:
            import av  # noqa: F401
        except ImportError:
            self._fail(tr("未安装 PyAV，无法解码视频流（请安装 av 依赖）"))
            return False

        expected_epoch = self._stop_epoch if _expected_epoch is None else _expected_epoch
        if _expected_epoch is not None and self._stop_interrupted(expected_epoch):
            return False
        try:
            self._running = True
            if _expected_epoch is None:
                self._user_stop = False
            self._last_error = ""
            self._fault = ""
            self._fault_detail = ""
            self._fault_notified = False
            self._consecutive_decode_errors = 0
            self._decode_thread_error = None
            self._ready_event.clear()
            self._transitioning = True
            self._pending_session = True
            self._codec_config = b""
            self._reset_lag_metrics(full=True)
            self._scid = random.randint(1, 0x7FFFFFFF)
            self._socket_name = f"scrcpy_{self._scid:08x}"

            # 0. 确定 max_size：0 表示使用设备原始分辨率（取较长边）
            if self._max_size <= 0:
                dev_w, dev_h = self._device.get_resolution()
                self._max_size = max(dev_w, dev_h)
                logger.debug(f"[AndroidStream] max_size=0，使用设备分辨率较长边: {self._max_size}")

            # 1. 推送 jar
            if self._stop_interrupted(expected_epoch):
                self._running = False
                return False
            if not self._push_jar() or self._stop_interrupted(expected_epoch):
                self._running = False
                return False

            # 2. 为本实例建立独占动态 forward。不能使用固定端口，也不能
            # --remove-all，否则多设备会互相抢占并清掉 Agent 的映射。
            self._cleanup_forward()
            self._video_port = self._device.forward_dynamic(
                f"localabstract:{self._socket_name}")
            if self._video_port is None or self._stop_interrupted(expected_epoch):
                if not self._stop_interrupted(expected_epoch):
                    self._fail(tr("无法建立 scrcpy 视频端口转发"))
                self._cleanup_forward()
                self._running = False
                return False
            logger.debug(
                f"[AndroidStream] adb forward tcp:{self._video_port} "
                f"-> localabstract:{self._socket_name}")

            # 3. 启动 server
            if not self._start_server() or self._stop_interrupted(expected_epoch):
                self.stop()
                return False

            # 4. 连接 socket
            if not self._connect_socket() or self._stop_interrupted(expected_epoch):
                self.stop()
                return False

            # 5. 读协议头（device meta + codec id + session packet）
            # scrcpy server 启动/初始化可能需要数秒（jar 推送、app_process
            # 拉起、编码器初始化），此前"3 次共 1.3 秒"的重试常常在 server
            # 就绪前就放弃。这里改为截止时间内的持续重连等待；dummy byte
            # 读不到只说明 server 还没准备好，不算通道异常。
            header_deadline = time.monotonic() + 10.0
            if total_deadline is not None:
                header_deadline = min(header_deadline, total_deadline)
            attempt = 0
            while True:
                if self._stop_interrupted(expected_epoch):
                    self.stop()
                    return False
                attempt += 1
                try:
                    header_ok = self._read_protocol_header()
                except ScrcpyProtocolError as exc:
                    # 协议不符重试无意义，直接中止并保留原因给上层展示
                    self._last_error = tr(
                        "scrcpy 协议版本变化，不符合预期："
                        "客户端按 {version} 实现，{detail}"
                    ).format(version=_SERVER_VERSION, detail=exc)
                    logger.error(f"[AndroidStream] {self._last_error}")
                    self.stop()
                    return False
                if header_ok:
                    break
                if time.monotonic() >= header_deadline:
                    self._fail(tr(
                        "等待 {seconds} 秒仍无法读取视频流协议头"
                        "（scrcpy server 启动失败或版本不符）").format(seconds=10))
                    self.stop()
                    return False
                logger.debug(
                    f"[AndroidStream] 协议头读取失败，server 未就绪，"
                    f"继续等待（第 {attempt} 次）")
                # 关闭当前 socket，等待后重连
                sock = self._sock
                self._sock = None
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
                time.sleep(0.5)
                if self._stop_interrupted(expected_epoch) or not self._connect_socket():
                    self.stop()
                    return False

            # 6. 启动解码线程
            if self._stop_interrupted(expected_epoch):
                self.stop()
                return False
            with self._decoder_lock:
                self._decoder = cast("_VideoDecoder", av.CodecContext.create("h264", "r"))
            self._decode_thread = threading.Thread(
                target=self._decode_loop, daemon=True, name="android-stream-decode"
            )
            self._decode_thread.start()
            self._last_rx_at = time.monotonic()
            self._last_frame_at = time.monotonic()

            # 7. 等待首帧（解码线程若已崩溃则立即失败，报真实原因）
            deadline = time.monotonic() + 5.0
            if total_deadline is not None:
                deadline = min(deadline, total_deadline)
            while not self._ready_event.is_set() and time.monotonic() < deadline:
                if not self._running or self._stop_interrupted(expected_epoch):
                    break
                decode_thread = self._decode_thread
                if decode_thread is not None and not decode_thread.is_alive():
                    break
                time.sleep(0.05)

            if self._stop_interrupted(expected_epoch):
                decode_thread = self._decode_thread
                if (
                    self._sock is not None
                    or self._server_proc is not None
                    or (decode_thread is not None and decode_thread.is_alive())
                    or self._video_port is not None
                ):
                    self.stop()
                else:
                    self._running = False
                return False

            if self._latest_frame is None:
                if self._decode_thread_error:
                    self._fail(tr(
                        "解码线程异常退出：{error}").format(error=self._decode_thread_error))
                else:
                    self._fail(tr(
                        "5 秒内未收到首帧（手机息屏、锁屏或当前画面无法编码时会出现）；"
                        "请点亮屏幕后重试"))
                self.stop()
                return False

            h, w = self._latest_frame.shape[:2]
            self._size = (w, h)
            self._last_frame_at = time.monotonic()
            logger.info(
                f"[AndroidStream] 启动成功 scrcpy={_SERVER_VERSION} "
                f"分辨率={w}x{h} max_fps={self._max_fps} max_size={self._max_size}"
            )
            self.paused_by_policy.clear()
            self._fallback_capture = None
            self._fallback_reason = ""
            return True

        except Exception as e:  # noqa: BLE001
            self._fail(tr("启动视频流失败：{error}").format(error=e))
            self.stop()
            return False

    def stop(self):
        """停止解码线程 → 关闭 socket → 终止 server → 清理 forward"""
        # 主动停止不算故障：置位后解码线程与看门狗都不会再报错
        self._user_stop = True
        self._running = False
        self._stop_epoch += 1
        self._ready_event.clear()
        self._transitioning = True

        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

        proc = self._server_proc
        self._server_proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

        decode_thread_stuck = False
        decode_thread = self._decode_thread
        if decode_thread is not None and decode_thread.is_alive():
            decode_thread.join(timeout=2.0)
            if decode_thread.is_alive():
                # 解码线程未按时退出（可能阻塞在 decoder.parse/decode），
                # 此时不能清 _decoder，否则线程访问已释放对象触发 native crash
                decode_thread_stuck = True
                self._stuck_decode_thread = decode_thread
                logger.warning("[AndroidStream] 解码线程 2s 内未退出，保留 decoder 引用避免竞态")
        if self._decode_thread is decode_thread:
            self._decode_thread = None

        self._cleanup_forward()
        # 只杀本会话的服务端。scid 是随机 31 位，按它精确匹配即可命中
        # 本实例的 sh 包装进程与 app_process；绝不能用 pkill -f scrcpy-server，
        # 那会连带杀掉同设备上其他目标、其他客户端（包括用户正在跑的批量任务）
        # 的会话——它们的 socket 只会收到一次静默 EOF。
        scid = self._scid
        if scid:
            try:
                subprocess.run(
                    [*self._device._base(), "shell",
                     "pkill", "-f", f"scid={scid:08x}"],
                    capture_output=True, timeout=5, **SUBPROCESS_NO_WINDOW,
                    **adb_subprocess_env_kwargs(),
                )
            except Exception as exc:  # noqa: BLE001 - 断连停流时 pkill 失败不得阻断清理与重建
                logger.debug(f"[AndroidStream] 清理远端 scrcpy 进程失败（已忽略）: {exc}")

        stuck = self._stuck_decode_thread
        if stuck is not None and not stuck.is_alive():
            if self._stuck_decode_thread is stuck:
                self._stuck_decode_thread = None
            stuck = None
        if not decode_thread_stuck and stuck is None:
            with self._decoder_lock:
                self._decoder = None
        logger.debug("[AndroidStream] 已停止")

    # ─── 截图接口（继承 CaptureBackend）────────────────────

    def capture(self, timeout: float = 5.0) -> np.ndarray | None:
        """零延迟取帧 — 返回后台线程已解码的最新帧副本"""
        active = self.resolve_active_capture()
        if active is not self:
            return active.capture(timeout=timeout)
        if self._on_demand:
            fallback = self._fallback_capture
            if fallback is not None:
                return fallback.capture(timeout=timeout)
            if not self.is_streaming and self.paused_by_policy.is_set():
                return self.capture_lossless(timeout=timeout)
        with self._frame_lock:
            if self._latest_frame is None:
                return None
            return self._latest_frame.copy()

    def capture_lossless(self, timeout: float = 10.0) -> np.ndarray | None:
        """无损截图 — 回退到 adb screencap 获取高质量图像（用于 OCR）

        scrcpy 视频流使用 H.264 有损压缩，文字边缘可能出现压缩伪影影响 OCR。
        此方法通过 screencap 获取无损 PNG 截图，确保文字清晰。

        Args:
            timeout: 超时秒数（默认 10s，screencap 比视频流慢）

        Returns:
            BGR numpy 数组，失败返回 None
        """
        try:
            # 无损直取仅用于比对/降级回退，超时或异常由调用方决定回退视频流，
            # 不得进入 ADB 恢复循环误判「动作可能已经执行」阻塞健康视频流。
            png_bytes = self._device.shell_bytes(
                "exec-out", "screencap", "-p",
                timeout=timeout, retry_safe=True, recover=False,
            )
        except subprocess.TimeoutExpired:
            logger.warning(f"[AndroidStream] screencap 超时（{timeout:.1f}s）")
            return None
        except Exception as e:
            logger.warning(f"[AndroidStream] screencap 执行异常: {e}")
            return None

        if not png_bytes:
            logger.error("[AndroidStream] screencap 返回空数据")
            return None

        try:
            import cv2
            arr = np.frombuffer(png_bytes, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is None:
                logger.error("[AndroidStream] PNG 解码失败")
                return None
            return img
        except Exception as e:
            logger.error(f"[AndroidStream] screencap 解码失败: {e}")
            return None

    def get_capture_size(self) -> tuple[int, int]:
        """返回实际截图尺寸 (width, height)"""
        fallback = self._fallback_capture
        if fallback is not None:
            return fallback.get_capture_size()
        if self._size is not None:
            return self._size
        deadline = time.monotonic() + 3.0
        while self._size is None and time.monotonic() < deadline:
            time.sleep(0.1)
        return self._size or (0, 0)

    def wait_ready(
        self, timeout: float = 10.0, *, expected_orientation: str = "any",
    ) -> bool:
        """等待当前 session 的首个有效帧，并可校验画面方向。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        orientation = str(expected_orientation or "any").lower()
        while self._running and time.monotonic() < deadline:
            if self._ready_event.wait(timeout=min(0.1, max(0.0, deadline - time.monotonic()))):
                with self._frame_lock:
                    frame = self._latest_frame
                    if frame is None:
                        continue
                    h, w = frame.shape[:2]
                if orientation == "landscape" and w <= h:
                    time.sleep(0.05)
                    continue
                if orientation == "portrait" and h <= w:
                    time.sleep(0.05)
                    continue
                return True
        return False

    # ─── 帧回调（UI 订阅）────────────────────────────────

    def set_on_frame(self, callback):
        """订阅帧回调，实现预览区实时视频流

        Args:
            callback: callable(np.ndarray) — 接收 BGR 帧。
                      注意此回调在解码线程执行，UI 侧需通过 Qt 信号转发到主线程。
        """
        self._on_frame_callback = callback

    # ─── 内部：jar 推送 ──────────────────────────────────

    def _push_jar(self) -> bool:
        """推送 scrcpy-server.jar 到设备（哈希一致跳过，不一致则先推临时文件再原子替换）"""
        if not self._jar_local.exists():
            self._fail(tr("找不到 scrcpy-server.jar：{path}").format(path=self._jar_local))
            return False
        try:
            local_sha = hashlib.sha256(self._jar_local.read_bytes()).hexdigest()
            probe = subprocess.run(
                [*self._device._base(), "shell", "sha256sum", _REMOTE_JAR_PATH],
                capture_output=True, timeout=5,
                **SUBPROCESS_TEXT, **SUBPROCESS_NO_WINDOW,
                **adb_subprocess_env_kwargs(),
            )
            if probe.returncode == 0:
                remote_sha = (probe.stdout or "").strip().split(None, 1)[0].lower()
                if remote_sha == local_sha.lower():
                    logger.debug(f"[AndroidStream] 设备端 jar 哈希一致，跳过推送: {_REMOTE_JAR_PATH}")
                    return True
        except Exception:  # noqa: BLE001 - sha256sum 不可用或超时直接走正常推送
            pass

        tmp_remote = f"{_REMOTE_JAR_PATH}.{self._scid:08x}.tmp"
        r = subprocess.run(
            [*self._device._base(), "push", str(self._jar_local), tmp_remote],
            capture_output=True, timeout=30,
            **SUBPROCESS_TEXT, **SUBPROCESS_NO_WINDOW,
            **adb_subprocess_env_kwargs(),
        )
        if r.returncode != 0:
            self._fail(tr("推送 scrcpy-server.jar 失败：{detail}").format(
                detail=(r.stderr or "").strip()[:200]))
            return False
        mv = subprocess.run(
            [*self._device._base(), "shell", "mv", "-f", tmp_remote, _REMOTE_JAR_PATH],
            capture_output=True, timeout=10,
            **SUBPROCESS_TEXT, **SUBPROCESS_NO_WINDOW,
            **adb_subprocess_env_kwargs(),
        )
        if mv.returncode != 0:
            try:
                subprocess.run(
                    [*self._device._base(), "shell", "rm", "-f", tmp_remote],
                    capture_output=True, timeout=5,
                    **SUBPROCESS_NO_WINDOW, **adb_subprocess_env_kwargs(),
                )
            except Exception:  # noqa: BLE001
                pass
            self._fail(tr("推送 scrcpy-server.jar 失败：{detail}").format(
                detail=(mv.stderr or "").strip()[:200]))
            return False
        logger.debug(f"[AndroidStream] jar 已推送到 {_REMOTE_JAR_PATH}")
        return True

    # ─── 内部：server 管理 ────────────────────────────────

    def _start_server(self) -> bool:
        """启动 scrcpy 4.1 server 进程"""
        scid_hex = f"{self._scid:08x}"
        shell_cmd = (
            f"CLASSPATH={_REMOTE_JAR_PATH} "
            f"app_process / com.genymobile.scrcpy.Server {_SERVER_VERSION} "
            f"scid={scid_hex} log_level=info audio=false "
            f"max_size={self._max_size} max_fps={self._max_fps} "
            f"control=false tunnel_forward=true cleanup=false"
        )
        self._server_stderr_tail.clear()
        try:
            self._server_proc = subprocess.Popen(
                [*self._device._base(), "shell", shell_cmd],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                **SUBPROCESS_NO_WINDOW,
                **adb_subprocess_env_kwargs(),
            )
            proc = self._server_proc
            self._stderr_thread = threading.Thread(
                target=self._drain_server_stderr,
                args=(proc,),
                daemon=True,
                name="android-stream-stderr",
            )
            self._stderr_thread.start()
            logger.debug(f"[AndroidStream] server 进程已启动 pid={self._server_proc.pid}")
        except Exception as e:
            self._fail(tr("启动 scrcpy server 失败：{error}").format(error=e))
            self._server_proc = None
            return False

        # 等待 server 就绪（监听 socket）
        time.sleep(1.5)
        if self._server_proc.poll() is not None:
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=1.0)
            detail = "\n".join(self._server_stderr_tail)[:300]
            self._fail(tr("scrcpy server 启动失败（返回码 {rc}）：{detail}").format(
                rc=self._server_proc.returncode,
                detail=detail))
            self._server_proc = None
            return False

        logger.debug("[AndroidStream] server 进程运行中")
        return True

    def _drain_server_stderr(self, proc: subprocess.Popen) -> None:
        """持续排空 scrcpy server stderr，防止 OS 管道缓冲写满导致视频流死锁。"""
        stream = proc.stderr
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode(errors="replace").strip()
                if line:
                    self._server_stderr_tail.append(line)
                    if len(self._server_stderr_tail) > 20:
                        del self._server_stderr_tail[:-20]
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    # ─── 内部：socket 连接 ────────────────────────────────

    def _connect_socket(self) -> bool:
        """通过 adb forward 连接 server 的 video socket"""
        port = self._video_port
        if port is None:
            logger.error("[AndroidStream] video forward 尚未建立")
            return False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                self._sock = socket.create_connection(("127.0.0.1", port), timeout=2)
                self._sock.settimeout(5.0)
                logger.debug(f"[AndroidStream] 已连接到 video socket (port {port})")
                return True
            except (ConnectionRefusedError, OSError):
                time.sleep(0.2)
        self._fail(tr("连接 scrcpy 视频端口超时（端口 {port}）").format(port=port))
        return False

    # ─── 内部：协议头解析 ─────────────────────────────────

    def _read_protocol_header(self) -> bool:
        """读取 scrcpy 4.1 协议头：dummy byte + 64 字节设备名 + 4 字节 codec ID + 12 字节 session packet

        tunnel_forward=true 时 server 先发 1 字节 dummy byte（0x00），用于检测连接错误。
        """
        assert self._sock is not None
        try:
            # 0. Dummy byte（1 字节，forward 连接特有）
            dummy = self._recv_exact(_DUMMY_BYTE_SIZE)
            if dummy is None:
                logger.error("[AndroidStream] 读取 dummy byte 失败")
                return False
            logger.debug(f"[AndroidStream] dummy byte: 0x{dummy[0]:02x}")

            # 1. 设备名（64 字节固定长度，UTF-8 零填充）
            meta = self._recv_exact(_DEVICE_META_SIZE)
            if meta is None:
                logger.error("[AndroidStream] 读取设备名失败")
                return False
            device_name = meta.decode("utf-8").rstrip("\x00")
            logger.debug(f"[AndroidStream] 设备名: {device_name}")

            # 2. Codec ID（4 字节，如 b'h264'）
            codec_id = self._recv_exact(4)
            if codec_id is None:
                logger.error("[AndroidStream] 读取 codec ID 失败")
                return False
            codec_name = codec_id.decode("ascii", errors="replace")
            logger.debug(f"[AndroidStream] codec: {codec_name}")

            # 3. Session packet（12 字节：flags + width + height）
            session = self._recv_exact(12)
            if session is None:
                logger.error("[AndroidStream] 读取 session packet 失败")
                return False
            if not session[0] & 0x80:
                raise ScrcpyProtocolError(
                    f"首包不是 session packet（期望首字节高位置 1，实际 "
                    f"0x{session[0]:02x}，前 12 字节 {session.hex()}）"
                )
            self._handle_session_packet(session, initial=True)

            return True

        except ScrcpyProtocolError:
            raise
        except Exception as e:
            logger.error(f"[AndroidStream] 读取协议头异常: {e}")
            return False

    def _recv_exact(self, n: int) -> bytes | None:
        """从 socket 精确读取 n 字节"""
        assert self._sock is not None
        buf = b""
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def _handle_session_packet(self, header: bytes, *, initial: bool = False) -> None:
        """接收 scrcpy 在启动及显示方向变化时发送的无 payload session 包。"""
        width = struct.unpack(">I", header[4:8])[0]
        height = struct.unpack(">I", header[8:12])[0]
        previous = self._session_size
        self._session_size = (width, height)
        self._pending_session = True
        self._codec_config = b""
        self._transitioning = True
        self._ready_event.clear()
        with self._frame_lock:
            self._latest_frame = None
        # 编码器重建后 PTS 可能换基准，旧锚点会把跳变算成巨大滞后。
        self._reset_lag_metrics()
        logger.info(
            f"[AndroidStream] session {'初始化' if initial else '切换'}: "
            f"{previous or '-'} -> {width}x{height}")
        if not initial:
            # Android 方向变化会重建 MediaCodec。PyAV 的旧参考帧不可跨 encoder
            # session 复用，因此同步丢弃并重建解码上下文。
            try:
                import av
                with self._decoder_lock:
                    self._decoder = cast("_VideoDecoder", av.CodecContext.create("h264", "r"))
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[AndroidStream] session 切换后重建解码器失败: {exc}")

    @staticmethod
    def _pop_stream_packet(buf: bytes):
        """从缓冲区弹出一个 scrcpy packet；数据不足返回 ``None``。

        返回 ``(kind, header, payload, remaining)``。session 包固定 12 字节且
        没有 payload；media 包的 payload 长度才由 header[8:12] 声明。
        """
        if len(buf) < 12:
            return None
        header = buf[:12]
        if header[0] & 0x80:
            return "session", header, b"", buf[12:]
        payload_size = struct.unpack(">I", header[8:12])[0]
        if payload_size > _MAX_MEDIA_PAYLOAD:
            raise _OversizePacketError(payload_size)
        if len(buf) < 12 + payload_size:
            return None
        return (
            "media", header, buf[12:12 + payload_size],
            buf[12 + payload_size:],
        )

    # ─── 内部：解码循环 ───────────────────────────────────

    def _decode_loop(self):
        """后台线程：持续读取 scrcpy 视频流 → 增量解码 → 更新最新帧

        scrcpy media packet 格式（12 字节帧头 + payload）：
        - byte 0-7: PTS + flags
          bit63=session packet（session 包不进入本循环）、bit62=codec config、
          bit61=keyframe；低 61 位是设备端 MediaCodec 的 PTS（微秒）
        - byte 8-11: packet size (H.264 payload 大小，big-endian)
        - byte 12+: raw H.264 payload
        """

        frame_interval = 1.0 / self._max_fps if self._max_fps > 0 else 0.0
        last_frame_time = 0.0
        buf = b""

        try:
            self._decode_loop_inner(frame_interval, last_frame_time, buf)
        except Exception as e:  # noqa: BLE001
            # 线程级致命错误（如转换函数签名/依赖问题）：记录真实原因，
            # 让 start() 的首帧等待立即失败并报出它，而不是落到"息屏"误导提示
            if not self._user_stop:
                logger.error(
                    f"[AndroidStream] 解码线程崩溃: {type(e).__name__}: {e}",
                    exc_info=True)
                self._decode_thread_error = f"{type(e).__name__}: {e}"

    def _decode_loop_inner(self, frame_interval: float, last_frame_time: float, buf: bytes) -> None:
        while self._running:
            self._maybe_log_metrics(time.monotonic())
            sock = self._sock
            if sock is None:
                break
            try:
                data = sock.recv(65536)
            except socket.timeout:
                continue
            except OSError as exc:
                # socket 被 stop() 关闭是正常退出；其余情况就是通道断了
                if not self._user_stop:
                    self._declare_fault(
                        FAULT_SOCKET_EOF,
                        tr("视频流连接被中断：{error}").format(error=exc))
                break
            except Exception as e:  # noqa: BLE001
                if not self._user_stop:
                    self._declare_fault(
                        FAULT_SOCKET_EOF,
                        tr("读取视频流异常：{error}").format(error=e))
                break

            if not data:
                if not self._user_stop:
                    self._declare_fault(
                        FAULT_SOCKET_EOF,
                        tr("视频流连接已被对端关闭（scrcpy 会话结束或被其他程序清理）"))
                break

            self._rx_bytes += len(data)
            self._last_rx_at = time.monotonic()
            buf += data

            # scrcpy 在方向/显示属性变化时会在同一流中再次插入无 payload
            # session packet，不能将其 byte 8-11 的 height 当成 payload size。
            while len(buf) >= 12:
                try:
                    parsed = self._pop_stream_packet(buf)
                except _OversizePacketError as exc:
                    # 剩余 payload 还在 socket 里，清空缓冲无法恢复包边界；
                    # 声明故障让恢复链重建会话。
                    self._count_oversize_packet(exc.size, time.monotonic())
                    self._declare_fault(
                        FAULT_DECODE,
                        tr("视频包长度异常，画面流已失步（需要重建会话）"))
                    return
                if parsed is None:
                    break
                kind, header, h264_data, buf = parsed
                if kind == "session":
                    self._handle_session_packet(header)
                    continue

                pts_flags = struct.unpack(">Q", header[:8])[0]
                if not h264_data:
                    logger.warning("[AndroidStream] 忽略空 media packet")
                    continue

                is_config = bool(pts_flags & _FLAG_CONFIG)
                if is_config:
                    # scrcpy 官方客户端对 H.26x 将 codec config 前置到下一帧。
                    self._codec_config += h264_data
                    continue

                now = time.monotonic()
                pts_us = pts_flags & _PTS_MASK
                # 用未拼接 SPS/PPS 的原始 payload 判断首个 slice 类型。
                self._observe_media_packet(pts_flags, h264_data, now)
                if self._codec_config:
                    h264_data = self._codec_config + h264_data
                    self._codec_config = b""

                # 解码 H.264 帧（加锁保护 decoder 并发访问）
                try:
                    with self._decoder_lock:
                        if self._decoder is None:
                            break
                        packets = self._decoder.parse(h264_data)
                except Exception:
                    self._note_decode_error()
                    continue

                for pkt in packets:
                    try:
                        with self._decoder_lock:
                            if self._decoder is None:
                                break
                            frames = self._decoder.decode(pkt)
                    except Exception:
                        self._note_decode_error()
                        continue
                    for frame in frames:
                        frame_now = time.monotonic()
                        # 先记滞后再限频：被限频丢掉的帧同样是「已解码」，
                        # 后续门控必须能看到解码队列的真实滞后。
                        self._record_decoded_frame(pts_us, frame_now)
                        if frame_interval and frame_now - last_frame_time < frame_interval:
                            continue
                        last_frame_time = frame_now

                        bgr = self._frame_to_bgr(frame)
                        h, w = bgr.shape[:2]
                        target = self._session_size
                        if target is not None and (w, h) != target:
                            logger.debug(
                                f"[AndroidStream] 丢弃旧 session 帧 {w}x{h}，"
                                f"等待 {target[0]}x{target[1]}")
                            continue
                        with self._frame_lock:
                            self._latest_frame = bgr
                            self._frame_sequence += 1
                        with self._metrics_lock:
                            self._published_frames += 1
                            self._metrics_published += 1
                        self._last_frame_at = time.monotonic()
                        self._consecutive_decode_errors = 0
                        self._size = (w, h)
                        if self._pending_session:
                            self._pending_session = False
                            self._generation += 1
                            self._transitioning = False
                            self._ready_event.set()
                            logger.info(
                                f"[AndroidStream] session 已就绪 generation="
                                f"{self._generation} frame={w}x{h}")

                        if self._on_frame_callback:
                            try:
                                self._on_frame_callback(bgr)
                            except Exception as e:
                                logger.debug(f"[AndroidStream] 帧回调异常: {e}")

            # 解析循环结束时 buf 只可能残留「一个包的前半段」；能涨到上限
            # 说明长度字段本身就是错的，没有可保留的包边界，只能整段丢弃。
            if len(buf) > _MAX_MEDIA_PAYLOAD + 12:
                self._count_oversize_packet(len(buf), time.monotonic())
                self._declare_fault(
                    FAULT_DECODE,
                    tr("视频包长度异常，画面流已失步（需要重建会话）"))
                return

        # flush decoder 仅在正常退出时执行（非停止信号触发），避免退出时阻塞
        if self._running:
            with self._decoder_lock:
                if self._decoder is None:
                    return
                try:
                    for frame in self._decoder.decode():
                        bgr = self._frame_to_bgr(frame)
                        with self._frame_lock:
                            self._latest_frame = bgr
                except Exception:
                    pass

    # ─── 内部：帧时延观测（Phase 1 只记录）────────────────

    def _reset_lag_metrics(self, *, full: bool = False) -> None:
        """重建/切换会话后重置 PTS 锚点与基线。

        编码器重建后 PTS 可能换基准，旧锚点会把跳变算成巨大滞后；基线
        也必须重学，否则会沿用上一个 session 的管线延迟。
        """
        with self._metrics_lock:
            self._pts_anchor = None
            self._last_pts = None
            self._lag_current = None
            self._lag_decoded = None
            self._lag_min = None
            self._lag_max_interval = None
            self._lag_baseline = None
            self._lag_samples.clear()
            self._baseline_window_open = False
            self._baseline_rate_window.clear()
            self._lag_interval_samples.clear()
            self._metrics_summary_at = time.monotonic()
            self._metrics_at = time.monotonic()
            self._metrics_recv = 0
            self._metrics_decoded = 0
            self._metrics_published = 0
            if full:
                self._recv_frames = 0
                self._decoded_frames = 0
                self._published_frames = 0
                self._flag_hist = [0] * 8
                self._idr_seen = 0
                self._idr_with_flag = 0
                self._flag_without_idr = 0
                self._key_flag_state = 0
                self._key_flag_warned = False
                self._oversize_packets = 0
                self._oversize_warned_at = 0.0

    def _observe_media_packet(
        self, pts_flags: int, payload: bytes, now: float,
    ) -> float | None:
        """记录一个 media 包的 PTS / flags，返回相对锚点的滞后。

        首包只建立锚点。关键帧位是协议假设，先靠 IDR NAL 交叉验证；
        验证通过前滞后照常采样，但日志会标 ``keyflag=0`` 便于复核。
        """
        pts_us = pts_flags & _PTS_MASK
        has_key_flag = bool(pts_flags & _FLAG_KEY_FRAME)
        nal_type = _first_slice_nal_type(payload)
        confirmed_now = False
        with self._metrics_lock:
            self._recv_frames += 1
            self._metrics_recv += 1
            self._flag_hist[(pts_flags >> 61) & 0x7] += 1
            if nal_type == _H264_NAL_IDR:
                self._idr_seen += 1
                if has_key_flag:
                    self._idr_with_flag += 1
                    if self._key_flag_state == 0:
                        self._key_flag_state = 1
                        confirmed_now = True
            elif has_key_flag:
                self._flag_without_idr += 1

            anchor = self._pts_anchor
            lag: float | None = None
            if anchor is None:
                self._pts_anchor = (pts_us, now)
                self._last_pts = pts_us
            elif self._last_pts is not None and pts_us < self._last_pts:
                # PTS 回退：编码器换了时间基准却没有发 session 包。此时
                # Δpts 是负数，算出来会像「巨大积压」，必须重建锚点。
                self._pts_anchor = (pts_us, now)
                self._last_pts = pts_us
                self._lag_current = None
            else:
                self._last_pts = pts_us
                candidate = (now - anchor[1]) - (pts_us - anchor[0]) / 1_000_000.0
                if candidate < -1.0:
                    # 反向跳变（PTS 前跳）同样说明基准变了。
                    self._pts_anchor = (pts_us, now)
                    self._lag_current = None
                else:
                    self._lag_current = candidate
                    lag = candidate
        if confirmed_now:
            logger.debug(
                "[AndroidStream] bit61 已确认为关键帧位（IDR NAL 与 flag 同步出现）")
        return lag

    def _lag_at(self, pts_us: int, now: float) -> float | None:
        """用锚点计算指定 PTS 在本机时刻 ``now`` 的滞后（秒）。"""
        with self._metrics_lock:
            anchor = self._pts_anchor
        if anchor is None:
            return None
        return (now - anchor[1]) - (pts_us - anchor[0]) / 1_000_000.0

    def _record_decoded_frame(self, pts_us: int, now: float) -> float | None:
        """记录每个解码帧的滞后，包括随后被限频丢弃的帧。"""
        if not self._metrics_enabled:
            return None
        lag = self._lag_at(pts_us, now)
        with self._metrics_lock:
            self._decoded_frames += 1
            self._metrics_decoded += 1
            if lag is None:
                return None
            self._lag_decoded = lag
            if self._lag_min is None or lag < self._lag_min:
                self._lag_min = lag
            if self._lag_max_interval is None or lag > self._lag_max_interval:
                self._lag_max_interval = lag
            self._lag_interval_samples.append(lag)
            if self._lag_baseline is None and self._baseline_window_open:
                self._lag_samples.append(lag)
        return lag

    def _count_oversize_packet(self, size: int, now: float) -> None:
        """记一次包头失步；剩余字节无法按包边界恢复，由调用方声明故障重建会话。"""
        with self._metrics_lock:
            self._oversize_packets += 1
            should_warn = now - self._oversize_warned_at >= 5.0
            if should_warn:
                self._oversize_warned_at = now
        if should_warn:
            logger.warning(
                f"[AndroidStream] 视频包声明 {size} 字节，缓冲已与包边界失步："
                "当前会话无法继续按包解析，等待重建")

    def _maybe_log_metrics(self, now: float) -> None:
        """每秒输出接收/解码/发布帧率与滞后分布，用来确认观测口径。"""
        if not self._metrics_enabled:
            return
        with self._metrics_lock:
            elapsed = now - self._metrics_at
            if elapsed < 1.0:
                return
            recv_fps = self._metrics_recv / elapsed
            dec_fps = self._metrics_decoded / elapsed
            pub_fps = self._metrics_published / elapsed
            self._metrics_recv = 0
            self._metrics_decoded = 0
            self._metrics_published = 0
            self._metrics_at = now

            baseline_window_open = False
            if self._lag_baseline is None and not self._baseline_window_open:
                self._baseline_rate_window.append(dec_fps)
                if len(self._baseline_rate_window) > _BASELINE_STABLE_SECONDS:
                    self._baseline_rate_window.pop(0)
                rates = self._baseline_rate_window
                if (len(rates) == _BASELINE_STABLE_SECONDS
                        and min(rates) >= _BASELINE_RATE_MIN_FPS
                        and max(rates) <= min(rates) * _BASELINE_RATE_MAX_RATIO):
                    self._baseline_window_open = True
                    baseline_window_open = True

            if (self._key_flag_state == 0 and self._idr_seen >= 3
                    and self._idr_with_flag == 0):
                self._key_flag_state = -1

            lag = self._lag_current
            lag_decoded = self._lag_decoded
            lag_min = self._lag_min
            lag_max = self._lag_max_interval
            self._lag_max_interval = None
            baseline = self._lag_baseline
            flag_hist = {f"{i:03b}": n for i, n in enumerate(self._flag_hist) if n}
            idr_seen = self._idr_seen
            idr_with_flag = self._idr_with_flag
            flag_without_idr = self._flag_without_idr
            oversize = self._oversize_packets
            key_flag_state = self._key_flag_state
            frozen = False
            if baseline is None and len(self._lag_samples) >= _LAG_BASELINE_SAMPLES:
                samples = sorted(self._lag_samples)
                baseline = max(
                    0.0, samples[int(len(samples) * _LAG_BASELINE_PERCENTILE)])
                self._lag_baseline = baseline
                self._lag_samples.clear()
                frozen = True

            summary = None
            if now - self._metrics_summary_at >= _METRICS_SUMMARY_SECONDS:
                self._metrics_summary_at = now
                if self._lag_interval_samples:
                    samples = sorted(self._lag_interval_samples)
                    summary = (
                        samples[int(len(samples) * 0.5)],
                        samples[int(len(samples) * 0.9)],
                        samples[-1],
                        len(samples),
                    )
                    self._lag_interval_samples.clear()

        def _ms(value: float | None) -> str:
            return "-" if value is None else f"{value * 1000:.0f}"

        logger.debug(
            f"[AndroidStream] 观测 recv={recv_fps:.1f}fps dec={dec_fps:.1f}fps "
            f"pub={pub_fps:.1f}fps lag={_ms(lag)}ms dec_lag={_ms(lag_decoded)}ms "
            f"base={_ms(baseline)}ms min={_ms(lag_min)}ms max={_ms(lag_max)}ms "
            f"flags={flag_hist} idr={idr_seen}/flag={idr_with_flag} "
            f"flag_non_idr={flag_without_idr} keyflag={key_flag_state} "
            f"oversize={oversize}")
        if frozen:
            logger.info(f"[AndroidStream] 滞后基线冻结 baseline={baseline:.3f}s")
        if baseline_window_open:
            logger.info("[AndroidStream] 帧率稳定，开始采样滞后基线")
        if summary is not None:
            p50, p90, max_lag, count = summary
            logger.info(
                f"[AndroidStream] 压测摘要 samples={count} "
                f"lag_p50={_ms(p50)}ms lag_p90={_ms(p90)}ms "
                f"lag_max={_ms(max_lag)}ms base={_ms(baseline)}ms "
                f"recv={recv_fps:.1f}fps dec={dec_fps:.1f}fps "
                f"pub={pub_fps:.1f}fps keyflag={key_flag_state} "
                f"oversize={oversize}")
        if key_flag_state == -1 and not self._key_flag_warned:
            self._key_flag_warned = True
            logger.warning(
                "[AndroidStream] 已看到 IDR 帧但 pts_flags 的 bit61 从未置位，"
                "关键帧位假设不成立，PTS 掩码需要复核")

    # ─── 内部：健康观测 ───────────────────────────────────

    def _note_decode_error(self) -> None:
        """统计解码失败（诊断计数）。不声明 fault：解码器可能自行恢复。"""
        self._decode_errors += 1
        self._consecutive_decode_errors += 1

    def _frame_to_bgr(self, frame) -> np.ndarray:
        """将 PyAV VideoFrame 转换为 BGR numpy 数组

        PyAV 的 to_ndarray 是否共享 AVFrame 缓冲取决于格式与版本；这里显式
        拷贝，保证发布出去的数据不依赖 frame 生命周期（解码线程随后会释放它）。
        """
        if frame.format.name != "bgr24":
            frame = frame.reformat(format="bgr24")
        arr = frame.to_ndarray()
        return np.array(arr, copy=True, order="C")

    # ─── 内部：forward 清理 ───────────────────────────────

    def _cleanup_forward(self):
        """只清理本实例创建的 adb forward 规则。"""
        port = self._video_port
        self._video_port = None
        if port is None:
            return
        self._device.remove_forward(f"tcp:{port}")
