"""自动调律平台路径策略的独立契约测试。"""

from types import SimpleNamespace
from unittest.mock import MagicMock, call

from loguru import logger

from lvjiang.apps.yysls_tuning.core.tuning_history.models import (
    RESET_COOLDOWN,
    RESET_COUNT_UNREADABLE,
    RESET_FAILED,
    RESET_MATERIAL_SHORTAGE,
)
from lvjiang.apps.yysls_tuning.workflows.implementations.tuning.recycler import (
    RecycleOutcome,
    TuningRecycler,
)
from lvjiang.apps.yysls_tuning.workflows.implementations.tuning.resetter import (
    TuningResetter,
)
from lvjiang.apps.yysls_tuning.workflows.implementations.tuning.route_strategy import (
    AndroidTuningRouteStrategy,
    DesktopTuningRouteStrategy,
)

EQUIP_DETAIL = "equip_detail"
CONTROL_SCENE = "general_control"


def test_route_dependencies_include_shared_page_actions():
    wf = MagicMock()
    routes = AndroidTuningRouteStrategy(wf)

    routes.load_dependencies()

    assert wf.engine.load_subcalls.call_args_list == [
        call("subcall/navigation.wf"),
        call("subcall/page_detection.wf"),
        call("subcall/page_action.wf"),
        call("subcall/loadout/equipment_scan.wf"),
    ]


def test_android_opens_recycle_dialog():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, CONTROL_SCENE=CONTROL_SCENE)
    wf.ocr_scene_by.return_value = "sub_func_2"
    routes = AndroidTuningRouteStrategy(wf)

    assert routes.open_recycle_dialog() is True
    wf.click_region.assert_any_call(EQUIP_DETAIL, "more_func")
    wf.ocr_scene_by.assert_called_once_with(
        EQUIP_DETAIL,
        ["sub_func_1", "sub_func_2", "sub_func_3", "sub_func_4"],
        "回收", "contains")
    wf.click_region.assert_any_call(EQUIP_DETAIL, "sub_func_2")
    assert wf.wait_stable.call_count == 2


def test_android_reuses_menu_after_tuning_and_consumes_ready_state():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, TUNE_SCENE="tune")
    wf.ocr_scene_by.return_value = "sub_func_2"
    routes = AndroidTuningRouteStrategy(wf)

    routes.leave_tune_detail(for_recycle=True)
    assert routes.open_recycle_dialog() is True
    assert wf.click_region.call_args_list == [
        call("tune", "back"),
        call(EQUIP_DETAIL, "sub_func_2"),
    ]
    # 下一件直接回收仍须展开菜单，不能沿用上一件的状态。
    wf.click_region.reset_mock()
    assert routes.open_recycle_dialog() is True
    assert wf.click_region.call_args_list == [
        call(EQUIP_DETAIL, "more_func"),
        call(EQUIP_DETAIL, "sub_func_2"),
    ]


def test_android_missing_recycle_after_tuning_closes_existing_menu():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, TUNE_SCENE="tune")
    wf.ocr_scene_by.return_value = ""
    routes = AndroidTuningRouteStrategy(wf)

    routes.leave_tune_detail(for_recycle=True)
    assert routes.open_recycle_dialog() is False
    assert wf.click_region.call_args_list == [
        call("tune", "back"),
        call(EQUIP_DETAIL, "more_func"),
    ]


def test_android_closes_menu_when_recycle_entry_missing():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, CONTROL_SCENE=CONTROL_SCENE)
    wf.ocr_scene_by.return_value = ""
    routes = AndroidTuningRouteStrategy(wf)

    assert routes.open_recycle_dialog() is False
    assert wf.click_region.call_args_list == [
        call(EQUIP_DETAIL, "more_func"),
        call(EQUIP_DETAIL, "more_func"),
    ]
    wf.wait_delay.assert_called_once_with("step_interval")


def test_android_restores_menu_after_locked_recycle():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL)
    routes = AndroidTuningRouteStrategy(wf)

    routes.close_recycle_entry_on_lock()

    wf.click_region.assert_called_once_with(EQUIP_DETAIL, "more_func")
    wf.wait_delay.assert_called_once_with("step_interval")


def test_desktop_opens_recycle_dialog_with_keypress():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL)
    routes = DesktopTuningRouteStrategy(wf)

    assert routes.open_recycle_dialog() is True
    wf.ocr_scene_by.assert_not_called()
    wf.press.assert_called_once_with("X", wait=None)
    wf.wait_stable.assert_called_once_with("page_refresh")


def test_desktop_checks_confirm_after_recycle_keypress():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, CONTROL_SCENE=CONTROL_SCENE)
    wf.output = {}
    wf.engine.call_subcall.return_value = 1
    routes = DesktopTuningRouteStrategy(wf)
    recycler = TuningRecycler(wf, routes)
    equip = SimpleNamespace(name="测试剑", type="剑", quality="gold")

    outcome = recycler.recycle_current(equip, "weapon_detail", "scan", "测试")

    assert outcome is RecycleOutcome.RECYCLED
    wf.engine.call_subcall.assert_called_once_with(
        "scan_and_confirm", ["回收装备", 1])


