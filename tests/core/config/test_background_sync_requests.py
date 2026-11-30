"""授权状态在运行中变化后补一轮后台下载，不必多等一次重启。

激活码与「接收在线配置更新」开关都在进程运行中才变，而 `start_background_sync()`
只在启动时调用一次。这里钉住的契约：补跑请求无论落在下载进行中还是下载已结束，
都必须真的再下载一轮——否则会员内容要「这次启动只下载、下次启动才安装」。
"""
import threading
import time

from lvjiang.core.config import remote


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _fake_job(monkeypatch):
    monkeypatch.setattr(remote, "build_sync_job", lambda: remote.SyncJob())
    monkeypatch.setattr(remote, "stage_outcome", lambda result: {})


def test_request_during_download_runs_another_round(monkeypatch):
    _fake_job(monkeypatch)
    rounds = []
    entered = threading.Event()
    release = threading.Event()

    def fake_run(job, *, timeout, cancelled):
        rounds.append(job)
        if len(rounds) == 1:
            entered.set()
            release.wait(5)
        return remote.SyncResult(job)

    monkeypatch.setattr(remote, "run_sync", fake_run)
    try:
        assert remote.start_background_sync(timeout=0.1) is True
        assert entered.wait(5)
        # 激活就发生在第一轮还没下完的时候：请求必须排队，不能因为线程活着被丢掉。
        remote.request_background_sync(timeout=0.1)
        assert len(rounds) == 1
        release.set()
        assert _wait_until(lambda: len(rounds) == 2)
        assert _wait_until(lambda: not remote.background_running())
    finally:
        release.set()
        remote.stop_background_sync(wait=5)


def test_request_after_download_finished_starts_a_new_round(monkeypatch):
    _fake_job(monkeypatch)
    rounds = []
    monkeypatch.setattr(
        remote, "run_sync",
        lambda job, *, timeout, cancelled: (rounds.append(job), remote.SyncResult(job))[1])
    try:
        assert remote.start_background_sync(timeout=0.1) is True
        assert _wait_until(lambda: not remote.background_running())
        assert len(rounds) == 1

        remote.request_background_sync(timeout=0.1)

        assert _wait_until(lambda: len(rounds) == 2)
        assert _wait_until(lambda: not remote.background_running())
    finally:
        remote.stop_background_sync(wait=5)
