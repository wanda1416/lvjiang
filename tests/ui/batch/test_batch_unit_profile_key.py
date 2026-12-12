"""属性单元选人键：勾选阶段只合并候选，开始运行才定值或报错。

触发这条规矩的真实场景：把任务从 A 换成 B 时会短暂出现两个都勾着的一瞬间，
那时候选是三个键的并集，不该把草稿里的选择写死，也不该拦住用户。
"""
from __future__ import annotations

from types import SimpleNamespace

from lvjiang.runtime.batch.models import BatchScript
from lvjiang.ui.batch.batch_tab import BatchTab


def _script(task_id: str, *keys: str) -> BatchScript:
    return BatchScript(id=task_id, name=task_id, unit_profile_keys=tuple(keys))


class _Stub:
    _unit_profile_key_candidates = BatchTab._unit_profile_key_candidates

    def __init__(self, *, unit: str, scripts, profile_key: str):
        self._item = SimpleNamespace(execution_unit_key=unit)
        self._scripts = list(scripts)
        self._draft = SimpleNamespace(
            workflow_params={"select_user": {"profile_key": profile_key}})
        self._host = None
        self.saved = 0

    def _checked_scripts(self):
        return self._scripts

    def _save_draft(self):
        self.saved += 1


def test_candidates_merge_while_two_tasks_are_momentarily_checked():
    """两个任务都勾着时候选是并集，下拉能同时列出三个键。"""
    stub = _Stub(
        unit="account",
        scripts=[
            _script("weekly_duchenxu", "zhige_of_week", "huaruizhi_of_week"),
            _script("weekly_jianghuyi", "wulujuan_level"),
        ],
        profile_key="zhige_of_week",
    )

    assert stub._unit_profile_key_candidates() == [
        "zhige_of_week", "huaruizhi_of_week", "wulujuan_level"]


def test_start_switches_to_first_candidate_when_saved_key_is_gone():
    """开始时才发现保存的键不在候选里：换成第一个候选并落草稿，不报错。"""
    stub = _Stub(
        unit="account",
        scripts=[_script("weekly_jianghuyi", "wulujuan_level")],
        profile_key="zhige_of_week",
    )

    assert BatchTab._ensure_unit_profile_key(stub) == ""
    assert stub._draft.workflow_params["select_user"]["profile_key"] == (
        "wulujuan_level")
    assert stub.saved == 1


def test_start_keeps_saved_key_when_still_a_candidate():
    stub = _Stub(
        unit="account",
        scripts=[_script("weekly_duchenxu", "zhige_of_week")],
        profile_key="zhige_of_week",
    )

    assert BatchTab._ensure_unit_profile_key(stub) == ""
    assert stub.saved == 0


def test_start_reports_error_only_when_nothing_declares_a_key():
    """任务没声明、参数也没填：只在开始时给出可行动的报错。"""
    stub = _Stub(unit="account", scripts=[_script("scan_wallet")],
                 profile_key="")

    message = BatchTab._ensure_unit_profile_key(stub)

    assert "batch_unit_profile_keys" in message
    assert stub.saved == 0


def test_user_unit_mode_is_untouched():
    stub = _Stub(unit="user", scripts=[_script("weekly_duchenxu")],
                 profile_key="")

    assert BatchTab._ensure_unit_profile_key(stub) == ""
    assert stub.saved == 0
