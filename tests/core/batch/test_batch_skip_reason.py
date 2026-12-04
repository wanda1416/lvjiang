"""「跳过」只有一种状态，但原因要能分辨。

引擎层不新增状态；原因走带外通道（progress_detail）与批量报告，两者都缺省为空，
所以不接原因的宿主行为不变。
"""
from __future__ import annotations

from lvjiang.core.batch.models import ST_SKIPPED, ST_SUCCESS
from lvjiang.core.batch.report import BatchReport
from lvjiang.core.batch.scheduler import BatchScheduler


class _Sink:
    def __init__(self):
        self.events = []

    def emit(self, *args):
        self.events.append(args)


class _Stub:
    def __init__(self, *, detail: bool):
        self.progress = _Sink()
        if detail:
            self.progress_detail = _Sink()


def test_status_event_stays_unchanged_and_reason_travels_out_of_band():
    stub = _Stub(detail=True)

    BatchScheduler._emit_progress(stub, 1, 0, "蔡元君", "weekly_duchenxu",
                                  ST_SKIPPED, "角色在线")

    assert stub.progress.events == [(1, 0, "蔡元君", "weekly_duchenxu", ST_SKIPPED)]
    assert stub.progress_detail.events == [
        (1, 0, "蔡元君", "weekly_duchenxu", ST_SKIPPED, "角色在线")]


def test_host_without_detail_signal_keeps_old_stream_only():
    """命令行/手机端只接 progress：不因为没有 progress_detail 而报错或重复。"""
    stub = _Stub(detail=False)

    BatchScheduler._emit_progress(stub, 1, 0, "蔡元君", "weekly_duchenxu",
                                  ST_SKIPPED, "角色在线")

    assert stub.progress.events == [(1, 0, "蔡元君", "weekly_duchenxu", ST_SKIPPED)]


def test_report_keeps_skip_reason_and_breaks_down_by_reason(tmp_path):
    """报告里同一个「跳过」必须写清来由，并在汇总里按原因分组。"""
    report = BatchReport(config_name="测试", scripts=[], workflows={},
                         total_rows=1, batch_run_id="b1")
    report.start_batch()
    for label, reason in (("蔡元君", "角色在线"), ("宛元芷", "用户声明跳过")):
        report.start_entry(label, label)
        report.record_prepare(ST_SKIPPED)
        report.start_script("weekly_duchenxu", "渡尘墟")
        report.end_script(ST_SKIPPED, reason=reason)
        report.start_script("daily_checkin", "每日签到")
        report.end_script(ST_SUCCESS)
        report.end_entry()
    report.end_batch()

    lines = report.render()

    assert "原因：角色在线" in lines
    assert "原因：用户声明跳过" in lines
    assert "角色在线：1" in lines
    assert "用户声明跳过：1" in lines
