"""只读节点不能落盘配置；长快照不能覆盖新数据；安装刷新不持临界区。"""
import json
import subprocess
import sys
import threading
from contextlib import contextmanager

import pytest

from lvjiang.core import access
from lvjiang.core.config.content import configuration_lock
from lvjiang.core.config.document_store import DocumentDirectoryStore
from lvjiang.core.config.resolver import ConfigResolver
from lvjiang.core.config.update_store import UpdateStore
from lvjiang.core.config.users import SessionManager, UserSessionConflict
from lvjiang.core.updates.bundle import tree_digest
from lvjiang.runtime.batch.config import (
    BatchConfigConflict,
    BatchConfigItem,
    BatchConfigStore,
)


def test_stale_user_session_rejects_same_field_and_preserves_both_unrelated_changes(tmp_path):
    manager = SessionManager(tmp_path / "users")
    manager.save("tester", {"count": 1, "old": 1})
    snapshot = manager.load("tester")
    manager.update("tester", lambda data: data.update(count=2, external=3))
    snapshot["count"] = 4
    with pytest.raises(UserSessionConflict):
        manager.save("tester", snapshot)
    assert manager.load("tester") == {"count": 2, "old": 1, "external": 3}
    snapshot["count"] = 2
    del snapshot["old"]
    manager.save("tester", snapshot)
    assert manager.load("tester") == {"count": 2, "external": 3}


def test_batch_draft_checks_baseline_and_explicit_override_updates_it(tmp_path):
    store = BatchConfigStore(tmp_path / "batch.json")
    draft = store.load()
    draft.add(BatchConfigItem(id="a", name="旧名称"))
    store.save(draft)
    draft.configs["a"].name = "草稿"
    store.mutate(lambda current: setattr(current.configs["a"], "name", "外部更新"))
    with pytest.raises(BatchConfigConflict):
        store.save(draft)
    assert store.load().configs["a"].name == "外部更新"
    store.save(draft, force=True)
    store.save(draft)
    assert store.load().configs["a"].name == "草稿"


def test_readonly_instance_can_write_documents_scenes_and_installs(tmp_path, monkeypatch):
    """只读实例没有任何写入限制：文档、场景与整目录安装都能执行。"""
    resolver = ConfigResolver(config_dir=tmp_path, dev_mode=False)
    directory = DocumentDirectoryStore(tmp_path / "session/plugin", {"sample": "sample.json"})
    monkeypatch.setattr(access, "_readonly", True)

    assert directory.load("sample") == {}
    directory.mutate("sample", lambda _: {"value": 1})
    assert directory.load("sample") == {"value": 1}
    resolver.write_entity("scenes/sample.yaml", "key: sample\n")
    assert resolver.load_merged("scenes/sample.yaml") is not None

    system = tmp_path / "system"
    system.mkdir()
    (system / "opaque").write_bytes(b"old")
    store = UpdateStore(tmp_path, "0.15.0", tree_digest({"opaque": b"old"}))
    store.install(member_files={"opaque": b"new"}, activate=lambda *_: None)
    assert (system / "opaque").read_bytes() == b"new"


def test_installed_callback_can_read_configuration_from_another_thread(tmp_path):
    system = tmp_path / "system"
    system.mkdir()
    (system / "opaque").write_bytes(b"old")
    store = UpdateStore(tmp_path, "0.15.0", tree_digest({"opaque": b"old"}))
    acquired = []

    def probe():
        with configuration_lock(tmp_path, blocking=False) as available:
            acquired.append(available)

    def refresh(*_args):
        worker = threading.Thread(target=probe)
        worker.start()
        worker.join(5)
        assert not worker.is_alive()

    store.install(member_files={"opaque": b"new"}, activate=refresh)
    assert acquired == [True]
    # 会员文件记录在 member 节点下；state 顶层只保留语义字段（files 已随修订号加载重构移除）。
    assert json.loads(store.state_path.read_text(encoding="utf-8"))["member"]["files"]
    assert not (tmp_path / "session/config.lock").exists()


