"""wf 顶层返回值统一协议契约测试：只认结构，不认任务。"""
import pytest

from lvjiang.workflows.result_protocol import (
    RESULT_FAILED,
    RESULT_SKIPPED,
    RESULT_SUCCESS,
    parse_workflow_return,
    return_failure_message,
)


@pytest.mark.parametrize("value, expected_status, expected_returned", [
    (None, RESULT_SUCCESS, False),
    (0, RESULT_SUCCESS, True),
    ({"status": "success"}, RESULT_SUCCESS, True),
    ({"status": "success", "message": "ok"}, RESULT_SUCCESS, True),
    ({"status": "skipped"}, RESULT_SKIPPED, True),
    ({"status": "skipped", "message": "已满"}, RESULT_SKIPPED, True),
])
def test_valid_non_failure_values(value, expected_status, expected_returned):
    parsed = parse_workflow_return(value)
    assert parsed.status == expected_status
    assert parsed.returned is expected_returned
    assert parsed.protocol_error is False
    assert return_failure_message(value) is None


def test_failed_status_dict_uses_its_message():
    parsed = parse_workflow_return({"status": RESULT_FAILED, "message": "任务自己的失败文案"})
    assert parsed.status == RESULT_FAILED
    assert parsed.protocol_error is False
    assert parsed.message == "任务自己的失败文案"
    assert return_failure_message(
        {"status": RESULT_FAILED, "message": "任务自己的失败文案"}) == "任务自己的失败文案"


@pytest.mark.parametrize("value", [{"status": "failed"}, {"status": "failed", "message": ""}])
def test_failed_status_without_message_gets_generic_text(value):
    assert return_failure_message(value) == "脚本返回失败"


def test_minus_one_is_failed_alias():
    parsed = parse_workflow_return(-1)
    assert parsed.status == RESULT_FAILED
    assert parsed.protocol_error is False
    assert "-1" in parsed.message
    message = return_failure_message(-1)
    assert message is not None and "-1" in message


@pytest.mark.parametrize("value", [
    1, 8, -2, 0.0, -1.0, 2.5, -0.5, True, False, "", "-1", [], {},
    {"status": "stopped"},
    {"status": "partial"},
    {"status": "processed"},
    {"status": "unknown"},
    {"error": "x"},
    {"message": "缺少 status"},
])
def test_illegal_values_are_protocol_errors(value):
    parsed = parse_workflow_return(value)
    assert parsed.status == RESULT_FAILED
    assert parsed.protocol_error is True
    assert return_failure_message(value) is not None
