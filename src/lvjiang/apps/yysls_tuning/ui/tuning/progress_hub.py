"""调律进度信号桥 —— worker 线程 → 主线程的安全数据通道

AutoTuningWorkflow 在 worker 线程中运行，进度对话框在主线程中显示。
TuningProgressHub 作为 QObject 持有 pyqtSignal，worker 线程发射信号后
Qt 自动经 QueuedConnection 投递到主线程槽函数，无需显式加锁。

注入链路：
  tuning_tab.configure() → wf_instance.progress_sink = hub
  auto_tuning → self.progress_sink.<signal>.emit(...)
  TuningProgressWidget 连接 hub 信号 → 更新 UI
"""
from __future__ import annotations

import copy
from functools import partial

from PyQt6.QtCore import QObject, pyqtSignal

from lvjiang.apps.yysls.core.config.tune_slots import SLOT_LABELS

# 部位 key → 中文名（工作流与对话框共享，避免各自维护）
SLOT_NAMES = SLOT_LABELS


class TuningProgressHub(QObject):
    """调律进度信号桥（worker 线程 → 主线程）

    所有信号从 worker 线程发射，经 Qt QueuedConnection 自动
    投递到主线程的 TuningProgressWidget 槽函数。
    参数只用基础类型（str/int/bool）+ object（dict/list），
    确保跨线程元类型注册安全。
    """

    # ─── 部位切换 ────────────────────────────────────────
    slot_entered = pyqtSignal(str, str)
    # (slot_key, slot_name_cn)

    # ─── 装备处理开始（OCR 解析完成，评级可能尚未完成）────
    equipment_started = pyqtSignal(object)
    # dict: {name, type, level, quality, affixes: list[dict],
    #        expect_rating, target_affixes: list[str], lock_status,
    #        cooldown_kind, cooldown_state, cooldown_expires_at}
    # expect_rating: 固定为空串；实际评级由随后异步发出的
    # equipment_assessed 提供。

    equipment_assessed = pyqtSignal(object)
    # dict: {expect_rating, rule_ratings: dict, stage}

    round_prepared = pyqtSignal(object)
    # dict: {round_no, food_used, food_reason, material_stock, will_tune}

    # ─── 单轮调律结果 ────────────────────────────────────
    tune_round_completed = pyqtSignal(object)
    # dict: {round_no, new_affix: dict|None, food_used, food_reason,
    #        material_stock: dict, current_affixes: list[dict], affix_count,
    #        expect_rating, final_rating}
    # expect_rating: 本轮调律后刷新的最大预期评级
    # final_rating: 合法转律后的评级上限（仅词条满 5 条时有值，否则为 None）

    # ─── 当前执行阶段（长耗时动作开始前即时更新）──────────
    operation_updated = pyqtSignal(object)
    # dict: {phase, message, action?, reason?, affix_count?, resets?,
    #        reset_outcome?}
    # phase: scan/navigation/material/tuning/decision/reset/finish
    # reset_outcome: completed/cooldown/exhausted/exhausted_recycled/
    #                material_shortage/failed

    # ─── 智能调律分析（仅本轮实际启用时展示）──────────
    smart_tuning_updated = pyqtSignal(object)
    # dict: {enabled, state, message, checkpoint, plans: list[dict],
    #        final_action?, final_action_label?, opinion?}
    # state: initial/analyzing/evaluated/final

    # ─── 重置边界：重置前归档为上一件，重置后作为新当前装备 ──
    equipment_reset = pyqtSignal(object)
    # dict: {name, type, level, quality, before_affixes, after_affixes,
    #        before_affix_count, after_affix_count, resets_used,
    #        before_rating, expect_rating, tuning_mode}
    # expect_rating 在重置边界固定为空，等待 equipment_assessed 刷新。

    # ─── 扫描处理决策（评级未达门槛 / 词条已满）──────────
    scan_decision = pyqtSignal(object)
    # dict: {name, action, reason}
    # action: "recycled" | "kept" | "force_tune" | "tune_full_recycle" |
    #         "protected" | "deferred"

    # ─── 装备处理结束 ────────────────────────────────────
    equipment_finished = pyqtSignal(object)
    # dict: {name, final_rating, rounds, affix_count,
    #        final_affixes: list[dict], status, reason?}
    # final_rating: 合法转律后的评级上限（仅词条满 5 条时有值，否则为空串）

    # ─── 批次进度 ────────────────────────────────────────
    batch_progress = pyqtSignal(object)
    # dict: {current_slot, slot_index, total_slots}

    # ─── 整体完成 ────────────────────────────────────────
    tuning_finished = pyqtSignal(object)
    # dict: {total_equipment, total_rounds, interrupted}
    # total_rounds 包含正常完成轮次和中断装备在中断前已完成的轮次。

    # ─── 工作流状态消息（材料不足确认等交互事件）──────────
    status_message = pyqtSignal(str)
    # str: 状态说明文案（如“大律准石 14 < 基准 80，材料不足”）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._latest: dict = {}
        for name in ("operation_updated", "batch_progress", "smart_tuning_updated",
                     "equipment_finished", "tuning_finished", "status_message"):
            getattr(self, name).connect(partial(self._remember, name))

    def _remember(self, name: str, value) -> None:
        self._latest[name] = copy.deepcopy(value)

    def snapshot(self) -> dict:
        """主线程读取各类最新反馈，不累计日志或装备全文历史。"""
        return copy.deepcopy(self._latest)
