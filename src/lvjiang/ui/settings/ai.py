"""AI 设置页：独立保存草稿，后台测试可取消。"""
from __future__ import annotations

import asyncio

from PyQt6.QtCore import QSignalBlocker, QTimer
from PyQt6.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...core.ai import AIError, AIModelList, AIReply, AIService, AISettings, AIStore
from ...i18n import tr
from ..async_ops import AsyncTaskScope, CancelToken
from ..widgets.button_styles import apply_button_style
from ..widgets.combo_box import AutoWidthComboBox, ComboWidthMode


def _run_ai_request(
    service: AIService,
    *,
    models: bool,
    token: CancelToken,
) -> AIReply | AIModelList | AIError:
    async def _execute() -> AIReply | AIModelList:
        async def watch_cancel() -> None:
            while not token.is_cancelled:
                await asyncio.sleep(0.05)

        async def call() -> AIReply | AIModelList:
            if models:
                return await service.list_models()
            return await service.test_connection()

        request = asyncio.create_task(call())
        cancel = asyncio.create_task(watch_cancel())
        try:
            done, _ = await asyncio.wait(
                {request, cancel}, return_when=asyncio.FIRST_COMPLETED
            )
            if cancel in done:
                raise asyncio.CancelledError
            return await request
        finally:
            request.cancel()
            cancel.cancel()
            await asyncio.gather(request, cancel, return_exceptions=True)

    try:
        return asyncio.run(_execute())
    except asyncio.CancelledError:
        return AIError("cancelled", "AI 请求已取消")
    except AIError as error:
        return error
    except Exception:
        return AIError("internal", "AI 请求失败，请检查连接配置")