def test_android_recycle_delegates_confirmation_to_shared_subcall():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, CONTROL_SCENE=CONTROL_SCENE)
    wf.output = {}
    wf.ocr_scene_by.return_value = "sub_func_2"
    wf.engine.call_subcall.return_value = 1
    routes = AndroidTuningRouteStrategy(wf)
    recycler = TuningRecycler(wf, routes)
    equip = SimpleNamespace(name="测试剑", type="剑", quality="gold")

    outcome = recycler.recycle_current(equip, "weapon_detail", "scan", "测试")

    assert outcome is RecycleOutcome.RECYCLED
    wf.engine.call_subcall.assert_called_once_with(
        "scan_and_confirm", ["回收装备", 1])


def test_android_missing_both_dialog_labels_means_locked_on_bag_page():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, CONTROL_SCENE=CONTROL_SCENE)
    wf.output = {}
    wf.ocr_scene_by.return_value = "sub_func_2"
    wf.engine.call_subcall.side_effect = lambda name, _args=None: {
        "scan_and_confirm": 0,
        "is_in_bag_page": 1,
    }[name]
    routes = AndroidTuningRouteStrategy(wf)
    recycler = TuningRecycler(wf, routes)
    equip = SimpleNamespace(name="测试剑", type="剑", quality="gold")

    outcome = recycler.recycle_current(
        equip, "weapon_detail", "scan", "测试")

    assert outcome is RecycleOutcome.LOCKED
    assert wf.engine.call_subcall.call_args_list == [
        call("scan_and_confirm", ["回收装备", 1]),
        call("is_in_bag_page", None),
    ]
    wf.engine._ui_callback.assert_not_called()
    assert wf.click_region.call_args_list == [
        call(EQUIP_DETAIL, "more_func"),
        call(EQUIP_DETAIL, "sub_func_2"),
        call(EQUIP_DETAIL, "more_func"),
    ]


def _run_manual_recycle_choice(choice: str):
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, CONTROL_SCENE=CONTROL_SCENE)
    wf.output = {}
    wf.ocr_scene_by.return_value = "sub_func_2"
    wf.engine.call_subcall.side_effect = lambda name, _args=None: {
        "scan_and_confirm": 0,
        "is_in_bag_page": 0,
    }[name]
    wf.engine._ui_callback.return_value = choice
    routes = AndroidTuningRouteStrategy(wf)
    recycler = TuningRecycler(wf, routes)
    equip = SimpleNamespace(name="测试剑", type="剑", quality="gold")

    outcome = recycler.recycle_current(equip, "weapon_detail", "scan", "测试")
    return wf, outcome


def test_manual_recycle_choice_records_actual_recycle():
    wf, outcome = _run_manual_recycle_choice("recycled")

    assert outcome is RecycleOutcome.RECYCLED
    assert wf.output["recycled_items"][0]["name"] == "测试剑"
    action, kwargs = wf.engine._ui_callback.call_args
    assert action == ("choose",)
    assert [item["value"] for item in kwargs["choices"]] == [
        "recycled", "kept", "stopped"]
    assert kwargs["cancel_value"] == "stopped"
    # 异常状态不猜测菜单层级，也不重新寻找回收入口。
    assert wf.click_region.call_args_list == [
        call(EQUIP_DETAIL, "more_func"),
        call(EQUIP_DETAIL, "sub_func_2"),
    ]


def test_manual_keep_choice_records_locked_equipment():
    wf, outcome = _run_manual_recycle_choice("kept")

    assert outcome is RecycleOutcome.LOCKED
    assert not wf.output.get("recycled_items")


def test_manual_end_choice_does_not_guess_equipment_outcome():
    wf, outcome = _run_manual_recycle_choice("stopped")

    assert outcome is RecycleOutcome.STOPPED
    assert not wf.output.get("recycled_items")


def test_desktop_missing_both_dialog_labels_means_locked():
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, CONTROL_SCENE=CONTROL_SCENE)
    wf.output = {}
    wf.engine.call_subcall.side_effect = lambda name, _args=None: {
        "scan_and_confirm": 0,
        "is_in_bag_page": 1,
    }[name]
    routes = DesktopTuningRouteStrategy(wf)
    recycler = TuningRecycler(wf, routes)
    equip = SimpleNamespace(name="测试剑", type="剑", quality="gold")

    outcome = recycler.recycle_current(
        equip, "weapon_detail", "scan", "测试")

    assert outcome is RecycleOutcome.LOCKED
    wf.click_region.assert_not_called()
    assert wf.engine.call_subcall.call_args_list == [
        call("scan_and_confirm", ["回收装备", 1]),
        call("is_in_bag_page", None),
    ]


