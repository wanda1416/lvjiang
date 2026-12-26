"""auto_tuning 端到端链路的分支覆盖测试

用 FakeWF 覆写场景交互原语（click_region/ocr_scene/ocr_scene_by/
recognize_references_by/wait_delay）并 spy 空接口，monkeypatch 模块级
判定函数 judge_equipment_potential（结构化结果，预期评级由真实的
summarize_potential/_expect_key 归纳），驱动 _process_equipment 的各分支：
already_full / 未达进入门槛 / no_tune_entry / tuned（含材料不足提前
结束），不依赖真实规则与真实 OCR。行为处置（扫描处理/调律处理）
由注入 run_ctx.base_group 的基础规则组（TuningGroup）驱动，
钩子委派真实实现。
"""

from unittest.mock import MagicMock

import numpy as np
import pytest

import lvjiang.apps.yysls.workflows.builtins.equipment  # noqa: F401
from lvjiang.apps.yysls.core.config import LevelConfig
from lvjiang.apps.yysls.core.equip_parser import Affix, EquipmentData
from lvjiang.apps.yysls_tuning.core.graduation.smart_tuning import (
    SmartTuningResult,
    SmartTuningStatus,
)
from lvjiang.apps.yysls_tuning.core.tuning_rules import (
    BehaviorRule,
    MaterialSettings,
    ScanBehavior,
    SmartTuningConfig,
    SmartTuningFailureAction,
    TuneBehavior,
    TuningGroup,
)
from lvjiang.apps.yysls_tuning.workflows.implementations import auto_tuning
from lvjiang.apps.yysls_tuning.workflows.implementations.auto_tuning import (
    AutoTuningWorkflow,
)
from lvjiang.apps.yysls_tuning.workflows.implementations.bag_traversal import (
    PositionalTraversal,
    ScrollState,
)
from lvjiang.apps.yysls_tuning.workflows.implementations.tuning import (
    TuningRecorder,
)
from lvjiang.apps.yysls_tuning.workflows.implementations.tuning import (
    judge as tuning_judge,
)
from lvjiang.apps.yysls_tuning.workflows.implementations.tuning.navigator import (
    TuningNavigator,
)
from lvjiang.apps.yysls_tuning.workflows.tuning_context import TuningRunContext
from lvjiang.core.config import load_user_config
from lvjiang.core.layout.manager import load_layout_by_key
from lvjiang.workflows.engine import WorkflowEngine

WEAPON_DETAIL = AutoTuningWorkflow.WEAPON_DETAIL
ARMOR_DETAIL = AutoTuningWorkflow.ARMOR_DETAIL
EQUIP_DETAIL = AutoTuningWorkflow.EQUIP_DETAIL
CONTROL_SCENE = AutoTuningWorkflow.CONTROL_SCENE
# 调律页与调律结果弹窗已合并为同一场景（结果在 result 视图），
# 故 _ocr_map 里两者字段共用一个场景条目
TUNE_SCENE = AutoTuningWorkflow.TUNE_SCENE

# judge_equipment_potential 的结构化结果样本：命中顶级 / 判为垃圾
_WORTHY = {"s": {"name": "血河", "rating": "顶级", "skipped": False,
                 "not_applicable": False, "reasons": ["词条匹配"]}}
_JUNK = {"s": {"name": "血河", "rating": "垃圾", "skipped": False,
               "not_applicable": False, "reasons": ["词条不符"]}}

# ─── subcall 桥：FakeWF 接线引擎 ─────────────────────────
# 导航改走 DSL subcall 后，FakeWF 需要一个真引擎：真布局 + 真等待
# 参数供 load_subcalls 静态校验，运行时 DSL 动作经
# engine._workflow = wf 委派到 FakeWF 覆写的原语。

_LAYOUT_CACHE = None
_DELAY_CACHE = None


def _system_layout():
    global _LAYOUT_CACHE
    if _LAYOUT_CACHE is None:
        _LAYOUT_CACHE = load_layout_by_key("android")
    assert _LAYOUT_CACHE is not None, "android加载失败"
    return _LAYOUT_CACHE


def _delay_params():
    global _DELAY_CACHE
    if _DELAY_CACHE is None:
        _DELAY_CACHE = load_user_config().delay_params
    return _DELAY_CACHE


def _make_subcall_engine(wf, run_env: str = "android") -> WorkflowEngine:
    """装配最小引擎：后端全 mock，DSL 动作委派到 wf 的覆写原语"""
    capture = MagicMock()
    capture.get_capture_size.return_value = (1920, 1080)
    capture.capture.return_value = np.zeros((10, 10, 3), dtype=np.uint8)
    engine = WorkflowEngine(
        capture=capture, ocr=MagicMock(), input_ctrl=MagicMock(),
        layout=_system_layout(), input_sim=MagicMock(),
        delay_params=_delay_params(),
        run_env=run_env,
    )
    engine._workflow = wf
    return engine


class FakeWF(AutoTuningWorkflow):
    """不走 BaseWorkflow.__init__ 的测试替身，记录调用并脚本化识别响应"""

    def __init__(self, run_env: str = "android"):
        self.output = {}
        # 默认注入空基础规则组（行为/材料/等级门槛全默认值），
        # 测试可覆写 run_ctx.base_group 注入定制配置
        self.run_ctx = TuningRunContext(judge_configs={}, judge_rule_keys=[],
                                        base_group=TuningGroup(),
                                        use_stone_cache=False)
        self._stopped = False
        # subcall 桥：真布局供 click_any 解析区域，引擎执行 DSL 导航
        self._layout = _system_layout()
        self._engine = _make_subcall_engine(self, run_env)
        # 显式加载导航 subcall（生产路径在 run() 中加载，测试路径在此加载）
        self.navigator.load_dependencies()
        self.clicks: list[tuple[str, str]] = []
        self.events: list[tuple] = []
        self.ocr_calls: list[tuple[str, list[str] | None]] = []
        self.scan_reject_calls: list = []
        self.full_calls: list = []
        self._ocr_map: dict[str, dict] = {}
        self._material_result: dict[str, str] = {}
        self._material_infos: dict[str, object] = {}
        self.material_info_calls = 0
        self._nav_tune_ok = True
        self._tune_page_ok = True

    @property
    def is_stopped(self) -> bool:
        # 与真实属性对齐：材料耗尽也视为停止（阻断不触发回收）
        return (
            self._stopped
            or self.executor.materials_exhausted
            or self.run_state.end_requested
        )

    def wait_delay(self, name: str):
        pass

    def wait_stable(self, timeout: float | str = 8.0, threshold: float = 0.02,
                    interval: float = 0.3, stable_duration: float = 0.5,
                    least: float = 0.5):
        pass

    def wait_seconds(self, seconds: float):
        pass

    def click_region(self, scene_key, field_key, jitter: bool = True, **kw):
        self.clicks.append((scene_key, field_key))
        self.events.append(("click", scene_key, field_key))

    def ocr_scene(self, scene_key, field_keys=None, min_confidence=None,
                  cleaning_group=None):
        self.engine.capture_frame(source="ocr_scene")
        self.ocr_calls.append((scene_key, field_keys))
        data = dict(self._ocr_map.get(scene_key, {}))
        # 默认值：标准确认弹窗包含「确认」（除非测试显式覆盖）。
        if scene_key == CONTROL_SCENE and "confirm" not in data:
            data["confirm"] = "确认"
        if scene_key == TUNE_SCENE and "reset_confirm" not in data:
            data["reset_confirm"] = "确认"
        # 导航预检：菜单页检查
        if scene_key == "game_menu_page":
            data.setdefault("baoguo", "包裹")
        # 导航预检：主界面检查（is_in_main_page 用）
        if scene_key == "game_main_page":
            data.setdefault("menu", "菜单")
        # 导航预检：包裹页 tab 检查
        if scene_key == "bag_detail":
            data.setdefault("sub_baoguo", "培养")
        if field_keys:
            # 真实 OCR 对成功截图保留每个文字字段，未识别到文字的值为空串。
            return {k: data.get(k, "") for k in field_keys}
        return data

    def ocr_scene_by(self, scene_key, field_keys, target_value, mode, min_confidence=None):
        self.engine.capture_frame(source="ocr_scene_by")
        # page_action.scan_and_confirm 通过 by contains_any 扫描通用确认区。
        if scene_key == CONTROL_SCENE and "confirm" in field_keys:
            targets = target_value if isinstance(target_value, list) else [target_value]
            configured = self._ocr_map.get(scene_key, {})
            for key in field_keys:
                text = configured.get(key, "确认" if key == "confirm" else "")
                if any(target in text for target in targets):
                    return key
            return ""
        # 导航预检：菜单页检查（is_in_menu_page 用）
        if scene_key == "game_menu_page" and ("baoguo" in field_keys or "peiyang" in field_keys or "wulinlu" in field_keys):
            return "baoguo" if "baoguo" in field_keys else "wulinlu"
        # 导航预检：主页多区域检查
        if scene_key == "game_main_page":
            return "菜单"  # 模拟在主页
        # 导航预检：包裹页 tab 检查
        if scene_key == "bag_detail" and "sub_baoguo" in field_keys:
            return "培养"  # 模拟在培养 tab
        # 导航预检：装备列表检查（recycle + sub_equip）
        if scene_key == "bag_equip_detail" and ("recycle" in field_keys or "sub_equip" in field_keys):
            if "recycle" in field_keys:
                return "回收"
            if "sub_equip" in field_keys:
                return "装备"
        # 调律按钮查找
        if scene_key == "equip_detail":
            return "sub_func_1" if self._nav_tune_ok else ""
        # 调律页校验：固定标题不受词条是否已满、动作按钮文字影响。
        if scene_key == "equip_tune_detail" and "tune_label" in field_keys:
            return (
                "tune_label"
                if self._tune_page_ok and target_value == "装备调律"
                else ""
            )
        return ""

    def recognize_references_by(self, scene_key, field_keys, target_value,
                               mode, group=None, min_confidence=None):
        return self._material_result.get(target_value, "")

    def recognize_references_info_panel(self, scene_key, panel_key, group=None):
        self.material_info_calls += 1
        self.events.append(("material_scan", scene_key, panel_key))
        return dict(self._material_infos)

    def click_panel(self, scene_key, panel_key, row, col, **kw):
        self.clicks.append((scene_key, panel_key, row, col))

    def _on_scan_reject(self, equip_data, potential, detail_scene=None,
                        already_full=False, **kwargs):
        self.scan_reject_calls.append(equip_data)
        if already_full:
            self.full_calls.append((equip_data, potential))
        return super()._on_scan_reject(equip_data, potential, detail_scene,
                                       already_full=already_full, **kwargs)


