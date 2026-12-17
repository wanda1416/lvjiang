"""_ModuleControlMixin：import/def/call proc 与控制流 if/for/for-range/loop/label/goto"""

from typing import TYPE_CHECKING, Any

from lark import Token

if TYPE_CHECKING:
    from ._host import _ParserHost as _ModuleControlMixinBase
else:
    _ModuleControlMixinBase = object

from ...errors import WorkflowUserError
from ..ast_nodes import (
    Break,
    CallProc,
    Continue,
    For,
    ForRange,
    FuncCall,
    Global,
    Goto,
    If,
    Import,
    Label,
    Literal,
    Loop,
    ProcDef,
    Return,
    Timeline,
    TimelineEntry,
    Try,
    UntilLoop,
    VarRef,
    WhileLoop,
)


class _ModuleControlMixin(_ModuleControlMixinBase):
    """模块化（import/def/call proc）与控制流（if/for/loop/label/goto）回调"""

    # ─── 模块化：import / def / call proc ─────────────────

    def import_stmt(self, items):
        """import "path.wf" — 引入外部文件的 def 定义（路径不解码转义）"""
        path = self._unquote_raw(str(items[0]))
        return Import(path=path, line_no=self._line(items))

    def def_stmt(self, items):
        """def proc_name($p1, $p2) ... end — 定义子过程

        items 结构: NAME Token, [def_param_list], body_stmts...
        """
        name_token = items[0]
        name_line, name_col, name_end_col = self._token_span(name_token)
        params = []
        raw_body = []
        for item in items[1:]:
            if isinstance(item, list) and all(isinstance(p, str) for p in item):
                params = item  # def_param_list 返回 list[str]
            elif item is not None and not isinstance(item, Token):
                raw_body.append(item)
        # 展平语法糖产生的列表（click/drag + wait_clause）
        body = self._flatten_body(raw_body)
        return ProcDef(
            name=str(name_token), params=params, body=body,
            line_no=name_line, name_col=name_col, name_end_col=name_end_col,
        )

    def def_param_list(self, items):
        """$p1, $p2 → [str, str]"""
        return [str(p) for p in items]

    def def_param(self, items):
        """$NAME → str(NAME)"""
        return str(items[0])

    def call_proc_stmt(self, items):
        """call proc_name($arg1, "arg2", ...) [as $output] — 调用过程"""
        name_token = items[0]
        name_line, name_col, name_end_col = self._token_span(name_token)
        args = []
        output_var = None
        for item in items[1:]:
            if isinstance(item, list):
                args = item  # call_arg_list 返回 list
            elif isinstance(item, str) and not isinstance(item, Token):
                # call_output_as 返回 str（变量名）
                output_var = item
            elif item is not None and not isinstance(item, Token):
                args.append(item)
        return CallProc(
            name=str(name_token), args=args, output_var=output_var,
            line_no=self._line(items), name_line=name_line,
            name_col=name_col, name_end_col=name_end_col,
        )

    def call_proc_assign_stmt(self, items):
        """call $result = proc_name($arg1, "arg2", ...) [as $output] — 调用过程并绑定返回值"""
        # 语法: "call" "$" NAME "=" NAME "(" [call_arg_list] ")" [call_output_clause]
        # items: [result_var_name, proc_name, ...args, output_var?]
        result_var = str(items[0])
        name_token = items[1]
        name_line, name_col, name_end_col = self._token_span(name_token)
        args = []
        output_var = None
        for item in items[2:]:
            if isinstance(item, list):
                args = item  # call_arg_list 返回 list
            elif isinstance(item, str) and not isinstance(item, Token):
                # call_output_as 返回 str（变量名）
                output_var = item
            elif item is not None and not isinstance(item, Token):
                args.append(item)
        return CallProc(
            name=str(name_token), args=args, result_var=result_var,
            output_var=output_var, line_no=self._line(items),
            name_line=name_line, name_col=name_col, name_end_col=name_end_col,
        )

    def call_output_as(self, items):
        """as $output → str(变量名)"""
        return str(items[0])

    def call_arg_list(self, items):
        """参数列表 → list"""
        return [self._normalize_expr(item) for item in items]

    # ─── 控制流 ───────────────────────────────────────────

    @staticmethod
    def _flatten_body(items):
        """展平复合语句体中的列表（语法糖 click/drag + wait_clause 展开产生）"""
        result = []
        for item in items:
            if item is None or isinstance(item, Token):
                continue
            if isinstance(item, list):
                result.extend(item)
            else:
                result.append(item)
        return result

    def _single_guard(self, condition, body, line_no: int, what: str):
        """把「条件 + 一条语句」归一成与块式 if 相同的 AST。

        ``->`` 只是行内写法，不引入新的控制流节点：守卫与 ``if ... end``
        产出同一个 ``If``，所以引擎、引用收集、按 run_env 的静态剪枝都
        不需要为它加分支。
        """
        if not body:
            raise WorkflowUserError(f"{what}必须包含一条语句")
        return If(
            condition=condition,
            then_body=body,
            else_body=[],
            line_no=line_no,
        )

    def if_guard_stmt(self, items):
        """if <条件> -> <单行语句> → If(条件, [语句])。"""
        line_no = self._line(items)
        return self._single_guard(
            items[0], self._flatten_body(items[1:]), line_no, "if 单行守卫")

    def env_guard_stmt(self, items):
        """env:"desktop" -> <单行语句> → If(env("desktop"), [语句])。

        ``env:"x"`` 是 ``env("x")`` 的简写，与 ``if env("x") -> ...`` 同义。
        """
        line_no = self._line(items)
        env_name = self._unquote(str(items[0]))
        if not env_name:
            raise WorkflowUserError("env 单行守卫的环境名不能为空")
        condition = FuncCall(
            func_name="env",
            func_args=[Literal(value=env_name)],
            line_no=line_no,
        )
        return self._single_guard(
            condition, self._flatten_body(items[1:]), line_no, "env 单行守卫")

    def if_stmt(self, items):
        condition = items[0]
        then_body = []
        else_body = []
        in_else = False
        for item in items[1:]:
            if isinstance(item, tuple) and len(item) == 2 and item[0] == "else":
                in_else = True
                else_body = item[1]  # else_clause 已经过展平
            elif item is not None and not isinstance(item, Token):
                if in_else:
                    else_body.append(item)
                else:
                    then_body.append(item)
        # 展平语法糖产生的列表（click/drag + wait_clause）
        then_body = self._flatten_body(then_body)
        else_body = self._flatten_body(else_body)
        return If(condition=condition, then_body=then_body, else_body=else_body, line_no=self._line(items))

    def else_clause(self, items):
        """返回标记元组，便于 if_stmt 区分 then/else

        支持两种形式：
        - else + 语句块 → ("else", [stmt1, stmt2, ...])
        - else if（elif_clause）→ ("else", [If(...)])
        """
        body = [i for i in items if i is not None and not isinstance(i, Token)]
        return ("else", body)

    def elif_clause(self, items):
        """else if 子句 → 构造嵌套 If 节点，包装为 else body

        items: condition, [body_stmts...], [else_clause]
        返回 ("else", [If(...)]) 供 if_stmt 使用
        """
        condition = items[0]
        then_body = []
        else_body = []
        in_else = False
        for item in items[1:]:
            if isinstance(item, tuple) and len(item) == 2 and item[0] == "else":
                in_else = True
                else_body = item[1]
            elif item is not None and not isinstance(item, Token):
                if in_else:
                    else_body.append(item)
                else:
                    then_body.append(item)
        then_body = self._flatten_body(then_body)
        else_body = self._flatten_body(else_body)
        nested_if = If(condition=condition, then_body=then_body, else_body=else_body, line_no=self._line(items))
        return ("else", [nested_if])

    def for_stmt(self, items):
        var_name = items[0].name
        iterable = items[1]
        body = self._flatten_body(items[2:])
        # 若 for_iter 返回 ForRange，直接设置 body 并返回
        if isinstance(iterable, ForRange):
            return ForRange(var=var_name, start=iterable.start, end=iterable.end,
                           body=body, line_no=self._line(items))
        return For(var=var_name, iterable=iterable, body=body, line_no=self._line(items))

    def for_range(self, items):
        """[start...end] 闭区间范围迭代"""
        # items = [start_endpoint, RANGE_OP_token, end_endpoint]
        # 过滤掉 RANGE_OP token
        endpoints = [i for i in items if not isinstance(i, Token) or i.type != 'RANGE_OP']
        return ForRange(var="", start=endpoints[0], end=endpoints[1], line_no=self._line(items))

    def loop_count_stmt(self, items):
        count_val = items[0]
        count: Any
        if isinstance(count_val, (int, float)):
            count = int(count_val)  # number 规则产出 float，loop 需要 int
        elif isinstance(count_val, VarRef):
            count = count_val  # 变量引用，运行时解析
        else:
            count = count_val
        body = self._flatten_body(items[1:])
        return Loop(count=count, body=body, line_no=self._line(items))

    def loop_while_stmt(self, items):
        """loop while <condition> ... end — 条件循环（条件为真继续）"""
        condition = items[0]
        body = self._flatten_body(items[1:])
        return WhileLoop(condition=condition, body=body, line_no=self._line(items))

    def loop_until_stmt(self, items):
        """loop until <condition> ... end — 条件循环（条件为真退出）"""
        condition = items[0]
        body = self._flatten_body(items[1:])
        return UntilLoop(condition=condition, body=body, line_no=self._line(items))

    def break_stmt(self, items):
        return Break(line_no=self._line(items))

    def continue_stmt(self, items):
        """continue — 跳过当前迭代"""
        return Continue(line_no=self._line(items))

    def global_stmt(self, items):
        """global $name[, $name...] — 声明跨过程共享变量。"""
        return Global(
            names=[item.name for item in items if isinstance(item, VarRef)],
            line_no=self._line(items),
        )

    def return_stmt(self, items):
        """return [value] — 返回值可选"""
        if not items:
            value = None
        else:
            item = items[0]
            # STRING token 需要解包为 Literal
            if isinstance(item, Token) and item.type == 'STRING':
                value = Literal(value=self._unquote(str(item)))
            else:
                value = item
        return Return(value=value, line_no=self._line(items))

    def label_stmt(self, items):
        return Label(name=str(items[0]), line_no=self._line(items))

    def goto_stmt(self, items):
        return Goto(target=str(items[0]), line_no=self._line(items))

    # ─── 输入时间线：timeline ────────────────────

    def timeline_offset(self, items):
        return items[0]

    def timeline_env_guard(self, items):
        """if env("desktop") -> <输入语句> — 条目级环境守卫，返回给 timeline_entry"""
        func_name = str(items[0])
        if func_name != "env":
            raise WorkflowUserError(
                f'timeline 条目守卫只支持 if env("...") -> ...，不支持 {func_name}(...)'
            )
        env_name = self._unquote(str(items[1]))
        if not env_name:
            raise WorkflowUserError("timeline 条目的环境名不能为空")
        return ("timeline_env", env_name, items[2])

    def timeline_env_guard_legacy(self, items):
        """env:"desktop" -> <输入语句> — 旧式条目级环境守卫，返回给 timeline_entry"""
        env_name = self._unquote(str(items[0]))
        if not env_name:
            raise WorkflowUserError("timeline 条目的环境名不能为空")
        return ("timeline_env", env_name, items[1])

    def timeline_entry(self, items):
        """@<偏移> [env:"x" ->] <输入语句> — 一路输入在时间线上的起点"""
        offset, action = items[0], items[1]
        env_name = ""
        if (isinstance(action, tuple) and len(action) == 3
                and action[0] == "timeline_env"):
            _, env_name, action = action
        # 带 wait_clauses 的语句会被展开成 [waits..., action, waits...] 列表。
        # after wait 在块内是陷阱：时序由 @偏移 决定，写了也不会生效，
        # 而"写了没生效"比不支持更难发现。直接拒绝并指出该用什么。
        if isinstance(action, list):
            raise WorkflowUserError(
                f"第 {self._line(items)} 行：timeline 块内不能用 after wait，"
                "各路的起跑时刻由 @偏移 决定；要表达持续时长请用 hold"
            )
        return TimelineEntry(
            offset=offset, action=action, env=env_name,
            line_no=self._line(items))

    def timeline_stmt(self, items):
        """timeline ... end — 块内各路按偏移并发执行

        偏移在这里排序一次，执行期不再排——排序属于"这个块长什么样"，
        是解析产物的一部分。变量偏移无法在解析期比较，保持书写顺序。
        """
        entries = [i for i in items if isinstance(i, TimelineEntry)]
        if not entries:
            raise WorkflowUserError(
                f"第 {self._line(items)} 行：timeline 块不能为空")
        if all(isinstance(e.offset, (int, float)) for e in entries):
            entries.sort(key=lambda e: e.offset)
        return Timeline(entries=entries, line_no=self._line(items))

    # ─── 异常处理：try / catch ───────────────────

    def try_stmt(self, items):
        """try ... [catch $err ...] end — 异常处理

        items 结构: [body_stmts...], [catch_clause_tuple]
        catch_clause_tuple 形如 ("catch", err_var|None, catch_body_list)
        """
        body: list[Any] = []
        catch_body: list[Any] = []
        err_var = None
        for item in items:
            if item is None or isinstance(item, Token):
                continue
            if isinstance(item, tuple) and len(item) >= 1 and item[0] == "catch":
                # catch_clause 返回的元组
                err_var = item[1] if len(item) > 1 else None
                catch_body = item[2] if len(item) > 2 else []
            elif isinstance(item, list):
                # transformer 可能把语句体包装为列表，展平
                body.extend(item)
            else:
                body.append(item)
        body = self._flatten_body(body)
        catch_body = self._flatten_body(catch_body)
        return Try(body=body, catch_body=catch_body, err_var=err_var, line_no=self._line(items))

    def catch_clause(self, items):
        """catch [$err] ... — 返回元组供 try_stmt 消费

        items 结构: [var_ref]?, body_stmts...
        """
        err_var = None
        body = []
        for item in items:
            if item is None or isinstance(item, Token):
                continue
            if isinstance(item, VarRef):
                err_var = item.name
            elif isinstance(item, list):
                body.extend(item)
            else:
                body.append(item)
        body = self._flatten_body(body)
        return ("catch", err_var, body)