def test_desktop_waits_after_locked_recycle():
    wf = MagicMock()
    routes = DesktopTuningRouteStrategy(wf)

    routes.close_recycle_entry_on_lock()

    wf.wait_delay.assert_called_once_with("step_interval")


def test_desktop_closes_equipment_detail_with_escape():
    wf = MagicMock()
    routes = DesktopTuningRouteStrategy(wf)

    routes.close_equipment_detail()

    wf.press.assert_called_once_with("ESC", wait=None)
    wf.wait_stable.assert_called_once_with("page_refresh")


def test_android_does_not_close_equipment_detail_explicitly():
    wf = MagicMock()
    routes = AndroidTuningRouteStrategy(wf)

    routes.close_equipment_detail()

    wf.press.assert_not_called()


def test_android_opens_reset_dialog_by_clicking_existing_region():
    wf = MagicMock(TUNE_SCENE="equip_tune_detail", CONTROL_SCENE=CONTROL_SCENE)
    routes = AndroidTuningRouteStrategy(wf)

    routes.open_reset_dialog()

    wf.click_region.assert_called_once_with("equip_tune_detail", "reset_tune")
    wf.press.assert_not_called()


def test_desktop_opens_reset_dialog_through_layout_action():
    wf = MagicMock(TUNE_SCENE="equip_tune_detail")
    routes = DesktopTuningRouteStrategy(wf)

    routes.open_reset_dialog()

    wf.click_region.assert_called_once_with("equip_tune_detail", "reset_tune")
    wf.press.assert_not_called()


def test_android_confirms_reset_entry_only_in_tune_scene():
    wf = MagicMock(TUNE_SCENE="equip_tune_detail", CONTROL_SCENE=CONTROL_SCENE)
    routes = AndroidTuningRouteStrategy(wf)

    routes.confirm_reset_entry()

    wf.click_region.assert_called_once_with(
        "equip_tune_detail", "reset_confirm")
    wf.press.assert_not_called()


def test_desktop_confirms_reset_entry_only_in_tune_scene():
    wf = MagicMock(TUNE_SCENE="equip_tune_detail", CONTROL_SCENE=CONTROL_SCENE)
    routes = DesktopTuningRouteStrategy(wf)

    routes.confirm_reset_entry()

    wf.click_region.assert_called_once_with(
        "equip_tune_detail", "reset_confirm")
    wf.press.assert_not_called()


def test_desktop_reset_waits_minimum_then_refresh_before_second_confirm(
        monkeypatch):
    """首次确认后必须先等够重置最短等待，再等一次页面刷新，才点二次确认。

    两段等待职责不同：最短等待是游戏冷却（新版 3 秒，游戏配置可改），
    页面刷新是等弹窗渲染出来。合并成一个固定值（旧的 secondary_confirm）
    时，游戏改冷却只能整段跟着改，且页面刷新会被算进冷却里。
    """
    wf = MagicMock(TUNE_SCENE="equip_tune_detail", CONTROL_SCENE=CONTROL_SCENE)
    wf.engine.call_subcall.return_value = 1

    def ocr_scene(_scene, fields):
        values = {
            "reset_tune": "重置调律 3/3",
            "reset_check": "当前装备剩余可重置次数：3",
            "reset_info": "持有 4",
            "reset_chuanlv_info": "持有 4",
            "reset_zhuanlv_info": "持有 1",
            "reset_confirm": "确认",
            "label": "是否消耗【传律石·极】*2重置全部调律词条？",
            "confirm": "确认",
            "cancel": "取消",
        }
        return {key: values[key] for key in fields}

    wf.ocr_scene.side_effect = ocr_scene
    wf.capture_region.side_effect = (
        lambda _scene, key: _checked_crop()
        if key == "reset_chuanlv_check" else _unchecked_crop())
    monkeypatch.setattr(
        "lvjiang.apps.yysls_tuning.workflows.implementations.tuning.resetter"
        ".get_game_config",
        lambda: SimpleNamespace(get_reset_min_wait_seconds=lambda: 3))
    routes = DesktopTuningRouteStrategy(wf)
    resetter = TuningResetter(wf, routes)

    result = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3),
        resets_used=0,
        why="测试规则命中",
        min_material_count=2,
    )

    assert result is True
    calls = wf.method_calls
    first_confirm = calls.index(
        call.click_region("equip_tune_detail", "reset_confirm"))
    min_wait = calls.index(call.wait_seconds(3))
    refresh = calls.index(call.wait_delay("page_refresh"))
    assert first_confirm < min_wait < refresh
    wf.engine.call_subcall.assert_called_once_with(
        "scan_and_confirm", ["重置二次确认", 1])


def test_navigation_subcall_failure_is_propagated():
    wf = MagicMock()
    wf.engine.call_subcall.return_value = -1
    routes = DesktopTuningRouteStrategy(wf)

    assert routes.enter_equip() is False
    assert routes.return_main() is False
    assert routes.enter_tune_detail() is False