def _equip(affix_count: int, quality: str = "gold", cap_pct: int = 50,
           name: str = "测试剑") -> dict:
    """构造装备 dict：affix_count 决定词条数，quality/cap_pct 影响狗粮策略"""
    d: dict = {
        "type": "剑", "name": name, "level": 110, "quality": quality,
        "_extra": {"affix_count": affix_count},
    }
    d["affix_1"] = {"name": "最大外功攻击", "value": 100, "cap_pct": cap_pct}
    for i in range(2, affix_count + 1):
        d[f"affix_{i}"] = {"name": "劲", "value": 10}
    return d


def _wf_with(base: TuningGroup) -> FakeWF:
    """注入基础规则组的 FakeWF（替代旧模块级补丁）"""
    wf = FakeWF()
    wf.run_ctx.base_group = base
    return wf


@pytest.fixture(autouse=True)
def _patch_core(monkeypatch):
    """tuning 包拆分后模块级引用需同步 patch（默认值，个别测试可再覆盖）"""
    monkeypatch.setattr(tuning_judge, "judge_equipment_potential",
                        lambda *a, **k: dict(_WORTHY))
    monkeypatch.setattr(TuningNavigator, "collect_new_affix",
                        lambda self, ed, text: None)


@pytest.fixture
def patch_worth(monkeypatch):
    """默认：值得调律（血河 顶级）；终局判定返回同一结构"""
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential",
                        lambda *a, **k: dict(_WORTHY))


@pytest.fixture
def patch_collect_affix(monkeypatch):
    """模拟每轮都成功解析出一个新词条，供调满路径使用。"""
    def collect(_self, equip_data, _text):
        index = len(equip_data.affixes) + 1
        affix = Affix(name=f"测试词条{index}", value=float(index))
        equip_data.affixes.append(affix)
        equip_data.extra_data["affix_count"] = len(equip_data.affixes)
        return f"{affix.name} {affix.value:g}"

    monkeypatch.setattr(TuningNavigator, "collect_new_affix", collect)


def test_blue_equipment_is_ignored_and_invalidates_stone_cache():
    wf = FakeWF()
    wf.run_ctx.use_stone_cache = True
    wf._stone_stock_strategy = None
    wf.stone_stock.accept_scan(1000)

    result = wf._process_equipment(
        "蓝色测试剑", _equip(1, quality="blue"), WEAPON_DETAIL)

    assert result
    assert wf.stone_stock.cache_invalid
    assert not wf.scan_reject_calls
    assert (TUNE_SCENE, "tune_btn") not in wf.clicks


class DesktopDetailFakeWF(FakeWF):
    """记录端游详情收尾按键，不触碰真实输入后端。"""

    def __init__(self):
        super().__init__("desktop")
        self.presses: list[str] = []

    def press(self, key, wait="step_interval"):
        self.presses.append(key)


def _script_equipment_read(monkeypatch, wf, equip):
    wf._ocr_map[WEAPON_DETAIL] = {
        "equip_level": "OCR", "equip_type": "OCR", "base_attr": "OCR",
    }
    monkeypatch.setattr(
        wf, "call_function", lambda name, args, engine=None: dict(equip))


def test_equipment_capture_failure_stops_tuning_instead_of_treating_as_empty_slot():
    wf = FakeWF()
    wf.engine._capture.capture.return_value = None
    wf.engine.call_subcall = MagicMock()
    with pytest.raises(RuntimeError, match="装备详情截图连续失败"):
        wf._scan_equipment_detail(WEAPON_DETAIL)
    assert wf.engine._capture.capture.call_count == 3
    wf.engine.call_subcall.assert_not_called()


def test_manual_recycle_end_stops_run_without_recording_locked():
    wf = FakeWF()
    wf._recycler = MagicMock()
    wf._recycler.recycle_current.return_value = (
        auto_tuning.RecycleOutcome.STOPPED)
    equip = EquipmentData(
        type="剑", name="待处理剑", level=110, quality="gold")

    outcome = wf._recycle_current(
        equip, WEAPON_DETAIL, "scan", "手动处理")

    assert outcome is auto_tuning.RecycleOutcome.STOPPED
    assert wf.run_state.end_requested is True
    assert wf.is_stopped is True
    assert wf.output["stop_reason"] == "用户选择结束任务"
    assert not wf.run_state.locked_fingerprints


def test_already_full(monkeypatch):
    """词条满仍走准入与首次调律处理，未实际调律不锁定。"""
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential",
                        lambda *a, **k: {"s": {"name": "x", "rating": "顶级",
                                               "skipped": False,
                                               "not_applicable": False,
                                               "reasons": []}})
    wf = FakeWF()
    wf._process_equipment("满词条剑", _equip(5), WEAPON_DETAIL)

    assert not wf.output.get("tuning_reports")
    assert not wf.full_calls
    assert not wf.scan_reject_calls
    # 未进入调律导航；scan 处置表默认无规则 → 保留不回收
    assert (EQUIP_DETAIL, "more_func") not in wf.clicks
    assert "recycled_items" not in wf.output


def test_below_entry_not_tuned(monkeypatch):
    """预期未达进入门槛 → 调 _on_scan_reject，不进调律，不收集 report"""
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential",
                        lambda *a, **k: dict(_JUNK))
    # 使用默认配置（无扫描处置规则）→ 保留，不碰回收链
    wf = FakeWF()
    wf._process_equipment("垃圾胚子", _equip(2), WEAPON_DETAIL)

    assert not wf.output.get("tuning_reports")
    assert len(wf.scan_reject_calls) == 1
    assert not wf.full_calls
    # 处置表无规则（默认）→ 保留，不碰回收链
    assert (EQUIP_DETAIL, "more_func") not in wf.clicks


def test_no_tune_entry(patch_worth):
    """值得但未找到调律入口 → no_tune_entry，不回报完成"""
    wf = FakeWF()
    wf._nav_tune_ok = False
    wf._process_equipment("无入口剑", _equip(2), WEAPON_DETAIL)

    reports = wf.output["tuning_reports"]
    assert reports[0]["status"] == "no_tune_entry"
    assert not wf.full_calls
    assert (TUNE_SCENE, "back") not in wf.clicks
    # 「更多」弹窗已开却无调律按钮：再点一次收起 → more_func 共 2 次
    assert wf.clicks.count((EQUIP_DETAIL, "more_func")) == 2