class AISettingsPage(QWidget):
    def __init__(self, parent=None, *, store: AIStore | None = None):
        super().__init__(parent)
        self.store = store if store is not None else AIStore()
        self._async_scope = AsyncTaskScope(self)
        self._last_fetch: tuple[str, str] | None = None
        self._shown = False
        self._auto_allowed = True
        saved = self.store.settings()
        outer = QVBoxLayout(self)
        tabs = QTabWidget()
        model_page = QWidget()
        layout = QVBoxLayout(model_page)
        from .agent import AgentSettingsPage
        self.agents_page = AgentSettingsPage()
        tabs.addTab(model_page, tr("模型接口"))
        tabs.addTab(self.agents_page, tr("外部 Agent"))
        outer.addWidget(tabs)
        intro = QLabel(tr("配置 OpenAI 兼容接口，供后续 AI 功能使用。连接测试会向所选模型发送一条简短请求，可能产生少量费用。"))
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self._form = QWidget()
        form = QFormLayout(self._form)
        self.url = QLineEdit(saved.base_url)
        self.url.setPlaceholderText("https://api.example.com/v1")
        self.model = AutoWidthComboBox(width_mode=ComboWidthMode.POPUP)
        self.model.setEditable(True)
        self.model.setInsertPolicy(AutoWidthComboBox.InsertPolicy.NoInsert)
        self.model.setEditText(saved.model)
        self.fetch_button = QPushButton(tr("获取模型"))
        apply_button_style(self.fetch_button, variant="neutral")
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText(tr("无需鉴权的本地服务可留空"))
        self.timeout = QSpinBox()
        self.timeout.setRange(1, 300)
        self.timeout.setSuffix(tr(" 秒"))
        self.timeout.setValue(int(saved.timeout) if 1 <= saved.timeout <= 300 else 30)
        form.addRow(tr("接口根地址"), self.url)
        model_row = QHBoxLayout()
        model_row.addWidget(self.model, 1)
        model_row.addWidget(self.fetch_button)
        form.addRow(tr("模型名称"), model_row)
        form.addRow("API Key", self.key)
        form.addRow(tr("请求超时"), self.timeout)
        layout.addWidget(self._form)
        note = QLabel(tr("接口根地址通常以 /v1 结尾，不包含 /chat/completions。API Key 保存到系统凭据库，不进入配置文件或手机同步数据。"))
        note.setWordWrap(True)
        layout.addWidget(note)
        row = QHBoxLayout()
        self.save_button = QPushButton(tr("保存 AI 配置"))
        self.test_button = QPushButton(tr("测试连接"))
        self.cancel_button = QPushButton(tr("取消请求"))
        self.cancel_button.setEnabled(False)
        for button in (self.save_button, self.test_button, self.cancel_button):
            row.addWidget(button)
            apply_button_style(button, variant="neutral")
        row.addStretch()
        layout.addLayout(row)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        layout.addStretch()
        if saved.base_url:
            try:
                self.key.setText(self.store.get_key(saved.base_url))
            except AIError as error:
                self._auto_allowed = False
                self.status.setText(tr(str(error)))
        self._saved_snapshot = self._snapshot()
        # 地址变化必须显式重填 Key，避免把旧服务凭据发送到新服务。
        self.url.textChanged.connect(self._url_changed)
        self.model.editTextChanged.connect(self._edited)
        self.key.textChanged.connect(self._key_changed)
        self.key.editingFinished.connect(lambda: QTimer.singleShot(0, self._auto_fetch))
        self.fetch_button.clicked.connect(self.fetch_models)
        self.timeout.valueChanged.connect(self._edited)
        self.save_button.clicked.connect(self.save)
        self.test_button.clicked.connect(self.test)
        self.cancel_button.clicked.connect(self.cancel_test)

    def showEvent(self, event):  # noqa: N802 - Qt API
        super().showEvent(event)
        if not self._shown:
            self._shown = True
            QTimer.singleShot(0, self._auto_fetch)

    def _auto_fetch(self):
        if (self._auto_allowed and self.isVisible()
                and self.url.text().strip()
                and not self._async_scope.has_active("request")):
            source = (self.url.text().strip().rstrip("/"), self.key.text().strip())
            if source != self._last_fetch:
                self.fetch_models()

    def _clear_models(self):
        current = self.model.currentText()
        with QSignalBlocker(self.model):
            self.model.clear()
            self.model.setEditText(current)

    def _key_changed(self):
        self._auto_allowed = True
        self._clear_models()
        self._edited()

    def _url_changed(self):
        self._auto_allowed = True
        self.key.clear()
        self._clear_models()
        self._edited()

    def _edited(self):
        self.status.clear()

    def settings(self, *, require_model: bool = True) -> AISettings:
        return AISettings(self.url.text(), self.model.currentText(), self.timeout.value()).validated(
            require_model=require_model)

    def _snapshot(self) -> tuple[str, str, int, str]:
        return (
            self.url.text().strip(),
            self.model.currentText().strip(),
            self.timeout.value(),
            self.key.text(),
        )

    def is_dirty(self) -> bool:
        return self._snapshot() != self._saved_snapshot

    def save(self) -> bool:
        try:
            self.store.save(self.settings(), self.key.text())
        except AIError as error:
            self.status.setText(tr(str(error)))
            return False
        except Exception:
            self.status.setText(tr("保存失败，请检查配置目录权限"))
            return False
        else:
            self._saved_snapshot = self._snapshot()
            self.status.setText(tr("AI 配置已保存"))
            return True

    def test(self):
        self._start_request(models=False)

    def fetch_models(self):
        self._start_request(models=True)

    def _start_request(self, *, models: bool):
        if self._async_scope.has_active("request"):
            return
        try:
            service = AIService(self.settings(require_model=not models), self.key.text())
        except AIError as error:
            self.status.setText(tr(str(error)))
            return
        if models:
            self._last_fetch = (service.settings.base_url, self.key.text().strip())
        self._set_testing(True)
        self.status.setText(tr("正在获取模型列表…") if models else tr("正在测试连接…"))
        self._async_scope.run_cancellable(
            lambda token: _run_ai_request(service, models=models, token=token),
            on_success=self._completed,
            key="request",
            lane="network",
        )

    def cancel_test(self):
        if not self._async_scope.has_active("request"):
            return
        self._async_scope.cancel_key("request")
        if self._async_scope.is_alive():
            self._set_testing(False)
            self.status.setText(tr("AI 请求已取消"))

    def _set_testing(self, testing: bool):
        self._form.setEnabled(not testing)
        self.fetch_button.setEnabled(not testing)
        self.save_button.setEnabled(not testing)
        self.test_button.setEnabled(not testing)
        self.cancel_button.setEnabled(testing)

    def _completed(self, result: AIReply | AIModelList | AIError):
        self._set_testing(False)
        if isinstance(result, AIError):
            self.status.setText(tr(str(result)))
        elif isinstance(result, AIModelList):
            current = self.model.currentText()
            with QSignalBlocker(self.model):
                self.model.clear()
                self.model.addItems(list(result.models))
                self.model.setCurrentIndex(-1)
                self.model.setEditText(current)
            if result.models:
                self.status.setText(tr("已获取 {count} 个模型；请选择模型后测试连接").format(count=len(result.models)))
            else:
                self.status.setText(tr("服务返回的模型列表为空，可手动填写模型名称后测试连接"))
        else:
            # 不展示服务返回的任意正文；成功表示实际获得非空文本回复。
            self.status.setText(tr("连接可用，模型已返回文本回复（耗时 {seconds} 秒）").format(seconds=f"{result.elapsed:.2f}"))
