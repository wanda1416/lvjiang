"""全局测试防线：严禁一切阻塞弹窗

原生 MessageBox 和 Qt 模态对话框在测试里都没人去点，一旦弹出就无限阻塞
pytest——不报错、不超时，CI 和无人值守只表现为「卡住了」。两条防线都把它们
换成立即抛错，需要驱动对话框的用例自行在测试内打桩。

- ``_no_native_dialogs``：平台原生 native_confirm/native_pause。走到
  confirm/pause 的路径必须自己打桩（stub _confirm_continue、注入
  _ui_callback 或 monkeypatch 内置函数）。native_notify 不阻塞但会在桌面弹
  真通知，替换为 no-op 消音。builtins.system 用 from-import 在加载时绑定了
  本地名，所以 platforms 与 system 两处都要补丁。
- ``_no_qt_modal_dialogs``：QMessageBox 等静态便捷函数与 QDialog.exec()。
"""

import os
from pathlib import Path

import pytest

from tests.config_write_guard import install_project_config_write_guard
from tests.pytest_resources import install_closed_directory_scan

# 子进程的 stdio 编码统一为 UTF-8：各用例普遍用 text=True, encoding="utf-8" 读取
# 子进程输出，而 Windows 默认按代码页（GBK）写 stdio，两端不一致时读取方会抛
# UnicodeDecodeError（CI 靠 PYTHONIOENCODING=utf-8 才对齐，本地没有就必然失败）。
# 在这里显式固定，使本地、CI 与所有子进程的编码约定一致，不再依赖外部环境变量。
os.environ["PYTHONIOENCODING"] = "utf-8"

# UI 测试一律离屏：此处必须在任何 PyQt6 导入之前落定，QApplication 一旦带窗口
# 创建就改不回来。有桌面会话的机器上如果真开了窗口，模态对话框既会挂在没人点的
# 位置上，也会干扰正在使用电脑的人；CI 无桌面时则直接起不来。
# 只设默认值：显式指定的平台（排障时临时改回有头模式）优先。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# 在收集测试模块前就封死真实 config；不能只依赖各用例自觉使用 tmp_path。
install_project_config_write_guard(Path(__file__).parents[1] / "config")

# 测试组合根显式装配配置声明；底层读取不再代替调用方发现插件。
from lvjiang.runtime.plugins import builtin_app_ids, load_config_policies  # noqa: E402

load_config_policies(builtin_app_ids())
from lvjiang.core.users.document import register_user_deleted_hook  # noqa: E402
from lvjiang.runtime.batch.config import (  # noqa: E402
    remove_username_from_batch_configs,
)

register_user_deleted_hook(remove_username_from_batch_configs)

# 框架测试共用的假插件夹具（``fake_app``）；框架测试不借真实插件当载体。
from tests.fake_plugin import fake_app  # noqa: E402,F401

# 收集阶段就修正 pytest 的目录句柄生命周期，覆盖 controller、worker 和会话收尾。
# 用例级 monkeypatch 会在临时目录清理前撤销，不能在 fixture 里安装。
install_closed_directory_scan()


def pytest_collection_modifyitems(config, items):
    """xdist 下把 ``slow`` 用例均匀撒进收集顺序，避免长尾全落在一个 worker。

    xdist 默认的 load 调度按收集顺序**成段**派发（保持同模块相邻以复用夹具），
    空闲 worker 不会从忙碌 worker 的队列里偷任务。同一文件里的 Excel 转换类
    用例（每条数秒、合计约 100s）总是排在一起，于是整段被派给同一个 worker：
    其余 worker 22s 就跑完空等，这一个要跑到 95s。均匀间隔插入后，每段派发
    只分到一两条慢用例。

    只在 worker 里重排（各 worker 算法相同、结果一致，满足 xdist 收集一致性
    校验）；串行运行保持原有顺序。``--dist worksteal`` 在 CI 会静默退出（见
    ci.yml），所以在收集顺序这一层解决。
    """
    if not hasattr(config, "workerinput"):
        return
    slow = [item for item in items if item.get_closest_marker("slow")]
    if not slow or len(slow) == len(items):
        return
    rest = [item for item in items if not item.get_closest_marker("slow")]
    stride = len(rest) / len(slow)
    ordered: list[pytest.Item] = []
    taken = 0
    for index, item in enumerate(slow):
        upto = int((index + 0.5) * stride)
        ordered.extend(rest[taken:upto])
        taken = upto
        ordered.append(item)
    ordered.extend(rest[taken:])
    items[:] = ordered


