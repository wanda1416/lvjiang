"""启动时检查「我的反馈」未读官方回复；失败必须静默，不得阻断启动。"""
from loguru import logger
from PyQt6.QtCore import QThread, pyqtSignal

from ...core.feedback import client as feedback_client
from ...core.feedback import receipts as feedback_receipts


class FeedbackInboxChecker(QThread):
    """后台拉取未读官方回复计数。"""

    # 不能叫 finished：避免遮蔽 QThread.finished，deleteLater 必须挂在线程退出后。
    succeeded = pyqtSignal(object)  # {"count": int, "items": [...]}
    error = pyqtSignal(str)

    def run(self):
        from ...core.telemetry.consent import is_offline_mode
        if is_offline_mode():
            self.error.emit("offline")
            return
        try:
            data = feedback_client.unread_my_feedback(
                receipts=feedback_receipts.receipt_payloads())
            self.succeeded.emit(data if isinstance(data, dict) else {"count": 0, "items": []})
        except feedback_client.FeedbackError as exc:
            logger.debug("启动时检查反馈回复失败：{}", exc)
            self.error.emit(str(exc))
        except Exception as exc:  # noqa: BLE001 — 线程边界
            logger.debug("启动时检查反馈回复失败：{}", exc)
            self.error.emit(str(exc))