def test_worth_tuned_to_full(patch_worth, patch_collect_affix, monkeypatch):
    """值得 → 调律循环到 5 条 → tuned + 返回 back。

    调律处理默认关 → 每轮走默认「继续调律」，词条满默认结束并保留。
    石头检查等材料配置注入代码默认值，不读真实 yaml（开关变更不应破测）。
    """
    wf = FakeWF()
    # gold + cap_pct 50 → 不加狗粮，_tune_once 走无材料路径
    wf._ocr_map[TUNE_SCENE] = {"auto_add": "一键添加", "auto_add_2": "", "tune_btn": "调律",
                               "tune_affix": "最大外功攻击 100", "tune_tip": ""}
    equip = _equip(2, quality="gold", cap_pct=50)
    equip["lock_status"] = "unlock"
    wf._process_equipment("待调剑", equip, WEAPON_DETAIL)

    reports = wf.output["tuning_reports"]
    assert reports[0]["status"] == "tuned"
    assert reports[0]["rounds"] == 3          # 2 → 5，共 3 轮
    assert reports[0]["final_affix_count"] == 5
    assert (TUNE_SCENE, "back") in wf.clicks   # 单次 back 返回背包页
    # back 回背包后再点一次「更多」收起弹窗 → more_func 共 2 次（展开 + 收起）
    assert wf.clicks.count((EQUIP_DETAIL, "more_func")) == 2
    # 无规则命中不能证明装备合格：词条满后只结束保留，不自动锁定
    assert "结束并保留装备" in reports[0]["stop_reason"]
    assert (EQUIP_DETAIL, "lock") not in wf.clicks
    assert "recycled_items" not in wf.output
    # 每轮调律结果挂在本件 report 下，与装备一一对应（不再全局平铺）
    assert len(reports[0]["tune_results"]) == 3
    assert "tune_results" not in wf.output


def test_worth_tuned_to_full_does_not_unlock_existing_lock(
        patch_worth, patch_collect_affix, monkeypatch):
    """关闭锁定保护也只允许处理装备，成品锁定必须保持幂等。"""
    wf = FakeWF()
    wf.run_ctx.skip_locked_equipment = False
    wf._ocr_map[TUNE_SCENE] = {
        "auto_add": "一键添加", "auto_add_2": "", "tune_btn": "调律",
        "tune_affix": "最大外功攻击 100", "tune_tip": ""}
    equip = _equip(2, quality="gold", cap_pct=50)
    equip["lock_status"] = "locked"

    wf._process_equipment("已锁定待调剑", equip, WEAPON_DETAIL)

    reports = wf.output["tuning_reports"]
    assert reports[0]["rounds"] == 3
    assert reports[0]["final_affix_count"] == 5
    assert (EQUIP_DETAIL, "lock") not in wf.clicks


# ─── 大律准石数量检查 ─────────────────────────

class _Stone:
    """已完成 yysls 解析的调律材料替身。"""

    def __init__(self, label="大律准石", count=None, devoted=None):
        self.label = label
        self.count = count
        self.devoted = devoted


def _reference(label="大律准石", count=None, devoted=None):
    """构造进入通用识别边界时的原始 ReferenceInfo。"""
    from lvjiang.core.recognizers import ReferenceInfo
    count_text = "" if count is None else str(count)
    if devoted is not None and count is not None:
        count_text = f"{devoted}/{count}"
    return ReferenceInfo(
        label=label, confidence=0.9,
        # 系统 schema 始终产出两个 key；无识别结果用空文本表示。
        ocr_texts={"level_text": "", "count_text": count_text},
    )


@pytest.fixture
def stone_check_on():
    """打开石头检查开关（基准 100），狗粮规则保持默认"""
    base = TuningGroup(materials=MaterialSettings(
        stone_check_enabled=True, stone_min_count=100))
    return base


# _check_stone_stock 单测直接传 settings + infos（识别已上提到 _tune_once）
_STONE_ON = MaterialSettings(stone_check_enabled=True, stone_min_count=100)


def test_initial_skip_does_not_waive_hard_stone_limit():
    """跳过的只是首次额外校验，默认 80 安全线仍然阻断一键添加。"""
    base = TuningGroup(materials=MaterialSettings(
        stone_check_enabled=True, stone_min_count=80,
        stone_insufficient_action="skip"))
    wf = _wf_with(base)
    wf.run_ctx.use_stone_cache = True
    wf.run_ctx.initial_stone_check_enabled = True
    wf.run_ctx.initial_stone_min_count = 100
    wf._stone_stock_strategy = None
    wf.stone_stock.accept_scan(700)
    wf.executor._choose_initial_stock = lambda _message: "skip"

    wf.executor._handle_initial_stock_check(700)

    assert not wf.stone_stock.needs_initial_check
    assert wf.executor._check_stone_stock(base.materials, None) is False
    assert "安全线 80" in wf.executor.abort_reason


def test_stone_check_ocr_fail_passes():
    """找到大律准石但数量 OCR 失败 → 视为装备而非调律石，按材料不足处理"""
    wf = FakeWF()
    infos = {(1, 2): _Stone(count=None, devoted=None)}
    assert wf.executor._check_stone_stock(_STONE_ON, infos) is False
    assert wf.executor.materials_exhausted


def test_stone_check_low_stops_all():
    """库存 < 基准 → 置标志全退，记 stop_reason，触发不足钩子"""
    wf = FakeWF()
    infos = {
        (1, 1): _Stone(label="小律准石", count=8),
        (1, 2): _Stone(count=50),
    }
    hook_calls = []
    wf.executor._on_materials_insufficient = \
        lambda stock, baseline: hook_calls.append((stock, baseline))
    assert wf.executor._check_stone_stock(_STONE_ON, infos) is False
    assert wf.executor.materials_exhausted
    assert "大律准石 50" in wf.output["stop_reason"]
    assert "材料不足" in wf.executor.abort_reason
    assert hook_calls == [(50, 100)]


def test_stone_check_missing_slot_stops():
    """材料区没有大律准石 → 视为已耗尽（stock=0）全退"""
    wf = FakeWF()
    infos = {(1, 1): _Stone(label="小律准石", count=8)}
    assert wf.executor._check_stone_stock(_STONE_ON, infos) is False
    assert wf.executor.materials_exhausted
    assert "大律准石 0" in wf.output["stop_reason"]


def test_stone_check_skip_action():
    """不足处理 skip → 本件终止但不全退，不足钩子仍触发"""
    wf = FakeWF()
    settings = MaterialSettings(stone_check_enabled=True, stone_min_count=100,
                                stone_insufficient_action="skip")
    hook_calls = []
    wf.executor._on_materials_insufficient = \
        lambda stock, baseline: hook_calls.append((stock, baseline))
    assert wf.executor._check_stone_stock(
        settings, {(1, 2): _Stone(count=50)}) is False
    assert not wf.executor.materials_exhausted
    assert "stop_reason" not in wf.output
    assert "跳过该装备" in wf.executor.abort_reason
    assert hook_calls == [(50, 100)]


def test_stone_check_ask_manual_value_is_rechecked():
    """硬性安全线不可豁免；人工修正后重新检查。"""
    wf = FakeWF()
    settings = MaterialSettings(stone_check_enabled=True, stone_min_count=100,
                                stone_insufficient_action="ask")
    asked = []
    wf.executor._confirm_hard_stone_failure = \
        lambda msg: asked.append(msg) or "manual"
    wf.executor._input_stock_units = lambda: 1200
    infos = {(1, 2): _Stone(count=50)}
    assert wf.executor._check_stone_stock(settings, infos) is True
    assert not wf.executor.materials_exhausted
    assert len(asked) == 1 and "大律准石 50" in asked[0]


def test_stone_check_ask_decline():
    """不足处理 ask + 用户拒绝 → 同 abort 全退"""
    wf = FakeWF()
    settings = MaterialSettings(stone_check_enabled=True, stone_min_count=100,
                                stone_insufficient_action="ask")
    wf.executor._confirm_hard_stone_failure = lambda msg: "end"
    assert wf.executor._check_stone_stock(
        settings, {(1, 2): _Stone(count=50)}) is False
    assert wf.executor.materials_exhausted
    assert "材料不足" in wf.output["stop_reason"]


def test_stone_low_aborts_tuning_flow(patch_worth, stone_check_on):
    """集成：调律循环内石头不足 → rounds=0，仍正常 back 退出调律页"""
    wf = _wf_with(stone_check_on)
    wf._ocr_map[TUNE_SCENE] = {"auto_add": "一键添加", "auto_add_2": "", "tune_btn": "调律"}
    wf._material_infos = {(1, 2): _reference(count=3)}
    wf._process_equipment("缺石剑", _equip(2, quality="gold", cap_pct=50),
                          WEAPON_DETAIL)

    reports = wf.output["tuning_reports"]
    assert reports[0]["rounds"] == 0
    assert wf.executor.materials_exhausted
    assert wf.output["stop_reason"]
    # 进页不读材料；首轮真实调律前只扫一次。
    assert wf.material_info_calls == 1
    # 退出路径仍收束：调律页 back 正常点击
    assert (TUNE_SCENE, "back") in wf.clicks


