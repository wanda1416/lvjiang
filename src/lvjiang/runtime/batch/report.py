"""批量执行报告生成器

在批量执行过程中记录各阶段的启动时间、耗时与结果，
执行结束后生成 Markdown 报告落盘到 logs/batch/。

设计原则：
- 报告只记录任务级信息（启动/结束时间、耗时、状态），
  不记录内部日志打印
- collect 结果只提取顶层摘要（key → 条目数），不深拷贝完整数据
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ...constants import PROJECT_ROOT
from ...core.fs_util import dated_output_dir
from ...core.timing import ActiveClock
from ...i18n import tr

# 报告输出目录
BATCH_REPORT_DIR = PROJECT_ROOT / "logs" / "batch"


@dataclass
class _ScriptRecord:
    """单个脚本的执行记录"""
    script_id: str
    script_name: str
    status: str = ""
    duration: float = 0.0
    active_duration: float | None = None
    collect_summary: str = ""
    #: 跳过/检查失败的具体原因（角色在线、声明跳过、进度已满……）。
    #: 状态只有一个「跳过」，原因才是用户真正要分辨的东西。
    reason: str = ""
    _start: float = 0.0
    _active_start: float | None = None

    def start(self, active_clock: ActiveClock | None = None) -> None:
        now = time.monotonic()
        self._start = now
        self._active_start = (
            active_clock.active_time(now) if active_clock is not None else None
        )

    def finish(
        self, status: str, collect_result: dict | None = None,
        reason: str = "", active_clock: ActiveClock | None = None,
    ) -> None:
        self.status = status
        if reason:
            self.reason = str(reason)
        if self._start:
            now = time.monotonic()
            self.duration = max(0.0, now - self._start)
            if active_clock is not None and self._active_start is not None:
                self.active_duration = min(
                    self.duration,
                    max(0.0, active_clock.active_time(now) - self._active_start),
                )
        if collect_result:
            self.collect_summary = _summarize_collect(collect_result)


@dataclass
class _EntryRecord:
    """单行（一个用户/角色）的执行记录"""
    label: str
    username: str
    status: str = ""
    prepare_status: str = ""
    #: 条目未执行的具体原因（如用户锁被哪个目标的运行实例占用）
    skip_reason: str = ""
    finish_status: str = ""
    error: str = ""
    scripts: list[_ScriptRecord] = field(default_factory=list)
    duration: float = 0.0
    active_duration: float | None = None
    _start: float = 0.0
    _active_start: float | None = None

    def start(self, active_clock: ActiveClock | None = None) -> None:
        now = time.monotonic()
        self._start = now
        self._active_start = (
            active_clock.active_time(now) if active_clock is not None else None
        )

    def finish(self, active_clock: ActiveClock | None = None) -> None:
        if self._start:
            now = time.monotonic()
            self.duration = max(0.0, now - self._start)
            if active_clock is not None and self._active_start is not None:
                self.active_duration = min(
                    self.duration,
                    max(0.0, active_clock.active_time(now) - self._active_start),
                )


class BatchReport:
    """批量执行报告

    用法：
        report = BatchReport(config_name, scripts, workflows)
        report.start_batch()
        for ...:
            report.start_entry(label, username)
            report.record_prepare(status)
            for script in scripts:
                report.start_script(script)
                ... execute ...
                report.end_script(status, collect_result)
            report.end_entry()
        report.end_batch(stopped=False)
        report.write()
    """

    def __init__(
        self,
        config_name: str,
        scripts: list[tuple[str, str]],   # [(id, name), ...]
        workflows: dict[str, str],         # 生命周期 wf
        total_rows: int = 0,
        batch_run_id: str = "",
        active_clock: ActiveClock | None = None,
    ):
        self._config_name = config_name
        self._scripts = scripts
        self._workflows = workflows
        self._total_rows = total_rows
        self._batch_run_id = batch_run_id
        self._active_clock = active_clock

        self._start_time: datetime | None = None
        self._end_time: datetime | None = None
        self._batch_wall_start: float = 0.0
        self._batch_active_start: float | None = None
        self._batch_wall_duration: float | None = None
        self._batch_active_duration: float | None = None
        self._stopped = False
        #: 通道级故障（画面流/ADB/代理不可恢复）导致的中止
        self._aborted = False
        self._channel_fault = ""
        self._entries: list[_EntryRecord] = []
        self._current_entry: _EntryRecord | None = None
        self._current_script: _ScriptRecord | None = None

    # ─── 生命周期回调 ──────────────────────────────────

    def start_batch(self) -> None:
        self._start_time = datetime.now()
        now = time.monotonic()
        self._batch_wall_start = now
        self._batch_active_start = (
            self._active_clock.active_time(now)
            if self._active_clock is not None
            else None
        )

    def start_entry(self, label: str, username: str) -> None:
        entry = _EntryRecord(label=label, username=username)
        entry.start(self._active_clock)
        self._entries.append(entry)
        self._current_entry = entry

    def set_entry_username(self, username: str) -> None:
        """属性单元准备完成后补全实际执行用户。"""
        if self._current_entry is not None:
            self._current_entry.username = username

    def record_prepare(self, status: str) -> None:
        if self._current_entry:
            self._current_entry.prepare_status = status

    def record_skip_reason(self, message: str) -> None:
        """记录条目被跳过的具体原因。

        报告只写 `跳过` 的话，用户事后无法分辨是自己没勾、是用户锁被另一个
        目标的任务占着，还是条目准备失败。
        """
        if self._current_entry:
            self._current_entry.skip_reason = message

    def record_finish(self, status: str) -> None:
        if self._current_entry:
            self._current_entry.finish_status = status

    def record_error(self, message: str) -> None:
        if self._current_entry:
            self._current_entry.error = message

    def record_channel_fault(self, detail: str) -> None:
        """记录执行通道故障（整批中止）。

        报告必须能一眼区分「用户中断」「条目内异常」和「通道坏了导致中止」：
        只有这个原因会让剩下的条目根本没被执行过。
        """
        self._aborted = True
        self._channel_fault = str(detail or "")

    def start_script(self, script_id: str, script_name: str) -> None:
        rec = _ScriptRecord(script_id=script_id, script_name=script_name)
        rec.start(self._active_clock)
        if self._current_entry:
            self._current_entry.scripts.append(rec)
        self._current_script = rec

    def end_script(
        self, status: str, collect_result: dict | None = None,
        *, reason: str = "",
    ) -> None:
        if self._current_script:
            self._current_script.finish(
                status, collect_result, reason, active_clock=self._active_clock,
            )
            self._current_script = None

    def end_entry(self) -> None:
        if self._current_entry:
            self._current_entry.finish(self._active_clock)
            self._current_entry = None

    def finish_pending(self) -> None:
        """中断时关闭尚未结束的脚本记录"""
        if self._current_script:
            self._current_script.finish(
                tr("跳过"), active_clock=self._active_clock,
            )
            self._current_script = None

    def end_batch(self, stopped: bool = False) -> None:
        self._end_time = datetime.now()
        self._stopped = stopped
        if self._batch_wall_start:
            now = time.monotonic()
            wall_sec = max(0.0, now - self._batch_wall_start)
            self._batch_wall_duration = wall_sec
            if self._active_clock is not None and self._batch_active_start is not None:
                self._batch_active_duration = min(
                    wall_sec,
                    max(0.0, self._active_clock.active_time(now) - self._batch_active_start),
                )

    # ─── 报告生成 ──────────────────────────────────────

    def write(self) -> Path | None:
        """生成 Markdown 报告并落盘，返回文件路径

        无实际执行条目时不生成报告（避免空文件）。
        """
        if not self._start_time or not self._entries:
            return None

        output_dir = dated_output_dir(BATCH_REPORT_DIR, self._start_time)
        output_dir.mkdir(parents=True, exist_ok=True)
        ts = self._start_time.strftime("%Y%m%d_%H%M%S")
        run_suffix = f"_{self._batch_run_id}" if self._batch_run_id else ""
        path = output_dir / f"批量报告_{ts}{run_suffix}.md"
        path.write_text(self.render(), encoding="utf-8", newline="\n")
        return path

    def render(self) -> str:
        """生成 Markdown 文本"""
        lines: list[str] = []
        st = self._start_time or datetime.now()
        lines.append(f"# 批量执行报告 — {st:%Y-%m-%d %H:%M:%S}")
        lines.append("")

        # ── 头部：启动参数 ──
        lines.append(f"- 配置名称：{self._config_name}")
        lines.append(f"- 启动时间：{st:%H:%M:%S}")
        if self._end_time:
            script_total = sum(len(e.scripts) for e in self._entries)
            if self._aborted:
                tag = tr("（执行通道中断，整批中止）")
            elif self._stopped:
                tag = tr("（用户中断）")
            elif script_total == 0:
                # 一个脚本都没跑起来却写「正常完成」，正是过去最误导人的地方
                tag = tr("（未执行任何脚本）")
            else:
                tag = tr("（正常完成）")
            lines.append(f"- 结束时间：{self._end_time:%H:%M:%S}{tag}")
            total_sec = (
                self._batch_wall_duration
                if self._batch_wall_duration is not None
                else max(0.0, (self._end_time - st).total_seconds())
            )
            active_sec = self._batch_active_duration
            if active_sec is not None and (total_sec - active_sec) >= 1.0:
                paused_sec = total_sec - active_sec
                lines.append(
                    f"- 总耗时：{_fmt_duration(total_sec)}"
                    f"（实际运行 {_fmt_duration(active_sec)}，暂停 {_fmt_duration(paused_sec)}）"
                )
            else:
                lines.append(f"- 总耗时：{_fmt_duration(total_sec)}")
        lines.append(f"- 计划执行：{self._total_rows} 单元轮次")
        lines.append(f"- 实际尝试：{len(self._entries)} 次")

        # 脚本列表
        script_names = "、".join(name for _, name in self._scripts)
        lines.append(f"- 执行脚本：{script_names or tr('（无）')}")

        # 工作流槽位
        wf_parts = []
        for key in ("batch_setup", "prepare_item", "finish_item",
                    "batch_teardown"):
            val = self._workflows.get(key, "")
            if val:
                wf_parts.append(f"{key}={val}")
        if wf_parts:
            lines.append(f"- 工作流：{', '.join(wf_parts)}")
        if self._aborted:
            lines.append(f"- 通道状态：{tr('执行通道中断，整批已中止')}")
            if self._channel_fault:
                lines.append(f"- 中断原因：{self._channel_fault}")
        lines.append("")

        # ── 逐行记录 ──
        for i, entry in enumerate(self._entries):
            lines.append(f"## {i + 1}. {entry.label}")
            lines.append("")
            if entry.username:
                lines.append(f"- 用户：{entry.username}")
            if entry.active_duration is not None and (entry.duration - entry.active_duration) >= 1.0:
                paused = entry.duration - entry.active_duration
                lines.append(
                    f"- 耗时：{_fmt_duration(entry.active_duration)}"
                    f"（总 {_fmt_duration(entry.duration)}，暂停 {_fmt_duration(paused)}）"
                )
            else:
                lines.append(f"- 耗时：{_fmt_duration(entry.duration)}")

            if entry.prepare_status:
                lines.append(f"- 条目准备：{entry.prepare_status}")
            if entry.skip_reason:
                lines.append(f"- 跳过原因：{entry.skip_reason}")
            if entry.finish_status:
                lines.append(f"- 条目收尾：{entry.finish_status}")
            if entry.error:
                lines.append(f"- 单元错误：{entry.error}")

            # 各脚本
            for sr in entry.scripts:
                status_icon = {tr("成功"): "✓", tr("失败"): "✗", tr("跳过"): "⊘"}.get(
                    sr.status, "?")
                line = f"- {sr.script_name}：{status_icon} {sr.status}"
                if sr.active_duration is not None and (sr.duration - sr.active_duration) >= 1.0:
                    paused = sr.duration - sr.active_duration
                    line += (
                        f"（{_fmt_duration(sr.active_duration)}，"
                        f"总 {_fmt_duration(sr.duration)}，暂停 {_fmt_duration(paused)}）"
                    )
                else:
                    line += f"（{_fmt_duration(sr.duration)}）"
                # 同一个「跳过」有不同来由（声明跳过 / 角色在线 / 进度已满……），
                # 报告里必须写出来，否则事后无法分辨这一格为什么没跑。
                if sr.reason and sr.status != tr("成功"):
                    line += f"  {tr('原因')}：{sr.reason}"
                if sr.collect_summary:
                    line += f"  {sr.collect_summary}"
                lines.append(line)
            lines.append("")

        # ── 汇总 ──
        lines.append(tr("## 汇总"))
        lines.append("")

        # 行级统计
        total_entries = len(self._entries)
        entry_success = sum(
            1 for e in self._entries
            if e.prepare_status != tr("失败") and e.finish_status != tr("失败")
            and not e.error
            and e.scripts
            and all(s.status == tr("成功") for s in e.scripts)
        )
        entry_lifecycle_fail = sum(
            1 for e in self._entries
            if e.prepare_status == tr("失败") or e.finish_status == tr("失败"))
        entry_error = sum(
            1 for e in self._entries
            if e.error and e.prepare_status != tr("失败")
            and e.finish_status != tr("失败"))
        entry_skipped = sum(
            1 for e in self._entries
            if not e.error and e.prepare_status == tr("跳过")
            and e.finish_status != tr("失败")
            and (not e.scripts or all(s.status == tr("跳过") for s in e.scripts)))
        entry_partial = (
            total_entries - entry_success - entry_lifecycle_fail
            - entry_error - entry_skipped)
        lines.append(f"- 行执行总计：{total_entries} 行")
        if self._aborted:
            lines.append(f"  - {tr('通道中断（整批中止）')}")
        lines.append(f"  - 全部成功：{entry_success}")
        if entry_partial:
            lines.append(f"  - 部分失败：{entry_partial}")
        if entry_skipped:
            lines.append(f"  - 跳过：{entry_skipped}")
        if entry_lifecycle_fail:
            lines.append(f"  - 生命周期失败：{entry_lifecycle_fail}")
        if entry_error:
            lines.append(f"  - 单元执行失败：{entry_error}")
        lines.append("")

        # 脚本级统计
        total_scripts = sum(len(e.scripts) for e in self._entries)
        success_count = sum(
            1 for e in self._entries for s in e.scripts if s.status == tr("成功"))
        fail_count = sum(
            1 for e in self._entries for s in e.scripts if s.status == tr("失败"))
        skip_count = sum(
            1 for e in self._entries for s in e.scripts if s.status == tr("跳过"))
        lines.append(f"- 脚本执行总计：{total_scripts} 次")
        lines.append(f"  - 成功：{success_count}")
        if fail_count:
            lines.append(f"  - 失败：{fail_count}")
        if skip_count:
            lines.append(f"  - 跳过：{skip_count}")
            # 按原因拆开，回答「这些跳过到底是什么」。
            reason_counts: dict[str, int] = {}
            for e in self._entries:
                for s in e.scripts:
                    if s.status == tr("跳过"):
                        key = s.reason or tr("未记录原因")
                        reason_counts[key] = reason_counts.get(key, 0) + 1
            for reason, count in sorted(
                reason_counts.items(), key=lambda item: (-item[1], item[0])
            ):
                lines.append(f"    - {reason}：{count}")

        return "\n".join(lines) + "\n"


# ─── 工具函数 ─────────────────────────────────────────

def _fmt_duration(seconds: float) -> str:
    """格式化耗时：秒 → '1m 23s' 或 '4.5s'"""
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.1f}s"
    m, s = divmod(int(seconds), 60)
    return f"{m}m {s:02d}s"


def _summarize_collect(result: dict) -> str:
    """将 collect 结果压缩为简短摘要

    只提取顶层 key 和条目数，不深拷贝完整数据。
    """
    if not isinstance(result, dict) or not result:
        return ""
    parts = []
    for key, val in result.items():
        if isinstance(val, list):
            parts.append(f"{key}={len(val)}")
        elif isinstance(val, dict):
            parts.append(f"{key}={len(val)}项")
        else:
            display = str(val)
            if len(display) > 50:
                display = display[:47] + "..."
            parts.append(f"{key}={display}")
    return f"collect: {{{', '.join(parts)}}}" if parts else ""
