"""调律重置用例。

负责次数、冷却和材料门槛检查，以及重置确认交互；不处理装备回收。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np
from loguru import logger

from lvjiang.apps.yysls.core.config import get_game_config
from lvjiang.apps.yysls_tuning.workflows.implementations.tuning.ports import (
    ResetHostPort,
)

from ......i18n import tr
from ....core.tuning_history.models import (
    RESET_COOLDOWN,
    RESET_COUNT_UNREADABLE,
    RESET_FAILED,
    RESET_MATERIAL_SHORTAGE,
)

# reset_check 的两种游戏原文：
#   可重置：当前装备剩余可重置次数:1
#   冷却期：6小时32分后可调律重置
# 匹配的是游戏截屏 OCR 出来的文字，游戏本身只有中文，不随本软件界面语言
# 变化，绝不能过 tr()（英文界面下会拿翻译后的英文去匹配中文截屏）。
#
# 判据取「次数」而不是「可重置」：后者虽然不是冷却文案的子串，却是它的
# **子序列**（可…调律…重置），OCR 少认「调律」两字就成了 "…后可重置"，
# 冷却中的装备会被误判成可重置，接着去点根本不存在的确认。「次数」两字
# 与冷却文案没有任何字符交集，漏字漏成它是不可能的；而漏认导致的反向
# 误判只会让本可重置的装备被当成冷却期跳过，是安全的那一侧。
_RESET_AVAILABLE_TOKEN = "次数"
_RESET_NOTIFY_TOKEN = "提醒"
_CHECKMARK_BRIGHT_RATIO = 0.08


@dataclass(frozen=True)
class _ResetStoneSpec:
    """新赛季重置材料槽定义（左槽转律石，右槽传律石，位置固定）。"""

    key: str
    label: str
    cost: int
    check_region: str
    info_region: str
    allow_attr: str
    min_count_attr: str


_CHUANLV_SPEC = _ResetStoneSpec(
    key="chuanlv",
    label="传律石",
    cost=2,
    check_region="reset_chuanlv_check",
    info_region="reset_chuanlv_info",
    allow_attr="reset_allow_chuanlv",
    min_count_attr="reset_chuanlv_min_count",
)
_ZHUANLV_SPEC = _ResetStoneSpec(
    key="zhuanlv",
    label="转律石",
    cost=1,
    check_region="reset_zhuanlv_check",
    info_region="reset_zhuanlv_info",
    allow_attr="reset_allow_zhuanlv",
    min_count_attr="reset_zhuanlv_min_count",
)
_RESET_STONE_SPECS = {
    "chuanlv": _CHUANLV_SPEC,
    "zhuanlv": _ZHUANLV_SPEC,
}
if TYPE_CHECKING:
    from lvjiang.apps.yysls_tuning.workflows.implementations.tuning.route_strategy import (
        TuningRouteStrategy,
    )


class TuningResetter:
    """执行一次受规则约束的调律重置。"""

    def __init__(self, wf: ResetHostPort, routes: TuningRouteStrategy):
        self._wf = wf
        self._routes = routes

    def reset_remaining(self) -> int | None:
        """读取重置按钮并解析剩余次数；``None`` 表示没读出明确数字。

        必须区分这两件事：读到 "重置调律(0)" 是**无疑义的次数用尽**，可以按
        配置转回收；而按钮整个没识别上（空串、把 0 读成 o、弹窗还没渲染完）
        是识别异常，下一次可能就读到了，绝不能当成 0 去触发回收。
        """
        wf = self._wf
        raw = wf.ocr_scene(wf.TUNE_SCENE, ["reset_tune"]).get(
            "reset_tune", ""
        ) or ""
        match = re.search(r"(\d+)\s*[/／]\s*\d+", raw)
        if match:
            return int(match.group(1))
        match = re.search(r"\d+", raw)
        return int(match.group()) if match else None

    def try_reset_tune(
        self,
        cfg: Any,
        resets_used: int,
        why: str,
        min_material_count: int | None = None,
        notify_if_cooling: bool = False,
        use_legacy_reset: bool = False,
    ) -> bool | tuple[str, str]:
        """检查约束并提交重置。

        - ``True``：重置成功。
        - ``False``：**确定且永久**的重置不可用，调用方按
          ``reset_exhausted_action`` 处置（可能是回收）。只有两种情况够格：
          按钮上读到明确的 0，或本地 ``max_resets`` 门槛。
        - ``(outcome, message)``：本次没做成，强制跳过该装备。``outcome`` 是
          ``tuning_history.models`` 里的 ``RESET_*`` 码，调用方直接透传，
          不再靠中文子串反推——那在英文界面下必然认错。
        - ``use_legacy_reset``：是否走旧版单材料 ``reset_info`` 路径（保留兼容，
          默认 ``False``，走新赛季双重置石选择逻辑）。
        """
        wf = self._wf
        logger.debug(
            "  [try_reset_tune] min_material_count={}, resets_used={}, legacy={}",
            min_material_count,
            resets_used,
            use_legacy_reset,
        )
        allowed_stones = () if use_legacy_reset else self._allowed_stones(cfg)
        if not use_legacy_reset and not allowed_stones:
            logger.info("  重置总开关已关闭或未允许任何重置石，跳过该装备")
            return (RESET_FAILED, tr("未开启重置或未允许任何重置石，跳过该装备"))
        if resets_used >= 1:
            logger.info("  本件已重置过一次，冷却期内不再重置")
            wf.emit_operation(
                "reset", "本件已重置过一次，正在开启重置冷却提醒",
                reason=why, resets=resets_used,
            )
            self._routes.open_reset_dialog()
            wf.wait_stable("page_refresh")
            self._enable_reset_notification()
            self._close_dialog()
            return (RESET_COOLDOWN, tr("本件已重置过一次，冷却期内不再重置"))
        if resets_used >= cfg.max_resets:
            logger.info("  重置次数已达上限（{}），不再重置", cfg.max_resets)
            return False
        remaining = self.reset_remaining()
        if remaining is None:
            logger.warning("  未能识别重置调律按钮上的剩余次数，跳过该装备")
            return (RESET_COUNT_UNREADABLE,
                    tr("无法识别重置次数，跳过该装备"))
        if remaining == 0:
            logger.info("  重置调律按钮无剩余次数，不再重置")
            return False

        logger.info("  执行重置调律（剩余次数 OCR: {}）：{}", remaining, why)
        wf.emit_operation(
            "reset",
            f"准备重置，剩余次数 {remaining}，正在检查冷却状态",
            reason=why,
            resets=resets_used,
        )
        self._routes.open_reset_dialog()
        wf.wait_stable("page_refresh")
        check_text = wf.ocr_scene(wf.TUNE_SCENE, ["reset_check"]).get(
            "reset_check", ""
        ) or ""
        if _RESET_AVAILABLE_TOKEN not in check_text:
            logger.info(
                "  冷却期检查未通过（reset_check={!r}），按既有冷却路径跳过",
                check_text,
            )
            notification_enabled = False
            if notify_if_cooling:
                notification_enabled = self._enable_reset_notification()
            # 原有冷却跳过和关闭页面的行为不变。只有两处识别都不能证明
            # 当前页面状态时才报异常，便于排查截图或 OCR 区域失配。
            if (not notification_enabled
                    and not ("后" in check_text and "重置" in check_text)):
                logger.error(
                    "  重置页状态无法判定，仍按冷却路径跳过："
                    "reset_check={!r}，reset_notify={}。请核对重置页截图与识别区域",
                    check_text,
                    "未识别到“提醒”" if notify_if_cooling else "未扫描（详情已有重置冷却记录）",
                )
            self._close_dialog()
            return (RESET_COOLDOWN, tr("装备重置冷却期，跳过该装备"))

        selected_stone: _ResetStoneSpec | None = None
        if use_legacy_reset:
            legacy_fail = self._check_legacy_material(
                min_material_count, why, resets_used
            )
            if legacy_fail is not None:
                return legacy_fail
        else:
            choice = self._select_reset_stone(
                cfg, allowed_stones, why, resets_used
            )
            if isinstance(choice, tuple):
                return choice
            selected_stone = choice

        wf.emit_operation(
            "reset", "检查通过，正在执行两次重置确认", reason=why, resets=resets_used
        )
        first_confirm = wf.ocr_scene(
            wf.TUNE_SCENE, ["reset_confirm"]).get("reset_confirm", "") or ""
        if not first_confirm:
            logger.warning("  未识别到首次重置确认按钮，取消重置")
            self._close_dialog()
            return (RESET_FAILED, tr("重置确认按钮识别失败，跳过该装备"))
        self._routes.confirm_reset_entry()
        # 首次确认点下去后游戏进入重置冷却，等够才点二次确认。等待分两段：
        # ① 游戏新版要求的最短等待（游戏配置 → 基础配置 → 装备养成，缺省 3 秒）；
        # ② 再等一次页面刷新，避免二次确认弹窗还没渲染出来就被点空。
        # 早先这里只有一个 secondary_confirm（6–7 秒），把游戏冷却和页面刷新
        # 混在同一个固定区间里，游戏缩短冷却后整段都得跟着改。
        min_wait = get_game_config().get_reset_min_wait_seconds()
        logger.debug("  重置二次确认前等待 {} 秒 + 页面刷新", min_wait)
        if min_wait > 0:
            wf.wait_seconds(min_wait)
        wf.wait_delay("page_refresh")
        if selected_stone is not None:
            dialog_err = self._verify_confirm_dialog_stone(selected_stone)
            if dialog_err is not None:
                return dialog_err
        if not self._routes.scan_and_confirm("重置二次确认"):
            # 首次确认点下去之后必然弹二次确认。弹不出来通常不是识别问题，
            # 而是账号开了安全锁需要解锁，机器自己点不出来。此时既不能替用户
            # 猜着取消（取消要先退模态、再退确认重置视图，中途状态不可控），
            # 也不能当没事继续，只能停下来交给人。
            logger.error("  未识别到二次重置确认按钮，等待用户确认处理")
            wf.emit_operation(
                "reset", "重置二次确认未出现，等待用户处理并确认继续",
                reason=why, resets=resets_used)
            confirmed = wf.call_function("confirm", [
                "重置：点击确认重置后没有出现二次确认弹窗。"
                "常见原因是账号开启了安全锁，需要先手动解锁。"
                "请处理好现场后选择是，程序会重新检查一次；"
                "选择否结束本次调律并保留现场。",
            ], engine=wf.engine)
            if not confirmed:
                message = tr("用户选择结束本次调律：重置二次确认未出现")
                wf.run_state.end_requested = True
                wf.output.setdefault("stop_reason", message)
                logger.info(message)
                return (RESET_FAILED, message)
            if not self._routes.scan_and_confirm("重置二次确认"):
                logger.warning("  人工介入后仍未识别到二次确认，跳过该装备")
                self._close_dialog()
                return (RESET_FAILED, tr("重置二次确认识别失败，跳过该装备"))
        wf.emit_operation("reset", "重置已提交，正在读取重置结果")
        wf.wait_stable("page_refresh")
        # 重置提交后：105 级直接回到调律页面；110 级会返还材料，多一层提示要
        # 关掉。这里不按等级分支，统一点一次 close_btn：它本质是一块安全的空
        # 关闭区（桌面布局绑定为 SPACE），有提示就关掉，没提示落在调律页面上
        # 也无副作用。
        #
        # 不用 general_control.blank_area：自动调律这几个弹窗上可能有按钮与它
        # 叠加，点下去会误触。blank_area 在调律流程里只作识别区，不作点击目标。
        # 若将来游戏改了这里的行为，从这条日志定位。
        logger.debug("  重置完成，点击 close_btn 关闭可能存在的材料返还提示")
        wf.click_region(wf.TUNE_SCENE, "close_btn")
        wf.wait_stable("page_refresh")
        return True

    @staticmethod
    def has_checkmark(crop: Any) -> bool:
        """判断重置材料勾选框截图内是否存在亮色对勾（√）。

        实测 PC/Android 两端：已勾选时亮白低饱和像素占比约 0.28~0.33，
        空框为 0.000；阈值取 0.08，两侧均留出 3 倍以上安全裕度。
        """
        if crop is None:
            return False
        arr = np.asarray(crop, dtype=np.float32)
        if arr.ndim != 3 or arr.shape[2] < 3 or arr.size == 0:
            return False
        rgb = arr[..., :3]
        lum = rgb.mean(axis=2)
        sat = rgb.max(axis=2) - rgb.min(axis=2)
        ratio = float(((lum > 180.0) & (sat < 45.0)).mean())
        return ratio >= _CHECKMARK_BRIGHT_RATIO

    @staticmethod
    def _allowed_stones(cfg: Any) -> tuple[_ResetStoneSpec, ...]:
        """按配置优先级返回当前允许使用的重置石规格列表。"""
        if not bool(getattr(cfg, "reset_enabled", True)):
            return ()
        priority = getattr(cfg, "reset_stone_priority", "chuanlv_first")
        order = (
            ("zhuanlv", "chuanlv")
            if priority == "zhuanlv_first"
            else ("chuanlv", "zhuanlv")
        )
        result: list[_ResetStoneSpec] = []
        for key in order:
            spec = _RESET_STONE_SPECS[key]
            default_allow = key == "chuanlv"
            if bool(getattr(cfg, spec.allow_attr, default_allow)):
                result.append(spec)
        return tuple(result)

    def _is_stone_checked(self, check_region: str) -> bool:
        crop = self._wf.capture_region(self._wf.TUNE_SCENE, check_region)
        return self.has_checkmark(crop)

    def _check_legacy_material(
        self,
        min_material_count: int | None,
        why: str,
        resets_used: int,
    ) -> tuple[str, str] | None:
        """旧版单材料重置检查（保留兼容，默认不开启）。"""
        if min_material_count is None:
            return None
        wf = self._wf
        wf.emit_operation(
            "reset",
            "冷却检查通过，正在读取重置材料数量",
            reason=why,
            resets=resets_used,
        )
        reset_info = wf.ocr_scene(wf.TUNE_SCENE, ["reset_info"]).get(
            "reset_info", ""
        ) or ""
        material_count = self.parse_material_count(reset_info)
        if material_count is None:
            logger.error(
                "  reset_info 未识别到「持有」关键字（reset_info={!r}），跳过",
                reset_info,
            )
            self._close_dialog()
            return (RESET_FAILED, tr("重置材料信息识别失败，跳过该装备"))
        if material_count < min_material_count:
            logger.info(
                "  重置材料不足（持有 {} < 要求 {}），跳过该装备",
                material_count,
                min_material_count,
            )
            self._close_dialog()
            return (RESET_MATERIAL_SHORTAGE, tr(
                "传律石不够（持有 {held} < 要求 {need}），跳过该装备"
            ).format(held=material_count, need=min_material_count))
        logger.info(
            "  重置材料检查通过（持有 {} >= 要求 {}）",
            material_count,
            min_material_count,
        )
        return None

    def _select_reset_stone(
        self,
        cfg: Any,
        allowed_stones: tuple[_ResetStoneSpec, ...],
        why: str,
        resets_used: int,
    ) -> _ResetStoneSpec | tuple[str, str]:
        """新赛季双材料重置选择：以勾选框 √ 为强标志，叠加最低数量保护。"""
        wf = self._wf
        wf.emit_operation(
            "reset",
            "冷却检查通过，正在检查并选择重置石",
            reason=why,
            resets=resets_used,
        )
        allow_unreadable = bool(
            getattr(cfg, "reset_allow_on_unreadable_count", True)
        )
        reasons: list[str] = []
        for spec in allowed_stones:
            checked = self._is_stone_checked(spec.check_region)
            if not checked:
                logger.debug("  尝试切换勾选 {}", spec.label)
                wf.click_region(wf.TUNE_SCENE, spec.check_region)
                wf.wait_delay("step_interval")
                checked = self._is_stone_checked(spec.check_region)
            if not checked:
                logger.info(
                    "  {} 无法勾选（未检测到 √），跳过该重置石", spec.label
                )
                reasons.append(f"{spec.label}不可用")
                continue

            min_keep = int(getattr(cfg, spec.min_count_attr, 0) or 0)
            info_text = wf.ocr_scene(wf.TUNE_SCENE, [spec.info_region]).get(
                spec.info_region, ""
            ) or ""
            held, parsed_cost = self.parse_stone_stock_and_cost(info_text)
            if held is None:
                if allow_unreadable:
                    logger.info(
                        "  {} 已勾选（√），持有数量未读出（{!r}），"
                        "按「无法读取材料数量时按满足执行」放行",
                        spec.label,
                        info_text,
                    )
                    return spec
                logger.warning(
                    "  {} 已勾选（√），但持有数量未读出（{!r}）且未允许盲放，"
                    "跳过该重置石",
                    spec.label,
                    info_text,
                )
                reasons.append(f"{spec.label}数量未读出")
                continue

            cost = parsed_cost if (parsed_cost is not None and parsed_cost > 0) else spec.cost
            required = max(cost, min_keep)
            if held < required:
                logger.info(
                    "  {} 数量不足或触发保护线（持有 {} < 要求 {}），跳过",
                    spec.label,
                    held,
                    required,
                )
                reasons.append(f"{spec.label}持有{held}<{required}")
                continue

            logger.info(
                "  选用 {} 执行重置（已勾选 √，持有 {} >= 要求 {}）",
                spec.label,
                held,
                required,
            )
            return spec

        detail = "；".join(reasons) if reasons else "无可用重置石"
        logger.info("  所有允许的重置石均不满足条件（{}），关闭重置弹窗", detail)
        self._close_dialog()
        return (
            RESET_MATERIAL_SHORTAGE,
            tr("重置材料不足或未满足保护条件（{detail}），跳过该装备").format(
                detail=detail
            ),
        )

    def _verify_confirm_dialog_stone(
        self, expected: _ResetStoneSpec,
    ) -> tuple[str, str] | None:
        """二次确认弹窗校验：主要拦截「缺少 / 前往获取」缺料弹窗。

        正常二次确认弹窗当前不含石名；若文本中出现石名且与预期不符，
        仍做兜底取消并中止，防止误耗非预期重置石。若弹窗文字为空（例如
        弹出安全锁），交由后续 scan_and_confirm 人工介入分支处理。
        """
        wf = self._wf
        label_text = wf.ocr_scene(wf.CONTROL_SCENE, ["label"]).get(
            "label", ""
        ) or ""
        if not label_text:
            return None
        if "缺少" in label_text or "前往获取" in label_text:
            logger.warning(
                "  二次确认弹窗提示缺少材料（原文={!r}），立即取消重置",
                label_text,
            )
            wf.click_region(wf.CONTROL_SCENE, "cancel")
            wf.wait_delay("step_interval")
            self._close_dialog()
            return (
                RESET_MATERIAL_SHORTAGE,
                tr("重置材料不足（弹窗提示缺少材料），已取消重置"),
            )
        actual_key: str | None = None
        if "转律石" in label_text:
            actual_key = "zhuanlv"
        elif "传律石" in label_text:
            actual_key = "chuanlv"
        if actual_key is None:
            return None
        if actual_key != expected.key:
            actual_label = _RESET_STONE_SPECS[actual_key].label
            logger.error(
                "  二次确认弹窗消耗材料不匹配（预期 {}，实际 {}，原文={!r}），"
                "立即取消重置",
                expected.label,
                actual_label,
                label_text,
            )
            wf.click_region(wf.CONTROL_SCENE, "cancel")
            wf.wait_delay("step_interval")
            self._close_dialog()
            return (
                RESET_FAILED,
                tr(
                    "二次确认消耗材料不符（预期 {expected}，实际 {actual}），已取消重置"
                ).format(expected=expected.label, actual=actual_label),
            )
        logger.debug(
            "  二次确认弹窗材料校验通过：{}（原文={!r}）",
            expected.label,
            label_text,
        )
        return None
    @staticmethod
    def parse_stone_stock_and_cost(text: str) -> tuple[int | None, int | None]:
        """解析新赛季重置石角标「持有/消耗」（如 '23/1'、'0/2'）；兼容旧「持有 N」。"""
        match = re.search(r"(\d+)\s*[/／]\s*(\d+)", text)
        if match:
            return int(match.group(1)), int(match.group(2))
        return TuningResetter.parse_material_count(text), None

    @staticmethod
    def parse_stone_stock(text: str) -> int | None:
        """解析新赛季重置石角标「持有/消耗」中的持有数量；兼容旧「持有 N」。"""
        held, _cost = TuningResetter.parse_stone_stock_and_cost(text)
        return held

    @staticmethod
    def parse_material_count(text: str) -> int | None:
        """解析「持有 N」；缺少“持有”返回 None，缺少数字返回 0。

        text 是游戏截屏 OCR 结果，恒为中文，不能过 tr()（同上）。
        """
        if "持有" not in text:
            return None
        match = re.search(r"持有\s*(\d+)", text)
        return int(match.group(1)) if match else 0

    def _close_dialog(self) -> None:
        # 用 reset_tune 视图自己的 reset_back，不用基底视图的 back：两者都在
        # 右上角，但位置有细微差别，拿基底坐标关重置弹窗是压着"恰好重合"在赌。
        self._wf.click_region(self._wf.TUNE_SCENE, "reset_back")
        self._wf.wait_delay("step_interval")

    def _enable_reset_notification(self) -> bool:
        """在已确认未设提醒的冷却分支中开启重置提醒。

        ``reset_notify`` 同时覆盖复选框和固定文案。只有 OCR 仍能看到“提醒”
        才点击，避免界面状态不明时盲点一个切换控件。
        """
        wf = self._wf
        text = wf.ocr_scene(wf.TUNE_SCENE, ["reset_notify"]).get(
            "reset_notify", ""
        ) or ""
        if _RESET_NOTIFY_TOKEN not in text:
            logger.warning(
                "  未识别到重置提醒入口（reset_notify={!r}），未能设置冷却提醒",
                text,
            )
            wf.emit_operation(
                "reset", "未识别到重置提醒入口，未能设置冷却提醒")
            return False
        wf.click_region(wf.TUNE_SCENE, "reset_notify")
        wf.wait_delay("step_interval")
        logger.info("  已开启重置冷却提醒")
        wf.emit_operation("reset", "已开启重置冷却提醒")
        return True