def test_navigation_subcall_success_is_propagated():
    wf = MagicMock()
    wf.engine.call_subcall.return_value = 0
    routes = DesktopTuningRouteStrategy(wf)

    assert routes.enter_equip() is True
    assert routes.return_main() is True
    assert routes.enter_tune_detail() is True


def test_android_confirms_recycle_by_clicking_region():
    """安卓回收也经公共确认子过程，具体点击方式由布局负责。"""
    wf = MagicMock(EQUIP_DETAIL=EQUIP_DETAIL, CONTROL_SCENE=CONTROL_SCENE)
    wf.output = {}
    wf.ocr_scene_by.return_value = "sub_func_1"
    wf.engine.call_subcall.return_value = 1
    routes = AndroidTuningRouteStrategy(wf)
    recycler = TuningRecycler(wf, routes)
    equip = SimpleNamespace(name="测试剑", type="剑", quality="gold")

    outcome = recycler.recycle_current(equip, "weapon_detail", "scan", "测试")

    assert outcome is RecycleOutcome.RECYCLED
    assert call.press("SPACE", wait=None) not in wf.method_calls
    wf.engine.call_subcall.assert_called_once_with(
        "scan_and_confirm", ["回收装备", 1])


def _checked_crop():
    """构造带亮白对勾（√）特征的勾选框图像。"""
    import numpy as np
    return np.full((20, 20, 3), 235, dtype=np.uint8)


def _unchecked_crop():
    """构造空勾选框图像（暗底无亮白像素）。"""
    import numpy as np
    return np.full((20, 20, 3), 30, dtype=np.uint8)


def _reset_wf(*, checked_regions=("reset_chuanlv_check",), **ocr_overrides):
    """构造一个各项门槛都通过的重置宿主；用 overrides 只打穿想测的那一步。"""
    wf = MagicMock(TUNE_SCENE="equip_tune_detail", CONTROL_SCENE=CONTROL_SCENE)
    values = {
        "reset_tune": "重置调律 3/3",
        "reset_check": "当前装备剩余可重置次数：3",
        "reset_info": "持有 4",
        "reset_chuanlv_info": "持有 4",
        "reset_zhuanlv_info": "持有 1",
        "reset_confirm": "确认",
        "reset_notify": "提醒",
        "label": "是否消耗【传律石·极】*2重置全部调律词条？",
        "confirm": "确认",
        "cancel": "取消",
    }
    values.update(ocr_overrides)
    wf.ocr_scene.side_effect = (
        lambda _scene, fields: {key: values[key] for key in fields})
    checked_set = set(checked_regions)
    wf.capture_region.side_effect = (
        lambda _scene, key: _checked_crop()
        if key in checked_set else _unchecked_crop())
    wf.engine.call_subcall.return_value = 1
    return wf


def test_first_confirm_ocr_failure_skips_instead_of_exhausting_resets():
    """首次确认识别失败必须走强制跳过。

    返回 False 会被 _handle_reset 当成"重置次数已用尽"，进而按
    reset_exhausted_action 处置——该配置可以是 recycle，装备会被误回收。
    """
    wf = _reset_wf(reset_confirm="")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    result = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2)

    outcome, message = result
    assert outcome == RESET_FAILED and message
    # 一次确认都不能点出去。
    assert call.click_region("equip_tune_detail", "reset_confirm") \
        not in wf.method_calls
    assert call.click_region(CONTROL_SCENE, "confirm") not in wf.method_calls


def test_second_confirm_missing_asks_user_then_rechecks():
    """二次确认缺失时询问用户并复查，不使用无人值守异常 pause。"""
    wf = _reset_wf(confirm="", cancel="")
    wf.engine.call_subcall.side_effect = [0, 0]
    wf.call_function.return_value = True
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    result = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2)

    assert wf.call_function.call_args.args[0] == "confirm"
    assert "安全锁" in wf.call_function.call_args.args[1][0]
    assert wf.call_function.call_args.kwargs["engine"] is wf.engine
    assert call.click_region(CONTROL_SCENE, "cancel") not in wf.method_calls
    assert call.click_region(CONTROL_SCENE, "confirm") not in wf.method_calls
    outcome, message = result
    assert outcome == RESET_FAILED and message


def test_second_confirm_recovers_after_the_user_intervenes():
    """用户确认处理完成后，复查能读到确认就继续把重置做完。"""
    wf = _reset_wf()
    wf.engine.call_subcall.side_effect = [0, 1]
    wf.call_function.return_value = True
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    assert resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2) is True
    assert wf.call_function.call_args.args[0] == "confirm"
    assert wf.engine.call_subcall.call_args_list == [
        call("scan_and_confirm", ["重置二次确认", 1]),
        call("scan_and_confirm", ["重置二次确认", 1]),
    ]


