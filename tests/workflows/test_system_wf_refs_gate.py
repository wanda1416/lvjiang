"""系统布局 × 系统 .wf 的静态引用集成门禁

test_workflow_references.py 用最小假布局覆盖 collect_refs / check_refs 的单元行为，
但「布局漏绑某个 key」「改了区域 key 忘同步脚本」这类错只有拿真实布局比对真实
脚本才能发现 —— 过去要等上机执行到那一行才炸，而实机失败时游戏已经被点到别处
去了（曾因此误开用户的闹钟应用）。

固定只读 config/system 层：随 APK 分发到设备端的就是这一层，且不受本机
config/local 影子文件影响，CI 与开发机结论一致。
"""


import pytest

from lvjiang.core.config import load_user_config
from lvjiang.core.layout.key_validation import validate_layout_activation_keys
from lvjiang.core.paths import get_config_system_dir
from lvjiang.workflows.engine import WorkflowEngine


def _system_wf_files() -> list:
    """系统 .wf 清单，跳过 `_` 前缀的编辑器临时脚本与录制产物

    _editor_run.wf / _recorded.wf / _testwf/ 的内容随上一次编辑器操作变化，
    不是分发物，不作为门禁对象。
    """
    workflows_dir = get_config_system_dir() / "workflows"
    return sorted(
        p for p in workflows_dir.rglob("*.wf")
        if not p.name.startswith("_")
        and not any(part.startswith("_") for part in p.relative_to(
            workflows_dir).parts[:-1])
    )


def _system_layouts() -> list[str]:
    """拥有独立场景文件的系统布局 key。"""
    layouts_dir = get_config_system_dir() / "layouts"
    if not layouts_dir.is_dir():
        return []
    return sorted(
        p.name for p in layouts_dir.iterdir()
        if p.is_dir() and not p.name.startswith("_")
    )


_VALIDATOR_CACHE: dict[str, WorkflowEngine] = {}


def _layout_entries() -> dict:
    """布局清单（key → LayoutEntry），布局环境归属的唯一来源。"""
    from lvjiang.core.layout.config import load_layout_entries

    return load_layout_entries()


def _layout_env(layout_name: str, depth: int = 0) -> str:
    """布局对应的运行环境：取清单里的 ``env`` 字段，别名布局沿 ``extends`` 继承。

    不按名字猜（`desktop` → desktop、其余 → android）：名字与环境是两件事，
    改名、加别名或新增环境时靠猜会静默错配，门禁就在错的布局上校验而看不出来。
    """
    entry = _layout_entries().get(layout_name)
    if entry is None or depth > 8:
        return ""
    if entry.env:
        return entry.env
    if entry.extends:
        return _layout_env(entry.extends, depth + 1)
    return ""


def _declared_envs(wf_path) -> list[str]:
    """脚本 `#% env` 声明的运行环境；空列表表示不限制。"""
    from lvjiang.workflows.metadata import parse_metadata_file

    return list(parse_metadata_file(wf_path).get("env") or [])


def _validator(layout_name: str) -> WorkflowEngine:
    """装配「只校验」的引擎：后端全为 None，validate_only 不触碰它们

    delay_params 必须取真实配置 —— 命名等待校验比对的就是它，传空会把
    `wait @step_interval` 全判成未定义。
    同一布局的引擎实例缓存复用，避免每个参数化用例重复加载布局+配置。
    """
    if layout_name in _VALIDATOR_CACHE:
        return _VALIDATOR_CACHE[layout_name]
    from lvjiang.core.layout.manager import load_layout_by_key
    layout = load_layout_by_key(layout_name)
    assert layout is not None, f"布局加载失败: {layout_name}"
    user_config = load_user_config()
    engine = WorkflowEngine(
        capture=None, ocr=None, input_ctrl=None,
        layout=layout,
        input_sim=user_config.input_sim,
        delay_params=user_config.delay_params,
        run_env=_layout_env(layout_name),
        window_left=0, window_top=0,
    )
    _VALIDATOR_CACHE[layout_name] = engine
    return engine


def test_system_layouts_and_workflows_exist():
    """门禁自身的前提：清单非空，否则下面的参数化会静默零用例通过"""
    assert _system_layouts(), "config/system/layouts 下没有布局，门禁形同虚设"
    assert _system_wf_files(), "config/system/workflows 下没有 .wf"