@pytest.fixture(autouse=True)
def _no_stuck_keyboard_modifiers():
    """用例结束时不得留下「按住」的键盘修饰键。

    ``QTest.mouseClick(..., ShiftModifier)`` 会把修饰键写进 QGuiApplication 的
    全局键盘状态且不会自动松开；之后同一 worker 里读 ``keyboardModifiers()``
    的控件（``QTableWidget.selectRow`` 等）都按「Shift 仍按住」处理，失败却落在
    xdist 恰好排在后面的无关用例上。在这里让泄漏的那条用例自己报错。
    """
    yield
    import sys

    if "PyQt6.QtWidgets" not in sys.modules:
        return
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication

    if QApplication.instance() is None:
        return
    stuck = QApplication.keyboardModifiers()
    if stuck == Qt.KeyboardModifier.NoModifier:
        return
    # 先复位，避免同一 worker 里后续用例被连带判错，再让本条用例报错。
    from PyQt6.QtGui import QWindow
    from PyQt6.QtTest import QTest

    window = QWindow()
    for key in (Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta):
        QTest.keyRelease(window, key)
    window.destroy()
    assert stuck == Qt.KeyboardModifier.NoModifier, (
        f"用例结束时键盘修饰键仍处于按下状态：{stuck!r}；"
        "带修饰键的 QTest 鼠标操作之后须补 QTest.keyRelease 松开")


@pytest.fixture(autouse=True)
def _isolated_instance_id(tmp_path_factory):
    """把实例出生标识隔离到测试临时目录。

    ``stable_instance_id`` 默认落真实 ``config/instance.id``（Android 为
    filesDir），会被全局写防线拦截；所有测试统一指到 tmp，并复位模块缓存。
    """
    from lvjiang.core.account import identity

    marker = tmp_path_factory.mktemp("instance-id") / "instance.id"
    original_path, original_cache = identity._instance_id_path, identity._stable_instance_id_cache
    identity._instance_id_path = lambda: marker
    identity._stable_instance_id_cache = None
    yield
    identity._instance_id_path = original_path
    identity._stable_instance_id_cache = original_cache


@pytest.fixture(autouse=True)
def _isolated_target_locks(tmp_path_factory, monkeypatch):
    """把跨进程目标锁隔离到测试临时目录，避免并发 worker 或真机锁互相干扰。"""
    lock_dir = tmp_path_factory.mktemp("target-locks")
    monkeypatch.setenv("LVJIANG_TARGET_LOCK_DIR", str(lock_dir))


@pytest.fixture(scope="session", autouse=True)
def _initialize_scene_registry_from_real_config(tmp_path_factory):
    """真实发布内容在隔离根初始化；读取/重载不得迁移开发者的 local。

    不能只在 initialize 时临时替换 get_root_resolver：后续插件回调和 reload
    也必须落回同一隔离根。用例自己的 monkeypatch 结束后恢复到此基线。
    """
    import shutil

    from lvjiang import constants
    from lvjiang.core.config import resolver
    from lvjiang.core.paths import CONFIG_SUBDIRECTORIES
    from lvjiang.core.scene.registry import initialize_scene_registry

    root = tmp_path_factory.mktemp("published-config")
    source = Path(__file__).parents[1] / "config" / "system"
    shutil.copytree(source, root / "system")
    shutil.copytree(source.parent / "i18n", root / "i18n")
    (root / "local").mkdir()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(constants, "CONFIG_DIR", root)
        patch.setitem(CONFIG_SUBDIRECTORIES, "system", Path("system"))
        patch.setitem(CONFIG_SUBDIRECTORIES, "local", Path("local"))
        patch.setattr(resolver, "_resolver", resolver.ConfigResolver(config_dir=root, dev_mode=False))
        initialize_scene_registry()
        yield