def test_declining_reset_confirmation_ends_run_without_touching_unknown_page():
    from lvjiang.apps.yysls_tuning.workflows.implementations.tuning.state import (
        TuningRunState,
    )

    wf = _reset_wf()
    wf.run_state = TuningRunState()
    wf.output = {}
    wf.engine.call_subcall.return_value = 0
    wf.call_function.return_value = False
    result = TuningResetter(wf, DesktopTuningRouteStrategy(wf)).try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2)

    assert wf.run_state.end_requested is True
    assert "用户选择结束" in wf.output["stop_reason"]
    assert result[0] == RESET_FAILED
    wf.engine.call_subcall.assert_called_once()
    assert call.click_region("equip_tune_detail", "reset_back") not in wf.method_calls


def test_second_confirm_is_delegated_to_shared_subcall():
    """二次确认必须走公共过程，不能重新实现单字段 OCR。"""
    wf = _reset_wf()
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    assert resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2) is True
    wf.engine.call_subcall.assert_called_once_with(
        "scan_and_confirm", ["重置二次确认", 1])


def test_reset_success_closes_the_refund_prompt_with_close_btn():
    """重置提交后用 close_btn 关掉可能存在的材料返还提示，不碰 blank_area。

    110 级会返还材料、多一层提示要关掉；105 级直接回调律页。close_btn 是一块
    安全的空关闭区（desktop绑定 SPACE），有提示就关掉、没提示也无副作用，
    所以不按等级分支。而 general_control.blank_area 在自动调律的弹窗上可能与
    按钮叠加，点下去会误触，调律流程里它只作识别区。
    """
    wf = _reset_wf()
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    assert resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2) is True

    calls = wf.method_calls
    close = calls.index(call.click_region("equip_tune_detail", "close_btn"))
    pre_confirm_wait = calls.index(call.wait_delay("page_refresh"))
    assert pre_confirm_wait < close
    wf.engine.call_subcall.assert_called_once_with(
        "scan_and_confirm", ["重置二次确认", 1])
    assert call.click_region(CONTROL_SCENE, "blank_area") not in calls
    assert call.wait_stable("page_refresh") in calls[close + 1:]


def test_reset_count_threshold_still_returns_false():
    """False 的唯一合法用途——次数门槛——必须保留，否则耗尽后不再转处置。"""
    wf = _reset_wf(reset_tune="重置调律 0/3")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    result = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中")

    assert result is False


def test_unreadable_reset_count_is_an_anomaly_not_an_exhausted_count():
    """读不出次数 → 记 count_unreadable 并跳过，绝不走次数耗尽转处置。

    转处置可以被配成 recycle。把"这一帧没看清"和"确实没次数了"混为一谈，
    等于让一次 OCR 抖动决定装备的生死。
    """
    wf = _reset_wf(reset_tune="重置调律")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    result = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中")

    assert result is not False
    outcome, message = result
    assert outcome == RESET_COUNT_UNREADABLE
    assert message
    # 连重置弹窗都不该打开。
    assert call.click_region("equip_tune_detail", "reset_tune") \
        not in wf.method_calls


def test_explicit_zero_still_reports_exhausted():
    """明确读到 0 是无疑义的用尽，仍交给 reset_exhausted_action。"""
    wf = _reset_wf(reset_tune="重置调律(0)")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    assert resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中") is False


def test_cooldown_text_is_not_mistaken_for_availability():
    """冷却期文案不能被判成可重置，OCR 漏字之后也不能。

    游戏原文：可重置「当前装备剩余可重置次数:1」/ 冷却「6小时32分后可调律重置」。
    判据一度是「可重置」——它不是冷却文案的子串，却是它的子序列
    （可…调律…重置）。OCR 少认「调律」两字，冷却中的装备就会被判成可重置，
    然后去点一个根本不存在的确认按钮。
    """
    for text in ("6小时32分后可调律重置",      # 游戏原文
                 "6小时32分后可重置",          # OCR 漏认「调律」
                 "1小时5分后可调律重置",
                 ""):                          # 整段没识别上
        wf = _reset_wf(reset_check=text)
        resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

        result = resetter.try_reset_tune(
            SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
            min_material_count=2)

        assert result is not False, text
        outcome, _message = result
        assert outcome == RESET_COOLDOWN, text
        # 冷却期绝不能走到确认。
        assert call.click_region("equip_tune_detail", "reset_confirm") \
            not in wf.method_calls


def test_available_text_is_recognized():
    """可重置的游戏原文要能通过检查，走到确认。"""
    wf = _reset_wf(reset_check="当前装备剩余可重置次数:1")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    assert resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2) is True


def test_cooldown_closes_the_dialog_with_the_reset_view_back():
    """关重置弹窗要用 reset_tune 视图的 reset_back，不是基底视图的 back。

    两者都在右上角，坐标只差一点点；拿基底的 back 关弹窗是赌它们恰好重合，
    偏出去就点空，弹窗留在屏上，后面几步全对着错的页面做。
    """
    wf = _reset_wf(reset_check="6小时32分后可调律重置")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, message = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2)

    assert outcome == RESET_COOLDOWN and message
    assert call.click_region("equip_tune_detail", "reset_back") \
        in wf.method_calls
    assert call.click_region("equip_tune_detail", "back") not in wf.method_calls


