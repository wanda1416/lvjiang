"""工作流文件头元数据解析测试。"""

import pytest

from lvjiang.runtime.task_params import parameters_for_env
from lvjiang.workflows.metadata import (
    METADATA_WARNING,
    WorkflowMetadataError,
    build_flow_config,
    metadata_for_script_config,
    parse_metadata,
    parse_metadata_file,
)

SAMPLE = """\
#% name: 单件装备调律
#% note: |-
#%   请先打开装备页面。
#%   确认无弹窗后执行。
#% runnable: true
#% batchable: true
#% batch_check: check_batch
#% parameters:
#%   - name: target_material
#%     label: 目标材料
#%     type: select
#%     default: 紫色狗粮
#%     options:
#%       - { value: "", label: 不添加 }
#%       - { value: 紫色狗粮, label: 紫色狗粮 }
#%   - name: bag_row
#%     label: 背包行号
#%     type: select
#%     default: "1"
#%     options: ["1", "2", "3"]

# 这是普通注释，不应被采集
click [scene].[area]
wait @step_interval
"""


@pytest.mark.parametrize("script_id", ["2fast", "_internal", "bad-id", "好友-送礼"])
def test_script_id_still_rejects_non_identifier_shapes(script_id):
    with pytest.raises(WorkflowMetadataError, match="Unicode 字母"):
        parse_metadata(f"#% id: {script_id}\n")


@pytest.mark.parametrize("value", ["", "2bad", "bad-name", []])
def test_batch_check_must_be_a_subcall_name(value):
    with pytest.raises(WorkflowMetadataError, match="batch_check"):
        parse_metadata(f"#% batch_check: {value!r}\n")


def test_batch_unit_profile_keys_keeps_declared_order_and_dedupes():
    """任务声明的选人键候选决定批量页下拉框的顺序，默认取第一个。

    顺序被改掉，默认值就换成另一个键，选谁去跑也跟着变，所以这里锁住顺序。
    """
    m = parse_metadata(
        "#% batch_unit_profile_keys: [zhige_of_week, huaruizhi_of_week, "
        "zhige_of_week]\n")
    assert m["batch_unit_profile_keys"] == ["zhige_of_week", "huaruizhi_of_week"]


@pytest.mark.parametrize(
    "value", ["zhige_of_week", "[zhige_of_week, '']", "[1]"])
def test_batch_unit_profile_keys_must_be_a_non_empty_string_list(value):
    with pytest.raises(WorkflowMetadataError, match="batch_unit_profile_keys"):
        parse_metadata(f"#% batch_unit_profile_keys: {value}\n")


def test_parse_options_value_label_pairs():
    m = parse_metadata(SAMPLE)
    p0 = m["parameters"][0]
    assert p0["name"] == "target_material"
    assert p0["default"] == "紫色狗粮"
    assert p0["options"][0] == {"value": "", "label": "不添加"}
    assert p0["options"][1] == {"value": "紫色狗粮", "label": "紫色狗粮"}
    # 简单字符串列表 options 也支持
    assert m["parameters"][1]["options"] == ["1", "2", "3"]


def test_group_is_optional_string_and_external_load_preserves_it(tmp_path):
    assert "group" not in parse_metadata("#% name: 示例\n")
    with pytest.raises(WorkflowMetadataError, match="group"):
        parse_metadata("#% group: [周常]\n")
    wf = tmp_path / "grouped.wf"
    wf.write_text('#% group: " 周常 "\nlog "运行"\n', encoding="utf-8")
    assert build_flow_config(wf)["group"] == "周常"


def test_parameter_env_is_validated_and_filters_only_declared_parameters():
    text = """\
#% parameters:
#%   - {name: common, type: text}
#%   - {name: desktop_key, type: text, env: [desktop]}
#%   - {name: android_area, type: text, env: [android]}
"""
    definitions = parse_metadata(text)["parameters"]

    assert definitions[1]["env"] == ["desktop"]
    assert [item["name"] for item in parameters_for_env(
        definitions, "desktop")] == ["common", "desktop_key"]
    assert [item["name"] for item in parameters_for_env(
        definitions, "android")] == ["common", "android_area"]


def test_parameter_env_must_be_a_string_list():
    text = "#% parameters:\n#%   - {name: key, type: text, env: desktop}\n"
    with pytest.raises(WorkflowMetadataError, match="parameters\\[0\\]\\.env"):
        parse_metadata(text)


@pytest.mark.parametrize("text, path", [
    ("#% env: [andriod]\n", "env"),
    ("#% parameters:\n#%   - {name: key, type: text, env: [pc]}\n",
     "parameters\\[0\\]\\.env"),
])
def test_env_must_use_environments_declared_in_app_config(text, path, monkeypatch):
    monkeypatch.setattr(
        "lvjiang.workflows.metadata.known_envs", lambda: ["android", "desktop"])
    with pytest.raises(WorkflowMetadataError, match=f"{path}.*未知环境.*android, desktop"):
        parse_metadata(text)