def test_stone_low_skip_continues_flow(patch_worth, monkeypatch):
    """集成：不足处理 skip → 本件 rounds=0 结束，不置全退标志，
    遍历可继续（is_stopped 仍为假）"""
    base = TuningGroup(materials=MaterialSettings(
        stone_check_enabled=True, stone_min_count=100,
        stone_insufficient_action="skip"))
    wf = _wf_with(base)
    wf._ocr_map[TUNE_SCENE] = {"auto_add": "一键添加", "auto_add_2": "", "tune_btn": "调律"}
    wf._material_infos = {(1, 2): _reference(count=3)}
    wf._process_equipment("缺石剑", _equip(2, quality="gold", cap_pct=50),
                          WEAPON_DETAIL)

    reports = wf.output["tuning_reports"]
    assert reports[0]["rounds"] == 0
    assert "跳过该装备" in reports[0]["stop_reason"]
    assert not wf.executor.materials_exhausted
    assert not wf.is_stopped
    assert "stop_reason" not in wf.output
    assert (TUNE_SCENE, "back") in wf.clicks


# ─── 一键添加后「调律」按钮就绪检查 ─────────────────


def test_tune_btn_not_ready_default_skips():
    """按钮未就绪 + 石头检查未启用 → 兜底 skip：本件终止不全退"""
    wf = FakeWF()   # _ocr_map 无 tune_btn → OCR 为空 → 重扫后仍未就绪
    assert wf.executor._ensure_tune_ready(MaterialSettings()) is False
    assert not wf.executor.materials_exhausted
    assert "stop_reason" not in wf.output
    assert "未就绪" in wf.executor.abort_reason
    assert "结束本件调律" in wf.executor.abort_reason


def test_tune_btn_not_ready_abort():
    """按钮未就绪 + 不足处理 abort → 置标志全退，记 stop_reason"""
    wf = FakeWF()
    settings = MaterialSettings(stone_check_enabled=True,
                                stone_insufficient_action="abort")
    assert wf.executor._ensure_tune_ready(settings) is False
    assert wf.executor.materials_exhausted
    assert "未就绪" in wf.output["stop_reason"]


def test_tune_btn_not_ready_ask_continue():
    """按钮未就绪 + ask 确认 → 按 skip 跳过本件，本次运行不再询问"""
    wf = FakeWF()
    settings = MaterialSettings(stone_check_enabled=True,
                                stone_insufficient_action="ask")
    asked = []
    wf.executor._confirm_material_insufficient = lambda msg: asked.append(msg) or "continue"
    assert wf.executor._ensure_tune_ready(settings) is False
    assert not wf.executor.materials_exhausted
    assert wf.executor._tune_ready_waived
    assert len(asked) == 1 and "未就绪" in asked[0]
    # 后续装备再次未就绪：直接按跳过处理，不再弹窗
    assert wf.executor._ensure_tune_ready(settings) is False
    assert len(asked) == 1
    assert not wf.executor.materials_exhausted


def test_tune_btn_not_ready_ask_decline():
    """按钮未就绪 + ask 拒绝 → 同 abort 全退"""
    wf = FakeWF()
    settings = MaterialSettings(stone_check_enabled=True,
                                stone_insufficient_action="ask")
    wf.executor._confirm_material_insufficient = lambda msg: "end"
    assert wf.executor._ensure_tune_ready(settings) is False
    assert wf.executor.materials_exhausted
    assert not wf.executor._tune_ready_waived
    assert "未就绪" in wf.output["stop_reason"]


def test_tune_btn_retry_recovers():
    """首扫未就绪、重扫变「调律」 → 放行（防 UI 刷新慢/OCR 波动误杀）"""
    wf = FakeWF()
    scans = [{"tune_btn": ""}, {"tune_btn": "调律"}]
    wf.ocr_scene = lambda scene, keys=None: scans.pop(0)
    assert wf.executor._ensure_tune_ready(MaterialSettings()) is True
    assert not scans          # 恰好扫了两次
    assert not wf.executor.materials_exhausted


def test_tune_btn_not_ready_flow(patch_worth, monkeypatch):
    """集成：一键添加后按钮没变「调律」→ 本件 rounds=0 结束，
    未启用石头检查也兜底：不盲点调律、不全退，仍正常 back 退出"""
    wf = FakeWF()
    wf._ocr_map[TUNE_SCENE] = {"auto_add": "一键添加", "auto_add_2": "",
                               "tune_btn": "一键添加"}   # 添加失败，文字未变
    wf._process_equipment("无料剑", _equip(2, quality="gold", cap_pct=50),
                          WEAPON_DETAIL)

    reports = wf.output["tuning_reports"]
    assert reports[0]["rounds"] == 0
    assert "未就绪" in reports[0]["stop_reason"]
    assert not wf.executor.materials_exhausted
    assert not wf.is_stopped
    # 点了一键添加，但没有盲点调律按钮
    assert (TUNE_SCENE, "auto_add") in wf.clicks
    assert (TUNE_SCENE, "tune_btn") not in wf.clicks
    assert (TUNE_SCENE, "back") in wf.clicks


# ─── 等级门槛 + 品阶异常前置拦截 ───────────────────


def test_below_min_level_ends_current_slot(monkeypatch):
    """有效装备等级低于门槛 → 标记当前部位结束，不走行为判定。"""
    from lvjiang.apps.yysls_tuning.core.tuning_rules import ScanBehavior
    base = TuningGroup(scan=ScanBehavior(min_level=120))
    wf = _wf_with(base)
    fp, outcome = wf._process_equipment_once(
        "低级剑", _equip(2, name="低级剑"), WEAPON_DETAIL)

    assert fp   # 保留装备，返回指纹
    assert outcome is None
    assert wf.slot_level_exhausted
    assert not wf.output.get("tuning_reports")   # 不进调律
    assert not wf.scan_reject_calls   # 不走扫描处置
    assert not wf.full_calls   # 不走已满处理
    assert (EQUIP_DETAIL, "more_func") not in wf.clicks   # 不触发回收


def test_missing_level_does_not_end_current_slot():
    """等级 OCR 缺失是异常数据，不得据此推断后续装备都低等级。"""
    wf = FakeWF()
    equip = _equip(2, name="等级异常剑")
    equip["level"] = None
    equip["quality"] = None

    wf._process_equipment_once("等级异常剑", equip, WEAPON_DETAIL)

    assert not wf.slot_level_exhausted


# ─── 行为处置（behavior 扫描处理 / 调律处理）──────────────


def _behavior_base(scan=None, tune=None) -> TuningGroup:
    """构造带行为配置的基础规则组（狗粮规则清空，免材料识别）"""
    return TuningGroup(
        materials=MaterialSettings(food_rules=[]),
        scan=scan or ScanBehavior(),
        tune=tune or TuneBehavior())


def _mock_game_config(level_configs=None):
    """创建带等级配置的 GameConfigManager mock"""
    mock_mgr = MagicMock()
    configs = level_configs or []
    mock_mgr.get_level_configs.return_value = configs
    mock_mgr.level_config_for = lambda level: next(
        (c for c in configs if c.level == level), None)
    return mock_mgr


class ScriptedSmartEvaluator:
    """按调用顺序返回既定结论的智能调律替身，并记录每次评估的词条数。

    词条数是判断「评估发生在重置前还是重置后」的唯一可靠依据：重置前预检
    拿到的是首词条画像（1 条），重置后的正式判定同样是 1 条，而按旧顺序
    先重置时，外层二次判定也只会看到 1 条——所以断言还配合 resets 与点击。
    """

    def __init__(self, config, statuses):
        self.active = True
        self.plan_infos: list = []
        self.config = config
        self._statuses = list(statuses)
        self.calls: list[int] = []

    def evaluate(self, slot, equip):
        self.calls.append(sum(
            1 for key, value in equip.items()
            if key.startswith("affix_") and isinstance(value, dict)))
        status = (self._statuses.pop(0) if self._statuses
                  else SmartTuningStatus.NO_IMPROVEMENT)
        return SmartTuningResult(status=status, reason="脚本化智能结论", plans=())


def _smart_tune_base(action: str, failure: str) -> TuningGroup:
    """基础规则无条件重置 + 指定失败动作的基础规则组。"""
    base = _behavior_base(tune=TuneBehavior(
        rules=[BehaviorRule(action=action)], max_resets=3))
    base.smart_tuning = SmartTuningConfig(
        failure_action=SmartTuningFailureAction(action=failure, enabled=True))
    return base