def test_second_reset_attempt_enables_notification_before_leaving():
    """本轮已重置过一次时，打开重置页补设提醒后再按冷却退出。"""
    wf = _reset_wf()
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, message = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=1, why="测试规则命中")

    assert outcome == RESET_COOLDOWN and message
    calls = wf.method_calls
    opened = calls.index(call.click_region("equip_tune_detail", "reset_tune"))
    notified = calls.index(call.click_region("equip_tune_detail", "reset_notify"))
    closed = calls.index(call.click_region("equip_tune_detail", "reset_back"))
    assert opened < notified < closed
    assert call.click_region("equip_tune_detail", "reset_confirm") not in calls


def test_newly_discovered_cooldown_enables_notification():
    """详情无重置冷却信息、弹窗才发现冷却时补设提醒。"""
    wf = _reset_wf(reset_check="6小时32分后可调律重置")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, message = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2, notify_if_cooling=True)

    assert outcome == RESET_COOLDOWN and message
    calls = wf.method_calls
    notified = calls.index(call.click_region("equip_tune_detail", "reset_notify"))
    closed = calls.index(call.click_region("equip_tune_detail", "reset_back"))
    assert notified < closed


def test_known_reset_cooldown_does_not_toggle_notification():
    """详情已有重置冷却信息时，不切换可能已经开启的提醒。"""
    wf = _reset_wf(reset_check="6小时32分后可调律重置")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, message = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2, notify_if_cooling=False)

    assert outcome == RESET_COOLDOWN and message
    assert call.click_region("equip_tune_detail", "reset_notify") \
        not in wf.method_calls


def test_missing_notification_text_does_not_blind_click():
    """提醒入口 OCR 失败时仍关闭弹窗，但不盲点切换控件。"""
    wf = _reset_wf(
        reset_check="6小时32分后可调律重置", reset_notify="")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, message = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2, notify_if_cooling=True)

    assert outcome == RESET_COOLDOWN and message
    assert call.click_region("equip_tune_detail", "reset_notify") \
        not in wf.method_calls
    assert call.click_region("equip_tune_detail", "reset_back") \
        in wf.method_calls


def test_unreadable_reset_page_logs_error_without_changing_cooldown_flow():
    """两个识别区都无状态证据时保留原跳过流程，并留下可定位错误。"""
    wf = _reset_wf(reset_check="", reset_notify="")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))
    errors: list[str] = []
    sink = logger.add(
        lambda message: errors.append(message.record["message"]), level="ERROR")
    try:
        outcome, message = resetter.try_reset_tune(
            SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
            min_material_count=2, notify_if_cooling=True)
    finally:
        logger.remove(sink)

    assert outcome == RESET_COOLDOWN and message
    assert any("重置页状态无法判定" in error for error in errors)
    assert call.click_region("equip_tune_detail", "reset_notify") \
        not in wf.method_calls
    assert call.click_region("equip_tune_detail", "reset_back") \
        in wf.method_calls


def test_material_shortage_closes_the_dialog_with_the_reset_view_back():
    wf = _reset_wf(reset_chuanlv_info="1/2")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, message = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
        min_material_count=2)

    assert outcome == RESET_MATERIAL_SHORTAGE and message
    assert call.click_region("equip_tune_detail", "reset_back") \
        in wf.method_calls
    assert call.click_region("equip_tune_detail", "back") not in wf.method_calls


def test_parse_stone_stock_handles_slash_and_legacy_formats():
    assert TuningResetter.parse_stone_stock("23/1") == 23
    assert TuningResetter.parse_stone_stock("0/2") == 0
    assert TuningResetter.parse_stone_stock("26／2") == 26
    assert TuningResetter.parse_stone_stock("持有 10") == 10
    assert TuningResetter.parse_stone_stock("") is None

def test_reset_v2_only_zhuanlv_checked_refuses_when_only_chuanlv_allowed():
    """只有转律石可勾选（传律石无法勾选出 √）且默认仅允许传律石时，绝不盲点确认。"""
    wf = _reset_wf(
        checked_regions=("reset_zhuanlv_check",),
        reset_chuanlv_info="持有 0",
        reset_zhuanlv_info="持有 1",
    )
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, message = resetter.try_reset_tune(
        SimpleNamespace(
            max_resets=3,
            reset_enabled=True,
            reset_allow_chuanlv=True,
            reset_allow_zhuanlv=False,
        ),
        resets_used=0,
        why="测试规则命中",
    )

    assert outcome == RESET_MATERIAL_SHORTAGE and "传律石" in message
    assert call.click_region("equip_tune_detail", "reset_chuanlv_check") \
        in wf.method_calls
    assert call.click_region("equip_tune_detail", "reset_confirm") \
        not in wf.method_calls
    assert call.click_region("equip_tune_detail", "reset_back") \
        in wf.method_calls