@pytest.fixture(autouse=True)
def _isolate_node_role(monkeypatch):
    """节点权限属于应用实例；测试的身份切换不能泄漏到下一个用例。"""
    from lvjiang.core import access
    monkeypatch.setattr(access, "_readonly", False)
    monkeypatch.setattr(access, "_lock_key_resolver", None)


@pytest.fixture(autouse=True)
def _no_native_dialogs(monkeypatch):
    def _banned(text: str, *args, **kwargs):
        raise AssertionError(
            f"测试中触发了原生阻塞弹窗（调用点必须在测试内打桩）: {text!r}")

    for mod in ("lvjiang.core.platforms",
                "lvjiang.workflows.builtins.system"):
        monkeypatch.setattr(f"{mod}.native_confirm", _banned)
        monkeypatch.setattr(f"{mod}.native_pause", _banned)
        monkeypatch.setattr(f"{mod}.native_notify", lambda *a, **k: None)


#: Qt 的模态入口：静态便捷函数按类名分组，另加实例上的 exec()。
#: 只列真正阻塞的——open()/show() 不等待，测试里出现是正常的。
_BLOCKING_QT_DIALOGS = {
    "QMessageBox": (
        "warning", "critical", "information", "question", "about", "aboutQt"),
    "QInputDialog": (
        "getText", "getMultiLineText", "getItem", "getInt", "getDouble"),
    "QFileDialog": (
        "getOpenFileName", "getOpenFileNames", "getSaveFileName",
        "getExistingDirectory"),
    "QColorDialog": ("getColor",),
    "QFontDialog": ("getFont",),
}


@pytest.fixture(autouse=True)
def _no_qt_modal_dialogs(monkeypatch):
    """全局测试防线：严禁 Qt 模态对话框。

    离屏模式下没人去点确定，``QMessageBox.warning`` 和 ``QDialog.exec()``
    会无限等下去——整个套件挂死，不报错也不超时，只能靠人去猜是哪一条卡住。
    真实事故：UI 槽函数里一个 AttributeError 被 ``except`` 接住后弹
    ``QMessageBox.warning``，本该是一条清晰的失败，结果变成全量卡在 84% 二十
    多分钟。

    这里把它们换成立即抛错，把「无限挂起」变成「秒级可见的失败」。需要驱动
    对话框的用例自行在测试内打桩（``monkeypatch.setattr(QMessageBox,
    "question", ...)``），测试体里的打桩晚于本 fixture，自然覆盖它。
    """
    from PyQt6 import QtWidgets

    def _banned(api: str):
        def _raise(*args, **kwargs):
            # 标题和正文都带上：各 API 的参数位置不一样，而被 except 兜住的
            # 原始错误通常在正文里，只取第一个字符串会把它丢掉。
            texts = [a for a in args if isinstance(a, str) and a.strip()]
            detail = " | ".join(texts)
            raise AssertionError(
                f"测试中触发了 Qt 模态对话框 {api}"
                + (f"：{detail}" if detail else "")
                + "。它在离屏模式下会无限阻塞，必须在测试内打桩；"
                  "若这是被 except 兜住的意外错误，请先修那个错误。")
        return _raise

    for class_name, methods in _BLOCKING_QT_DIALOGS.items():
        cls = getattr(QtWidgets, class_name, None)
        if cls is None:
            continue
        for method in methods:
            if hasattr(cls, method):
                monkeypatch.setattr(cls, method, _banned(
                    f"{class_name}.{method}()"))
    # QMessageBox/QInputDialog 等都继承 QDialog，实例 exec() 一并封死。
    monkeypatch.setattr(
        QtWidgets.QDialog, "exec", _banned("QDialog.exec()"))