def test_env_accepts_custom_environment_from_app_config(monkeypatch):
    """环境列表来自系统参数 app.yaml 的 envs，不是代码常量。"""
    monkeypatch.setattr(
        "lvjiang.workflows.metadata.known_envs", lambda: ["android", "desktop", "ios"])

    assert parse_metadata("#% env: [ios]\n") == {"env": ["ios"]}


def test_env_skips_value_check_when_app_config_unavailable(monkeypatch):
    monkeypatch.setattr("lvjiang.workflows.metadata.known_envs", lambda: [])

    assert parse_metadata("#% env: [anything]\n") == {"env": ["anything"]}


def test_bom_prefixed_file_still_parses(tmp_path):
    """Windows 记事本默认带 BOM；BOM 文件不能因为首行不匹配 ``#%`` 而静默消失。"""
    path = tmp_path / "bom.wf"
    path.write_bytes("\ufeff#% name: x\n#% runnable: true\nwait 1\n".encode("utf-8"))

    assert parse_metadata_file(path) == {"name": "x", "runnable": True}


def test_first_non_metadata_line_ends_metadata():
    m = parse_metadata(SAMPLE)
    assert "这是普通注释" not in str(m)
    assert "[area]" not in str(m)

    text = '#% name: 前段\nlog "start"\n#% name: 后段\n'
    assert parse_metadata(text) == {"name": "前段"}


def test_metadata_must_start_on_first_line():
    text = "# 普通文件说明\n#% name: 不再解析\n"
    assert parse_metadata(text) == {}


def test_malformed_yaml_raises():
    text = "#% name: [unclosed\n#%   bad: : :\n"
    with pytest.raises(WorkflowMetadataError, match="YAML 解析失败"):
        parse_metadata(text)


def test_checkgroup_numeric_default_key_is_a_metadata_error():
    text = """\
#% parameters:
#%   - name: choices
#%     type: checkgroup
#%     options: [a]
#%     default:
#%       1: true
"""
    with pytest.raises(WorkflowMetadataError, match="选项键"):
        parse_metadata(text)


def test_invalid_utf8_file_is_isolated(tmp_path, monkeypatch):
    path = tmp_path / "broken.wf"
    path.write_bytes(b"\xff\xfe")
    errors = []
    monkeypatch.setattr("lvjiang.workflows.metadata.logger.error", errors.append)

    metadata, warning = metadata_for_script_config(path)

    assert metadata == {}
    assert warning == METADATA_WARNING
    assert any("UTF-8" in message for message in errors)


def test_known_parameter_missing_required_structure_raises():
    text = "#% parameters:\n#%   - name: x\n#%     type: select\n"
    with pytest.raises(WorkflowMetadataError, match="select 参数必须声明 options"):
        parse_metadata(text)


@pytest.mark.parametrize("value", ["true", "false"])
def test_text_parameter_accepts_multiline_boolean(value):
    param = parse_metadata(
        f"#% parameters:\n#%   - {{name: codes, type: text, multiline: {value}}}\n"
    )["parameters"][0]
    assert param["multiline"] is (value == "true")


@pytest.mark.parametrize("value", ['"true"', "1", "null"])
def test_text_parameter_rejects_invalid_multiline(value):
    with pytest.raises(WorkflowMetadataError, match="必须是布尔值"):
        parse_metadata(
            f"#% parameters:\n#%   - {{name: codes, type: text, multiline: {value}}}\n"
        )


@pytest.mark.parametrize("field", ["default", "placeholder"])
def test_text_parameter_rejects_non_string(field):
    """YAML 里漏引号会把 123 解析成整数，注入后拿到的不是字符串。

    等到运行期才发现，游戏已经被点到输入框那一步了，这里当场拦下。
    """
    text = f'#% parameters:\n#%   - {{name: code, type: text, {field}: 123}}\n'
    with pytest.raises(WorkflowMetadataError, match="必须是字符串"):
        parse_metadata(text)


def test_list_parameter_accepts_only_string_list_default_and_options():
    param = parse_metadata(
        "#% parameters:\n"
        "#%   - name: keys\n"
        "#%     type: list\n"
        "#%     default: [a, b]\n"
        "#%     options: [a, b, c]\n"
    )["parameters"][0]
    assert param["type"] == "list"
    assert param["default"] == ["a", "b"]

    with pytest.raises(WorkflowMetadataError, match="字符串列表"):
        parse_metadata(
            "#% parameters:\n#%   - {name: keys, type: list, default: a}\n")
    with pytest.raises(WorkflowMetadataError, match="options 中不存在"):
        parse_metadata(
            "#% parameters:\n"
            "#%   - {name: keys, type: list, default: [x], options: [a]}\n")


def test_build_flow_config_metadata_error_becomes_own_warning(tmp_path):
    """手动加载坏元数据仍得到可执行配置，不向调用方抛异常。"""
    wf = tmp_path / "bad.wf"
    wf.write_text("#% name: [unclosed\nlog \"still runnable\"\n", encoding="utf-8")

    cfg = build_flow_config(wf)

    assert cfg["name"] == "[外部] bad.wf"
    assert cfg["note"] == METADATA_WARNING
    assert cfg["parameters"] == []