def test_reset_v2_unreadable_count_respects_toggle():
    """勾选框确认有 √ 但持有数量未读出时，受 reset_allow_on_unreadable_count 控制。"""
    wf_allow = _reset_wf(reset_chuanlv_info="")
    resetter_allow = TuningResetter(
        wf_allow, DesktopTuningRouteStrategy(wf_allow))
    assert resetter_allow.try_reset_tune(
        SimpleNamespace(
            max_resets=3,
            reset_allow_on_unreadable_count=True,
        ),
        resets_used=0,
        why="测试规则命中",
    ) is True

    wf_deny = _reset_wf(reset_chuanlv_info="")
    resetter_deny = TuningResetter(
        wf_deny, DesktopTuningRouteStrategy(wf_deny))
    outcome, _msg = resetter_deny.try_reset_tune(
        SimpleNamespace(
            max_resets=3,
            reset_allow_on_unreadable_count=False,
        ),
        resets_used=0,
        why="测试规则命中",
    )
    assert outcome == RESET_MATERIAL_SHORTAGE
    assert call.click_region("equip_tune_detail", "reset_confirm") \
        not in wf_deny.method_calls


def test_reset_v2_fallback_to_zhuanlv_when_chuanlv_below_min_count():
    """传律石低于最低数量保护时，若允许转律石则点击切换转律石并完成重置。"""
    checked = {"reset_chuanlv_check"}
    wf = _reset_wf(
        reset_chuanlv_info="持有 5",
        reset_zhuanlv_info="持有 3",
        label="是否消耗【转律石·极】*1重置全部调律词条？",
    )

    def capture_region(_scene, key):
        return _checked_crop() if key in checked else _unchecked_crop()

    def click_region(_scene, key, **_kw):
        if key == "reset_zhuanlv_check":
            checked.clear()
            checked.add("reset_zhuanlv_check")

    wf.capture_region.side_effect = capture_region
    wf.click_region.side_effect = click_region
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    result = resetter.try_reset_tune(
        SimpleNamespace(
            max_resets=3,
            reset_enabled=True,
            reset_allow_chuanlv=True,
            reset_chuanlv_min_count=10,
            reset_allow_zhuanlv=True,
            reset_zhuanlv_min_count=2,
            reset_stone_priority="chuanlv_first",
        ),
        resets_used=0,
        why="测试规则命中",
    )

    assert result is True
    assert call.click_region("equip_tune_detail", "reset_zhuanlv_check") \
        in wf.method_calls
    assert call.click_region("equip_tune_detail", "reset_confirm") \
        in wf.method_calls


def test_reset_v2_confirm_dialog_mismatch_cancels_and_aborts():
    """二次确认弹窗实际消耗的重置石与预期不符时，立即点取消并中止。"""
    wf = _reset_wf(
        label="是否消耗【转律石·极】*1重置全部调律词条？",
    )
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, message = resetter.try_reset_tune(
        SimpleNamespace(
            max_resets=3,
            reset_enabled=True,
            reset_allow_chuanlv=True,
            reset_allow_zhuanlv=False,
        ),
        resets_used=0,
        why="测试规则命中",
    )

    assert outcome == RESET_FAILED and "不符" in message
    assert call.click_region("equip_tune_detail", "reset_back") \
        in wf.method_calls
    wf.engine.call_subcall.assert_not_called()


def test_reset_v2_confirm_dialog_missing_material_cancels_and_aborts():
    """二次确认弹窗出现“缺少以下材料，是否前往获取？”时立即取消，不跳转。"""
    wf = _reset_wf(
        label="缺少以下材料，是否前往获取？ | 100阶 | 0/1",
    )
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, message = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3), resets_used=0, why="测试规则命中",
    )

    assert outcome == RESET_MATERIAL_SHORTAGE and "缺少材料" in message
    assert call.click_region(CONTROL_SCENE, "cancel") in wf.method_calls
    assert call.click_region("equip_tune_detail", "reset_back") \
        in wf.method_calls
    wf.engine.call_subcall.assert_not_called()
    wf.engine.call_subcall.assert_not_called()


def test_reset_v2_disabled_or_no_stone_allowed_skips_without_opening_dialog():
    """关闭重置或两种石头都不允许时，不打开重置弹窗直接跳过。"""
    for cfg in (
        SimpleNamespace(max_resets=3, reset_enabled=False),
        SimpleNamespace(
            max_resets=3,
            reset_enabled=True,
            reset_allow_chuanlv=False,
            reset_allow_zhuanlv=False,
        ),
    ):
        wf = _reset_wf()
        resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))
        outcome, _msg = resetter.try_reset_tune(
            cfg, resets_used=0, why="测试规则命中"
        )
        assert outcome == RESET_FAILED
        wf.click_region.assert_not_called()


