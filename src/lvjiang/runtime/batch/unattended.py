"""无人值守：中止后的收尾与恢复。

无人值守被异常打断后，借配置的恢复 wf 把目标恢复到公共初始界面
（``_recover_unattended``）。这些方法通过 ``self`` 使用编排器的引擎、
用户表与消息回调。
"""

from __future__ import annotations

from ...workflows.result_protocol import RESULT_STOPPED, RESULT_SUCCESS
from ._host import _BatchMixinBase
from .models import BatchStageResult, UnattendedInterrupt


class UnattendedMixin(_BatchMixinBase):
    """无人值守相关的恢复与收尾。"""


    def _unattended_active(self) -> bool:
        """无人值守是否真的生效：必须同时配好恢复 wf。

        少了恢复 wf 就改道 pause 只会把整批推到错误页面上连环失败，
        不如照旧弹窗等人。配置层已经拦了一道，这里不依赖它。
        """
        return bool(self._spec.unattended
                    and self._spec.workflows.recover_unattended)


    def _unattended_ui_callback(self, kind: str, **kwargs) -> object:
        """用户决策交互按既有契约透传宿主，仅 pause 触发无人值守异常恢复。"""
        if kind != "pause":
            callback = self._ctx.ui_callback
            return callback(kind, **kwargs) if callback is not None else None
        text = str(kwargs.get("message") or kind)
        self._unattended_hit = text
        raise UnattendedInterrupt(text)

    def _recover_unattended(self, run_idx: int, username: str,
                            batch_state: dict, *, pending: bool) -> BatchStageResult | None:
        """无人值守中止后把目标恢复到公共初始界面。

        所有批量任务都从该初始界面起步，所以恢复目标只有这一个。具体怎么收——
        页面检测、返回或强制重启客户端——全部交给配置的恢复 wf。

        只在确实撞了弹窗时动作：任务因别的原因失败时画面通常还在可用状态，
        没有理由顺手重启一次客户端。

        ``pending`` 为真表示本条目还有未执行的任务，恢复 wf 据此决定要不要
        继续恢复到当前用户的可执行状态。
        """
        if not self._unattended_hit:
            return None
        text, self._unattended_hit = self._unattended_hit, ""
        wf_name = self._spec.workflows.recover_unattended
        if not wf_name:
            self._log(
                f"[批量] 无人值守中止（{text}）；未配置恢复 wf，直接继续下一个任务")
            return None
        self._log(f"[批量] 无人值守中止（{text}）；执行恢复 wf 回到公共初始界面")
        result = self._run_stage(
            "recover_unattended", wf_name, run_idx, username, batch_state,
            extra_variables={
                # 本条目还有没跑的任务时，恢复流程除回到公共初始界面外，还需恢复
                # 到当前用户的可执行状态，调度器才能接着跑下一项；全跑完了就停在
                # 公共初始界面等待下一个用户。
                "batch_recover_pending": bool(pending),
                "batch_recover_username": username,
            })
        self._unattended_hit = ""
        if result.status == RESULT_STOPPED:
            self._stopped = True
        elif result.status != RESULT_SUCCESS:
            self._log(f"[批量] 无人值守恢复未成功：{result.message}", "warning")
        return result
