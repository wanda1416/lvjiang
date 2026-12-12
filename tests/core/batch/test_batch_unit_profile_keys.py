"""属性单元选人键候选：任务声明 → 条目准备阶段注入的变量。

候选顺序决定批量页下拉框的默认值（第一个），所以顺序与去重都要锁住；
声明为空时变量必须是空列表，准备工作流据此退回手填的 profile_key。
"""
from __future__ import annotations

from types import SimpleNamespace

from lvjiang.runtime.batch.models import BatchScript
from lvjiang.runtime.batch.stages import StageExecutionMixin


class _Stub(StageExecutionMixin):
    def __init__(self, scripts):
        self._spec = SimpleNamespace(scripts=tuple(scripts))


def _script(task_id: str, *keys: str) -> BatchScript:
    return BatchScript(id=task_id, name=task_id, unit_profile_keys=tuple(keys))


def test_candidates_follow_task_order_and_dedupe():
    """渡尘墟声明两个键、江湖弈声明另一个键：按任务顺序合并去重。"""
    stub = _Stub([
        _script("weekly_duchenxu", "zhige_of_week", "huaruizhi_of_week"),
        _script("weekly_jianghuyi", "wulujuan_level", "zhige_of_week"),
    ])

    assert stub._unit_profile_key_candidates() == [
        "zhige_of_week", "huaruizhi_of_week", "wulujuan_level"]


def test_no_declaration_yields_empty_candidates():
    """没声明就保持引入本字段之前的行为：不给候选，参数仍靠手填。"""
    stub = _Stub([_script("scan_wallet")])

    assert stub._unit_profile_key_candidates() == []