def test_reset_legacy_path_still_works_when_explicitly_enabled():
    """旧版单材料重置路径保留在代码中，显式开启时仍按 reset_info 校验。"""
    wf = _reset_wf(checked_regions=(), reset_info="持有 1")
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))

    outcome, _msg = resetter.try_reset_tune(
        SimpleNamespace(max_resets=3),
        resets_used=0,
        why="测试规则命中",
        min_material_count=2,
        use_legacy_reset=True,
    )

    assert outcome == RESET_MATERIAL_SHORTAGE
    wf.capture_region.assert_not_called()


def test_has_checkmark_matches_real_android_and_desktop_screenshots():
    """基于本地 PC/Android 真实截图校验布局坐标与 √ 检测准确性。"""
    import json
    from pathlib import Path

    from PIL import Image

    root = Path(__file__).parents[4]
    cases = [
        ("android", "equip_tune_detail__reset_tune.webp", False, True),
        ("android", "equip_tune_detail__reset_tune__2.webp", True, False),
        ("android", "equip_tune_detail__reset_tune__3.webp", False, True),
        ("desktop", "equip_tune_detail__reset_tune.webp", False, True),
        ("desktop", "equip_tune_detail__reset_tune__2.webp", True, False),
        ("desktop", "equip_tune_detail__reset_tune__3.webp", False, True),
    ]
    checked_any = False
    for plat, filename, exp_zhuanlv, exp_chuanlv in cases:
        shot = root / "config/session/screenshots" / plat / filename
        if not shot.exists():
            continue
        checked_any = True
        layout = json.loads(
            (root / "config/system/layouts" / plat / "training/equip_tune_detail.json")
            .read_text(encoding="utf-8")
        )
        regs = {r["key"]: r for r in layout["regions"]}
        im = Image.open(shot).convert("RGB")
        w, h = im.size
        for key, expected in (
            ("reset_zhuanlv_check", exp_zhuanlv),
            ("reset_chuanlv_check", exp_chuanlv),
        ):
            r = regs[key]
            crop = im.crop((
                int(w * r["x_ratio"]),
                int(h * r["y_ratio"]),
                int(w * (r["x_ratio"] + r["w_ratio"])),
                int(h * (r["y_ratio"] + r["h_ratio"])),
            ))
            assert TuningResetter.has_checkmark(crop) is expected, (
                f"{plat}/{filename} {key} expected {expected}"
            )
    if not checked_any:
        import pytest
        pytest.skip("本地 session 截图不存在，跳过真实截图校验")

def test_auto_tuning_navigation_asks_confirm_instead_of_pause(monkeypatch):
    """真实公共导航在自动调律显式确认模式下，不触发无人值守 pause。"""
    from pathlib import Path

    from lvjiang.workflows.grammar import parse_text
    from tests.workflows.conftest import make_engine

    engine = make_engine(run_env="android")
    nav = Path(__file__).parents[4] / "config/system/workflows/subcall/navigation.wf"
    engine._procs.update(parse_text(nav.read_text(encoding="utf-8")).procs)
    original_call = engine._exec_call_proc

    def call_proc(node):
        if node.name.startswith("is_in_"):
            engine.variables[node.result_var] = 0
        else:
            original_call(node)

    def scan(node):
        engine.variables[node.target.name] = "sub_func_1"

    monkeypatch.setattr(engine, "_exec_call_proc", call_proc)
    monkeypatch.setattr(engine, "_exec_scan", scan)
    monkeypatch.setattr(engine, "_exec_click", MagicMock())
    monkeypatch.setattr(engine, "_exec_wait", MagicMock())
    interactions = []
    engine._ui_callback = lambda kind, **kw: interactions.append(kind) or False
    routes = AndroidTuningRouteStrategy(MagicMock(engine=engine))

    assert routes.enter_equip() is False
    assert routes.enter_tune_detail() is False
    assert interactions == ["confirm", "confirm"]


def test_parse_stone_stock_and_cost():
    assert TuningResetter.parse_stone_stock_and_cost("23/1") == (23, 1)
    assert TuningResetter.parse_stone_stock_and_cost("0／2") == (0, 2)
    assert TuningResetter.parse_stone_stock_and_cost("持有 5") == (5, None)
    assert TuningResetter.parse_stone_stock("23/1") == 23


def test_select_reset_stone_uses_parsed_denominator_cost():
    """分母若读出大于 spec.cost 的消耗（如 3/4），应按实际分母 4 判定不足。"""
    from lvjiang.apps.yysls_tuning.core.tuning_rules.models import TuneBehavior

    wf = _reset_wf(
        reset_zhuanlv_info="3/4",
        checked_regions=("reset_zhuanlv_check",),
    )
    cfg = TuneBehavior(
        reset_enabled=True,
        reset_allow_chuanlv=False,
        reset_allow_zhuanlv=True,
        reset_zhuanlv_min_count=0,
    )
    resetter = TuningResetter(wf, DesktopTuningRouteStrategy(wf))
    result = resetter.try_reset_tune(cfg, resets_used=0, why="测试分母消耗")
    assert isinstance(result, tuple)
    outcome, message = result
    assert outcome == RESET_MATERIAL_SHORTAGE
    assert "3<4" in message
