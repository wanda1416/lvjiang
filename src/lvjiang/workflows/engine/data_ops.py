"""数据指令 Mixin：scan / recognize / collect / eval / call proc"""

from pathlib import Path
from typing import Any

from loguru import logger

from ...core.layout.coord_types import RectCoordRef
from ..grammar import (
    ArithOp,
    ByClause,
    CallProc,
    Collect,
    EntityRef,
    Eval,
    EvalFieldChainAssign,
    FieldAccess,
    Find,
    FuncCall,
    KeywordRef,
    Literal,
    PanelRef,
    Recognize,
    Scan,
    SubsceneEntityRef,
    VarRef,
)
from ..runtime_layout import (
    enabled_regions,
    require_enabled,
    resolve_subscene_instance,
    resolve_subscene_region,
    resolve_subscene_target_scene,
)
from ._host import _EngineMixinBase
from .signals import WorkflowUserError, _ReturnSignal

#: 过程调用嵌套上限。DSL 的过程调用没有递归保护时，互递归（a 调 b、b 调 a）
#: 会一路打到 Python 的 RecursionError —— 那时报错是引擎内部栈帧，既看不出
#: 是哪个 .wf 打转，也可能在解释器边缘留下半执行的按键状态。这里显式限深，
#: 超限按脚本错误上报。
_MAX_CALL_DEPTH = 64