@pytest.fixture(autouse=True)
def _qt_runs_offscreen():
    """UI 测试必须跑在离屏平台上（AGENTS 2.12）。

    默认值由本文件顶部的 ``QT_QPA_PLATFORM`` 提供；这里守的是「环境里有遗留值、
    或用例自己切回有头模式」的情况——那会让窗口真开到用户桌面上，模态对话框挂在
    没人点的位置，整套测试表现为卡死而不是失败。用例结束才断言，因为平台上没
    导入 Qt 的用例不该被这条拦住。
    """
    yield
    import sys

    if "PyQt6.QtGui" not in sys.modules:
        return
    from PyQt6.QtGui import QGuiApplication

    app = QGuiApplication.instance()
    if app is None:
        return
    platform = app.platformName()
    assert platform in {"offscreen", "minimal"}, (
        f"UI 测试跑在 {platform!r} 平台上：不要在测试里切换到有头模式"
        "（离屏由 tests/conftest.py 的 QT_QPA_PLATFORM 统一设定，见 AGENTS 2.12）")


_PLUGIN_RELOAD_CALLBACKS: list | None = None


def _reload_plugin_configuration() -> None:
    """按内置插件声明的 configuration_reload_callbacks 清理插件缓存。

    测试组合根不认识任何具体插件：插件自己的会话存储、游戏配置等单例由插件
    通过 hook 声明的回调复位（与生产环境配置快照重载走同一入口）。
    """
    global _PLUGIN_RELOAD_CALLBACKS
    if _PLUGIN_RELOAD_CALLBACKS is None:
        from lvjiang.runtime.plugins import builtin_app_ids, load_app

        callbacks = []
        for app_id in builtin_app_ids():
            try:
                callbacks.extend(load_app(app_id).configuration_reload_callbacks)
            except Exception:  # noqa: BLE001 - 缺失或损坏的插件不拖垮整套测试
                continue
        _PLUGIN_RELOAD_CALLBACKS = callbacks
    for callback in _PLUGIN_RELOAD_CALLBACKS:
        callback()


@pytest.fixture(autouse=True)
def _isolate_session_store(tmp_path, tmp_path_factory, monkeypatch):
    """每个用例使用独立的 session.json 和插件会话目录。"""
    from lvjiang import constants
    from lvjiang.core.config.resolver import get_resolver
    from lvjiang.core.config.session import reset_session_store
    from lvjiang.core.paths import CONFIG_SUBDIRECTORIES

    monkeypatch.setitem(CONFIG_SUBDIRECTORIES, "local", tmp_path_factory.mktemp("runtime-local"))
    get_resolver().clear_read_cache()
    get_resolver().reset_edit_baselines()
    monkeypatch.setattr(constants, "SESSION_CONFIG_DIR", tmp_path / "session")
    monkeypatch.setattr(constants, "OUTPUT_DIR", tmp_path / "logs" / "output")
    monkeypatch.setattr(
        constants, "SESSION_PATH", tmp_path / "session" / "session.json",
    )
    monkeypatch.setattr(
        constants, "BATCH_CONFIG_PATH", tmp_path / "session" / "batch.json",
    )
    monkeypatch.setattr(
        constants, "WORKFLOW_CONFIG_PATH", tmp_path / "session" / "workflow.json",
    )
    reset_session_store()
    _reload_plugin_configuration()
    yield
    reset_session_store()
    _reload_plugin_configuration()


@pytest.fixture(autouse=True)
def _isolate_profile_store(tmp_path, monkeypatch):
    """每个用例使用独立 Profile 定义与数据库，禁止读取用户真实数据。

    Profile 不经过 SessionStore，拥有独立的 profile.yaml/profile.db 路径与
    模块级单例。只隔离 session.json 仍会让工作流测试因已有业务周期定义而
    失败，或者在调用 profile_declare 时尝试修改真实配置。
    """
    from lvjiang.core.profile import layout, repository, schema

    profile_dir = tmp_path / "session"
    monkeypatch.setattr(schema, "_PROFILE_PATH", profile_dir / "profile.yaml")
    monkeypatch.setattr(repository, "_DB_PATH", profile_dir / "profile.db")
    # 总览可见结构（profile.json）随 constants.SESSION_CONFIG_DIR 隔离；这里清掉
    # 模块级缓冲，免得上一个用例记录的度量环境或读盘错误串到这一条。
    layout.set_environment(layout.LayoutMetric())
    layout.last_read_error = ""
    schema._config = None
    repository.reset_profile_db()
    yield
    layout.set_environment(layout.LayoutMetric())
    layout.last_read_error = ""
    schema._config = None
    repository.reset_profile_db()


