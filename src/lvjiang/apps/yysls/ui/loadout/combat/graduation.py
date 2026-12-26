"""毕业率计算 Mix-in —— 后台线程调度与上下文快照。

职责：
- GraduationContext 数据类：流派/方案/基础属性公共快照
- CombatGraduationMixin：防抖、经 JobController 提交计算、结果接收
"""
from __future__ import annotations

from dataclasses import dataclass

from loguru import logger

from ....core.combat.combat_attrs import CombatAttributes
from ...events import GRADUATION_UPDATED, get_event_hub
from ..background import JobContext, JobController
from ._host import _CombatMixinBase


@dataclass(frozen=True)
class GraduationContext:
    """供其他组件读取的毕业率计算上下文快照。"""

    school: str
    scheme: str
    base_attrs: CombatAttributes
    world_level: int
    gongjue: str = ""  # 当前弓玦类型（"会意"/"精准"/"会心"/"拂沙"/"照霜"/""）


class CombatGraduationMixin(_CombatMixinBase):
    """毕业率计算 Mix-in。

    需要主类提供：
    - self._host（宿主 API）
    - self._graduation_generation（int，请求代次）
    - self._pending_graduation（tuple | None，待处理请求）
    - self._graduation_timer（QTimer，防抖定时器）
    - self._combo_scheme（QComboBox，方案下拉）
    - self._get_current_school() -> str
    - self._get_current_gongjue() -> str
    - self._get_base_attrs() -> CombatAttributes

    计算结果通过 yysls 事件适配器向上传递，
    由 LoadoutPanel 统一存储和分发。
    """

    def _schedule_graduation(self, combat_attrs: CombatAttributes) -> None:
        """延迟提交毕业率计算；新请求会使旧结果自动失效。"""
        if getattr(self, "_preview", False):
            # 预览实例不向面板发布毕业率——那是当前方案的数字，不是预览的
            return
        self._graduation_generation += 1
        generation = self._graduation_generation
        self._graduation_timer.stop()
        school = self._get_current_school()
        scheme = self._combo_scheme.currentText()
        user_name = self._host.active_user_name() or ""
        if not school or not scheme or not user_name:
            self._pending_graduation = None
            get_event_hub(self._host).publish(GRADUATION_UPDATED, None)
            return

        attrs_snapshot = CombatAttributes.from_dict(combat_attrs.to_dict())
        world_level = self._effective_world_level()
        self._pending_graduation = (
            generation, user_name, school, scheme, world_level, attrs_snapshot,
        )
        self._graduation_timer.start()

    def _graduation_controller(self) -> JobController:
        jobs = getattr(self, "_graduation_jobs", None)
        if jobs is None:
            jobs = JobController(self)  # type: ignore[arg-type]
            jobs.finished.connect(self._on_graduation_finished)
            jobs.failed.connect(self._on_graduation_failed)
            self._graduation_jobs = jobs
        return jobs

    def _start_graduation_task(self) -> None:
        request = self._pending_graduation
        if request is None:
            return
        generation, user_name, school, scheme, world_level, attrs = request
        if generation != self._graduation_generation:
            return

        def compute(_ctx: JobContext):
            from ....core.graduation import get_graduation_calculator

            calculator = get_graduation_calculator(
                school, scheme, world_level)
            result = calculator.calculate(attrs) if calculator else None
            return (generation, user_name, school, scheme, world_level, result)

        self._graduation_controller().start(compute)

    def _on_graduation_failed(self, message: str) -> None:
        logger.error(f"毕业率计算失败: {message}")
        get_event_hub(self._host).publish(GRADUATION_UPDATED, None)

    def _on_graduation_finished(self, payload) -> None:
        """仅接收仍与当前用户和配置一致的后台计算结果。"""
        generation, user_name, school, scheme, world_level, result = payload
        if (
            generation != self._graduation_generation
            or user_name != (self._host.active_user_name() or "")
            or school != self._get_current_school()
            or scheme != self._combo_scheme.currentText()
            or world_level != self._effective_world_level()
        ):
            return
        # 结果通过信号向上传递给 LoadoutPanel
        get_event_hub(self._host).publish(GRADUATION_UPDATED, result)

    def get_graduation_context(self) -> GraduationContext | None:
        """返回当前流派/方案及不含装备的基础属性公共快照。

        注意：base_attrs 不含弓玦属性，弓玦类型单独传递，
        由调用方（如最优组合搜索对话框）按需重算。
        """
        school = self._get_current_school()
        scheme = self._combo_scheme.currentText()
        if not school or not scheme:
            return None
        base_attrs = self._get_base_attrs()
        gongjue = self._get_current_gongjue()
        return GraduationContext(
            school=school,
            scheme=scheme,
            base_attrs=CombatAttributes.from_dict(base_attrs.to_dict()),
            world_level=self._effective_world_level(),
            gongjue=gongjue,
        )
