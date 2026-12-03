"""桌面后台服务的 Qt 线程适配器；业务服务位于 core。"""
from PyQt6.QtCore import QObject, QThread, pyqtSignal
from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget

from ..core.telemetry import reporter
from ..core.updates.release import UpdateCheckError, fetch_latest_release


def dialog_thread_host(widget: QWidget | None) -> QObject | None:
    """为对话框发起的后台 QThread 挑选长生命周期宿主。

    模态 ``QDialog.exec()`` 返回后会把 C++ 所有权交回 Python，局部变量离开
    作用域即触发 ``~QDialog()``；若把后台线程挂在对话框自身下且线程仍在跑，
    Qt 会以 ``QThread: Destroyed while thread is still running`` 直接 abort。
    优先挂到祖先 ``QMainWindow``（随主窗口关闭停机），找不到时退回 ``QApplication``。
    """
    current: QObject | None = widget.parent() if widget is not None else None
    while current is not None:
        if isinstance(current, QMainWindow):
            return current
        current = current.parent()
    return QApplication.instance()


class TelemetryReporter(QThread):
    """匿名上报服务的 Qt 线程适配；结果回到主线程记账。"""
    finished_ok = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, job: reporter.ReportJob, parent=None):
        super().__init__(parent)
        self._job = job

    def run(self):
        try:
            outcome = reporter.run_report(self._job)
        except Exception as error:
            self.failed.emit(str(error))
            return
        self.finished_ok.emit(outcome)


class UpdateChecker(QThread):
    """更新检查服务的 Qt 线程适配。"""
    # 不能叫 finished：那会遮蔽 QThread.finished（线程真正退出唯一的可靠信号），
    # 导致 deleteLater 无法安全挂在线程退出之后。
    succeeded = pyqtSignal(object)
    error = pyqtSignal(str)

    def run(self):
        try:
            release = fetch_latest_release()
        except UpdateCheckError as error:
            self.error.emit(str(error))
            return
        self.succeeded.emit(release)