_RECYCLE_ALL = [BehaviorRule(action="recycle")]   # 无条件 → 全部回收


def test_scan_recycles_junk(monkeypatch):
    """扫描处置回收：未达门槛 + 处置规则命中 → 更多→回收→确认"""
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential",
                        lambda *a, **k: dict(_JUNK))
    base = _behavior_base(scan=ScanBehavior(
                                            rules=_RECYCLE_ALL))
    wf = _wf_with(base)
    fp = wf._process_equipment("垃圾适子", _equip(2), WEAPON_DETAIL)

    assert fp == ""   # row=None → 空指纹由上层按空 slot 处理
    assert len(wf.scan_reject_calls) == 1
    # 回收链：展开「更多」→ 子菜单「回收」→ 确认弹窗
    assert wf.clicks.count((EQUIP_DETAIL, "more_func")) == 1
    assert (EQUIP_DETAIL, "sub_func_1") in wf.clicks
    assert (CONTROL_SCENE, "confirm") in wf.clicks
    items = wf.output["recycled_items"]
    assert len(items) == 1 and items[0]["stage"] == "scan"
    assert not wf.output.get("tuning_reports")


def _first_affix_judge(equip, *a, **k):
    """仅注入首词条（affixes 只剩 1 条）→ 顶级；全词条 → 垃圾"""
    return dict(_WORTHY) if len(equip.affixes) <= 1 else dict(_JUNK)


def test_scan_first_affix_only_spares_resettable(monkeypatch):
    """调律门槛仅识别首词条，随后用完整装备执行首次调律处理。"""
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential",
                        _first_affix_judge)
    base = _behavior_base(
        scan=ScanBehavior(entry_first_affix_only=True),
        tune=TuneBehavior(
            rules=[BehaviorRule(action="skip")]))
    wf = _wf_with(base)
    fp = wf._process_equipment("待重置金装", _equip(3), WEAPON_DETAIL)

    assert fp   # 保留，返回指纹
    assert not wf.scan_reject_calls
    assert not wf.clicks  # 首次调律处理在详情页直接结束
    assert not wf.output.get("recycled_items")


# 自选词条语义：紫武器带金色数值珍贵词条（首词条≥90%）→
# 命中跳过不回收；兜底回收规则排后验证不命中分支
_AFFIX_SKIP_RULE = BehaviorRule(
    parts=["武器"], max_quality="purple_only", judge_scope="affix",
    ratings=["最大外功攻击"], pct_op="ge", pct=90, action="skip")


def _patch_worthy_equipment(monkeypatch) -> None:
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential",
                        lambda *a, **k: dict(_WORTHY))
    monkeypatch.setattr(tuning_judge, "judge_equipment_potential",
                        lambda *a, **k: dict(_WORTHY))
    monkeypatch.setattr(
        auto_tuning, "get_game_config",
        lambda: _mock_game_config([LevelConfig(level=110, allow_reset=True)]))


_RESET_OCR = {
    "auto_add": "一键添加", "auto_add_2": "", "tune_btn": "调律",
    "tune_affix": "最大外功攻击 100", "tune_tip": "",
    "reset_tune": "重置调律(3)",
    "reset_check": "当前装备剩余可重置次数：3",
    "reset_info": "持有 100",
}
_REPRO_EQUIPMENT = ("首词条合格剑", _equip(2, quality="gold", cap_pct=50),
                    WEAPON_DETAIL)


def test_smart_reset_precheck_prevents_wasted_reset(monkeypatch):
    """重置前判定无法提升时，不能先花掉两颗传律石再发现没有收益。

    基础规则命中重置后，智能调律原来只在重置之后判定；判定为不可提升时
    这次重置已经提交。预检必须先用首词条画像给出结论，让重置根本不发生。
    """
    _patch_worthy_equipment(monkeypatch)
    base = _smart_tune_base("reset", "tune_full_recycle")
    wf = _wf_with(base)
    wf.run_ctx.smart_tuning_enabled = True
    evaluator = ScriptedSmartEvaluator(
        base.smart_tuning, [SmartTuningStatus.NO_IMPROVEMENT])
    wf._smart_evaluator = evaluator
    wf._smart_config = base.smart_tuning
    wf._ocr_map[TUNE_SCENE] = dict(_RESET_OCR)

    wf._process_equipment(*_REPRO_EQUIPMENT)

    report = wf.output["tuning_reports"][0]
    assert evaluator.calls == [1], "预检应只评估首词条画像一次"
    assert report["resets"] == 0, "判定不可提升时不应提交重置"
    assert (TUNE_SCENE, "reset_tune") not in wf.clicks
    assert (TUNE_SCENE, "reset_confirm") not in wf.clicks
    assert report["smart_tuning_decisions"][0]["checkpoint"] == (
        "首次调律处理/重置前")


def test_tune_locked_equipment_closes_recycle_menu_without_recycling(
        monkeypatch):
    """关闭锁定保护后，首次调律处理拟回收也不触碰已锁定装备。"""
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential",
                        lambda *a, **k: dict(_WORTHY))
    base = _behavior_base(tune=TuneBehavior(
        rules=[BehaviorRule(action="recycle")]))
    wf = _wf_with(base)
    wf.run_ctx.skip_locked_equipment = False
    wf._ocr_map[TUNE_SCENE] = {
        "auto_add": "一键添加", "auto_add_2": "", "tune_btn": "调律",
        "tune_affix": "最大外功攻击 100", "tune_tip": "",
    }
    equip = _equip(2, quality="gold", cap_pct=50, name="已锁定剑")
    equip["lock_status"] = "locked"

    fp = wf._process_equipment("已锁定剑", equip, WEAPON_DETAIL)

    assert fp
    assert wf.run_state.is_locked(fp)
    assert not wf.clicks
    assert (CONTROL_SCENE, "confirm") not in wf.clicks
    assert not wf.output.get("recycled_items")
    assert not wf.output.get("tuning_reports")


def test_tune_reset_restores_and_retunes(monkeypatch, patch_collect_affix):
    """首次调律处理重置后，从首词条继续调满并形成最终评级。"""
    calls = {"n": 0}

    def judge(*a, **k):
        calls["n"] += 1
        return dict(_JUNK) if calls["n"] == 2 else dict(_WORTHY)
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential", judge)
    monkeypatch.setattr(tuning_judge, "judge_equipment_potential", judge)
    base = _behavior_base(
        tune=TuneBehavior(
            rules=[BehaviorRule(ratings=["junk"], action="reset")],
            max_resets=3))
    monkeypatch.setattr(auto_tuning, "get_game_config",
                        lambda: _mock_game_config([LevelConfig(level=110, allow_reset=True)]))
    wf = _wf_with(base)
    wf._ocr_map[TUNE_SCENE] = {"auto_add": "一键添加", "auto_add_2": "", "tune_btn": "调律",
                               "tune_affix": "最大外功攻击 100",
                               "tune_tip": "", "reset_tune": "重置调律(3)",
                               "reset_check": "当前装备剩余可重置次数：3",
                               "reset_info": "持有 100",
                               "reset_chuanlv_info": "持有 100",
                               "reset_zhuanlv_info": "持有 1"}
    import numpy as np
    monkeypatch.setattr(
        wf, "capture_region",
        lambda _scene, key: np.full((20, 20, 3), 235, dtype=np.uint8)
        if key == "reset_chuanlv_check"
        else np.full((20, 20, 3), 30, dtype=np.uint8),
    )
    fp = wf._process_equipment("可救剑", _equip(2, quality="gold",
                                             cap_pct=50), WEAPON_DETAIL)

    assert fp
    reports = wf.output["tuning_reports"]
    assert reports[0]["status"] == "tuned"
    assert reports[0]["resets"] == 1
    assert reports[0]["rounds"] == 4              # 重置不是调律轮次，1→5 共 4 轮
    assert reports[0]["final_affix_count"] == 5   # 重置后继续调到满
    assert "结束并保留装备" in reports[0]["stop_reason"]
    assert (EQUIP_DETAIL, "lock") not in wf.clicks
    assert (TUNE_SCENE, "reset_tune") in wf.clicks
    assert (TUNE_SCENE, "reset_confirm") in wf.clicks
    assert (CONTROL_SCENE, "confirm") in wf.clicks
    assert (TUNE_SCENE, "close_btn") in wf.clicks  # 关闭重置结果弹窗
    assert "recycled_items" not in wf.output