class _FakeClipboard:
    """进程内假剪贴板，只实现生产代码用到的 QClipboard 接口。

    QMimeData 兼作存储，这样 mimeData().hasImage() / hasUrls() 等判断
    与真实剪贴板行为一致。QClipboard 各方法都可带 mode 参数，一律用
    *args 吞掉。
    """

    def __init__(self):
        from PyQt6.QtCore import QMimeData
        self._mime = QMimeData()

    def text(self, *args):
        return self._mime.text()

    def setText(self, text, *args):  # noqa: N802
        self._mime.setText(text)

    def image(self, *args):
        from PyQt6.QtGui import QImage
        data = self._mime.imageData()
        return data if isinstance(data, QImage) else QImage()

    def setImage(self, image, *args):  # noqa: N802
        self._mime.setImageData(image)

    def mimeData(self, *args):  # noqa: N802
        return self._mime

    def setMimeData(self, mime, *args):  # noqa: N802
        self._mime = mime

    def clear(self, *args):
        self._mime.clear()


@pytest.fixture(autouse=True)
def _isolate_clipboard(monkeypatch):
    """每个用例使用独立的进程内剪贴板，禁止测试接触系统剪贴板。

    系统剪贴板是跨进程的全局资源：xdist 并行时多个 worker 抢同一块
    剪贴板，Windows 上表现为 OleSetClipboard 拿不到锁（COM 0x800401d0），
    写入静默失败，随后读到的是别的 worker 刚写进去的内容，断言随机失败。
    顺带避免跑测试时覆盖开发者自己的剪贴板。
    """
    from PyQt6.QtWidgets import QApplication

    clipboard = _FakeClipboard()
    monkeypatch.setattr(QApplication, "clipboard", lambda *args: clipboard)


@pytest.fixture(autouse=True)
def distributed_plans_store(monkeypatch):
    """把 app.yaml 的 plans 键换成内存里的一份，与 session 层对称隔离。

    方案存两层：session.json（已由 _isolate_session_store 隔离）和
    config/system|local 的 app.yaml 顶层 plans。后者是入库文件，自带三条
    随包分发的预置方案，于是：

    * load_plans() 把预置方案排在本机方案前面，任何「列表里有几条」的断言
      都会偏移；
    * save_plans() 恒写两层，入参与真实分发层不一致就真去写 app.yaml；
      dev 模式落的是 system 层，被 config_write_guard 拦成失败。

    所以不是「distributed=True 的用例才需要」，凡碰方案的用例都需要——
    改成 autouse，免得每加一个测试文件就重新踩一次。需要检视内存内容的
    用例照常按名字请求，拿到的是同一份。
    """
    from lvjiang.core.config import plans as plans_mod

    store: dict = {}
    monkeypatch.setattr(
        plans_mod, "_load_distributed_raw", lambda: store.get("plans", []))
    monkeypatch.setattr(
        plans_mod, "_save_distributed_raw",
        lambda items: store.__setitem__("plans", items))
    return store


@pytest.fixture(autouse=True)
def _isolate_workflow_diagnostic_images(tmp_path, monkeypatch):
    """WF 失败分支会真实留图，全部写入本用例临时目录，禁止污染项目 logs。"""
    # engine.core 的 PROJECT_ROOT 仅用于 screenshot 输出；配置读取根不变。
    monkeypatch.setattr("lvjiang.workflows.engine.core.PROJECT_ROOT", tmp_path)


@pytest.fixture(autouse=True)
def _reset_task_executors():
    """用例结束后统一收线并重置 core.tasks 全局执行器，避免跨用例污染或残留线程。"""
    yield
    import sys

    if "lvjiang.core.tasks.executor" not in sys.modules:
        return
    from lvjiang.core.tasks import reset_executors

    reset_executors(wait=True)