def _readline_with_timeout(stream, timeout: float) -> str:
    """跨平台地给管道 ``readline`` 加超时（Windows 的 select 不能用于管道）。"""
    box: list[str] = []

    def _read() -> None:
        box.append(stream.readline())

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive() or not box:
        raise RuntimeError(f"lock holder did not report ready within {timeout}s")
    return box[0].strip()


def _release_lock_holder(proc: subprocess.Popen) -> None:
    """关闭 stdin 让子进程释放锁，并收干净所有管道以免 ResourceWarning。"""
    try:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
    finally:
        for stream in (proc.stdout, proc.stderr, proc.stdin):
            if stream is not None and not stream.closed:
                stream.close()


@contextmanager
def _occupied_user_lease(users_dir_path, username: str):
    """模拟另一个进程持有该用户的执行租约。

    必须在子进程里占锁：Windows 的 ``msvcrt.locking`` 按文件句柄互斥，
    同进程第二个句柄会失败；Linux 的 ``fcntl.lockf`` 按进程算，同进程再锁
    会直接成功，测不出跨进程占用。子进程不走 ``Lease``，本进程的
    ``_held`` 缓存也不会命中。
    """
    lease = access.user_lease(username, users_dir_path)
    child = (
        "import sys\n"
        "from pathlib import Path\n"
        "from fasteners import InterProcessLock\n"
        "lock_path = sys.argv[1]\n"
        "Path(lock_path).parent.mkdir(parents=True, exist_ok=True)\n"
        "lock = InterProcessLock(lock_path)\n"
        "if not lock.acquire(blocking=True):\n"
        "    raise SystemExit('failed to acquire lock')\n"
        "print('LOCKED', flush=True)\n"
        "try:\n"
        "    sys.stdin.read()\n"
        "finally:\n"
        "    lock.release()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child, lease.key],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        try:
            line = _readline_with_timeout(proc.stdout, 10.0)
        except RuntimeError as exc:
            err = ""
            if proc.poll() is not None and proc.stderr is not None:
                err = proc.stderr.read()
            raise RuntimeError(
                f"lock holder did not become ready (rc={proc.poll()}): {err}"
            ) from exc
        if line != "LOCKED":
            err = ""
            if proc.poll() is not None and proc.stderr is not None:
                err = proc.stderr.read()
            raise RuntimeError(
                f"lock holder ready line was {line!r} (rc={proc.poll()}): {err}"
            )
        yield
    finally:
        _release_lock_holder(proc)


def test_ui_state_write_is_not_blocked_by_user_execution_lease(tmp_path):
    """界面偏好与任务数据无关：别的进程在跑任务时也必须写得进去。

    历史崩溃：点击装备槽位保存筛选走 user_write_access，被对方进程的租约
    拒绝后直接冒到 Qt 事件循环。
    """
    from lvjiang.core.users import document as user_config

    users_dir = tmp_path / "users"
    users_dir.mkdir()
    user_config.save_user_metadata(
        user_config.User(name="测试用户", created_at=""), users_dir)

    with _occupied_user_lease(users_dir, "测试用户"):
        user_config.set_user_ui_state(
            "测试用户", "equip_filter", {"sort": "level"}, users_dir)
        assert user_config.get_user_ui_state(
            "测试用户", "equip_filter", users_dir) == {"sort": "level"}


def test_user_metadata_write_still_respects_the_execution_lease(tmp_path):
    """任务执行期间仍然不允许别的进程改用户资料，界面偏好是唯一的例外。"""
    from lvjiang.core.users import document as user_config

    users_dir = tmp_path / "users"
    users_dir.mkdir()
    user_config.save_user_metadata(
        user_config.User(name="测试用户", created_at=""), users_dir)

    with _occupied_user_lease(users_dir, "测试用户"):
        with pytest.raises(access.AccessDeniedError):
            user_config.set_user_workflow_params(
                "测试用户", "wf", {"n": 1}, users_dir)
