"""纯 Python 分通道受控任务执行器（零 Qt 依赖）。

设计目标：
1. 按通道（``network`` / ``io`` / ``compute`` / ``default``）隔离并发上限，
   避免弱网点击堆积大量 OS 线程或拖慢其它类型任务；
2. 支持按 ``dedup_key`` 做通道内在途去重（同一通道内相同键复用同一次在途 Future；
   UI 层的 ``AsyncTaskScope`` 会自动附加作用域前缀，避免不同对话框关闭时误取消彼此任务）；
3. 所有在途任务统一登记，支持协作取消（``CancelToken``）与应用退出时集中收线；
4. 关闭收线时向在途任务发出协作取消信号并取消未开始排队任务，同时记录仍未
   结束的在途任务（底层 ``ThreadPoolExecutor`` 线程在 Python 退出阶段会由
   atexit 等待完成，因此耗时任务应配置合理的网络/IO 超时并响应 ``CancelToken``）。
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Generic, TypeVar

from loguru import logger

from .cancel import CancelToken, TaskCancelledError

T = TypeVar("T")

#: 各通道默认并发上限。
LANE_MAX_WORKERS: dict[str, int] = {
    "network": 6,
    "io": 4,
    "compute": 4,
    "default": 4,
}


class TaskHandle(Generic[T]):
    """单次后台任务的只读句柄，封装 Future 与协作取消令牌。"""

    def __init__(
        self,
        future: Future[T],
        cancel_token: CancelToken,
        *,
        lane: str,
        dedup_key: str | None = None,
    ) -> None:
        self._future = future
        self.cancel_token = cancel_token
        self.lane = lane
        self.dedup_key = dedup_key

    def cancel(self) -> bool:
        """发出协作取消信号，并尝试取消尚未开始排队的 Future。"""
        self.cancel_token.cancel()
        return self._future.cancel()

    def done(self) -> bool:
        return self._future.done()

    def result(self, timeout: float | None = None) -> T:
        return self._future.result(timeout=timeout)

    def add_done_callback(
        self,
        callback: Callable[[bool, T | Exception], None],
    ) -> None:
        """注册完成回调 ``callback(ok, value_or_exc)``。

        若任务已完成会立即在当前线程触发；否则在工作线程完成时触发。
        """

        def _on_future_done(fut: Future[T]) -> None:
            if fut.cancelled():
                callback(False, TaskCancelledError("task cancelled"))
                return
            exc = fut.exception()
            if exc is not None:
                err = exc if isinstance(exc, Exception) else RuntimeError(str(exc))
                callback(False, err)
                return
            callback(True, fut.result())

        self._future.add_done_callback(_on_future_done)


class TaskExecutor:
    """单个命名通道的受控线程池执行器。"""

    def __init__(self, lane: str, max_workers: int | None = None) -> None:
        self.lane = lane
        self._max_workers = max_workers or LANE_MAX_WORKERS.get(lane, 4)
        self._lock = threading.Lock()
        self._closed = False
        self._pool: ThreadPoolExecutor | None = None
        self._active: set[TaskHandle[object]] = set()
        self._dedup: dict[str, TaskHandle[object]] = {}

    def _ensure_pool(self) -> ThreadPoolExecutor:
        if self._pool is None:
            self._pool = ThreadPoolExecutor(
                max_workers=self._max_workers,
                thread_name_prefix=f"lvjiang-{self.lane}",
            )
        return self._pool

    def submit(
        self,
        fn: Callable[[], T],
        *,
        dedup_key: str | None = None,
        cancel_token: CancelToken | None = None,
    ) -> TaskHandle[T]:
        """提交纯 Python 任务到本通道；命中 ``dedup_key`` 时复用在途句柄。"""
        with self._lock:
            if self._closed:
                raise RuntimeError(f"TaskExecutor lane={self.lane!r} is already shut down")
            if dedup_key is not None:
                existing = self._dedup.get(dedup_key)
                if existing is not None and not existing.done():
                    return existing  # type: ignore[return-value]

            token = cancel_token or CancelToken()
            pool = self._ensure_pool()

            def _runner() -> T:
                token.raise_if_cancelled()
                return fn()

            future: Future[T] = pool.submit(_runner)
            handle: TaskHandle[T] = TaskHandle(
                future, token, lane=self.lane, dedup_key=dedup_key,
            )
            self._active.add(handle)  # type: ignore[arg-type]
            if dedup_key is not None:
                self._dedup[dedup_key] = handle  # type: ignore[assignment]

        def _cleanup(_fut: Future[T]) -> None:
            with self._lock:
                self._active.discard(handle)  # type: ignore[arg-type]
                if dedup_key is not None and self._dedup.get(dedup_key) is handle:
                    self._dedup.pop(dedup_key, None)

        future.add_done_callback(_cleanup)
        return handle

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def cancel_all(self) -> int:
        """向本通道所有在途任务发出协作取消信号，返回受影响任务数。"""
        with self._lock:
            handles = list(self._active)
        for handle in handles:
            handle.cancel()
        return len(handles)

    def shutdown(self, *, wait: bool = False) -> None:
        """停止接新任务并取消未开始的排队任务。"""
        self.cancel_all()
        with self._lock:
            self._closed = True
            pool = self._pool
            self._pool = None
            remaining = len(self._active)
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=True)
        if not wait and remaining > 0:
            logger.warning(
                "[core.tasks] 通道 {} 关闭时仍有 {} 个在途任务尚未退出",
                self.lane,
                remaining,
            )


_REGISTRY_LOCK = threading.Lock()
_EXECUTORS: dict[str, TaskExecutor] = {}
_SHUTDOWN = False


def get_executor(lane: str = "default") -> TaskExecutor:
    """获取指定命名通道的进程级单例执行器。"""
    key = lane or "default"
    with _REGISTRY_LOCK:
        if _SHUTDOWN:
            raise RuntimeError("TaskExecutor registry is already shut down")
        executor = _EXECUTORS.get(key)
        if executor is None:
            executor = TaskExecutor(key)
            _EXECUTORS[key] = executor
        return executor


def submit_task(
    fn: Callable[[], T],
    *,
    lane: str = "default",
    dedup_key: str | None = None,
    cancel_token: CancelToken | None = None,
) -> TaskHandle[T]:
    """向指定通道提交后台任务的快捷入口。"""
    return get_executor(lane).submit(
        fn, dedup_key=dedup_key, cancel_token=cancel_token,
    )


def active_task_count(lane: str | None = None) -> int:
    """返回当前活跃的在途任务数（传入 ``lane`` 时仅统计该通道）。"""
    with _REGISTRY_LOCK:
        if lane is not None:
            executor = _EXECUTORS.get(lane)
            return executor.active_count() if executor is not None else 0
        executors = list(_EXECUTORS.values())
    return sum(ex.active_count() for ex in executors)


def spawn_daemon_thread(fn: Callable[[], None], *, name: str) -> threading.Thread:
    """启动一个退出期不该被等待的 fire-and-forget 线程。

    只给「结果靠回调交付、没人会等待、底层可能阻塞在 C/套接字调用」的任务用：
    ``ThreadPoolExecutor`` 的线程是非 daemon 的，解释器退出时 atexit 会逐个 join，
    这类任务会把进程退出拖到它自己结束为止。这些任务从来不参与通道计数，
    也不该被 ``shutdown_all`` 收线。
    """
    thread = threading.Thread(target=fn, name=name, daemon=True)
    thread.start()
    return thread


def shutdown_all(*, wait: bool = False) -> None:
    """应用退出时统一收线：取消在途任务并关闭所有通道线程池。"""
    global _SHUTDOWN
    with _REGISTRY_LOCK:
        _SHUTDOWN = True
        executors = list(_EXECUTORS.values())
        _EXECUTORS.clear()
    for executor in executors:
        executor.shutdown(wait=wait)


def reset_executors(*, wait: bool = True) -> None:
    """关闭所有执行器并重新开放注册表（仅供测试夹具复用进程时重置状态）。"""
    global _SHUTDOWN
    with _REGISTRY_LOCK:
        executors = list(_EXECUTORS.values())
        _EXECUTORS.clear()
        _SHUTDOWN = False
    for executor in executors:
        executor.shutdown(wait=wait)