class _DataOpsMixin(_EngineMixinBase):
    """数据指令执行：OCR/识别取数、collect 输出、eval 赋值、过程调用"""

    _base_dir: Path | None
    _debug_step_over_depth: int
    step_mode: bool

    def _resolve_literal(self, value) -> Any:
        """递归解析 literal 内的 VarRef/FieldAccess/Literal（用于 default 的 dict/list）

        dict/list 的 value 可能包含 VarRef、FieldAccess 或 Literal，需要递归解析。
        其他类型（str/int/float/bool/None）直接返回。

        ``Literal`` 这一支不能漏：dict/list 字面量的**标量**元素在解析阶段就被
        包成了 ``Literal`` 节点（见 grammar 的 dict_val_* / list_item_* 规则），
        漏掉它 ``default $d = {"a": true}`` 存进变量表的会是 ``Literal(value=True)``
        这个 AST 节点本身，而不是 ``True``。后果很隐蔽——节点对象恒为真值，
        ``if $d.a`` 无论写 true 还是 false 都成立，开关型默认值会全部失效。
        （``eval`` 走的是另一条求值路径，没有这个问题，所以只有 ``default`` 中招。）
        """
        if isinstance(value, dict):
            return {k: self._resolve_literal(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._resolve_literal(item) for item in value]
        if isinstance(value, (VarRef, FieldAccess)):
            return self._resolve(value)
        if isinstance(value, Literal):
            return value.value
        return value

    def _dynamic_field_keys(self, region_var) -> list[str]:
        """[scene].$var 动态区域 → 字段 key 列表

        变量未定义/为空时 str(None) 会变成 "None" 这种永远查不到的假 key，
        识别层只能报「区域未绑定坐标」，看不出根因是变量没值，故先拦一道。
        """
        region_key = self._resolve(region_var)
        if region_key is None or region_key == "" or region_key == []:
            desc = getattr(region_var, "name", region_var)
            raise WorkflowUserError(f"动态区域 ${desc} 取到空值，无法定位区域")
        if isinstance(region_key, list):
            # 列表变量：展开为多字段 key
            return [str(k) for k in region_key]
        return [str(region_key)]

    def _resolve_min_confidence(self, where) -> float | None:
        """解析 where 子句中的置信度阈值，返回 float 或 None（无 where 子句）"""
        if where is None:
            return None
        val = self._resolve(where.min_confidence)
        if val is None:
            return None
        return float(val)

    def _whole_panel_key(self, scene: str, field_keys, by, verb: str) -> str | None:
        """单一 key 且指向 panel（而非 region）时返回 panel key，否则 None

        region 与 panel 同名时 region 优先（保持既有语义）。
        """
        if not field_keys or len(field_keys) != 1:
            return None
        key = str(field_keys[0])
        if any(r.key == key for r in self._layout.get_scene_regions(scene)):
            return None
        if self._find_panel_in_layout(scene, key) is None:
            return None
        return key

    def _exec_scan(self, node: Scan):
        # PanelRef: panel cell 级 OCR（单格或范围）
        if isinstance(node.scene, PanelRef):
            ref = node.scene
            if isinstance(ref.row, tuple) or isinstance(ref.col, tuple):
                self._scan_panel_range(node)
            else:
                self._scan_panel_cell(node)
            return
        if isinstance(node.scene, SubsceneEntityRef):
            self._scan_subscene(node)
            return
        # 解析场景名（可能是 str 或 VarRef）
        scene_ref = node.scene.scene if isinstance(node.scene, EntityRef) else node.scene
        if isinstance(scene_ref, VarRef):
            scene = self.variables.get(scene_ref.name, "")
        else:
            scene = str(scene_ref)
        field_keys = None
        if node.fields:
            field_keys = [self._resolve(f) for f in node.fields]
        elif node.region_var:
            # 动态 region：[scene].$var → 解析变量值
            field_keys = self._dynamic_field_keys(node.region_var)
        var_name = node.target.name if isinstance(node.target, VarRef) else str(node.target)
        min_conf = self._resolve_min_confidence(node.where)

        if node.by is not None and node.by.match_mode == "image":
            self._scan_regions_by_image(
                scene, field_keys, var_name, min_confidence=min_conf)
            return

        # 单一 key 指向 panel → 整面板逐格 OCR（$var.[行].[列] 取值）
        panel_key = self._whole_panel_key(scene, field_keys, node.by, "scan")
        if panel_key is not None:
            if node.by is not None:
                # 整面板 + by：返回首个命中的行列 {row, col}
                self._scan_panel_by(scene, panel_key, var_name, node.by, min_confidence=min_conf, cleaning_group=node.cleaning_group)
            else:
                self._scan_panel_whole(scene, panel_key, var_name, min_confidence=min_conf, cleaning_group=node.cleaning_group)
            return

        if node.by is not None:
            # ── by 子句：短路 OCR，返回字段名 str ──
            by_clause: ByClause = node.by
            target_value = self._resolve(by_clause.target)
            kwargs: dict[str, Any] = {"min_confidence": min_conf}
            if node.cleaning_group is not None:
                kwargs["cleaning_group"] = node.cleaning_group
            matched_key = self._ensure_workflow().ocr_scene_by(
                scene, field_keys or [], target_value, by_clause.match_mode,
                **kwargs)
            self.variables[var_name] = matched_key  # str（命中字段名或 ""）
        else:
            kwargs = {"min_confidence": min_conf}
            if node.cleaning_group is not None:
                kwargs["cleaning_group"] = node.cleaning_group
            ocr_result = self._ensure_workflow().ocr_scene(
                scene, field_keys, **kwargs)
            self.variables[var_name] = ocr_result  # dict
            # 存 region 元数据，供 click [scene].$key 解析坐标
            regions = self._layout.get_scene_regions(scene)
            if field_keys:
                regions = [r for r in regions if r.key in field_keys]
            else:
                regions = enabled_regions(regions)
            self._coord_meta[var_name] = {r.key: r for r in regions}

    def _scan_subscene(self, node: Scan) -> None:
        ref = node.scene
        scene = str(self._resolve(ref.scene))
        reference = str(self._resolve(ref.reference))
        entity = str(self._resolve(ref.entity))
        target_scene = resolve_subscene_target_scene(scene, reference)
        region = resolve_subscene_region(
            self._layout, scene, reference, entity)
        var_name = node.target.name if isinstance(node.target, VarRef) else str(node.target)
        min_conf = self._resolve_min_confidence(node.where)
        workflow = self._ensure_workflow()
        if node.by is not None and node.by.match_mode == "image":
            if region.template is None:
                raise WorkflowUserError(
                    f"区域 [{target_scene}].[{entity}] 未绑定模板")
            try:
                instance = resolve_subscene_instance(
                    self._layout, scene, reference)
                self.variables[var_name] = workflow.match_region_templates(
                    [region], min_score=min_conf, scene_key=target_scene,
                    scale_canvas_ratio=instance.w_ratio)
            except ValueError as exc:
                raise WorkflowUserError(str(exc)) from exc
            self._coord_meta[var_name] = {entity: region}
        elif node.by is not None:
            target = self._resolve(node.by.target)
            kwargs: dict[str, Any] = {
                "min_confidence": min_conf,
                "regions_override": [region],
            }
            if node.cleaning_group is not None:
                kwargs["cleaning_group"] = node.cleaning_group
            self.variables[var_name] = workflow.ocr_scene_by(
                target_scene, [entity], target, node.by.match_mode,
                **kwargs)
        else:
            kwargs = {
                "min_confidence": min_conf,
                "regions_override": [region],
            }
            if node.cleaning_group is not None:
                kwargs["cleaning_group"] = node.cleaning_group
            self.variables[var_name] = workflow.ocr_scene(
                target_scene, [entity], **kwargs)
            self._coord_meta[var_name] = {entity: region}

    def _scan_regions_by_image(
        self, scene: str, field_keys: list[str] | None, var_name: str,
        *, min_confidence: float | None,
    ) -> None:
        """执行 Region 布局绑定模板匹配；Panel 不参与。"""
        all_regions = self._layout.get_scene_regions(scene)
        if field_keys:
            by_key = {r.key: r for r in all_regions}
            regions = []
            for key in field_keys:
                region = by_key.get(key)
                if region is None:
                    if self._find_panel_in_layout(scene, key) is not None:
                        raise WorkflowUserError(
                            f"scan by image 不支持 Panel: [{scene}].[{key}]")
                    raise WorkflowUserError(
                        f"scan by image: 区域 [{scene}].[{key}] 未绑定坐标")
                require_enabled(region, scene, "region")
                if region.template is None:
                    raise WorkflowUserError(
                        f"区域 [{scene}].[{key}] 未绑定模板")
                regions.append(region)
        else:
            # 整场景形式只检查启用且声明了模板绑定的 Region。
            regions = [r for r in enabled_regions(all_regions)
                       if r.template is not None]
        try:
            result = self._ensure_workflow().match_region_templates(
                regions, min_score=min_confidence, scene_key=scene)
        except ValueError as exc:
            raise WorkflowUserError(str(exc)) from exc
        self.variables[var_name] = result
        self._coord_meta[var_name] = {r.key: r for r in regions}

    def _exec_recognize(self, node: Recognize):
        """执行 recognize：匹配场景字段，并可经 ``with`` 转换 rich 结果。"""
        # with 子句必须配合 as rich 使用
        if node.with_func is not None and not node.rich:
            var_desc = node.target.name if isinstance(node.target, VarRef) else str(node.target)
            raise WorkflowUserError(
                f"'with' 子句必须与 'as rich' 搭配使用，"
                f"请改为 'as rich ${var_desc} with ...'"
            )
        # PanelRef: panel cell 级参考图识别（单格或范围）
        if isinstance(node.scene, PanelRef):
            ref = node.scene
            if isinstance(ref.row, tuple) or isinstance(ref.col, tuple):
                self._recognize_panel_range(node)
            else:
                self._recognize_panel_cell(node)
            return
        if isinstance(node.scene, SubsceneEntityRef):
            self._recognize_subscene(node)
            return
        # 解析场景名（可能是 str 或 VarRef）
        scene_ref = node.scene.scene if isinstance(node.scene, EntityRef) else node.scene
        if isinstance(scene_ref, VarRef):
            scene = self.variables.get(scene_ref.name, "")
        else:
            scene = str(scene_ref)
        var_name = node.target.name if isinstance(node.target, VarRef) else str(node.target)
        field_keys = None
        if node.fields:
            field_keys = [self._resolve(f) for f in node.fields]
        elif node.region_var:
            # 动态 region：[scene].$var → 解析变量值
            field_keys = self._dynamic_field_keys(node.region_var)

        # 解析可选的 group 子句
        group = None
        if node.group is not None:
            group = self._resolve(node.group)
        min_conf = self._resolve_min_confidence(node.where)

        # 单一 key 指向 panel → 整面板逐格参考图识别
        panel_key = self._whole_panel_key(scene, field_keys, node.by, "recognize")
        if panel_key is not None:
            if node.by is not None:
                # 整面板 + by：返回首个命中的行列 {row, col}。
                self._recognize_panel_by(scene, panel_key, var_name, node.by, group=group, min_confidence=min_conf)
            else:
                self._recognize_panel_whole(scene, panel_key, var_name, group=group, min_confidence=min_conf, rich=node.rich, with_func=node.with_func)
            return

        if node.by is not None:
            # ── by 子句：参考图匹配，返回 slot 名 str ──
            by_clause: ByClause = node.by
            target_value = self._resolve(by_clause.target)
            matched_slot = self._ensure_workflow().recognize_references_by(
                scene, field_keys or [], target_value, by_clause.match_mode,
                group=group, min_confidence=min_conf, full=by_clause.full,
            )
            self.variables[var_name] = matched_slot  # str（命中 slot 名或 ""）
        elif node.rich:
            # ── rich 模式：返回包含输入/输出元数据和插件解析字段的富 dict ──
            rich_result, region_map = self._ensure_workflow().recognize_references_rich(
                scene, field_keys, group=group, min_confidence=min_conf,
                with_func=node.with_func,
            )
            self.variables[var_name] = rich_result      # {slot_key: enriched_dict}
            self._coord_meta[var_name] = region_map     # {slot_key: Region}
        else:
            ref_result, region_map = self._ensure_workflow().recognize_references(
                scene, field_keys, group=group, min_confidence=min_conf,
            )
            self.variables[var_name] = ref_result       # {slot_key: "参考图标识"}
            self._coord_meta[var_name] = region_map     # {slot_key: Region}

    def _recognize_subscene(self, node: Recognize) -> None:
        ref = node.scene
        scene = str(self._resolve(ref.scene))
        reference = str(self._resolve(ref.reference))
        entity = str(self._resolve(ref.entity))
        target_scene = resolve_subscene_target_scene(scene, reference)
        region = resolve_subscene_region(
            self._layout, scene, reference, entity)
        var_name = node.target.name if isinstance(node.target, VarRef) else str(node.target)
        group = self._resolve(node.group) if node.group is not None else None
        min_conf = self._resolve_min_confidence(node.where)
        workflow = self._ensure_workflow()
        if node.by is not None:
            target = self._resolve(node.by.target)
            self.variables[var_name] = workflow.recognize_references_by(
                target_scene, [entity], target, node.by.match_mode,
                group=group, min_confidence=min_conf, full=node.by.full,
                regions_override=[region])
        elif node.rich:
            rich_result, region_map = workflow.recognize_references_rich(
                target_scene, [entity], group=group,
                min_confidence=min_conf, with_func=node.with_func,
                regions_override=[region])
            self.variables[var_name] = rich_result
            self._coord_meta[var_name] = region_map
        else:
            ref_result, region_map = workflow.recognize_references(
                target_scene, [entity], group=group,
                min_confidence=min_conf, regions_override=[region])
            self.variables[var_name] = ref_result
            self._coord_meta[var_name] = region_map

    def _exec_collect(self, node: Collect):
        """collect <expression> [as "label" | as $alias_var] — 将值存入输出 dict"""
        if isinstance(node.source, VarRef):
            var_name = node.source.name
            if var_name not in self.variables:
                logger.warning(f"collect: 变量 ${var_name} 未定义，跳过")
                return
            value = self.variables[var_name]  # 可能是 None（null）
            default_key = var_name
        elif isinstance(node.source, FieldAccess):
            value = self._resolve(node.source)
            # 默认 key 取最后一级字段名（如 session.equipped → "equipped"）
            fn = node.source.field_name
            if isinstance(fn, str):
                default_key = fn
            elif isinstance(fn, Literal):
                default_key = str(fn.value)
            else:
                default_key = self._field_path(node.source)
        elif isinstance(node.source, Literal):
            value = node.source.value
            default_key = "value"
        else:
            value = self._resolve(node.source)
            default_key = "value"
        # 解析 key：优先 alias_var（动态），其次 alias（静态），最后 default_key
        if node.alias_var:
            key = self.variables.get(node.alias_var.name, default_key)
        elif node.alias:
            key = node.alias
        else:
            key = default_key
        self.output[key] = value
        logger.debug(f"collect: {key} = {value}")

    def _exec_eval(self, node: Eval):
        # 字面量赋值快捷路径：eval $var = "str" | 123 | -1.5
        if node.func_name == "__literal__":
            lit_val = node.func_args[0].value
            if node.target is not None:
                self.variables[node.target] = lit_val
                logger.debug(f"eval: {node.target} = {lit_val!r}")
            return

        # 空字典初始化：eval $var = {}（兼容旧规则）
        if node.func_name == "__empty_dict__":
            if node.target is not None:
                self.variables[node.target] = {}
                logger.debug(f"eval: {node.target} = {{}}")
            return

        # 字典字面量：eval $var = {"k": v, ...}
        if node.func_name == "__dict__":
            raw_dict = node.func_args[0]
            dict_val = {k: self._resolve(v) for k, v in raw_dict.items()}
            if node.target is not None:
                self.variables[node.target] = dict_val
                logger.debug(f"eval: {node.target} = {dict_val!r}")
            return

        # 列表赋值：eval $var = ["a", "b", $c]
        if node.func_name == "__list__":
            if node.target is not None:
                list_val = [self._resolve(item) for item in node.func_args]
                self.variables[node.target] = list_val
                logger.debug(f"eval: {node.target} = {list_val!r}")
            return

        # 范围元组赋值：eval $var = (1, 2) 或 $var = (1, 2)
        # 注：range_literal 现已改为返回 TupleLiteral，此路径从解析器侧已不可达，
        # 保留作为防御性兼容，以防旧版本 AST 序列化数据流入
        if node.func_name == "__range__":
            if node.target is not None:
                range_val = node.func_args[0].value  # (float, float)
                self.variables[node.target] = range_val
                logger.debug(f"eval: {node.target} = {range_val!r}")
            return

        # 泛化元组赋值：eval $var = ($a, $b) / eval $var = (1, $b)
        if node.func_name == "__tuple__":
            if node.target is not None:
                tuple_val = tuple(self._resolve(elem) for elem in node.func_args)
                # (x, y, w, h) 四元数值 → 矩形坐标（脚本工作台画布框出来的区域），
                # 与 [scene].[region] 求值结果同型，可 click / 喂图色函数
                if len(tuple_val) == 4 and all(
                    isinstance(v, (int, float)) and not isinstance(v, bool) for v in tuple_val
                ):
                    x, y, w, h = (float(v) for v in tuple_val)
                    self.variables[node.target] = RectCoordRef(cx=x + w / 2, cy=y + h / 2, w=w, h=h)
                    logger.debug(f"eval: {node.target} = rect({x}, {y}, {w}, {h})")
                    return
                self.variables[node.target] = tuple_val
                logger.debug(f"eval: {node.target} = {tuple_val!r}")
            return

        # 默认值赋值：default $var = value — 仅当变量未从外部传入时才赋值
        if node.func_name == "__default__":
            if node.target is not None and node.target not in self.variables:
                default_val = self._resolve(node.func_args[0])
                self.variables[node.target] = default_val
                logger.debug(f"default: {node.target} = {default_val!r}")
            return

        # 表达式赋值：eval $var = $dict.$key | $other_var
        if node.func_name == "__expr__":
            expr_node = node.func_args[0]
            if isinstance(expr_node, FieldAccess):
                val = self._eval_field_raw(expr_node)
            else:
                val = self._resolve(expr_node)
            if node.target is not None:
                self.variables[node.target] = val
                logger.debug(f"eval: {node.target} = {val!r}")
            return

        # 算术表达式赋值：eval $var = $a + $b * 2
        if node.func_name == "__arith__":
            arith_node = node.func_args[0]
            val = self._eval_arith(arith_node) if isinstance(arith_node, ArithOp) else self._resolve_arith(arith_node)
            if node.target is not None:
                self.variables[node.target] = val
                logger.debug(f"eval: {node.target} = {val!r}")
            return

        # 函数调用路径
        result = self._call_func_from_eval(node)

        if node.target is not None:
            self.variables[node.target] = result
            logger.debug(f"eval: {node.target} = {result}")
        else:
            logger.debug(f"eval: {node.func_name}(...) = {result} (返回值未使用)")

    def _exec_eval_field_assign(self, node: EvalFieldChainAssign):
        """eval $dict.key = value 或 eval session.key = value — 字段赋值

        支持 VarRef 根（$dict.key）和 KeywordRef 根（session.key / context.key）。

        写路径只接受字典：列表的下标可读（``_eval_field_raw`` 支持 ``$list[0]``），
        但不可写。过去越界写入只打一条 error 日志、旧值原地不动，脚本看起来像
        赋值成功；现在一律抛 ``WorkflowUserError``，让失败当场可见。
        """
        field_chain = self._extract_field_chain(node.target)
        path = ".".join(str(f) for f in field_chain)

        # 第一个字段是变量名或关键字名
        root_name = field_chain[0]
        container: Any
        if root_name == "session":
            container = self.session
        elif root_name == "context":
            container = self.context
        else:
            container = self.variables.get(root_name)
        if not isinstance(container, dict):
            raise WorkflowUserError(
                f"不能对 ${path} 做字段赋值：${root_name} 的值是 "
                f"{type(container).__name__}，不是字典。"
                "字段赋值只能写字典；列表请用 append() 追加")

        # 遍历到倒数第二个字段，获取父字典
        current = container
        for field_name in field_chain[1:-1]:
            if not isinstance(current, dict):
                raise WorkflowUserError(
                    f"不能对 ${path} 做字段赋值：路径上的 {field_name!r} 处在 "
                    f"{type(current).__name__} 里，不是字典，无法继续下钻。"
                    "字段赋值只能写字典；列表请用 append() 追加")
            next_val = current.get(field_name)
            if next_val is None:
                # 自动创建空字典
                next_val = {}
                current[field_name] = next_val
            current = next_val

        if not isinstance(current, dict):
            raise WorkflowUserError(
                f"不能对 ${path} 做字段赋值：写入目标是 "
                f"{type(current).__name__}，不是字典。"
                "字段赋值只能写字典；列表请用 append() 追加")

        final_field = field_chain[-1]
        if not isinstance(final_field, str):
            raise WorkflowUserError(
                f"不能对 ${path} 做字段赋值：字典的 key 必须是字符串，"
                f"这里解析出 {type(final_field).__name__}。"
                f'请改写为 $var."{final_field}" 或先把 key 转成字符串')

        # 解析右侧值：FuncCall 调用函数，空 dict 初始化，其余统一走 _resolve
        # （_resolve 覆盖 VarRef / Literal / FieldAccess，后者用于 $a.b = $c.d.e）
        if isinstance(node.value, FuncCall):
            value = self._call_func(node.value)
        elif isinstance(node.value, dict):
            value = {k: self._resolve(v) for k, v in node.value.items()}
        else:
            value = self._resolve(node.value)
        current[final_field] = value
        logger.debug(f"eval: {path} = {value!r}")

    def _extract_field_chain(self, node: FieldAccess) -> list:
        """从 FieldAccess 节点提取字段名链

        支持 VarRef / KeywordRef 作为根。返回的链第一个元素是变量名或关键字名。

        动态字段名（$dict.$key 形式）解析出的值必须已经是 str——dict key
        跟 JSON object key 一样只应该是字符串，这里不做 int/float 隐式转
        str（那是读路径 _eval_field_raw 专门为 $var.[3] 这种字面量按行列
        取值设计的兼容行为，写路径没有理由静默模仿）。$key 想用数值构造，
        脚本自己显式转（如 `eval $key = "" + $rows`），类型一目了然，也
        不会在 dict 里意外留下一个字符串以外的 key。

        动态字段名不是 str 时直接抛错：写路径不能静默丢掉这次写入。
        """
        chain = []
        current = node
        while isinstance(current, FieldAccess):
            fn = current.field_name
            if isinstance(fn, str):
                chain.append(fn)
            elif isinstance(fn, VarRef):
                dynamic_key = self.variables.get(fn.name, "")
                if not isinstance(dynamic_key, str):
                    raise WorkflowUserError(
                        f"不能对 $var 做字段赋值：动态字段名 ${fn.name} 的值是 "
                        f"{type(dynamic_key).__name__}（{dynamic_key!r}）。"
                        f"字典 key 必须是字符串，请先显式转换"
                        f'（如 eval ${fn.name}_key = "" + ${fn.name}）')
                chain.append(dynamic_key)
            elif isinstance(fn, Literal):
                chain.append(fn.value)
            elif isinstance(fn, KeywordRef):
                chain.append(fn.name)
            current = current.root
        # 最底层是 VarRef（变量名）或 KeywordRef（关键字名）
        if isinstance(current, VarRef):
            chain.append(current.name)
        elif isinstance(current, KeywordRef):
            chain.append(current.name)
        chain.reverse()
        return chain

    def _call_func(self, node: FuncCall):
        """执行函数调用并返回结果"""
        resolved_args = [self._resolve(arg) for arg in node.func_args]
        return self._ensure_workflow().call_function(node.func_name, resolved_args, engine=self)

    def _call_func_from_eval(self, node: Eval):
        """从 Eval 节点执行函数调用"""
        resolved_args = [self._resolve(arg) for arg in node.func_args]
        return self._ensure_workflow().call_function(node.func_name, resolved_args, engine=self)

    def _exec_call_proc(self, node: CallProc):
        """call proc_name($arg1, "arg2", ...) [as $output] — 调用子过程

        变量隔离：save/restore caller variables。
        output 隔离：save/restore caller output，子过程的 collect 写入隔离的 output。
        session/context/_coord_meta 共享引用，不隔离。
        return 在过程中 = 退出过程（捕获 _ReturnSignal）。
        若指定 result_var，则将返回值绑定到该变量。
        若指定 output_var，则将子过程的 output dict 绑定到该变量。
        """
        proc_def = self._procs.get(node.name)
        if proc_def is None:
            logger.error(f"call: 未定义的过程 {node.name}")
            return
        if len(node.args) > len(proc_def.params):
            # 多写的实参过去被静默丢弃：脚本看着能跑，实际调用的是另一个语义。
            # 少写实参则保持原样——库里大量 `call is_in_main_page()` 调用
            # 就是靠形参缺失时读作 null 的约定在跑，收紧它会打断既有脚本。
            raise WorkflowUserError(
                f"call {node.name}: 最多接受 {len(proc_def.params)} 个实参，"
                f"实际写了 {len(node.args)} 个（第 {node.line_no} 行）")
        logger.debug(f"--- call {node.name}({len(node.args)} args) ---")
        # 1. 先在调用方作用域中解析参数值
        resolved_args = []
        for i in range(len(proc_def.params)):
            if i < len(node.args):
                resolved_args.append(self._resolve(node.args[i]))
            # 未传参数保持未定义状态（访问时返回 null）
        # 2. 执行过程体（变量/output 隔离）。单步模式把 call 当成一个原子
        # 语句：调用行只停一次，过程体（包括来自 import 的过程）不再逐行暂停或
        # 把其源文件行号错误映射到当前编辑器。
        step_over = self.step_mode
        if step_over:
            self._debug_step_over_depth += 1
        try:
            return_value, callee_output = self._run_proc(proc_def, resolved_args)
        finally:
            if step_over:
                self._debug_step_over_depth -= 1
        # 3. 绑定返回值到调用方变量
        if node.result_var is not None:
            self.variables[node.result_var] = return_value
        # 4. 绑定子过程 output 到调用方变量
        if node.output_var is not None:
            self.variables[node.output_var] = callee_output

    def _run_proc(self, proc_def, resolved_args: list):
        """执行过程体并返回 (return_value, callee_output)，变量/output 隔离

        call 语句与 call_subcall（Python 桥）共用的过程执行核心：
        子过程从干净变量表与空 output 开始，结束后恢复调用方快照。

        过程体内的 replay input_trace 等相对路径引用须相对过程自身
        所在文件解析，而不是调用方所在文件——过程可能来自 import 引入
        的另一个 .wf，所以执行期间临时把 _base_dir 切到 proc_sources
        记录的定义文件目录（_proc_sources 未命中时保持调用方当前值，
        兼容测试直接构造 ProcDef 而不经过 loaded_procs 注册的场景）。
        """
        # 调用前先提交调用方对全局变量的最新写入；子过程从共享全局值
        # 加形参开始，普通变量仍保持完全隔离。
        if self._call_depth >= _MAX_CALL_DEPTH:
            raise WorkflowUserError(
                f"过程调用嵌套超过 {_MAX_CALL_DEPTH} 层（当前进入 {proc_def.name}）："
                "疑似递归未收敛，请检查过程的互相调用")
        self._call_depth += 1
        self._sync_global_variables()
        saved_vars = self.variables
        saved_output = dict(self.output)
        self.variables = dict(self._global_variables)
        self.output = {}  # type: ignore[var-annotated]  # 子过程从空 output 开始
        saved_base_dir = self._base_dir
        proc_source = self._proc_sources.get(proc_def.name)
        if proc_source is not None:
            self._base_dir = Path(proc_source).parent
        return_value = None
        try:
            # 绑定参数（使用预解析的值）
            for i, param_name in enumerate(proc_def.params):
                if i < len(resolved_args):
                    self.variables[param_name] = resolved_args[i]
            # 执行过程体（return = 退出过程）
            try:
                self._exec_body(proc_def.body)
            except _ReturnSignal as e:
                return_value = e.value  # 捕获返回值
        finally:
            self._call_depth -= 1
            # 先提交子过程对全局变量的写入，再恢复调用方局部变量并注入
            # 全局最新值。即便过程通过 return 或异常退出，全局写入也不丢失。
            callee_output = dict(self.output)
            self._sync_global_variables()
            self.variables = saved_vars
            self._apply_global_variables()
            self.output = saved_output
            self._base_dir = saved_base_dir
        return return_value, callee_output

    def _exec_find(self, node: Find):
        """find [scene].[area] as $var by ... [where ...] — 在指定区域或全画布 OCR 搜索目标文字

        与 scan/recognize 共享 scene_target + by_clause 语义。
        未找到时变量存入空字符串 ""（falsy），可用 if $var 判断。
        支持 region 和 panel 作为搜索区域（两者都有矩形坐标，对 find 等价）。
        """
        from ...core.layout.models import Region

        # 解析 by 子句（必填）：匹配模式 + 搜索目标
        by_clause: ByClause = node.by
        match_mode = by_clause.match_mode
        min_conf = self._resolve_min_confidence(node.where)

        # 解析搜索区域（支持 region 和 panel）
        search_region: Region | None = None
        if isinstance(node.search_scene, VarRef) and node.search_region is None:
            area = self.variables.get(node.search_scene.name)
            if isinstance(area, RectCoordRef):
                if area.w <= 0 or area.h <= 0:
                    raise WorkflowUserError("find: 矩形搜索范围宽高必须大于零")
                search_region = Region(
                    key="", x_ratio=area.cx - area.w / 2, y_ratio=area.cy - area.h / 2,
                    w_ratio=area.w, h_ratio=area.h,
                )
            elif not isinstance(area, str) or not area:
                raise WorkflowUserError("find: 独立搜索范围变量必须是矩形坐标")
        if node.search_scene is not None and node.search_region is not None:
            # 解析场景名
            if isinstance(node.search_scene, VarRef):
                scene = self.variables.get(node.search_scene.name, "")
            else:
                scene = str(node.search_scene)
            # 解析区域名
            if isinstance(node.search_region, VarRef):
                region_key = self.variables.get(node.search_region.name, "")
            else:
                region_key = str(node.search_region)
            # 先查 region（region 优先），再查 panel
            regions = self._layout.get_scene_regions(scene)
            region_map = {r.key: r for r in regions}
            if region_key in region_map:
                search_region = require_enabled(
                    region_map[region_key], scene, "region"
                )
            else:
                # 尝试作为 panel 查找
                panel_obj = self._find_panel_in_layout(scene, region_key)
                if panel_obj is not None:
                    # Panel 转 Region：只取矩形坐标，忽略 rows/cols
                    search_region = Region(
                        key=panel_obj.key,
                        x_ratio=panel_obj.x_ratio,
                        y_ratio=panel_obj.y_ratio,
                        w_ratio=panel_obj.w_ratio,
                        h_ratio=panel_obj.h_ratio,
                    )
                else:
                    raise WorkflowUserError(
                        f"find: 搜索区域 [{scene}].[{region_key}] 在当前布局未绑定坐标"
                    )

        # 执行搜索：by image → 模板定位；其余 → OCR 文字搜索
        if match_mode == "image":
            (match_target, binding_score,
             record_w, record_h, allow_inverted) = self._resolve_find_image_target(
                by_clause.target)
            result = self._ensure_workflow().find_image_in_region(
                match_target, search_region,
                min_score=binding_score if min_conf is None else min_conf,
                record_w=record_w, record_h=record_h,
                allow_inverted=allow_inverted,
            )
        else:
            match_target = self._resolve(by_clause.target)
            result = self._ensure_workflow().find_text_in_region(
                match_target, match_mode, search_region,
                min_confidence=min_conf, cleaning_group=node.cleaning_group,
            )
        # 结果存入变量：FoundRegion（找到）或 ""（未找到，falsy）
        self.variables[node.var_name] = result

    def _resolve_find_image_target(
        self, target,
    ) -> tuple[str, float | None, int, int, bool]:
        """解析 find 模板来源；Region 即便 disabled 也可作为纯模板载体。

        按名引用（字符串 / 变量）时没有布局绑定，录制尺寸要从别处取——见
        :meth:`_named_template_record`，否则换分辨率就会静默失配。
        """
        if not isinstance(target, EntityRef):
            name = str(self._resolve(target))
            record_w, record_h = self._named_template_record(name)
            return name, None, record_w, record_h, False
        scene = target.scene
        key = target.entity
        region = next(
            (item for item in self._layout.get_scene_regions(scene)
             if item.key == key),
            None,
        )
        if region is None:
            raise WorkflowUserError(
                f"find: 模板来源 Region [{scene}].[{key}] 在当前布局未绑定")
        if region.template is None:
            raise WorkflowUserError(
                f"find: 模板来源 Region [{scene}].[{key}] 未绑定模板")
        return (
            region.template.name, region.template.min_score,
            region.template.record_w, region.template.record_h,
            region.template.allow_inverted,
        )

    def _named_template_record(self, name: str) -> tuple[int, int]:
        """按名模板的录制尺寸：索引 → 当前布局里同名绑定 → 未登记(0, 0)。

        ``templates.yaml`` 只登记没有布局绑定的普通分组模板；布局分组的尺寸权威在
        Layout 绑定里，所以按名引用它们时从**当前布局**取——脚本本来就只在特定布局
        下跑，跨布局换算没有意义。两处都没有就返回 0，维持"按原始像素匹配"的旧行为。
        """
        from ...core.recognizers.template_locator import normalize_template_name
        from ...core.templates import load_index

        try:
            base = normalize_template_name(name)
        except ValueError:
            return 0, 0
        entry = load_index().get(base) or {}
        width = int(entry.get("record_w") or 0)
        height = int(entry.get("record_h") or 0)
        if width > 0 and height > 0:
            return width, height

        regions = getattr(self._layout, "regions", None)
        if isinstance(regions, dict):
            for scene_regions in regions.values():
                for region in scene_regions:
                    binding = getattr(region, "template", None)
                    if (binding is not None and binding.name == base
                            and binding.record_w > 0 and binding.record_h > 0):
                        return int(binding.record_w), int(binding.record_h)
        return 0, 0