def test_tune_reset_disabled_skips_without_recycling(monkeypatch):
    """重置关闭或两种重置石都未勾选时，命中重置规则只跳过，不触发回收。"""
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential",
                        lambda *a, **k: dict(_JUNK))
    monkeypatch.setattr(tuning_judge, "judge_equipment_potential",
                        lambda *a, **k: dict(_JUNK))
    base = _behavior_base(
        tune=TuneBehavior(
            rules=[BehaviorRule(ratings=["junk"], action="reset")],
            max_resets=3,
            reset_exhausted_action="recycle",
            reset_enabled=False,
        ))
    monkeypatch.setattr(auto_tuning, "get_game_config",
                        lambda: _mock_game_config([LevelConfig(level=120, allow_reset=True)]))
    wf = _wf_with(base)
    wf._process_equipment("保底剑", _equip(2, quality="gold", cap_pct=50),
                          WEAPON_DETAIL)

    assert (TUNE_SCENE, "reset_tune") not in wf.clicks
    assert "recycled_items" not in wf.output


def test_tune_reset_exhausted_recycles(monkeypatch):
    """命中重置但次数用尽 + 转处置配回收 → back 后回收装备"""
    calls = {"n": 0}

    def judge(*a, **k):
        calls["n"] += 1
        return dict(_WORTHY) if calls["n"] == 1 else dict(_JUNK)
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential", judge)
    monkeypatch.setattr(tuning_judge, "judge_equipment_potential", judge)
    base = _behavior_base(
        tune=TuneBehavior(
            rules=[BehaviorRule(ratings=["junk"], action="reset")],
            reset_exhausted_action="recycle"))
    monkeypatch.setattr(auto_tuning, "get_game_config",
                        lambda: _mock_game_config([LevelConfig(level=110, allow_reset=True)]))
    wf = _wf_with(base)
    wf._ocr_map[TUNE_SCENE] = {"auto_add": "一键添加", "auto_add_2": "", "tune_btn": "调律",
                               "tune_affix": "最大外功攻击 100",
                               "tune_tip": "", "reset_tune": "重置调律(0)"}
    fp = wf._process_equipment("用尽剑", _equip(2, quality="gold",
                                             cap_pct=50), WEAPON_DETAIL)

    assert fp == ""
    reports = wf.output["tuning_reports"]
    assert reports[0]["recycled"] is True
    assert "重置次数已用尽转回收" in reports[0]["recycle_reason"]
    items = wf.output["recycled_items"]
    assert len(items) == 1 and items[0]["stage"] == "tune"
    assert (TUNE_SCENE, "reset_confirm") not in wf.clicks


def test_locked_equipment_is_protected_before_rating(monkeypatch):
    """用户启用锁定保护时，不做潜力评级，也不触碰详情操作入口。"""
    judge = MagicMock(side_effect=AssertionError("不应执行潜力评级"))
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential", judge)
    wf = FakeWF()
    equip = _equip(2, name="保护剑")
    equip["lock_status"] = "locked"

    fp, outcome = wf._process_equipment_once("保护剑", equip, WEAPON_DETAIL)

    assert fp and outcome is None
    judge.assert_not_called()
    assert not wf.clicks


@pytest.mark.parametrize("kind,state,expected_status", [
    ("transmute", "cooling", "transmute_protected"),
    ("transmute", "completed", "transmute_protected"),
    ("unknown", "completed", "cooldown_unknown"),
    ("reset", "cooling", "reset_cooling"),
])
def test_cooldown_protection_precedes_rating(
        monkeypatch, kind, state, expected_status):
    judge = MagicMock(side_effect=AssertionError("不应执行潜力评级"))
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential", judge)
    wf = FakeWF()
    events: list[tuple[str, tuple]] = []
    wf._history_session = MagicMock()
    wf._history_session.consume.side_effect = (
        lambda event, *args: events.append((event, args)))
    equip = _equip(2, name="冷却剑")
    equip["cooldown_kind"] = kind
    equip["cooldown_state"] = state

    fp, outcome = wf._process_equipment_once("冷却剑", equip, WEAPON_DETAIL)

    assert fp and outcome is None
    judge.assert_not_called()
    finished = [args[0] for event, args in events
                if event == "equipment_finished"]
    assert finished[-1]["status"] == expected_status
    assert not wf.clicks


def test_reset_remaining_parses():
    """括号/斜杠样式均可解；明确的 0 与"没读出数字"必须分开。"""
    wf = FakeWF()
    wf._ocr_map[TUNE_SCENE] = {"reset_tune": "重置调律(3)"}
    assert wf.resetter.reset_remaining() == 3
    wf._ocr_map[TUNE_SCENE] = {"reset_tune": "重置调律 2/3"}
    assert wf.resetter.reset_remaining() == 2
    # 明确读到 0 = 无疑义的次数用尽，可以转处置。
    wf._ocr_map[TUNE_SCENE] = {"reset_tune": "重置调律(0)"}
    assert wf.resetter.reset_remaining() == 0
    # 没读出数字 = 识别异常，绝不能当成 0。
    wf._ocr_map[TUNE_SCENE] = {"reset_tune": "重置调律"}
    assert wf.resetter.reset_remaining() is None
    wf._ocr_map[TUNE_SCENE] = {"reset_tune": ""}
    assert wf.resetter.reset_remaining() is None


class ScrollFakeWF(FakeWF):
    """专供旧方案 _scroll_and_verify_step 的替身：桩掉拖拽/对齐/读行原语"""

    def __init__(self):
        super().__init__()
        self.row_fps: dict[int, str] = {}   # 窗口行号 -> 指纹
        self._n_rows = 3
        self.drags = 0

    def drag_grid(self, *a, **k):
        self.drags += 1

    def align_panel(self, *a, **k):
        class _A:
            pass
        obj = _A()
        obj.n_rows = self._n_rows
        return obj

    def _read_row(self, detail_scene, row, col=1):
        return ("name", self.row_fps.get(row, ""), {})


def test_scroll_tolerates_fp_drift_when_second_row_confirms():
    """首行指纹漂移但第二行==fps[+1] → 视为正常步进并更新指纹"""
    wf = ScrollFakeWF()
    fps = ["A", "B", "C"]
    wf.row_fps = {1: "X", 2: "C"}   # 首行漂移为 X，第二行 == fps[2]
    state, rows = PositionalTraversal()._scroll_and_verify_step(
        wf, WEAPON_DETAIL, fps, first_real_row=1, panel_rows=3)
    assert state == ScrollState.PROCESS
    assert rows == 3
    assert fps[1] == "X"            # 漂移指纹已更新


def test_scroll_assumes_step_when_second_row_mismatch():
    """首行未知且第二行也对不上 → 按步进假定：刷新指纹并 PROCESS"""
    wf = ScrollFakeWF()
    fps = ["A", "B", "C"]
    wf.row_fps = {1: "X", 2: "Z"}   # 第二行也对不上
    t = PositionalTraversal()
    state, rows = t._scroll_and_verify_step(
        wf, WEAPON_DETAIL, fps, first_real_row=1, panel_rows=3)
    assert state == ScrollState.PROCESS
    assert fps[1] == "X"            # 假定步进，该位置指纹已刷新
    assert t._assume_streak == 1


def test_scroll_frontier_unknown_fp_assumes_step():
    """前沿处（first_real_row==len(fps)-1）读到未知指纹且第二行为空
    → 无候选可反查，按步进假定而非抛异常（原线上崩溃场景）"""
    wf = ScrollFakeWF()
    fps = ["A", "B"]
    wf.row_fps = {1: "X"}           # 首行未知，第二行读空
    t = PositionalTraversal()
    state, rows = t._scroll_and_verify_step(
        wf, WEAPON_DETAIL, fps, first_real_row=1, panel_rows=3)
    assert state == ScrollState.PROCESS
    assert fps[1] == "X"
    assert t._assume_streak == 1


def test_scroll_drift_short_confirmed_by_second_row_bottoms():
    """首行漂移但第二行证明未步进 → 刷新指纹并入滚少了流程，
    补滚后指纹命中满窗到底（复现硬到底+首行漂移的线上现场）"""
    wf = ScrollFakeWF()
    fps = ["A", "B", "C"]
    wf.row_fps = {1: "X", 2: "B"}   # 第二行 == fps[1] → 滚动没动
    t = PositionalTraversal()
    state, rows = t._scroll_and_verify_step(
        wf, WEAPON_DETAIL, fps, first_real_row=1, panel_rows=3)
    assert state == ScrollState.BOTTOM
    assert fps[0] == "X"            # 原首行漂移指纹已刷新
    assert wf.drags == 2            # 大步进 + 1 次补滚，第 2 次即确认到底
    assert t._assume_streak == 0    # 反查命中，不计入假定


