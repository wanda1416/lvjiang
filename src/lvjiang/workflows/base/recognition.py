"""截图 / OCR / 参考图识别与 by 短路识别"""

from typing import Any

import numpy as np
from loguru import logger

from ...core.layout.models import CanvasConfig, FoundRegion, Region
from ...core.ocr.engine import clip_roi
from ...core.recognizers import ReferenceInfo
from ...i18n import tr
from ..capture_snapshot import CaptureSnapshotMixin
from ..runtime_layout import enabled_regions, require_regions_enabled
from ._host import _BaseWorkflowMixinBase


class _RecognitionMixin(CaptureSnapshotMixin, _BaseWorkflowMixinBase):
    """截图与识别能力（OCR / 参考图匹配 / by 短路）"""

    # ─── 区域解析 ──────────────────────────────────────────

    @staticmethod
    def _log_capture_failed(op: str, scene_key: str = "", keys=None) -> None:
        """截图失败的统一日志（带上下文）

        截图失败与「文字确实不在画面上」在返回值上无法区分：两者都让
        by 子句得到 ""、普通 OCR 得到 {}，工作流据此走「条件不成立」分支
        继续往下点。设备/串流卡住时排障全靠这条日志，必须带够定位信息。
        """
        parts = [f"{op}: 截图失败（调用方将按未命中处理）"]
        if scene_key:
            parts.append(f"scene={scene_key}")
        if keys:
            parts.append(f"keys={'、'.join(str(k) for k in keys)}")
        logger.error("，".join(parts))

    def _require_regions(
        self,
        scene_key: str,
        field_keys: list[str],
        regions: list[Region],
    ) -> list[Region]:
        """按 field_keys 顺序取出 region，任一 key 未绑定坐标即报错

        显式点名的字段（含 [scene].$var 动态解析出来的）一旦在布局里
        找不到，静默跳过会让 by 子句退化成「未命中」、普通 OCR 少字段，
        流程照旧往下走，日志上完全看不出是绑定丢了。故缺失即抛错中断。

        Args:
            scene_key: 场景 key
            field_keys: 点名的字段列表（非空）
            regions: 该场景在当前布局已绑定的区域

        Returns:
            与 field_keys 同序的 Region 列表
        """
        region_map = {r.key: r for r in regions}
        missing = [k for k in field_keys if k not in region_map]
        if missing:
            raise ValueError(
                f"场景 {scene_key} 的区域未绑定坐标: {'、'.join(missing)}，"
                f"请在场景布局编辑器中绑定后重试"
            )
        return require_regions_enabled([region_map[k] for k in field_keys], scene_key)

    # ─── 截图与 OCR ────────────────────────────────────────

    def ocr_scene(self, scene_key: str, field_keys: list[str] | None = None,
                  min_confidence: float | None = None,
                  regions_override: list[Region] | None = None,
                  cleaning_group: str | None = None) -> dict[str, str]:
        """对指定场景执行截图 + OCR

        Args:
            scene_key: 场景 key
            field_keys: 可选，只 OCR 指定字段列表
            min_confidence: 可选，置信度阈值，过滤低于阈值的 OCR 结果

        Returns:
            {field_key: ocr_text, ...}
        """
        img = self.capture_frame(source="ocr_scene")
        if img is None:
            self._log_capture_failed("ocr_scene", scene_key, field_keys)
            return {}

        canvas = self._layout.get_canvas()
        regions = (regions_override if regions_override is not None
                   else self._layout.get_scene_regions(scene_key))
        if field_keys and regions_override is None:
            regions = self._require_regions(scene_key, field_keys, regions)
        else:
            regions = enabled_regions(regions)
            if not regions:
                logger.warning(f"场景 {scene_key} 没有定义可用区域")
                return {}

        kwargs: dict[str, Any] = {"min_confidence": min_confidence}
        if cleaning_group is not None:
            kwargs["cleaning_group"] = cleaning_group
        result = self._ocr.ocr_scene_regions(
            img, canvas, regions, scene_key, **kwargs)
        fields_display = field_keys if field_keys else [r.key for r in regions]
        logger.debug(f"frame_seq={self.last_capture_seq} OCR [{scene_key}]:{fields_display} => {result}")
        return result

    def capture_region(
        self, scene_key: str, field_key: str,
    ) -> np.ndarray | None:
        """截取并裁剪指定场景中的单个区域图像；截图或裁切失败返回 None。"""
        img = self.capture_frame(source="capture_region")
        if img is None:
            self._log_capture_failed("capture_region", scene_key, [field_key])
            return None
        canvas = self._layout.get_canvas()
        regions = self._layout.get_scene_regions(scene_key)
        region = self._require_regions(scene_key, [field_key], regions)[0]
        h, w = img.shape[:2]
        canvas_x = canvas.x_ratio * w
        canvas_y = canvas.y_ratio * h
        canvas_w = canvas.w_ratio * w
        canvas_h = canvas.h_ratio * h
        x1, y1, x2, y2 = clip_roi(
            int(canvas_x + region.x_ratio * canvas_w),
            int(canvas_y + region.y_ratio * canvas_h),
            int(canvas_x + (region.x_ratio + region.w_ratio) * canvas_w),
            int(canvas_y + (region.y_ratio + region.h_ratio) * canvas_h),
            w, h,
        )
        crop = img[y1:y2, x1:x2]
        return crop if crop.size > 0 else None
    # ─── 参考图识别 ────────────────────────────────────────

    def recognize_references(
        self,
        scene_key: str,
        slot_keys: list[str] | None = None,
        group: str | list[str] | None = None,
        min_confidence: float | None = None,
        regions_override: list[Region] | None = None,
    ) -> tuple[dict[str, str], dict]:
        """对指定场景的每个 slot 执行参考图匹配

        Args:
            scene_key: 场景 key
            slot_keys: 可选，只识别指定 slot
            group: 可选，限定参考图分组范围
            min_confidence: 可选，置信度阈值，低于阈值的视为未识别

        Returns:
            (result, region_map)
            result: {slot_key: label, ...}  空槽为 ""
            region_map: {slot_key: Region, ...}  供 coord_meta 存储
        """
        img = self.capture_frame(source="recognize_references")
        if img is None:
            self._log_capture_failed("scan panel", scene_key, slot_keys)
            return {}, {}

        canvas = self._layout.get_canvas()
        regions = (regions_override if regions_override is not None
                   else self._layout.get_scene_regions(scene_key))
        if slot_keys and regions_override is None:
            regions = self._require_regions(scene_key, slot_keys, regions)
        else:
            regions = enabled_regions(regions)
            if not regions:
                logger.warning(f"场景 {scene_key} 没有定义可用区域")
                return {}, {}

        # 建立 region_map（供 coord_meta 存储）
        region_map = {r.key: r for r in regions}

        # 逐 slot 裁切 + 识别
        result: dict[str, str] = {}
        h, w = img.shape[:2]
        canvas_x = canvas.x_ratio * w
        canvas_y = canvas.y_ratio * h
        canvas_w = canvas.w_ratio * w
        canvas_h = canvas.h_ratio * h

        for region in regions:
            x1, y1, x2, y2 = clip_roi(
                int(canvas_x + region.x_ratio * canvas_w),
                int(canvas_y + region.y_ratio * canvas_h),
                int(canvas_x + (region.x_ratio + region.w_ratio) * canvas_w),
                int(canvas_y + (region.y_ratio + region.h_ratio) * canvas_h),
                w, h,
            )
            slot_img = img[y1:y2, x1:x2]

            if slot_img.size == 0:
                logger.warning(f"slot {region.key} 裁切为空，跳过")
                result[region.key] = ""
                continue

            # plain 只返回参考标签，不读取 meta schema 的输出 OCR 字段。
            info = self.reference_recognizer.recognize(
                slot_img, group=group, include_output_ocr=False)
            if min_confidence is not None and info.confidence < min_confidence:
                result[region.key] = ""
            else:
                result[region.key] = info.label
            logger.debug(
                f"frame_seq={self.last_capture_seq} 参考图匹配 [{scene_key}].[{region.key}]: "
                f"label={info.label!r} confidence={info.confidence:.3f}"
            )

        fields_display = slot_keys if slot_keys else [r.key for r in regions]
        logger.info(f"frame_seq={self.last_capture_seq} 参考图匹配 [{scene_key}]:{fields_display} => {result}")
        return result, region_map

    def recognize_references_rich(
        self,
        scene_key: str,
        slot_keys: list[str] | None = None,
        group: str | list[str] | None = None,
        min_confidence: float | None = None,
        with_func=None,
        regions_override: list[Region] | None = None,
    ) -> tuple[dict[str, dict], dict]:
        """rich 模式参考图识别：返回包含输入/输出元数据的富 dict

        与 recognize_references 相同的截图+裁切逻辑，
        区别：构建 base dict（type/confidence/meta/ocr_texts），
        若指定 with_func 则调用内置函数进行 dict->dict 转换。

        Returns:
            (result, region_map)
            result: {slot_key: enriched_dict, ...}  空槽为 {}
            region_map: {slot_key: Region, ...}  供 coord_meta 存储
        """
        from .. import builtins

        # 解析 with 转换函数
        transform = None
        if with_func is not None:
            func_name = with_func.value if hasattr(with_func, 'value') else str(with_func)
            transform = builtins.get_function(func_name)
            if transform is None:
                raise ValueError(f"未知内置函数: {func_name}")

        img = self.capture_frame(source="recognize_references_info")
        if img is None:
            self._log_capture_failed("scan panel", scene_key, slot_keys)
            return {}, {}

        canvas = self._layout.get_canvas()
        regions = (regions_override if regions_override is not None
                   else self._layout.get_scene_regions(scene_key))
        if slot_keys and regions_override is None:
            regions = self._require_regions(scene_key, slot_keys, regions)
        else:
            regions = enabled_regions(regions)
            if not regions:
                logger.warning(f"场景 {scene_key} 没有定义可用区域")
                return {}, {}

        region_map = {r.key: r for r in regions}
        recognizer = self.reference_recognizer

        result: dict[str, dict] = {}
        h, w = img.shape[:2]
        canvas_x = canvas.x_ratio * w
        canvas_y = canvas.y_ratio * h
        canvas_w = canvas.w_ratio * w
        canvas_h = canvas.h_ratio * h

        for region in regions:
            x1, y1, x2, y2 = clip_roi(
                int(canvas_x + region.x_ratio * canvas_w),
                int(canvas_y + region.y_ratio * canvas_h),
                int(canvas_x + (region.x_ratio + region.w_ratio) * canvas_w),
                int(canvas_y + (region.y_ratio + region.h_ratio) * canvas_h),
                w, h,
            )
            slot_img = img[y1:y2, x1:x2]

            if slot_img.size == 0:
                logger.warning(f"slot {region.key} 裁切为空，跳过")
                result[region.key] = {}
                continue

            info = recognizer.recognize(slot_img, group=group)
            if min_confidence is not None and info.confidence < min_confidence:
                result[region.key] = {}
            elif not info.label:
                result[region.key] = {}  # 空槽
            else:
                base = recognizer.build_rich_base(info)
                if transform is not None:
                    base = transform(base)
                result[region.key] = base
            logger.debug(
                f"frame_seq={self.last_capture_seq} rich 匹配 [{scene_key}].[{region.key}]: "
                f"label={info.label!r}"
            )

        fields_display = slot_keys if slot_keys else [r.key for r in regions]
        logger.info(f"frame_seq={self.last_capture_seq} rich 匹配 [{scene_key}]:{fields_display} => {result}")
        return result, region_map

    def recognize_references_info_panel(
        self,
        scene_key: str,
        panel_key: str,
        group: str | list[str] | None = None,
    ) -> dict[tuple[int, int], ReferenceInfo]:
        """Panel grid 模式参考图识别：一次截图，逐 cell 返回识别结果对象

        使用 panel grid 裁剪每个 cell，适用于参考对象按网格排列的场景。
        保留识别器结果的全部字段（type/level/count/devoted/count_text/confidence），
        供数量检查等策略消费；裁切失败的 cell 不入结果。

        Args:
            scene_key: 场景 key
            panel_key: panel key
            group: 可选，限定参考图分组范围

        Returns:
            {(row, col): ReferenceInfo, ...}，row/col 均为 1-based
        """
        img = self.capture_frame(source="recognize_panel")
        if img is None:
            self._log_capture_failed("recognize panel", scene_key, [panel_key])
            return {}

        # 获取 panel 对象
        panel_obj = self._find_panel(scene_key, panel_key)
        if panel_obj is None:
            logger.warning(f"panel {scene_key}/{panel_key} 未找到")
            return {}

        # 校准 panel 网格，获取每个 cell 的像素坐标 (row-major flat list)
        canvas = self._layout.get_canvas()
        cells_list = self._ocr.calibrate_panel_cells(img, canvas, panel_obj)
        if not cells_list:
            logger.warning(f"panel {scene_key}/{panel_key} 无有效 cell")
            return {}

        # row-major list → (row, col) dict，转为 1-based
        infos: dict[tuple[int, int], ReferenceInfo] = {}
        cols = panel_obj.cols
        img_h, img_w = img.shape[:2]
        for idx, (x1, y1, x2, y2) in enumerate(cells_list):
            row, col = idx // cols + 1, idx % cols + 1
            cx1, cy1, cx2, cy2 = clip_roi(x1, y1, x2, y2, img_w, img_h)
            crop = img[cy1:cy2, cx1:cx2]
            if crop.size == 0:
                logger.warning(f"cell ({row},{col}) 裁切为空，跳过")
                continue
            info = self.reference_recognizer.recognize(crop, group=group)
            infos[(row, col)] = info

        summary = {f"({r},{c})": i.label if i.label else tr("空")
                   for (r, c), i in infos.items()}
        logger.info(f"frame_seq={self.last_capture_seq} 参考图识别 panel [{scene_key}/{panel_key}]: => {summary}")
        return infos

    # ─── by 子句：短路识别 ──────────────────────────────────

    @staticmethod
    def _crop_region(img, region: Region, canvas: CanvasConfig) -> np.ndarray | None:
        """从大图中按 region 归一化坐标裁剪出小图"""
        h, w = img.shape[:2]
        cx = canvas.x_ratio * w
        cy = canvas.y_ratio * h
        cw = canvas.w_ratio * w
        ch = canvas.h_ratio * h
        x1, y1, x2, y2 = clip_roi(
            int(cx + region.x_ratio * cw),
            int(cy + region.y_ratio * ch),
            int(cx + (region.x_ratio + region.w_ratio) * cw),
            int(cy + (region.y_ratio + region.h_ratio) * ch),
            w, h,
        )
        crop = img[y1:y2, x1:x2]
        if crop.size == 0:
            return None
        return crop

    @staticmethod
    def _validate_by_target(target_value, mode: str):
        """校验 by 子句 target 类型与 match_mode 是否匹配"""
        if mode in ("equals_any", "contains_any"):
            if not isinstance(target_value, list):
                raise ValueError(
                    f"by {mode} 要求 target 为 list 类型，"
                    f"实际为 {type(target_value).__name__}: {target_value!r}"
                )
        # equals / contains 接受 str（或可转 str 的值），无需严格校验

    @staticmethod
    def _match_text(text: str, target_value, mode: str) -> bool:
        """按 match_mode 判断 text 是否命中 target"""
        if mode == "equals":
            return text.strip() == str(target_value).strip()
        elif mode == "contains":
            return str(target_value) in text
        elif mode == "equals_any":
            stripped = text.strip()
            return any(stripped == str(v).strip() for v in target_value)
        elif mode == "contains_any":
            return any(str(v) in text for v in target_value)
        return False

    def ocr_scene_by(
        self,
        scene_key: str,
        field_keys: list[str],
        target_value,
        mode: str,
        min_confidence: float | None = None,
        regions_override: list[Region] | None = None,
        cleaning_group: str | None = None,
    ) -> str:
        """短路 OCR：一次截图，逐字段识别，首个命中即返回字段名

        Args:
            scene_key: 场景 key
            field_keys: 要识别的字段列表
            target_value: 匹配目标值（str 或 list，由 mode 决定）
            mode: equals | contains | equals_any | contains_any
            min_confidence: 可选，置信度阈值，过滤低于阈值的 OCR 结果

        Returns:
            首个命中的 field_key（str），全部未命中返回 ""

        Raises:
            ValueError: field_keys 里有 key 在当前布局未绑定坐标
        """
        self._validate_by_target(target_value, mode)

        img = self.capture_frame(source="ocr_scene_by")
        if img is None:
            self._log_capture_failed("scan by", scene_key, field_keys)
            return ""

        canvas = self._layout.get_canvas()
        regions = (regions_override if regions_override is not None
                   else self._layout.get_scene_regions(scene_key))
        if field_keys and regions_override is None:
            # 按 field_keys 顺序识别，未绑定的 key 直接报错（否则会被当成未命中）
            ordered_regions = self._require_regions(scene_key, field_keys, regions)
        else:
            ordered_regions = enabled_regions(regions)
            if not ordered_regions:
                logger.warning(f"场景 {scene_key} 没有定义可用区域")
                return ""

        # 未命中时要能回答「那到底读到了什么」。只记 key 列表的话，
        # 「框标歪了读到别的字」「OCR 把两个字拆成两个框、被 ' | ' 隔开导致
        # contains 落空」「整个框读了个空」这三种成因在日志里长得一模一样。
        seen: list[str] = []
        for region in ordered_regions:
            crop = self._crop_region(img, region, canvas)
            if crop is None:
                logger.debug(f"frame_seq={self.last_capture_seq} by OCR: region {region.key} 裁剪为空，跳过")
                seen.append(f"{region.key}=<裁剪为空>")
                continue
            ocr_results = (self._ocr.recognize(
                crop, cleaning_group=cleaning_group)
                if cleaning_group else self._ocr.recognize(crop))
            if min_confidence is not None:
                ocr_results = [r for r in ocr_results if r.confidence >= min_confidence]
            text = " | ".join(r.text for r in ocr_results) if ocr_results else ""
            if self._match_text(text, target_value, mode):
                logger.debug(f"frame_seq={self.last_capture_seq} by OCR 命中: [{scene_key}].[{region.key}] text={text!r} mode={mode}")
                return region.key
            seen.append(f"{region.key}={text!r}")

        logger.debug(
            f"frame_seq={self.last_capture_seq} by OCR 未命中: [{scene_key}] mode={mode} target={target_value!r} "
            f"实际读到: {'; '.join(seen) if seen else '<无区域>'}")
        return ""

    def recognize_references_by(
        self,
        scene_key: str,
        field_keys: list[str],
        target_value,
        mode: str,
        group: str | list[str] | None = None,
        min_confidence: float | None = None,
        full: bool = False,
        regions_override: list[Region] | None = None,
    ) -> str:
        """参考图识别：一次截图，逐 slot 识别

        Args:
            scene_key: 场景 key
            field_keys: 要识别的 slot 列表
            target_value: 匹配目标值（str 或 list，由 mode 决定）
            mode: equals | contains | equals_any | contains_any
            group: 可选，限定参考图分组范围
            min_confidence: 可选，置信度阈值，低于阈值的视为未识别
            full: False=短路匹配（首个命中即返回），True=全量匹配（取最高置信度）

        Returns:
            命中的 slot_key（str），全部未命中返回 ""
            full=False: 首个命中的 slot_key
            full=True: 置信度最高的 slot_key

        Raises:
            ValueError: field_keys 里有 key 在当前布局未绑定坐标
        """
        self._validate_by_target(target_value, mode)

        img = self.capture_frame(source="recognize_scene_by")
        if img is None:
            self._log_capture_failed("scan by", scene_key, field_keys)
            return ""

        canvas = self._layout.get_canvas()
        regions = (regions_override if regions_override is not None
                   else self._layout.get_scene_regions(scene_key))
        if field_keys and regions_override is None:
            ordered_regions = self._require_regions(scene_key, field_keys, regions)
        else:
            ordered_regions = enabled_regions(regions)
            if not ordered_regions:
                logger.warning(f"场景 {scene_key} 没有定义可用区域")
                return ""

        best_key = ""
        best_confidence = -1.0

        for region in ordered_regions:
            crop = self._crop_region(img, region, canvas)
            if crop is None:
                logger.debug(f"frame_seq={self.last_capture_seq} by 参考图识别: region {region.key} 裁剪为空，跳过")
                continue
            # by 只消费标签和置信度，输出 OCR 字段不会进入返回值。
            info = self.reference_recognizer.recognize(
                crop, group=group, include_output_ocr=False)
            if min_confidence is not None and info.confidence < min_confidence:
                logger.debug(f"frame_seq={self.last_capture_seq} by 参考图识别: region {region.key} 置信度 {info.confidence:.3f} < {min_confidence}，跳过")
                continue
            if self._match_text(info.label, target_value, mode):
                if full:
                    # 全量模式：记录最高置信度的命中项
                    if info.confidence > best_confidence:
                        best_key = region.key
                        best_confidence = info.confidence
                    logger.debug(f"frame_seq={self.last_capture_seq} full by 参考图识别: region {region.key} label={info.label!r} confidence={info.confidence:.3f}")
                else:
                    # 短路模式：首个命中即返回
                    logger.info(f"frame_seq={self.last_capture_seq} by 参考图识别命中: [{scene_key}].[{region.key}] label={info.label!r} mode={mode} group={group}")
                    return region.key

        if full and best_key:
            logger.info(f"frame_seq={self.last_capture_seq} full by 参考图识别命中: [{scene_key}].[{best_key}] confidence={best_confidence:.3f} mode={mode} group={group}")
            return best_key

        logger.info(f"frame_seq={self.last_capture_seq} by 参考图识别未命中: [{scene_key}]:{field_keys} mode={mode} group={group}")
        return ""

    # ─── find 指令：文字搜索 ─────────────────────────────────

    def find_text_in_region(
        self,
        target_value,
        mode: str,
        search_region: Region | None = None,
        min_confidence: float | None = None,
        cleaning_group: str | None = None,
    ) -> FoundRegion | str:
        """在指定区域或全画布搜索目标文字，返回文字的画布归一化坐标区域

        Args:
            target_value: 搜索目标（str 或 list，由 mode 决定）
            mode: equals | contains | equals_any | contains_any
            search_region: 搜索区域（None 表示搜索全画布）
            min_confidence: 可选，置信度阈值，过滤低于阈值的 OCR 结果

        Returns:
            命中: FoundRegion（画布归一化坐标）
            未命中: 空字符串 ""
        """
        self._validate_by_target(target_value, mode)

        img = self.capture_frame(source="find_text")
        if img is None:
            self._log_capture_failed("find")
            return ""

        canvas = self._layout.get_canvas()
        h, w = img.shape[:2]

        # 计算搜索区域的像素坐标与画布偏移
        canvas_px_x = canvas.x_ratio * w
        canvas_px_y = canvas.y_ratio * h
        canvas_px_w = canvas.w_ratio * w
        canvas_px_h = canvas.h_ratio * h
        if canvas_px_w <= 0 or canvas_px_h <= 0:
            logger.warning("find: 画布尺寸为空")
            return ""

        if search_region is not None:
            # 指定区域：裁剪后 OCR（钳位防止负坐标回绕）
            crop_x1, crop_y1, crop_x2, crop_y2 = clip_roi(
                int(canvas_px_x + search_region.x_ratio * canvas_px_w),
                int(canvas_px_y + search_region.y_ratio * canvas_px_h),
                int(canvas_px_x + (search_region.x_ratio + search_region.w_ratio) * canvas_px_w),
                int(canvas_px_y + (search_region.y_ratio + search_region.h_ratio) * canvas_px_h),
                w, h,
            )
        else:
            # 全画布搜索
            crop_x1, crop_y1, crop_x2, crop_y2 = clip_roi(
                int(canvas_px_x),
                int(canvas_px_y),
                int(canvas_px_x + canvas_px_w),
                int(canvas_px_y + canvas_px_h),
                w, h,
            )
        crop = img[crop_y1:crop_y2, crop_x1:crop_x2]
        if crop.size == 0:
            logger.warning("find: 搜索区域裁剪为空")
            return ""

        ocr_results = (self._ocr.recognize(
            crop, cleaning_group=cleaning_group)
            if cleaning_group else self._ocr.recognize(crop))
        if not ocr_results:
            logger.debug(f"frame_seq={self.last_capture_seq} find: OCR 无结果")
            return ""

        # 置信度过滤
        if min_confidence is not None:
            ocr_results = [r for r in ocr_results if r.confidence >= min_confidence]
            if not ocr_results:
                logger.debug(f"frame_seq={self.last_capture_seq} find: 置信度过滤后无结果（阈值 {min_confidence}）")
                return ""

        # 遍历 OCR 结果，找第一个匹配的文字
        for ocr_result in ocr_results:
            text = ocr_result.text
            if self._match_text(text, target_value, mode):
                # 将 OCR bbox（裁剪图内像素坐标）转为画布归一化坐标
                # bbox 是四角坐标 [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]
                xs = [p[0] for p in ocr_result.bbox]
                ys = [p[1] for p in ocr_result.bbox]
                if not xs or not ys:
                    continue
                min_x, max_x = min(xs), max(xs)
                min_y, max_y = min(ys), max(ys)

                # 裁剪图内像素 → 全图像素 → 画布归一化
                full_x1 = crop_x1 + min_x
                full_y1 = crop_y1 + min_y
                full_x2 = crop_x1 + max_x
                full_y2 = crop_y1 + max_y

                ratio_x1 = (full_x1 - canvas_px_x) / canvas_px_w
                ratio_y1 = (full_y1 - canvas_px_y) / canvas_px_h
                ratio_x2 = (full_x2 - canvas_px_x) / canvas_px_w
                ratio_y2 = (full_y2 - canvas_px_y) / canvas_px_h

                found = FoundRegion(
                    x_ratio=ratio_x1,
                    y_ratio=ratio_y1,
                    w_ratio=ratio_x2 - ratio_x1,
                    h_ratio=ratio_y2 - ratio_y1,
                    text=text,
                )
                logger.info(
                    f"frame_seq={self.last_capture_seq} find 命中: text={text!r} mode={mode} "
                    f"region=({ratio_x1:.3f},{ratio_y1:.3f},{ratio_x2 - ratio_x1:.3f},{ratio_y2 - ratio_y1:.3f})"
                )
                return found

        logger.debug(f"frame_seq={self.last_capture_seq} find 未命中: target={target_value!r} mode={mode}")
        return ""

    def ocr_region_blocks(
        self,
        scene_key: str,
        region_key: str,
        min_confidence: float | None = None,
        cleaning_group: str | None = None,
    ) -> list[dict]:
        """对指定区域做一次 OCR，返回该区域**所有**文字块（画布归一化坐标）。

        与 :meth:`find_text_in_region` 共用裁剪与坐标换算，但不做筛选——
        把区域内所有文字块原样返回，供上层按自定义规则匹配（例如剧情选项
        查表后定位应点击的那个选项，需要每个选项各自的 bbox）。

        Returns:
            ``[{"text", "confidence", "x_ratio", "y_ratio", "w_ratio", "h_ratio"}]``
        """
        img = self.capture_frame(source="ocr_region_blocks")
        if img is None:
            self._log_capture_failed("ocr_region_blocks", scene_key, [region_key])
            return []

        canvas = self._layout.get_canvas()
        regions = self._layout.get_scene_regions(scene_key)
        region = next((item for item in regions if item.key == region_key), None)
        if region is None:
            raise ValueError(f"区域 [{scene_key}].[{region_key}] 在当前布局不存在")

        height, width = img.shape[:2]
        canvas_px_x = canvas.x_ratio * width
        canvas_px_y = canvas.y_ratio * height
        canvas_px_w = canvas.w_ratio * width
        canvas_px_h = canvas.h_ratio * height
        if canvas_px_w <= 0 or canvas_px_h <= 0:
            return []
        crop_x1, crop_y1, crop_x2, crop_y2 = clip_roi(
            int(canvas_px_x + region.x_ratio * canvas_px_w),
            int(canvas_px_y + region.y_ratio * canvas_px_h),
            int(canvas_px_x + (region.x_ratio + region.w_ratio) * canvas_px_w),
            int(canvas_px_y + (region.y_ratio + region.h_ratio) * canvas_px_h),
            width, height,
        )
        crop = img[crop_y1:crop_y2, crop_x1:crop_x2]
        if crop.size == 0:
            logger.warning(f"ocr_region_blocks: 区域 [{scene_key}].[{region_key}] 裁剪为空")
            return []

        results = (
            self._ocr.recognize(crop, cleaning_group=cleaning_group)
            if cleaning_group
            else self._ocr.recognize(crop)
        )
        if min_confidence is not None:
            results = [item for item in results if item.confidence >= min_confidence]

        blocks: list[dict] = []
        for result in results:
            xs = [point[0] for point in result.bbox]
            ys = [point[1] for point in result.bbox]
            if not xs or not ys:
                continue
            full_x1 = crop_x1 + min(xs)
            full_y1 = crop_y1 + min(ys)
            full_x2 = crop_x1 + max(xs)
            full_y2 = crop_y1 + max(ys)
            blocks.append(
                {
                    "text": result.text,
                    "confidence": result.confidence,
                    "x_ratio": (full_x1 - canvas_px_x) / canvas_px_w,
                    "y_ratio": (full_y1 - canvas_px_y) / canvas_px_h,
                    "w_ratio": (full_x2 - full_x1) / canvas_px_w,
                    "h_ratio": (full_y2 - full_y1) / canvas_px_h,
                }
            )
        logger.debug(
            f"frame_seq={self.last_capture_seq} ocr_region_blocks "
            f"[{scene_key}].[{region_key}] 识别 {len(blocks)} 块"
        )
        return blocks


    def find_image_in_region(
        self,
        template_name: str,
        search_region: Region | None = None,
        min_score: float | None = None,
        record_w: int = 0,
        record_h: int = 0,
        allow_inverted: bool = False,
    ) -> FoundRegion | str:
        """在指定区域或全画布做模板定位，返回命中区域（画布归一化）或 ""

        模板来自 config/system/templates/<name>.png；布局绑定可提供录制画布尺寸。
        min_score 为 None 时用 DEFAULT_MIN_SCORE。
        """
        from ...core.recognizers.template_locator import (
            DEFAULT_MIN_SCORE,
            get_template_store,
            locate,
            resolution_scale,
            search_box,
            with_record_size,
        )

        tpl = get_template_store().get(template_name)
        if tpl is None:
            raise ValueError(tr("find: 模板 {name} 不存在（config/system/templates/）").format(name=template_name))
        tpl = with_record_size(tpl, record_w, record_h)

        img = self.capture_frame(source="find_image")
        if img is None:
            self._log_capture_failed("find")
            return ""

        canvas = self._layout.get_canvas()
        h, w = img.shape[:2]
        canvas_px_x = canvas.x_ratio * w
        canvas_px_y = canvas.y_ratio * h
        canvas_px_w = canvas.w_ratio * w
        canvas_px_h = canvas.h_ratio * h

        if search_region is not None:
            # 与 scan by image 同一套口径：round 取整 + 按模板尺寸外扩
            x1, y1, x2, y2, scale = search_box(img.shape, tpl, canvas, search_region)
        else:
            x1, y1 = int(canvas_px_x), int(canvas_px_y)
            x2, y2 = int(canvas_px_x + canvas_px_w) - 1, int(canvas_px_y + canvas_px_h) - 1
            scale = resolution_scale(int(round(canvas_px_w)), tpl.record_w)

        hit = locate(
            img, tpl, x1, y1, x2, y2, scales=(scale,),
            min_score=DEFAULT_MIN_SCORE if min_score is None else float(min_score),
            allow_inverted=allow_inverted,
        )
        if hit is None:
            logger.debug(f"frame_seq={self.last_capture_seq} find: 模板 {template_name} 未命中")
            return ""
        found = FoundRegion(
            x_ratio=(hit.cx - hit.w / 2 - canvas_px_x) / canvas_px_w,
            y_ratio=(hit.cy - hit.h / 2 - canvas_px_y) / canvas_px_h,
            w_ratio=hit.w / canvas_px_w,
            h_ratio=hit.h / canvas_px_h,
            text=template_name,
        )
        logger.info(
            f"frame_seq={self.last_capture_seq} find 命中模板: {template_name} score={hit.score:.3f} scale={hit.scale:.2f} "
            f"center=({found.center_ratios()[0]:.3f},{found.center_ratios()[1]:.3f})"
        )
        return found

    def match_region_templates(
        self,
        regions: list[Region],
        min_score: float | None = None,
        *,
        scene_key: str = "",
        scale_canvas_ratio: float = 1.0,
    ) -> str:
        """按顺序匹配各 Region 的布局模板，返回首个命中的 key 或空串。

        一次调用只截一帧；每张模板的搜索范围严格限制在自己的 Region 内。
        ``min_score`` 非空时覆盖各绑定保存的默认阈值。
        """
        from ...core.recognizers.template_locator import (
            get_template_store,
            locate_in_region,
            with_record_size,
        )

        for region in regions:
            if region.template is None:
                raise ValueError(
                    f"区域 [{scene_key}].[{region.key}] 未绑定模板")
        if not regions:
            return ""

        img = self.capture_frame(source="scan_by_image")
        if img is None:
            self._log_capture_failed(
                "scan by image", scene_key, [r.key for r in regions])
            return ""

        canvas = self._layout.get_canvas()
        store = get_template_store()

        for region in regions:
            binding = region.template
            assert binding is not None
            tpl = store.get(binding.name)
            if tpl is None:
                raise ValueError(
                    f"区域 [{scene_key}].[{region.key}] 的模板不存在: "
                    f"{binding.name}.png")
            tpl = with_record_size(
                tpl, binding.record_w, binding.record_h)
            threshold = binding.min_score if min_score is None else float(min_score)
            hit = locate_in_region(
                img, tpl, canvas, region, threshold,
                scale_canvas_ratio=scale_canvas_ratio,
                allow_inverted=binding.allow_inverted)
            if hit is not None:
                logger.info(
                    f"frame_seq={self.last_capture_seq} scan by image 命中: scene={scene_key} region={region.key} "
                    f"template={binding.name} score={hit.score:.3f} "
                    f"scale={hit.scale:.2f} inverted={hit.inverted}")
                return region.key
        return ""