def test_desktop_layout_has_required_activation_bindings():
    """统一 DSL 后，桌面布局必须把等价实体准确绑定到对应按键。"""
    layout = _validator("desktop")._layout
    expected = {
        ("general_control", "confirm"): "SPACE",
        ("general_control", "safe_cancel"): "ESC",
        ("general_control", "safe_ok"): "SPACE",
        ("general_combat", "weapon"): "NUMPAD8",
        ("general_combat", "assassinate"): "F",
        ("general_combat", "wuxueji"): "Q",
        ("general_combat", "teshuji"): "GRAVE",
        ("general_combat", "xieshi"): "E",
        ("general_combat", "xuli"): "R",
        ("general_combat", "shanbi"): "SHIFT",
        ("general_combat", "tiaoyue"): "SPACE",
        ("general_combat", "qishu_1"): "1",
        ("general_combat", "qishu_2"): "2",
        ("general_combat", "qishu_3"): "3",
        ("general_combat", "qishu_4"): "4",
        ("general_combat", "bow"): "NUMPAD2",
        ("equip_tune_detail", "reset_tune"): "R",
        ("equip_tune_detail", "reset_confirm"): "SPACE",
        ("general_action", "camera_shot"): "SPACE",
        ("general_action", "back"): "ESC",
        ("training_xinfa", "purchase"): "SPACE",
        ("training_xinfa", "confirm"): "SPACE",
        ("baiye_main", "goto_baiye"): "SPACE",
        ("game_main_page", "menu"): "ESC",
        ("bag_detail", "back"): "ESC",
        ("game_menu_page", "back"): "ESC",
    }
    for (scene_key, entity_key), activation_key in expected.items():
        entity = next(
            item
            for item in (
                layout.get_scene_regions(scene_key)
                + layout.get_scene_points(scene_key)
            )
            if item.key == entity_key
        )
        assert entity.activation_key == activation_key, (
            f"{scene_key}.{entity_key} 应绑定 {activation_key}，"
            f"实际为 {entity.activation_key!r}"
        )


def test_desktop_layout_has_no_activation_key_conflicts():
    """桌面布局同一场景视图内，一个按键只能表示一个动作。"""
    validate_layout_activation_keys(_validator("desktop")._layout)


@pytest.mark.parametrize(
    "wf_path", _system_wf_files(),
    ids=lambda p: p.relative_to(get_config_system_dir() / "workflows").as_posix())
def test_wf_refs_all_bound(wf_path):
    """每个系统 .wf 引用的场景/区域/坐标点/方向/面板都已在该布局绑定

    失败信息即 format_problems 的清单（含文件名:行号），直接照着补绑即可。

    只校验脚本自己声明支持的环境：`#% env: [android]` 的脚本不该因为桌面布局
    没标定对应场景而报错 —— 那不是漏绑，是这个平台还没支持。未声明 env 的
    脚本（子过程库、批量生命周期）不限制环境，仍然按全部布局校验。

    按 ``wf_path`` 参数化、把环境留在函数内循环，而不是把整张矩阵折进单个
    用例：每个脚本都要读盘并完整解析，折成单项会让 xdist 只能在一个 worker
    上串行跑完全部脚本，成为整条流水线的长尾（实测占 CI 墙钟六成）。
    """
    declared = _declared_envs(wf_path)
    for layout_name in _system_layouts():
        if declared and _layout_env(layout_name) not in declared:
            continue
        _validator(layout_name).validate_only(wf_path)


def test_declared_envs_are_real_platform_keys():
    """`#% env` 写错平台名会让脚本在所有布局上被静默跳过，门禁等于空转。

    所以声明值必须落在布局实际覆盖的环境集合内 —— `[Android]`、`[pc]`
    这类拼写在这里就会被挡下，而不是等到某天发现门禁从没校验过它。
    """
    known = {_layout_env(name) for name in _system_layouts()}
    assert known, "没有布局，无法判定合法环境名"
    for path in _system_wf_files():
        unknown = set(_declared_envs(path)) - known
        assert not unknown, (
            f"{path.relative_to(get_config_system_dir() / 'workflows')} "
            f"声明了未知运行环境: {sorted(unknown)}"
        )