def test_scroll_two_consecutive_assumes_bottom():
    """连续两轮未知指纹 → 第二次不再假定，按到底收束防死循环"""
    wf = ScrollFakeWF()
    fps = ["A", "B", "C"]
    wf.row_fps = {1: "X", 2: "Z"}
    t = PositionalTraversal()
    state1, _ = t._scroll_and_verify_step(
        wf, WEAPON_DETAIL, fps, first_real_row=1, panel_rows=3)
    assert state1 == ScrollState.PROCESS    # 第一次：假定步进
    wf.row_fps = {1: "Y", 2: "Z"}           # 下一轮仍读到未知指纹
    state2, _ = t._scroll_and_verify_step(
        wf, WEAPON_DETAIL, fps, first_real_row=2, panel_rows=3)
    assert state2 == ScrollState.BOTTOM     # 第二次：收束
    assert t._assume_streak == 2


def test_scroll_assume_streak_resets_on_match():
    """假定后下一轮指纹真实命中 → 连续假定计数清零"""
    wf = ScrollFakeWF()
    t = PositionalTraversal()
    t._assume_streak = 1
    fps = ["A", "B", "C"]
    wf.row_fps = {1: "B"}           # 正常步进
    state, _ = t._scroll_and_verify_step(
        wf, WEAPON_DETAIL, fps, first_real_row=1, panel_rows=3)
    assert state == ScrollState.PROCESS
    assert t._assume_streak == 0


def test_scroll_first_real_row_beyond_fps_bottoms():
    """假定步进越过全部已知行且无新行 → 无候选可比，直接到底不再拖拽"""
    wf = ScrollFakeWF()
    state, rows = PositionalTraversal()._scroll_and_verify_step(
        wf, WEAPON_DETAIL, ["A", "B"], first_real_row=2, panel_rows=3)
    assert state == ScrollState.BOTTOM
    assert wf.drags == 0


def test_scroll_short_full_window_bottom_after_two():
    """滚少了且补滚后窗口仍满行（拖拽无效果）→ 第 2 次即确认到底"""
    wf = ScrollFakeWF()
    fps = ["A", "B", "C"]
    wf.row_fps = {1: "A"}           # 首行始终 == fps[0]，滚不动
    state, rows = PositionalTraversal()._scroll_and_verify_step(
        wf, WEAPON_DETAIL, fps, first_real_row=1, panel_rows=3)
    assert state == ScrollState.BOTTOM
    assert wf.drags == 2            # 大步进 + 1 次补滚，第 2 次判定即结束


def test_scroll_short_partial_window_needs_three():
    """滚少了但窗口非满行（真滚少）→ 补滚到第 3 次仍滚少才按到底收束"""
    wf = ScrollFakeWF()
    wf._n_rows = 2                  # align 只检测到 2/3 行
    fps = ["A", "B", "C"]
    wf.row_fps = {1: "A"}
    state, rows = PositionalTraversal()._scroll_and_verify_step(
        wf, WEAPON_DETAIL, fps, first_real_row=1, panel_rows=3)
    assert state == ScrollState.BOTTOM
    assert wf.drags == 3            # 大步进 + 2 次补滚


class TestTuningDocIntegration:
    """调律说明文档端到端：假流程注入 ctx.doc_dir 后跑通并检查叙事内容"""

    def test_doc_written_only_for_tuned(
            self, monkeypatch, patch_collect_affix, tmp_path):
        """好剑调律到满写入文档；垃圾剑被跳过完全不出现在文档中"""
        monkeypatch.setattr(
            auto_tuning, "judge_equipment_potential",
            lambda equip_data, *a, **k: dict(
                _WORTHY if equip_data.name == "好剑" else _JUNK))
        wf = FakeWF()
        wf._engine.run_username = "小明"
        wf.ctx.doc_dir = tmp_path
        wf._ocr_map[TUNE_SCENE] = {
            "auto_add": "一键添加", "auto_add_2": "", "tune_btn": "调律",
            "tune_affix": "最大外功攻击 100", "tune_tip": ""}

        wf._open_doc(["main_weapon"])
        wf._process_equipment(
            "好剑", _equip(2, quality="gold", cap_pct=50, name="好剑"),
            WEAPON_DETAIL)
        wf._process_equipment("垃圾剑", _equip(2, name="垃圾剑"),
                              WEAPON_DETAIL)
        wf._close_doc()

        docs = list(tmp_path.rglob("调律说明_小明_*.md"))
        assert len(docs) == 1
        text = docs[0].read_text(encoding="utf-8")
        # 文档头
        assert "- 操作用户：小明" in text
        assert "- 调律部位：主武器" in text
        # 装备节：只写命中的规则与轮次叙事
        assert "## 1. 好剑 · 剑（110级 金色）" in text
        assert "- 血河：顶级（词条匹配）" in text
        assert "狗粮策略：" in text
        assert "第 1 轮：一键添加律准石 → 新词条「测试词条3 3」" in text
        assert "  → 无行为规则命中 → 继续调律" in text
        assert "  → 词条已满，无行为规则命中 → 结束并保留装备" in text
        assert ("本件小结：共 3 轮，词条 5/5，结束原因："
                "词条已满，无行为规则命中 → 结束并保留装备") in text
        # 运行小结
        assert "## 运行结束" in text
        assert "（正常完成）" in text
        assert "- 实际调律 1 件，共 3 轮" in text
        # 成品清单：好剑终局顶级 → 入选，含首词条与其余词条
        assert "### 成品清单（一般及以上）" in text
        assert "1. 好剑 · 剑（110级 金色）— 血河：顶级" in text
        assert "   - 首词条：最大外功攻击 100（50%）" in text
        assert "   - 其余词条：劲 10" in text
        # 被判定不值得的装备完全不写
        assert "垃圾剑" not in text

    def test_summary_items_filter(self):
        """_summary_items：按适用规则最高评级筛一般及以上；
        跳过/不适用规则不参与；垃圾/无适用规则排除"""
        def _report(name, judgement):
            return {"name": name, "type": "剑", "level": 110,
                    "quality": "gold", "final_judgement": judgement,
                    "final_affixes": [
                        {"name": f"词条{i}", "value": 10}
                        for i in range(1, 6)
                    ]}

        def _j(rating, skipped=False, na=False):
            return {"name": "血河", "rating": rating,
                    "skipped": skipped, "not_applicable": na,
                    "reasons": []}

        tuned = [
            _report("顶级剑", {"s": _j("顶级")}),
            _report("一般剑", {"s": _j("一般")}),
            _report("垃圾剑", {"s": _j("垃圾")}),
            _report("跳过剑", {"s": _j("顶级", skipped=True)}),
            _report("不适用剑", {"s": _j("顶级", na=True)}),
            _report("双规则剑", {"a": _j("垃圾"),
                     "b": {"name": "会意", "rating": "优秀",
                           "skipped": False, "not_applicable": False,
                           "reasons": []}}),
            {**_report("未满剑", {"s": _j("优秀")}),
             "final_affixes": [{"name": "劲", "value": 10}]},
        ]
        items = TuningRecorder.summary_items(tuned)
        assert [i["name"] for i in items] == ["顶级剑", "一般剑", "双规则剑"]
        assert items[0]["rating_text"] == "血河：顶级"
        # 双规则：最高档优秀入选，rating_text 罗列全部适用规则
        assert items[2]["rating_text"] == "血河：垃圾；会意：优秀"


    def test_interrupted_current_report_is_finalized(self, tmp_path):
        """F10 时当前装备的部分报告必须先写入 Markdown 再关闭。"""
        wf = FakeWF()
        wf._engine.run_username = "小明"
        wf.ctx.doc_dir = tmp_path
        wf._open_doc(["main_weapon"])
        equip = _equip(2, name="中断剑")
        wf.recorder.start_report("中断剑", equip, 2)
        wf.recorder.doc_start_equipment(equip)
        wf.recorder.report_set("rounds", 1)
        wf.recorder.report_set("final_affix_count", 3)
        wf.recorder.report_set("latest_affixes", [
            equip["affix_1"], equip["affix_2"],
            {"name": "敏", "value": 10},
        ])

        assert wf.recorder.finalize_interrupted_current()
        wf._stopped = True
        wf._close_doc()

        report = wf.recorder.collect_reports()[-1]
        assert report["status"] == "interrupted"
        assert report["rounds"] == 1
        assert report["stop_reason"] == "用户中断"
        text = next(tmp_path.rglob("调律说明_小明_*.md")).read_text(encoding="utf-8")
        assert "用户中断，保存当前装备的部分调律结果" in text
        assert "本件小结：共 1 轮，词条 3/5" in text
        assert "## 运行结束" in text

    def test_open_doc_failure_degrades(self, monkeypatch):
        """文档创建失败（OSError）→ 只警告，_doc 置 None，流程不中断"""
        def boom(*a, **k):
            raise OSError("disk full")
        monkeypatch.setattr(auto_tuning, "TuningDocWriter", boom)
        wf = FakeWF()
        wf._open_doc(["main_weapon"])
        assert wf.recorder.doc is None
        wf._close_doc()   # 幂等，不抛


class TestResolveSelectedSlots:
    """调律部位解析：ctx 未注入时读取用户级启动配置。

    设备端经 task_runner 启动 auto_tuning 时 run_ctx 为默认实例
    （selected_slots=None）；部位从绑定用户的配置读取。
    """

    @pytest.fixture
    def session(self, tmp_path, monkeypatch):
        import lvjiang.constants as constants_mod
        import lvjiang.core.config.session as store_mod
        path = tmp_path / "session.json"
        monkeypatch.setattr(constants_mod, "SESSION_PATH", path)
        store_mod.reset_session_store()
        return store_mod.get_session_store()

    def _device_wf(self):
        wf = FakeWF()
        wf.run_ctx = TuningRunContext()  # selected_slots=None，模拟设备端未注入
        return wf

    def test_device_reads_user_config_snapshot(self, session):
        wf = self._device_wf()
        wf.engine.workflow_config_snapshot = {
            "selected_slots": ["ring", "head"]}
        assert wf._resolve_selected_slots() == ["ring", "head"]


    def test_injected_ctx_ignores_saved_config(self, session):
        session.set_node("wf_configs", {"auto_tuning": {"selected_slots": ["ring"]}})
        wf = self._device_wf()
        wf.run_ctx = TuningRunContext(selected_slots=["main_weapon"])  # UI 已注入
        assert wf._resolve_selected_slots() == ["main_weapon"]


    def test_legacy_session_config_is_ignored(self, session):
        session.set_node("wf_configs", {
            "auto_tuning": {"selected_slots": ["ring"]}})
        from lvjiang.apps.yysls.core.config.tune_slots import DEFAULT_SLOTS

        assert self._device_wf()._resolve_selected_slots() == list(DEFAULT_SLOTS)


# ─── 滚动定位 / 指定调律 / 初始跳过 ─────────────────────


# ─── 基础规则组回退链 ──────────────────────────────


# ─── 武器分组：槽位类型未知时的退化语义 ────────────────────

class TestGroupedTypeUnknownDegrades:
    """槽位已装备装备解析失败时，不得谎称「不同类型」。

    这份数据唯一的用途就是武器分组判定。拿不到类型却按「不同类型」处理，
    会把一次 OCR 抖动误判成「该类型组已到底」，静默砍掉整个部位后面所有
    装备——而日志还写着「不同类型」，排障时指向完全错误的方向。
    约定：类型未知 → 退化为按部位终止语义，并在读取处记 error。
    """

    def test_matches_returns_none_when_slot_unread(self):
        wf = FakeWF()
        wf._equipped_items = {}
        assert wf._grouped_type_matches("main_weapon", "剑") is None

    def test_matches_returns_none_when_slot_parse_failed(self):
        wf = FakeWF()
        wf._equipped_items = {"main_weapon": None}
        assert wf._grouped_type_matches("main_weapon", "剑") is None


    def test_matches_discriminates_same_and_different(self):
        wf = FakeWF()
        wf._equipped_items = {"main_weapon": {"type": "剑"}}
        assert wf._grouped_type_matches("main_weapon", "剑") is True
        assert wf._grouped_type_matches("main_weapon", "枪") is False

    def test_same_type_wuku_does_not_end_the_slot(self):
        wf = FakeWF()
        wf._current_slot = "main_weapon"
        wf._equipped_items = {"main_weapon": {"type": "剑"}}
        equip = _equip(2, name="武库剑")
        equip["is_wuku"] = True
        equip["type"] = "剑"

        wf._process_equipment_once("武库剑", equip, ARMOR_DETAIL)

        assert not wf.slot_level_exhausted, "同类型武库不应结束武器部位"

    def test_unknown_type_wuku_degrades_to_slot_bottom(self):
        """类型未知 → 保守终止（与非分组部位一致），但绝不进入处理。"""
        wf = FakeWF()
        wf._current_slot = "main_weapon"
        wf._equipped_items = {"main_weapon": None}
        equip = _equip(2, name="武库剑")
        equip["is_wuku"] = True
        equip["type"] = "剑"

        fp, outcome = wf._process_equipment_once("武库剑", equip, ARMOR_DETAIL)

        assert wf.slot_level_exhausted
        assert outcome is None
        assert not wf.output.get("tuning_reports")
        assert not wf.full_calls


class TestWukuPanelEvents:
    """武库装备必须在面板上有明确提示，不能让扫描毫无征兆地停下。"""

    @staticmethod
    def _attach_hub(wf) -> list[dict]:
        """挂一个假 progress hub —— 真实信号经显式 progress_sink 发出。"""
        from types import SimpleNamespace

        seen: list[dict] = []
        wf.progress_sink = SimpleNamespace(
            equipment_finished=SimpleNamespace(emit=seen.append))
        return seen

    @staticmethod
    def _statuses(seen) -> list[str]:
        return [info.get("status") for info in seen]

    def test_non_weapon_reports_slot_boundary(self):
        wf = FakeWF()
        wf._current_slot = "head"
        seen = self._attach_hub(wf)
        wf._mark_non_weapon_wuku_bottom(True, "武库冠")
        assert self._statuses(seen) == ["wuku_bottom"]


    def test_same_weapon_group_reports_skip(self):
        wf = FakeWF()
        wf._current_slot = "main_weapon"
        wf._equipped_items = {"main_weapon": {"type": "剑"}}
        equip = _equip(2, name="武库剑")
        equip["is_wuku"] = True
        equip["type"] = "剑"
        seen = self._attach_hub(wf)
        wf._process_equipment_once("武库剑", equip, ARMOR_DETAIL)
        assert self._statuses(seen) == ["wuku_skip"]
        assert not wf.slot_level_exhausted

    def test_different_weapon_group_reports_boundary(self):
        wf = FakeWF()
        wf._current_slot = "main_weapon"
        wf._equipped_items = {"main_weapon": {"type": "剑"}}
        equip = _equip(2, name="武库枪")
        equip["is_wuku"] = True
        equip["type"] = "枪"
        seen = self._attach_hub(wf)
        wf._process_equipment_once("武库枪", equip, ARMOR_DETAIL)
        assert self._statuses(seen) == ["wuku_bottom"]
        assert wf.slot_level_exhausted


def test_user_end_during_reset_keeps_unknown_page_untouched(monkeypatch):
    """重置询问拒绝已设置结束标记，装备收尾不能继续点击未知弹层。"""
    monkeypatch.setattr(auto_tuning, "judge_equipment_potential",
                        lambda *a, **k: dict(_WORTHY))
    monkeypatch.setattr(tuning_judge, "judge_equipment_potential",
                        lambda *a, **k: dict(_WORTHY))
    wf = _wf_with(_behavior_base())

    def end_reset(*args, **kwargs):
        wf.run_state.end_requested = True
        wf.output["stop_reason"] = "用户选择结束本次调律"
        return "skip", "用户选择结束本次调律", 0, 2

    monkeypatch.setattr(wf, "_execute_tuning_processing", end_reset)
    monkeypatch.setattr(wf.navigator, "leave_tune", MagicMock())
    wf._process_equipment("待确认装备", _equip(2, quality="gold", cap_pct=50), WEAPON_DETAIL)
    assert wf.is_stopped is True
    wf.navigator.leave_tune.assert_not_called()
    assert not wf.output.get("recycled_items")


def test_full_recycle_batch_obeys_each_slot_stone_safety_line(monkeypatch):
    """批量添加前逐槽预计消耗；不会跨过原逐轮库存门槛。"""
    from lvjiang.apps.yysls_tuning.workflows.implementations.tuning.stone_stock import (
        CachedStoneStock,
    )

    wf = FakeWF()
    wf.run_ctx.use_stone_cache = True
    stock = wf.stone_stock
    assert isinstance(stock, CachedStoneStock)
    stock.set_manual(600)
    monkeypatch.setattr(stock, "required_tune_units", lambda _equip, _target: 100)
    equip = EquipmentData.from_dict(_equip(2))
    settings = MaterialSettings(stone_check_enabled=True, stone_min_count=50)
    # 添加第三条前剩 60、第四条前剩 50，可以添加；第五条前剩 40，不再添加。
    assert wf.executor._batch_fill_count(equip, settings, 3) == 2
    assert stock.stock_units == 600  # 添加准备不提前记实际消耗。
    monkeypatch.setattr(stock, "required_tune_units", lambda _equip, _target: None)
    assert wf.executor._batch_fill_count(equip, settings, 3) == 1
