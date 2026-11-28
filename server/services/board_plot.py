# -*- coding: utf-8 -*-
"""黑板图形 DSL：校验 + 采样（B 期 2026-11-04；三期扩容 11-04 晚）。

小智云端大脑经 board_draw 工具传来结构化图形描述，本模块负责：
- 安全解析函数表达式（手写递归下降，绝不 eval——大脑内容不可信）；
- 曲线采样（默认区间自动取样，含渐近线断线处理）；
- 数轴 / 点线几何 / 统计图 / 框图流程图的引用、范围与布局校验（三期扩容）；
- 产出纯数据渲染契约（可 JSON 序列化、无 HTML），前端 SVG 直接映射。

校验口径与讲义卡一致：超限/非法 **拒收** 并回指导语，逼大脑自己修正，
不上半残图形。这是「黑板禁文字墙后必须能画」的图形侧生命线。

渲染契约（data 字段，前端 tb_charts.js 直接映射到 ECharts/rough）：
三期起所有图统一附带：
  marks: [{name,x,y,step}]  可被 board_highlight point=N 激光指认的命名标记；
  step_total: int           分步作图总步数（reveal=N 只显 step<=N 的元素）。
四期起 marks 允许可没有坐标（自动布局的树/桑基/漏斗/极坐标）：此时带 item=系列或节点名，
  前端改走 ECharts highlight（高亮该名字）而不是移动激光笔。
坐标空间：function/numberline/geometry/stats(bar|line|scatter|box|histogram)/unitcircle/
  timeline 为数据坐标；pie/diagram(barmodel) 的 marks 为归一偏移；diagram 为 360x240 像素空间。
  function:   {"plot_type","x_range","y_range","curves":[{expr,segs}],
               "guides":[{x1,y1,x2,y2,label,step}],
               "shades":[{x0,x1,upper[[x,y]],lower[[x,y]],label,step}],   ← 不等式/曲边面积
               "tangents":[{x,y,k,seg,label,step}],"marks","step_total"}   ← 切线与导数
  numberline: {"plot_type","range","points":[{v,label,step}],
               "intervals":[{from,to,label,step}],"marks","step_total"}
  geometry:   {"plot_type","view"(等比),"points"(可 mid:["B","C"] 派生中点，坐标服务端算),
               "segments","circles",
               "polygons","angles","ticks","dims","notes","marks","step_total"}
  stats:      {"plot_type":"stats","shape":"bar|pie|line|scatter|box|histogram", ...,
               scatter 可带 "trend":{"kind","a","b","c","seg","equation"}，
               "marks","step_total"}；多系列散点每系列名字必填真术语、
               每系列至少一个点带 label（v0.2.7 标注纪律）；marks 前几位是
               系列级（带 series=N，指整组）。
               八期起系列/扇区可带 "color":"黄|蓝|粉|浅绿|紫|橙|红|深绿"（受控调色板，
               契约回写 hex+中文名，前端照契约上色；不写=按系列序取色，观感不变）
  diagram:    {"plot_type":"diagram","shape":"flow|barmodel"|"tree"(root 嵌套)
               |"sankey"(nodes+links)|"funnel"(slices), "marks","step_total"}
  mermaid:    {"plot_type":"mermaid","diagram":正字图型,"code":纠偏后的 DSL 全文,
               "lines":非空行数}（思路图：渲染面在前端 mermaid-js vendor，服务端只过
               图型白名单/尺寸/危险语法闸；不支持 step/reveal/marks 分步与指认）
  polar:      {"plot_type":"polar","theta_range","curves":[{name,segs:[[r,deg]]}],"marks","step_total"}
  unitcircle: {"plot_type":"unitcircle","radius","show":["sin","cos","tan"],
               "rays":[{deg,x,y,sin,cos,label,lines:[{kind,from,to}],step}],"marks","step_total"}
  timeline:   {"plot_type":"timeline","range","events":[{t,label,note,side,step}],"marks","step_total"}
"""
from __future__ import annotations

import json
import math
import re

# ---------------------------------------------------------------- 限制常量
_EXPR_MAX = 60            # 单条表达式字符上限
_CURVES_MAX = 3           # 函数曲线最多几条
_SAMPLES = 121            # 每条曲线采样点数（奇数，含中点）
_X_SPAN_MAX = 200.0       # 函数 x 区间跨度上限
_NL_POINTS_MAX = 16       # 数轴标注点上限
_NL_IV_MAX = 6            # 数轴区间上限
_GEO_POINTS_MAX = 12
_GEO_SEGS_MAX = 12
_GEO_CIRCLES_MAX = 4
_COORD_MAX = 100.0        # 几何坐标绝对值上限
_LABEL_MAX = 10           # 标注字符上限（要装得下「结构化学习」这类真实术语）

# 三期扩容闸（与二期同风格：超限拒收+中文指导）
_MARKS_MAX = 8            # 函数图可命名标记数
_MARK_NAME_MAX = 8
_GUIDES_MAX = 6           # 函数图辅助线/垂线数
_GEO_POLY_MAX = 4         # 多边形数
_GEO_ANG_MAX = 6          # 角弧/直角记号数
_GEO_TICK_MAX = 4         # 平行相等记号组数
_GEO_DIM_MAX = 4          # 尺寸标注数
_GEO_NOTE_MAX = 4         # 文字注记数
# geometry 合法输入字段全集（中位线定理「只点点不连线」事故）：白名单外的键过去被
# 静默忽略——老师用 elements 当线段数组，点画上去了、线全丢了还报成功。现拒收并给写法。
# 评审 Major：不收 view/marks/step_total——builder 不读它们（返回时自动派生），
# 写进来同样是「写了也丢」，一律拒收告知。
_GEO_KEYS = {"plot_type", "points", "segments", "circles", "polygons",
             "angles", "ticks", "dims", "notes", "relations"}
_GEO_REL_MAX = 8                  # 关系声明最多 8 条
_REL_KINDS = {"parallel", "perpendicular", "equal", "collinear", "midpoint"}
_NOTE_TEXT_MAX = 12
_STATS_CAT_MAX = 8        # 统计图类别数
_STATS_SERIES_MAX = 3
_STATS_SLICES_MAX = 8     # 饼图扇区数
_SCATTER_PTS_MAX = 30     # 散点每系列上限
_DIAG_NODES_MAX = 8
_DIAG_EDGES_MAX = 12
_BAR_PARTS_MAX = 6        # 线段图（bar model）分段数
_SPEC_JSON_MAX = 4000     # spec 序列化总字符闸（四期图型变复杂，仍远小于工具描述的入参闸）
# 等比投影宽高比：与前端可绘区严格同例（viewBox 360x240 四周 PAD=14 → 332x212），
# 评审 Minor-6：写死 1.5 会让圆/直角被纵向拉伸 ~4%，记号「看着不像 90°」。
_ASPECT = 332.0 / 212.0
_STEP_MAX = 60            # 分步作图步数上限

_FUNCS = {
    "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan,
    "sqrt": math.sqrt, "abs": abs,
    "ln": math.log, "log": math.log10, "exp": math.exp,
}
_CONSTS = {"pi": math.pi, "e": math.e}


# ---------------------------------------------------------------- 表达式解析
# 词法 + 递归下降：expr := term (+|- term)*；term := unary ((*|/|隐式乘) unary)*
# unary := -unary | power；power := atom (^unary)?；atom := 数|x|常量|func(...)|(...)
# 隐式乘允许 "2x" "3sin(x)" "(x+1)(x-1)"——大脑最常写的省略形式。

class _ExprError(ValueError):
    pass


def _tokenize(s: str) -> list[str]:
    toks, i = [], 0
    while i < len(s):
        c = s[i]
        if c.isspace():
            i += 1
            continue
        if c.isdigit() or c == '.':
            j = i
            while j < len(s) and (s[j].isdigit() or s[j] == '.'):
                j += 1
            toks.append(s[i:j])
            i = j
            continue
        if c.isalpha():
            j = i
            while j < len(s) and s[j].isalpha():
                j += 1
            toks.append(s[i:j].lower())
            i = j
            continue
        if c in "+-*/^()," :
            toks.append(c)
            i += 1
            continue
        raise _ExprError(f"表达式里有不支持的字符「{c}」")
    if len(toks) > 100:
        raise _ExprError("表达式太复杂（超 100 个词符），拆成多条简单曲线")
    return toks


class _Parser:
    def __init__(self, toks):
        self.t = toks
        self.i = 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def eat(self, expect=None):
        c = self.peek()
        if c is None:
            raise _ExprError("表达式意外结束")
        if expect is not None and c != expect:
            raise _ExprError(f"期望「{expect}」，实际是「{c}」")
        self.i += 1
        return c

    def parse(self):
        f = self.expr()
        if self.peek() is not None:
            raise _ExprError(f"「{self.peek()}」后面读不懂了")
        return f

    def expr(self):
        node = self.term()
        while self.peek() in ("+", "-"):
            op = self.eat()
            node = (op, node, self.term())
        return node

    def term(self):
        node = self.unary()
        while True:
            c = self.peek()
            if c in ("*", "/"):
                self.eat()
                node = (c, node, self.unary())
            elif c is not None and c not in ("+", "-", ")", "^") :
                # 隐式乘：后继是 数字/标识符/(  例如 2x、3sin(x)、(x+1)(x-1)
                node = ("*", node, self.unary())
            else:
                return node

    def unary(self):
        if self.peek() == "-":
            self.eat()
            return ("neg", self.unary())
        if self.peek() == "+":
            self.eat()
            return self.unary()
        return self.power()

    def power(self):
        node = self.atom()
        if self.peek() == "^":
            self.eat()
            node = ("^", node, self.unary())  # 右结合
        return node

    def atom(self):
        c = self.peek()
        if c is None:
            raise _ExprError("表达式不完整")
        if c == "(":
            self.eat()
            node = self.expr()
            self.eat(")")
            return node
        if c[0].isdigit() or c == ".":
            self.eat()
            try:
                return ("num", float(c))
            except ValueError:
                raise _ExprError(f"数字「{c}」写得不合法") from None
        # 标识符：x / 常量 / 函数调用
        self.eat()
        if c == "x":
            return ("x",)
        if c in _CONSTS:
            return ("num", _CONSTS[c])
        if c in _FUNCS:
            self.eat("(")
            arg = self.expr()
            self.eat(")")
            return ("call", c, arg)
        raise _ExprError(f"不认识「{c}」：expr 写函数右半边（y=x² 就写 x^2，别把 y= 写进来），"
                         "只能用 x、pi、e 和 sin cos tan sqrt abs ln log exp")


def _eval_node(node, x: float) -> float:
    k = node[0]
    if k == "num":
        return node[1]
    if k == "x":
        return x
    if k == "neg":
        return -_eval_node(node[1], x)
    if k == "call":
        return _FUNCS[node[1]](_eval_node(node[2], x))
    a = _eval_node(node[1], x)
    b = _eval_node(node[2], x)
    if k == "+":
        return a + b
    if k == "-":
        return a - b
    if k == "*":
        return a * b
    if k == "/":
        return a / b if b != 0 else math.nan
    if k == "^":
        try:
            return a ** b
        except (OverflowError, ValueError, ZeroDivisionError):
            return math.nan
    raise _ExprError("内部错误：未知运算")


def compile_expr(s: str):
    """表达式字符串 → f(x) 闭包。非法抛 _ExprError（带大脑能懂的中文指导）。"""
    s = (s or "").strip().replace("**", "^").replace("×", "*").replace("÷", "/")
    if not s:
        raise _ExprError("表达式为空")
    if len(s) > _EXPR_MAX:
        raise _ExprError(f"表达式超长（>{_EXPR_MAX}字符），拆简单点")
    tree = _Parser(_tokenize(s)).parse()
    return lambda x: _eval_node(tree, x)


# ---------------------------------------------------------------- 数值小工具

def _num(v, name):
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise _ExprError(f"{name} 必须是数字（写成 3、1.5 这样的纯数；文字描述放 label）") from None
    if not math.isfinite(f):
        raise _ExprError(f"{name} 不是有限数字")
    return f


def _label(v, name):
    s = str(v or "").strip()
    return s[:_LABEL_MAX]


# 占位名闸门：「节点1/步二/第3层」这类假名画上板就是噪音——空名与占位格式一起拒，
# 当场回指导逼大脑写真实术语（与本文件「超限拒收+中文指导」同一哲学）。
_PH_NAME_RE = re.compile(
    r"^(?:"
    r"(?:节点|步骤|步|环节|类|系列)\s*[0-9〇一二三四五六七八九十两]+"
    r"|第\s*[0-9〇一二三四五六七八九十两]+\s*(?:件|项|层|段|步|题|类)"
    r")$")


def _named(v, what, i, max_len=_LABEL_MAX, ex="「回归」「分类」「结构化学习」"):
    """语义名字槽（树/流程节点、扇区、事件、类别…）：空名或占位名拒收。
    拒收必递出路（2026-11-24 验收三轮：实弹课三次拒收后老师直接弃图干讲——
    只指出错不告诉去哪找料，反馈环在弱模型这里断掉）。"""
    s = str(v or "").strip()[:max_len]
    if not s:
        raise _ExprError(f"{what} {i} 的名字不能空：写讲解里的真实术语（如{ex}），"
                         f"「{what}N」这类占位名不上板；不知道填什么就再调一次 "
                         f"get_lesson_material 重取课文，从课文里挑名词当名字")
    if _PH_NAME_RE.match(s):
        raise _ExprError(f"{what}「{s}」是占位名，图上看不出在讲什么："
                         f"改用讲解内容的真名字（如{ex}）；可从 "
                         f"get_lesson_material 重取的课文里挑名词")
    return s


def _pair(v, name):
    if not (isinstance(v, (list, tuple)) and len(v) == 2):
        raise _ExprError(f"{name} 要写成 [最小值, 最大值]")
    a, b = _num(v[0], f"{name} 左端"), _num(v[1], f"{name} 右端")
    if a >= b:
        raise _ExprError(f"{name} 要满足 左端 < 右端")
    return [a, b]


def _step_of(el, default):
    """元素 step 字段：省略=自动顺序号；显式=1~上限整数（分步作图用）。"""
    s = (el or {}).get("step")
    if s is None:
        return int(default)
    try:
        s = int(s)
    except (TypeError, ValueError, OverflowError):
        raise _ExprError("step 要写成整数（第几步出现，从 1 起）") from None
    if not 1 <= s <= _STEP_MAX:
        raise _ExprError(f"step 要在 1~{_STEP_MAX} 之间")
    return s


def _fit_aspect(xmin, xmax, ymin, ymax):
    """等比投影视窗：按前端 360x240 画布比例（_ASPECT）扩边，
    几何图角度/直角记号才不视觉上「不像 90°」，圆不会被拉扁。"""
    sx, sy = xmax - xmin, ymax - ymin
    cx, cy = (xmin + xmax) / 2, (ymin + ymax) / 2
    if sx <= 1e-9:
        sx = 1.0
    if sy <= 1e-9:
        sy = 1.0
    if sx / sy < _ASPECT:
        sx = sy * _ASPECT
    else:
        sy = sx / _ASPECT
    return {"xmin": round(cx - sx / 2, 3), "xmax": round(cx + sx / 2, 3),
            "ymin": round(cy - sy / 2, 3), "ymax": round(cy + sy / 2, 3)}


# ---------------------------------------------------------------- 函数图求解小工具
# marks（命名标记）与 guides（辅助线）都在后端算成数据坐标：
# 前端零数学，指认 laser 点直接取 marks[i] 坐标映射。

def _sample_fn(f, xr, n=601):
    d = (xr[1] - xr[0]) / (n - 1)
    xs, ys = [], []
    for k in range(n):
        x = xr[0] + k * d
        try:
            y = float(f(x))
        except Exception:  # noqa: BLE001 采样点函数异常按无定义处理
            y = math.nan
        xs.append(x)
        ys.append(y if math.isfinite(y) else math.nan)
    return xs, ys


def _find_root(f, xr):
    """区间内找 f=0 的根（采样符号变化 + 二分细化）；找不到回 None。"""
    xs, ys = _sample_fn(f, xr)
    for k in range(len(xs) - 1):
        y0, y1 = ys[k], ys[k + 1]
        if math.isnan(y0) or math.isnan(y1):
            continue
        if y0 == 0.0:
            return xs[k]
        if y0 * y1 < 0:
            a, b, fa = xs[k], xs[k + 1], y0
            for _ in range(50):
                m = (a + b) / 2
                try:
                    fm = float(f(m))
                except Exception:  # noqa: BLE001
                    break
                if not math.isfinite(fm):
                    break
                if fm == 0.0 or b - a < 1e-9:
                    return m
                if fa * fm < 0:
                    b = m
                else:
                    a, fa = m, fm
            return (a + b) / 2
    return None


def _fn_curve_idx(v, n, d=0, what="marks.curve"):
    try:
        i = int(v if v is not None else d)
    except (TypeError, ValueError, OverflowError):
        raise _ExprError(f"{what} 是曲线序号，写 0 起的整数") from None
    if not 0 <= i < n:
        raise _ExprError(f"{what}={i} 超出曲线数（共 {n} 条）")
    return i


def _fn_marks(fns, xr, ms):
    """函数图命名标记。三种写法（择一）：
      {name,curve,x}             线上点（y 由曲线算出）
      {name,curve,at:"root|max|min"}  零点/区间最大/区间最小
      {name,curve1,curve2}       两曲线交点
    """
    if not isinstance(ms, list):
        raise _ExprError('marks 要写成数组：[{"name":"A","curve":0,"x":1}]')
    if len(ms) > _MARKS_MAX:
        raise _ExprError(f"函数图标记最多 {_MARKS_MAX} 个，先标最关键的")
    out = []
    for m in ms:
        m = m or {}
        name = str(m.get("name") or "").strip()[:_MARK_NAME_MAX] or f"标记{len(out) + 1}"
        at = str(m.get("at") or "").strip().lower()
        if at in ("", "root", "max", "min") and m.get("x") is not None and not at:
            i = _fn_curve_idx(m.get("curve"), len(fns))
            x = _num(m.get("x"), "标记 x")
            try:
                y = float(fns[i](x))
            except Exception:  # noqa: BLE001
                y = math.nan
            if not math.isfinite(y):
                raise _ExprError(f"曲线 {i} 在 x={x} 处没有值，标记放不住")
        elif at in ("root", "zero"):
            i = _fn_curve_idx(m.get("curve"), len(fns))
            x = _find_root(fns[i], xr)
            if x is None:
                raise _ExprError(f"曲线 {i} 在区间内找不到零点；可直接写 {{name,curve,x}} 定点")
            y = 0.0
        elif at in ("max", "min"):
            i = _fn_curve_idx(m.get("curve"), len(fns))
            xs, ys = _sample_fn(fns[i], xr)
            valid = [(x, y) for x, y in zip(xs, ys) if math.isfinite(y)]
            if not valid:
                raise _ExprError(f"曲线 {i} 在区间内没有有效点")
            x, y = (max if at == "max" else min)(valid, key=lambda t: t[1])
        elif m.get("curve1") is not None and m.get("curve2") is not None:
            i = _fn_curve_idx(m.get("curve1"), len(fns), 0)
            j = _fn_curve_idx(m.get("curve2"), len(fns), 1)
            if i == j:
                raise _ExprError("交点的 curve1/curve2 不能是同一条曲线")
            x = _find_root(lambda t: fns[i](t) - fns[j](t), xr)
            if x is None:
                raise _ExprError(f"曲线 {i} 与 {j} 在区间内没有交点")
            y = float(fns[i](x))
            if not math.isfinite(y):
                raise _ExprError("交点处曲线值无效，换区间试试")
        else:
            raise _ExprError('每个标记写 {name,curve,x}（线上点）、'
                             '{name,curve,at:"root|max|min"}（零点/峰谷）或 '
                             '{name,curve1,curve2}（交点）之一')
        out.append({"name": name, "x": round(x, 4), "y": round(y, 4),
                    "step": len(out) + 1})
    return out


def _fn_guides(gs, marks):
    """辅助线：{mark,to:"x|y"}=标记落到坐标轴的垂线；或 {x1,y1,x2,y2,label} 任意虚线。"""
    if not isinstance(gs, list):
        raise _ExprError('guides 要写成数组：[{"mark":"A","to":"x"}]')
    if len(gs) > _GUIDES_MAX:
        raise _ExprError(f"辅助线最多 {_GUIDES_MAX} 条")
    by = {m["name"]: m for m in marks}
    out, n = [], len(marks)
    for g in gs:
        g = g or {}
        label = _label(g.get("label"), "")
        if g.get("mark") is not None:
            ref = str(g.get("mark"))
            if ref not in by:
                raise _ExprError(f"垂线引用了未定义标记「{ref}」（现有：{'、'.join(by) or '无'}）")
            m = by[ref]
            to = str(g.get("to") or "x").strip().lower()
            if to == "x":
                x1, y1, x2, y2 = m["x"], m["y"], m["x"], 0.0
            elif to == "y":
                x1, y1, x2, y2 = m["x"], m["y"], 0.0, m["y"]
            else:
                raise _ExprError('垂线 to 只能写 "x"（落到 x 轴）或 "y"（落到 y 轴）')
        else:
            x1 = _num(g.get("x1"), "辅助线 x1")
            y1 = _num(g.get("y1"), "辅助线 y1")
            x2 = _num(g.get("x2"), "辅助线 x2")
            y2 = _num(g.get("y2"), "辅助线 y2")
            if (x1, y1) == (x2, y2):
                raise _ExprError("辅助线两端不能重合")
        n += 1
        out.append({"x1": round(x1, 4), "y1": round(y1, 4),
                    "x2": round(x2, 4), "y2": round(y2, 4),
                    "label": label, "step": n})
    return out


# ------------------------------------------------- 阴影区域与切线（四期扩容 2026-11-05）

_SHADES_MAX = 4           # 阴影/面积区域块数
_SHADE_SAMPLES = 41       # 区域上下边界采样点数
_TANGENTS_MAX = 3         # 切线条数


def _shade_bound(fns, v, a, b, what):
    """区域边界："axis"（y=0）| "curve:i"（曲线索引）。返回等间距点列，无效点拒收。"""
    if v is None:
        v = "axis"
    s = str(v).strip().lower()
    pts = []
    step = (b - a) / (_SHADE_SAMPLES - 1)
    for k in range(_SHADE_SAMPLES):
        x = a + k * step
        if s == "axis":
            y = 0.0
        elif s.startswith("curve:"):
            i = _fn_curve_idx(s[6:], len(fns), 0, what="区域边界")
            try:
                y = float(fns[i](x))
            except Exception:  # noqa: BLE001
                y = math.nan
            if not math.isfinite(y):
                raise _ExprError(f"阴影区域的 {what}=曲线 {i} 在 x={round(x, 3)} 处没有值，缩小区域区间")
        else:
            raise _ExprError(f'{what} 只写成 "axis" 或 "curve:序号"（如 "curve:0"），你写的是「{v}」')
        pts.append([round(x, 4), round(y, 4)])
    return pts


def _fn_shades(fns, xr, shs, start_step):
    """阴影/面积区域（不等式表示域、曲边图形面积）。写法：
    {x_from,x_to,top:"curve:0",bottom:"axis",label}；top/bottom 缺省为 curve:0 / axis。"""
    if not isinstance(shs, list):
        raise _ExprError('shades 要写成数组：[{"x_from":0,"x_to":1,"top":"curve:0","bottom":"axis"}]')
    if len(shs) > _SHADES_MAX:
        raise _ExprError(f"阴影区域最多 {_SHADES_MAX} 块，一张图只涂当前要讲的那块")
    out, n = [], start_step
    for sh in shs:
        sh = sh or {}
        a = _num(sh.get("x_from"), "区域 x_from")
        b = _num(sh.get("x_to"), "区域 x_to")
        if b - a < 1e-9:
            raise _ExprError(f"区域要满足 x_from < x_to（{a}→{b} 不行）")
        if not (xr[0] <= a and b <= xr[1]):
            raise _ExprError(f"区域 [{a},{b}] 超出 x_range {xr}")
        n += 1
        out.append({"x0": round(a, 4), "x1": round(b, 4),
                    "upper": _shade_bound(fns, sh.get("top") if sh.get("top") is not None
                                           else "curve:0", a, b, "top"),
                    "lower": _shade_bound(fns, sh.get("bottom") if sh.get("bottom") is not None
                                           else "axis", a, b, "bottom"),
                    "label": _label(sh.get("label"), ""), "step": n})
    return out


def _deriv(f, x):
    """中心差分导数（只用于画切线，不声称精确）。异常/非有限 → None。"""
    h = max(abs(x) * 1e-5, 1e-5)
    try:
        return (f(x + h) - f(x - h)) / (2 * h)
    except Exception:  # noqa: BLE001
        return None


def _fn_tangents(fns, xr, tans, marks, start_step):
    """切线（导数几何意义）：{curve,x,label[,len]}。同时产出一个可激光指认的切点标记。"""
    if not isinstance(tans, list):
        raise _ExprError('tangents 要写成数组：[{"curve":0,"x":1,"label":"切线"}]')
    if len(tans) > _TANGENTS_MAX:
        raise _ExprError(f"切线最多 {_TANGENTS_MAX} 条")
    out, n = [], start_step
    for t in tans:
        t = t or {}
        i = _fn_curve_idx(t.get("curve"), len(fns), 0, what="切线 curve")
        x0 = _num(t.get("x"), "切点 x")
        if not (xr[0] <= x0 <= xr[1]):
            raise _ExprError(f"切点 x={x0} 超出 x_range {xr}")
        try:
            y0 = float(fns[i](x0))
        except Exception:  # noqa: BLE001
            y0 = math.nan
        k = _deriv(fns[i], x0)
        if not math.isfinite(y0) or k is None or not math.isfinite(k):
            raise _ExprError(f"曲线 {i} 在 x={x0} 处不可导或无定义，换个切点")
        span = (xr[1] - xr[0]) * 0.18
        if abs(k) > 1e4:                       # 近竖直：改纵向延伸
            x1, x2 = x0, x0
            y1, y2 = y0 - span, y0 + span
        else:
            x1, x2 = x0 - span, x0 + span
            y1, y2 = y0 - k * span, y0 + k * span
        n += 1
        name = _label(t.get("label"), "") or f"切{len(out) + 1}"
        out.append({"x": round(x0, 4), "y": round(y0, 4), "k": round(k, 4),
                    "seg": [[round(x1, 4), round(y1, 4)], [round(x2, 4), round(y2, 4)]],
                    "label": name, "step": n})
        marks.append({"name": name, "x": round(x0, 4), "y": round(y0, 4), "step": n})
    return out


# ------------------------------------------------- 极坐标 / 单位圆 / 时间轴（四期新增图型）

_POLAR_MAX = 3
_POLAR_SAMPLES = 121
_UC_ANGLES_MAX = 4
_UC_SHOW = ("sin", "cos", "tan")
_TL_EVENTS_MAX = 8


def _build_polar(spec: dict):
    """极坐标曲线：expr 里的 x = 极角（度），值是半径 r；配 theta_range=[0,360]。
    输出 pts=[[r, deg]]，前端直接喂 ECharts 极坐标系列（角度轴=deg）。"""
    tr = _pair(spec.get("theta_range") or [0, 360], "theta_range")
    if tr[1] - tr[0] <= 0 or tr[1] - tr[0] > 1440:
        raise _ExprError("theta_range 要写成起点到更大的终点（最多扫两圈 1440°）")
    curves = spec.get("curves")
    if not isinstance(curves, list) or not curves:
        raise _ExprError('极坐标图至少一条曲线：[{"expr":"1+cos(x)"}]（x=角度，值=半径）')
    if len(curves) > _POLAR_MAX:
        raise _ExprError(f"极坐标曲线最多 {_POLAR_MAX} 条")
    out, step, marks = [], 0, []
    for cv in curves:
        expr = (cv or {}).get("expr")
        if not isinstance(expr, str):
            raise _ExprError('每条曲线要 {"expr":"2sin(x)"} 这样写（x 是角度度数）')
        f = compile_expr(expr)
        pts, cur = [], []
        d = (tr[1] - tr[0]) / (_POLAR_SAMPLES - 1)
        for k in range(_POLAR_SAMPLES):
            deg = tr[0] + k * d
            try:
                r = float(f(math.radians(deg)))
            except Exception:  # noqa: BLE001
                r = math.nan
            if not math.isfinite(r) or abs(r) > 1e4:
                if cur:
                    pts.append(cur)
                cur = []
                continue
            cur.append([round(r, 4), round(deg, 3)])
        if cur:
            pts.append(cur)
        if not pts:
            raise _ExprError(f"曲线「{expr}」在这个 theta_range 内没有有效点，换个角度区间")
        step += 1
        name = _label((cv or {}).get("name"), "") or f"曲线{len(out) + 1}"
        out.append({"expr": expr.strip(), "name": name, "segs": pts, "step": step})
        if len(marks) < _MARKS_MAX:
            r0, deg0 = pts[0][-1][0], pts[0][-1][1]
            marks.append({"name": name, "x": None, "y": None, "r": r0, "deg": deg0,
                          "item": name, "step": step})
    return {"plot_type": "polar", "theta_range": tr, "curves": out,
            "marks": marks, "step_total": step}


def _build_unitcircle(spec: dict):
    """单位圆与三角函数线：angles=[30,120]（度数，≤4 个），show=["sin","cos","tan"]。
    数据坐标就是直角坐标（圆半径 1），激光笔可直接落到终边点。"""
    ang = spec.get("angles") or []
    if not isinstance(ang, list) or not ang:
        raise _ExprError('单位圆要写 angles：[{"angles":[30,120],"show":["sin","cos"]}]')
    if len(ang) > _UC_ANGLES_MAX:
        raise _ExprError(f"单位圆终边最多 {_UC_ANGLES_MAX} 条，一条一条讲")
    show = spec.get("show") or ["sin", "cos"]
    if not isinstance(show, list):
        raise _ExprError('show 要写成数组：["sin","cos","tan"]')
    bad = [s for s in show if str(s).strip().lower() not in _UC_SHOW]
    if bad:
        raise _ExprError(f"三角函数线只支持 sin/cos/tan，你写了「{bad[0]}」")
    show = [str(s).strip().lower() for s in show]
    rays, marks, c = [], [], 0
    for a in ang:
        deg = _num(a if not isinstance(a, dict) else a.get("deg"), "终边角度")
        if abs(deg) > 3600:
            raise _ExprError("终边角度绝对值超 3600°，先化到一圈以内")
        lab = _label(a.get("label"), "") if isinstance(a, dict) else ""
        rad = math.radians(deg)
        x, y = math.cos(rad), math.sin(rad)
        rx, ry = round(x, 4), round(y, 4)
        c += 1
        ray = {"deg": round(deg, 3), "x": rx, "y": ry,
               "sin": ry, "cos": rx, "label": lab or f"{round(deg, 1)}°",
               "step": c, "lines": []}
        if "sin" in show:
            ray["lines"].append({"kind": "sin", "from": [rx, 0.0], "to": [rx, ry]})
        if "cos" in show:
            # 余弦线（课本口径）：在 x 轴上从原点到 (cos, 0)
            ray["lines"].append({"kind": "cos", "from": [0.0, 0.0], "to": [rx, 0.0]})
        if "tan" in show:
            if abs(x) < 1e-6:
                raise _ExprError(f"角度 {deg}° 的终边接近竖直，正切线放不住，换一个角度或去掉 tan")
            ty = round(math.tan(rad), 4)
            # 板面可视 y 约 ±1.2：正切值出画就截到画内，免得一条粉笔线甩到黑板外
            if abs(ty) > 1.15:
                ty = 1.15 if ty > 0 else -1.15
            ray["lines"].append({"kind": "tan", "from": [1.0, 0.0], "to": [1.0, ty]})
        rays.append(ray)
        marks.append({"name": ray["label"], "x": rx, "y": ry, "step": c})
    return {"plot_type": "unitcircle", "radius": 1.0, "show": show, "rays": rays,
            "marks": marks, "step_total": c}


def _build_timeline(spec: dict):
    """时间轴：events=[{t, label, note}]（≤8 件），t 用数值（年份/秒/编号均可）。
    数据坐标 x=t、y=0；事件卡片上/下交替（side）避免重叠。"""
    evs = spec.get("events") or []
    if not isinstance(evs, list) or len(evs) < 2:
        raise _ExprError('时间轴至少两个事件：[{"t":1912,"label":"民国"},{...}]')
    if len(evs) > _TL_EVENTS_MAX:
        raise _ExprError(f"时间轴最多 {_TL_EVENTS_MAX} 个事件，挑最关键的")
    rng = spec.get("range")
    out, ts = [], []
    for i, ev in enumerate(evs):
        ev = ev or {}
        if isinstance(ev, str):   # 裸字符串事件（"1912 民国成立"）：当 label，序号自动（2026-11-25 宽容收编）
            ev = {"label": ev}
        if not isinstance(ev, dict):
            raise _ExprError('时间轴事件要写成 {"t":1912,"label":"民国成立"} 这样的对象')
        tv = ev.get("t", ev.get("time"))
        try:
            t = _num(tv, "事件 t（时间/序号）")
        except _ExprError:
            t = float(i + 1)      # 把时间写成文字：不拒收，改按序号排
        # 文字 t 不丢信息（评审 Minor-2）：label 空则直接拿它当 label，
        # 两者都在则合并「文字·label」，不把老师写的时序词静默丢弃
        _tv_txt = tv if isinstance(tv, str) else ""
        _lab0 = str(ev.get("label") or "").strip()
        if _tv_txt and _lab0 and _tv_txt not in _lab0:
            _lab0 = f"{_tv_txt}·{_lab0}"
        label = _named(_lab0 or _tv_txt, "时间轴事件", i + 1,
                       ex="「改革开放」")
        note = str(ev.get("note") or "").strip()[:_NOTE_TEXT_MAX]
        ts.append(t)
        out.append({"t": t, "label": label, "note": note,
                    "step": _step_of(ev, i + 1), "side": 1 if i % 2 == 0 else -1})
    a, b = min(ts), max(ts)
    if rng is not None:
        rng = _pair(rng, "range")
        if not (rng[0] <= a and b <= rng[1]):
            raise _ExprError(f"事件时间 {a}~{b} 超出 range {rng}")
    else:
        span = (b - a) * 0.08 or 1.0
        rng = [round(a - span, 4), round(b + span, 4)]
    marks = [{"name": e["label"], "x": e["t"], "y": 0.0, "step": e["step"]} for e in out]
    return {"plot_type": "timeline", "range": rng, "events": out,
            "marks": marks, "step_total": len(out)}


# ---------------------------------------------------------------- 五类图构建

def _build_function(spec: dict):
    xr = _pair(spec.get("x_range") or [-5, 5], "x_range")
    if xr[1] - xr[0] > _X_SPAN_MAX:
        raise _ExprError(f"x 区间跨度超了（限 {_X_SPAN_MAX}），缩小看重点区间")
    curves = spec.get("curves")
    if not isinstance(curves, list) or not curves:
        raise _ExprError("curves 至少要一条曲线：[{\"expr\":\"x^2\"}]")
    if len(curves) > _CURVES_MAX:
        raise _ExprError(f"曲线最多 {_CURVES_MAX} 条，先画最关键的")
    out_curves, all_ys, fns = [], [], []
    step = (xr[1] - xr[0]) / (_SAMPLES - 1)
    for cv in curves:
        expr = (cv or {}).get("expr")
        if not isinstance(expr, str):
            raise _ExprError("每条曲线要 {\"expr\":\"x^2\"} 这样写")
        f = compile_expr(expr)
        fns.append(f)
        segs, cur = [], []
        for k in range(_SAMPLES):
            x = xr[0] + k * step
            try:
                y = f(x)
            except (ValueError, OverflowError, ZeroDivisionError):
                y = math.nan
            if y is None or not math.isfinite(y) or abs(y) > 1e6:
                if cur:
                    segs.append(cur)
                cur = []
                continue
            cur.append([round(x, 4), round(y, 4)])
            all_ys.append(y)
        if cur:
            segs.append(cur)
        if not segs:
            raise _ExprError(f"曲线「{expr}」在 x_range 内没有有效点，换个区间")
        out_curves.append({"expr": expr.strip(), "segs": segs})
    if not all_ys:
        raise _ExprError("所有曲线都没有有效点")
    ys = sorted(all_ys)
    lo, hi = ys[int(len(ys) * 0.02)], ys[min(int(len(ys) * 0.98), len(ys) - 1)]
    if hi - lo < 1e-9:
        lo, hi = lo - 1, hi + 1
    pad = (hi - lo) * 0.08
    marks = _fn_marks(fns, xr, spec.get("marks") or [])
    guides = _fn_guides(spec.get("guides") or [], marks)
    n0 = len(marks) + len(guides)
    shades = _fn_shades(fns, xr, spec.get("shades") or [], n0)
    tangents = _fn_tangents(fns, xr, spec.get("tangents") or [], marks, n0 + len(shades))
    return {"plot_type": "function", "x_range": xr,
            "y_range": [round(lo - pad, 4), round(hi + pad, 4)],
            "curves": out_curves, "marks": marks, "guides": guides,
            "shades": shades, "tangents": tangents,
            "step_total": n0 + len(shades) + len(tangents)}


def _build_numberline(spec: dict):
    rng = _pair(spec.get("range") or [-5, 5], "range")
    pts = spec.get("points") or []
    ivs = spec.get("intervals") or []
    if not isinstance(pts, list) or not isinstance(ivs, list):
        raise _ExprError("points/intervals 要写成数组")
    if len(pts) > _NL_POINTS_MAX:
        raise _ExprError(f"数轴标注点最多 {_NL_POINTS_MAX} 个")
    if len(ivs) > _NL_IV_MAX:
        raise _ExprError(f"数轴区间最多 {_NL_IV_MAX} 段")
    if not pts and not ivs:
        raise _ExprError("数轴至少标一个点或一个区间，光一条线没意义")
    out_pts = []
    for p in pts:
        v = _num((p or {}).get("v"), "标注点 v")
        if not (rng[0] <= v <= rng[1]):
            raise _ExprError(f"标注点 {v} 超出 range {rng}")
        out_pts.append({"v": v, "label": _label((p or {}).get("label"), ""),
                        "step": _step_of(p, len(out_pts) + 1)})
    out_ivs = []
    c = len(out_pts)
    for iv in ivs:
        a = _num((iv or {}).get("from"), "区间 from")
        b = _num((iv or {}).get("to"), "区间 to")
        if a >= b:
            raise _ExprError(f"区间要满足 from < to（{a}→{b} 不行）")
        if not (rng[0] <= a and b <= rng[1]):
            raise _ExprError(f"区间 [{a},{b}] 超出 range {rng}")
        c += 1
        out_ivs.append({"from": a, "to": b,
                        "label": _label((iv or {}).get("label"), ""),
                        "step": _step_of(iv, c)})
    marks = [{"name": p["label"] or f"点{p['v']}", "x": p["v"], "y": 0.0,
              "step": p["step"]} for p in out_pts]
    return {"plot_type": "numberline", "range": rng,
            "points": out_pts, "intervals": out_ivs,
            "marks": marks, "step_total": len(out_pts) + len(out_ivs)}


def _geo_ref(named, ref, what):
    ref = str(ref or "")
    if ref not in named:
        raise _ExprError(f"{what}「{ref}」不是已定义的点标签（现有：{'、'.join(named)}）")
    return named[ref]


def _angle_calc(named, at, fr, to, label):
    """角记号：顶点 at，两边过 fr、to。近似直角 → square 记号，否则角弧。
    弧度均为数学坐标（y 向上），前端做 y 翻转。"""
    B = _geo_ref(named, at, "角顶点")
    A = _geo_ref(named, fr, "角边起点")
    C = _geo_ref(named, to, "角边终点")
    ux, uy = A[0] - B[0], A[1] - B[1]
    vx, vy = C[0] - B[0], C[1] - B[1]
    lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
    if lu < 1e-6 or lv < 1e-6:
        raise _ExprError(f"角 {at} 的两条边太短（有端点重合了）")
    cos = (ux * vx + uy * vy) / (lu * lv)
    square = abs(cos) < 0.03
    a0 = math.atan2(uy, ux)
    a1 = math.atan2(vy, vx)
    d = (a1 - a0) % (2 * math.pi)
    if d > math.pi:  # 取小于 180° 的那侧：反向从 a1 扫到 a0
        a0, a1, d = a1, a0, 2 * math.pi - d
    r = min(0.8, 0.3 * min(lu, lv))
    mid = a0 + d / 2
    return {"vx": round(B[0], 3), "vy": round(B[1], 3),
            "a0": round(a0, 4), "sweep": round(d, 4), "r": round(r, 3),
            "square": square, "label": str(label or "").strip()[:_NOTE_TEXT_MAX],
            "lx": round(B[0] + math.cos(mid) * (r + 0.3), 3),
            "ly": round(B[1] + math.sin(mid) * (r + 0.3), 3)}


def _tick_calc(named, seg_str, n):
    """相等/平行记号：在线段中点画 n 道垂直短划（如 AB∥CD 各打一道 «）。"""
    seg_str = str(seg_str or "").strip()
    if len(seg_str) != 2:
        raise _ExprError(f'相等记号 segs 要写两个点名，如 "AB"（收到「{seg_str}」）')
    a, b = seg_str[0], seg_str[1]
    p, q = _geo_ref(named, a, "记号线段端点"), _geo_ref(named, b, "记号线段端点")
    dx, dy = q[0] - p[0], q[1] - p[1]
    L = math.hypot(dx, dy)
    if L < 1e-6:
        raise _ExprError(f"线段 {seg_str} 长度为 0（两端点重合）")
    ux, uy = dx / L, dy / L
    px, py = -uy, ux
    mx, my = (p[0] + q[0]) / 2, (p[1] + q[1]) / 2
    half, gap = 0.16, 0.12
    lines = []
    for i in range(n):
        off = (i - (n - 1) / 2.0) * gap
        cx, cy = mx + ux * off, my + uy * off
        lines.append([[round(cx - px * half, 3), round(cy - py * half, 3)],
                      [round(cx + px * half, 3), round(cy + py * half, 3)]])
    return {"seg": seg_str, "lines": lines}


def _dim_calc(named, a, b, label, offset):
    """尺寸标注：平行于 AB 的带箭头线段 + 延长引导线 + 文字（全在数据坐标算好）。"""
    p, q = _geo_ref(named, a, "尺寸端点"), _geo_ref(named, b, "尺寸端点")
    dx, dy = q[0] - p[0], q[1] - p[1]
    L = math.hypot(dx, dy)
    if L < 1e-6:
        raise _ExprError("尺寸标注两端点重合")
    px, py = -dy / L, dx / L
    o = 0.4 if offset is None else _num(offset, "尺寸偏移 offset")
    x1, y1 = p[0] + px * o, p[1] + py * o
    x2, y2 = q[0] + px * o, q[1] + py * o
    lx, ly = (x1 + x2) / 2 + px * 0.28, (y1 + y2) / 2 + py * 0.28
    return {"x1": round(x1, 3), "y1": round(y1, 3),
            "x2": round(x2, 3), "y2": round(y2, 3),
            "ext1": [[round(p[0], 3), round(p[1], 3)], [round(x1, 3), round(y1, 3)]],
            "ext2": [[round(q[0], 3), round(q[1], 3)], [round(x2, 3), round(y2, 3)]],
            "label": str(label or "").strip()[:_NOTE_TEXT_MAX] or f"{round(L, 2)}",
            "lx": round(lx, 3), "ly": round(ly, 3)}


def _rel_pair(named, pair, what):
    """relations 的线段引用：["D","E"] 两个已定义点名 → (p1, p2, 向量)。"""
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        raise _ExprError(f'关系 {what} 要写两个点名，如 ["D","E"]')
    p1 = _geo_ref(named, pair[0], f"{what} 端点")
    p2 = _geo_ref(named, pair[1], f"{what} 端点")
    if p1 == p2:
        raise _ExprError(f"关系 {what} 的两个点不能是同一个点")
    return p1, p2, (p2[0] - p1[0], p2[1] - p1[1])


def _relation_check(named, rels):
    """声明式关系核验（通用版，接替场景定制镜子）：老师把数学关系写进
    relations，服务端确定性数值核验，不符拒收并在退货单里给实际偏差。
    几何概念的错必然在坐标上留痕——系统不懂概念，但验得起老师吹的牛。
    容差全用相对口径（坐标 round 3 位，绝对阈值随边长放大失真，评审教训）。"""
    out = []
    for r in rels:
        if not isinstance(r, dict):
            raise _ExprError('relations 每条要写对象，如 {"kind":"parallel",'
                             '"a":["D","E"],"b":["A","B"]}')
        kind = str(r.get("kind") or "").strip().lower()
        if kind not in _REL_KINDS:
            raise _ExprError('关系 kind 只能写 parallel/perpendicular/equal/'
                             'collinear/midpoint，如 {"kind":"parallel",'
                             '"a":["D","E"],"b":["A","B"]}')
        if kind == "collinear":
            ps = r.get("points")
            if not isinstance(ps, (list, tuple)) or len(ps) < 2:
                raise _ExprError('collinear 要写 points:["B","D","C"]（≥2 个点名）')
            coords = [_geo_ref(named, x, "共线点") for x in ps]
            # 取最远点对作基线，其余点验到基线距离（叉积相对容差）
            bi, bj, blen = 0, 1, -1.0
            for i in range(len(coords)):
                for j in range(i + 1, len(coords)):
                    d = math.hypot(coords[i][0] - coords[j][0],
                                   coords[i][1] - coords[j][1])
                    if d > blen:
                        bi, bj, blen = i, j, d
            bad = ""
            if blen > 0:
                bx, by = coords[bi], coords[bj]
                vx, vy = by[0] - bx[0], by[1] - bx[1]
                for k, c in enumerate(coords):
                    if k in (bi, bj):
                        continue
                    # 叉积第二项是 c 相对基线**起点**的 y 分量（评审 Critical：
                    # 曾误写 by[0] 量纲错乱，竖直基线碰巧掩盖，水平基线全部误拒）
                    cross = abs((c[0] - bx[0]) * vy - (c[1] - bx[1]) * vx)
                    if cross >= 1e-3 * max(vx * vx + vy * vy, 1e-6):
                        dev = cross / max(math.hypot(vx, vy), 1e-9)
                        bad = (f'「{ps[k]}」离 {ps[bi]}{ps[bj]} 连线偏差 {dev:.3f}，'
                               f'不共线；要它在线上就把坐标落在线上')
                        break
            if bad:
                raise _ExprError(f"声明 {''.join(str(x) for x in ps)} 共线，但 " + bad)
            out.append("".join(str(x) for x in ps) + " 共线")
        elif kind == "midpoint":
            mref = r.get("m") or r.get("point")
            of = r.get("of") or r.get("seg")
            mp = _geo_ref(named, mref, "中点")
            p1, p2, _ = _rel_pair(named, of, "midpoint 的边")
            mx, my = (p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0
            side = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
            dev = math.hypot(mp[0] - mx, mp[1] - my)
            if dev >= 1e-3 * max(side, 1.0):
                raise _ExprError(
                    f'声明 {mref} 是 {of[0]}{of[1]} 中点，但实际 ({mp[0]},{mp[1]}) '
                    f'离真中点 ({round(mx, 3)},{round(my, 3)}) 偏 {dev:.3f}；'
                    f'建议该点直接写 mid:["{of[0]}","{of[1]}"] 让系统算坐标')
            out.append(f"{mref}={of[0]}{of[1]} 中点")
        else:
            a1, a2, va = _rel_pair(named, r.get("a"), "a 边")
            b1, b2, vb = _rel_pair(named, r.get("b"), "b 边")
            nm = f"{r.get('a')[0]}{r.get('a')[1]}"  # 线段展示名（点名直拼）
            nb = f"{r.get('b')[0]}{r.get('b')[1]}"
            cross = abs(va[0] * vb[1] - va[1] * vb[0])
            mag = max(math.hypot(*va) * math.hypot(*vb), 1e-6)
            if kind == "parallel":
                if cross >= 1e-3 * mag:
                    dev = math.degrees(math.asin(min(1.0, cross / mag)))
                    raise _ExprError(f"声明 {nm}∥{nb}，但实际夹角约 {dev:.1f}°，不平行；"
                                     f"改坐标或擦掉这条声明")
                out.append(f"{nm}∥{nb}")
            elif kind == "perpendicular":
                dot = abs(va[0] * vb[0] + va[1] * vb[1])
                if dot >= 1e-3 * mag:
                    ang = math.degrees(math.acos(max(-1.0, min(
                        1.0, (va[0] * vb[0] + va[1] * vb[1]) / mag))))
                    raise _ExprError(f"声明 {nm}⊥{nb}，但实际夹角约 {ang:.1f}°，不垂直；"
                                     f"改坐标或擦掉这条声明")
                out.append(f"{nm}⊥{nb}")
            else:  # equal
                la, lb = math.hypot(*va), math.hypot(*vb)
                if abs(la - lb) >= 1e-3 * max(la, lb, 1e-6):
                    raise _ExprError(f"声明 {nm}={nb} 等长，但实际 {nm}={la:.3f}、"
                                     f"{nb}={lb:.3f}；改坐标或擦掉这条声明")
                out.append(f"{nm}={nb}")
    return out


def _build_geometry(spec: dict):
    bad = [str(k) for k in spec if k not in _GEO_KEYS]
    if bad:
        raise _ExprError(
            f"geometry 不认识字段 {'、'.join(sorted(set(bad)))}，已拒收（避免画上去却缺内容）。"
            '线段要写 segments:[{"a":"A","b":"B"}]（a/b 用点的 label），'
            "视野/标记/步数由系统自动派生不必写，输入仅 points/segments/circles/"
            "polygons/angles/ticks/dims/notes/relations")
    pts = spec.get("points") or []
    segs = spec.get("segments") or []
    cir = spec.get("circles") or []
    polys = spec.get("polygons") or []
    angs = spec.get("angles") or []
    tks = spec.get("ticks") or []
    dims = spec.get("dims") or []
    notes = spec.get("notes") or []
    if not isinstance(pts, list) or not pts:
        raise _ExprError("geometry 至少要有点 points：[{\"x\":0,\"y\":0,\"label\":\"O\"}]")
    # dims 算「有线」：尺寸标注经 _dim_calc 会画带箭头可见线段（评审 Minor-3），
    # 只画标注不连线的图屏幕上有内容，不误伤；angles/ticks/notes 不自产长线，不算。
    if len(pts) >= 3 and not (segs or cir or polys or dims):
        raise _ExprError(
            f"点了 {len(pts)} 个点但一条线都没有（segments/circles/polygons 全空），"
            '屏幕上只会是几个孤点。把要点连起来：segments:[{"a":"A","b":"B"}]')
    if len(pts) > _GEO_POINTS_MAX:
        raise _ExprError(f"几何点最多 {_GEO_POINTS_MAX} 个")
    if len(segs) > _GEO_SEGS_MAX:
        raise _ExprError(f"线段最多 {_GEO_SEGS_MAX} 条")
    if len(cir) > _GEO_CIRCLES_MAX:
        raise _ExprError(f"圆最多 {_GEO_CIRCLES_MAX} 个")
    if len(polys) > _GEO_POLY_MAX:
        raise _ExprError(f"多边形最多 {_GEO_POLY_MAX} 个")
    if len(angs) > _GEO_ANG_MAX:
        raise _ExprError(f"角记号最多 {_GEO_ANG_MAX} 个")
    if len(tks) > _GEO_TICK_MAX:
        raise _ExprError(f"相等记号组最多 {_GEO_TICK_MAX} 组")
    if len(dims) > _GEO_DIM_MAX:
        raise _ExprError(f"尺寸标注最多 {_GEO_DIM_MAX} 处")
    if len(notes) > _GEO_NOTE_MAX:
        raise _ExprError(f"文字注记最多 {_GEO_NOTE_MAX} 条")
    rels = spec.get("relations") or []
    if rels and not isinstance(rels, list):
        raise _ExprError('relations 要写关系列表 [{"kind":"parallel",...}]')
    if len(rels) > _GEO_REL_MAX:
        raise _ExprError(f"关系声明最多 {_GEO_REL_MAX} 条")
    named, out_pts = {}, []
    for p in pts:
        p = p or {}
        mid = p.get("mid")
        if mid is not None:
            # 中点派生（中位线画成中线事故）：坐标由服务端算，老师不心算、
            # 系统知道谁是中点，线段身份镜子才照得出来
            if not isinstance(mid, (list, tuple)) or len(mid) != 2:
                raise _ExprError('中点派生写 mid:["B","C"]（两个已定义的点名，写在它们后面）')
            pa = _geo_ref(named, mid[0], "中点参考")
            pb = _geo_ref(named, mid[1], "中点参考")
            if pa == pb:
                raise _ExprError("中点的两个参考点不能是同一个点")
            # named 存未舍入精确坐标供 relations 核验（评审 Minor：舍入误差在
            # 小坐标图上可能与容差同量级造成误拒）；渲染/契约仍用 round 后值
            ex, ey = (pa[0] + pb[0]) / 2.0, (pa[1] + pb[1]) / 2.0
            x, y = round(ex, 3), round(ey, 3)
        else:
            ex = ey = None
            x = _num(p.get("x"), "点 x")
            y = _num(p.get("y"), "点 y")
        if abs(x) > _COORD_MAX or abs(y) > _COORD_MAX:
            raise _ExprError(f"点 ({x},{y}) 坐标超 ±{_COORD_MAX}，缩到可视范围")
        label = _label(p.get("label"), "") or f"P{len(out_pts) + 1}"
        if label in named:
            raise _ExprError(f"点名「{label}」重复，每个点要用不同标签")
        named[label] = (x, y) if mid is None else (ex, ey)
        entry = {"x": x, "y": y, "label": label,
                 "step": _step_of(p, 1)}   # 点默认定义即出现
        if mid is not None:
            entry["mid_of"] = [str(mid[0]).strip(), str(mid[1]).strip()]
        out_pts.append(entry)
    c = 1  # 步序计数器：线段起按定义顺序自动递增
    out_segs = []
    for sg in segs:
        a, b = str((sg or {}).get("a") or ""), str((sg or {}).get("b") or "")
        if a not in named or b not in named:
            raise _ExprError(f"线段 {a}{b} 端点必须是已定义的点标签（现有：{'、'.join(named)}）")
        if a == b:
            raise _ExprError(f"线段 {a}{b} 两端不能是同一个点")
        s = _step_of(sg, c)
        c = max(c, s) + 1
        out_segs.append({"a": a, "b": b, "step": s})
    out_cir = []
    for cc in cir:
        cc = cc or {}
        if "center" in cc:
            cx, cy = _geo_ref(named, cc.get("center"), "圆心")
        else:
            cx = _num(cc.get("cx"), "圆心 cx")
            cy = _num(cc.get("cy"), "圆心 cy")
        r = _num(cc.get("r"), "半径 r")
        if not (0 < r <= _COORD_MAX):
            raise _ExprError(f"半径 r={r} 要落在 (0, {_COORD_MAX}]")
        s = _step_of(cc, c)
        c = max(c, s) + 1
        out_cir.append({"cx": cx, "cy": cy, "r": r,
                        "label": _label(cc.get("label"), ""), "step": s})
    out_polys = []
    for pg in polys:
        pg = pg or {}
        refs = pg.get("pts")
        if not isinstance(refs, list) or len(refs) < 3:
            raise _ExprError("多边形 pts 至少 3 个点名：[\"A\",\"B\",\"C\"]")
        coords = []
        for ref in refs:
            x, y = _geo_ref(named, ref, "多边形顶点")
            coords.append({"x": round(x, 3), "y": round(y, 3)})
        s = _step_of(pg, c)
        c = max(c, s) + 1
        out_polys.append({"pts": coords, "fill": bool(pg.get("fill")),
                          "label": _label(pg.get("label"), ""), "step": s})
    out_angs = []
    for ag in angs:
        ag = ag or {}
        calc = _angle_calc(named, ag.get("at"), ag.get("from"), ag.get("to"),
                           ag.get("label"))
        s = _step_of(ag, c)
        c = max(c, s) + 1
        calc["step"] = s
        out_angs.append(calc)
    out_tks = []
    for tk in tks:
        tk = tk or {}
        sg_list = tk.get("segs")
        if not isinstance(sg_list, list) or not sg_list:
            raise _ExprError('相等记号写 {"segs":["AB","CD"],"n":1}（n=划道数 1~3）')
        try:
            n = int(tk.get("n", 1))
        except (TypeError, ValueError, OverflowError):
            raise _ExprError("记号 n（划道数）要写 1~3 的整数") from None
        if not 1 <= n <= 3:
            raise _ExprError("记号 n（划道数）要在 1~3 之间")
        items = [_tick_calc(named, sg, n) for sg in sg_list]
        s = _step_of(tk, c)
        c = max(c, s) + 1
        out_tks.append({"items": items, "n": n, "step": s})
    out_dims = []
    for dm in dims:
        dm = dm or {}
        calc = _dim_calc(named, dm.get("a"), dm.get("b"), dm.get("label"),
                         dm.get("offset"))
        s = _step_of(dm, c)
        c = max(c, s) + 1
        calc["step"] = s
        out_dims.append(calc)
    out_notes = []
    for nt in notes:
        nt = nt or {}
        x = _num(nt.get("x"), "注记 x")
        y = _num(nt.get("y"), "注记 y")
        text = str(nt.get("text") or "").strip()[:_NOTE_TEXT_MAX]
        if not text:
            raise _ExprError("文字注记要写 text（≤12 字）")
        s = _step_of(nt, c)
        c = max(c, s) + 1
        out_notes.append({"x": round(x, 3), "y": round(y, 3), "text": text,
                          "step": s})
    out_rels = _relation_check(named, rels) if rels else []
    xs = [p["x"] for p in out_pts]
    ys = [p["y"] for p in out_pts]
    for cc in out_cir:
        xs += [cc["cx"] - cc["r"], cc["cx"] + cc["r"]]
        ys += [cc["cy"] - cc["r"], cc["cy"] + cc["r"]]
    for pg in out_polys:
        xs += [v["x"] for v in pg["pts"]]
        ys += [v["y"] for v in pg["pts"]]
    for dm in out_dims:
        xs += [dm["x1"], dm["x2"], dm["lx"]]
        ys += [dm["y1"], dm["y2"], dm["ly"]]
    for nt in out_notes:
        xs.append(nt["x"])
        ys.append(nt["y"])
    pad = 0.6
    view = _fit_aspect(min(xs) - pad, max(xs) + pad,
                       min(ys) - pad, max(ys) + pad)
    marks = [{"name": p["label"], "x": p["x"], "y": p["y"], "step": p["step"]}
             for p in out_pts]
    for ag in out_angs:
        nm = ag.get("label") or f"∠{round(math.degrees(ag['sweep']))}°"
        marks.append({"name": str(nm)[:_MARK_NAME_MAX], "x": ag["vx"],
                      "y": ag["vy"], "step": ag["step"]})
    return {"plot_type": "geometry", "view": view,
            "points": out_pts, "segments": out_segs, "circles": out_cir,
            "polygons": out_polys, "angles": out_angs, "ticks": out_tks,
            "dims": out_dims, "notes": out_notes, "relations": out_rels,
            "marks": marks, "step_total": max(c - 1, 1)}


# ------------------------------------------------- 受控调色板（八期方案 A，降维课复盘）
# spec 里过去没有颜色通道：前端按系列序号上色，老师看不见真实颜色只能猜着说
#（实际事故：嘴上说「蓝点」，屏幕上系列2是淡蓝绿底上显灰，学生只看到黄点）。
# 现在系列/扇区可写 "color"；不写时后端把序号色也回写进契约——屏幕真相永远以
# 契约为准，describe() 的回报与渲染同源。
# ⚠ PALETTE 顺序必须与 static/js/tb_charts.js 的 COLORS 一一对应（双侧同步约定）。
PALETTE = [
    ("#fcd34d", "黄"), ("#7dd3fc", "蓝"), ("#f9a8d4", "粉"), ("#6ee7b7", "浅绿"),
    ("#a5b4fc", "紫"), ("#fdba74", "橙"), ("#f87171", "红"), ("#4ade80", "深绿"),
]
_COLOR_ALIAS = {
    "黄": 0, "yellow": 0, "amber": 0,
    "蓝": 1, "blue": 1, "浅蓝": 1, "sky": 1,
    "粉": 2, "pink": 2,
    "浅绿": 3, "green": 3, "mint": 3,
    "紫": 4, "purple": 4, "violet": 4, "indigo": 4, "蓝紫": 4,
    "橙": 5, "orange": 5,
    "红": 6, "red": 6,
    "深绿": 7, "darkgreen": 7,
}


def _resolve_color(raw, what: str):
    """颜色名（中英枚举）→ (hex, 中文名)；不认识的颜色名拒收并列清单。"""
    idx = _COLOR_ALIAS.get(str(raw or "").strip().lower())
    if idx is None:
        raise _ExprError(f'{what} 的颜色「{raw}」不认识，可选：'
                         + "、".join(n for _, n in PALETTE)
                         + "（也可写 yellow/blue 等英文）")
    return PALETTE[idx]


def _series_color(s, i: int, what: str):
    """系列色：spec 写了 color 用写的；没写按系列序取板色（与前端默认一致）。"""
    if isinstance(s, dict) and s.get("color") not in (None, ""):
        return _resolve_color(s["color"], what)
    return PALETTE[i % len(PALETTE)]


def _geo_seg_roles(res: dict) -> str:
    """线段身份镜子（中位线画成中线事故）：只要图里有 mid 派生的中点，
    逐条线段报端点真实身份——老师嘴上说的概念与屏幕实际连线对不上时，
    黑板实况里一眼可照。全为已给点时返空串（无中点可照，不产噪声）。"""
    pts = {p.get("label"): p for p in res.get("points") or [] if p.get("label")}
    if not any(p.get("mid_of") for p in pts.values()):
        return ""

    def role(name):
        p = pts.get(name) or {}
        mo = p.get("mid_of")
        if mo:
            return f"中点{name}（{mo[0]}{mo[1]}边中点）"
        return f"已给点{name}"

    def third_side(a, b):
        """两中点的中位线：第三边=两组参考点里不共用的那两个（中点定理）。"""
        ra, rb = pts.get(a, {}).get("mid_of") or [], pts.get(b, {}).get("mid_of") or []
        if len(ra) != 2 or len(rb) != 2 or sorted(ra) == sorted(rb):
            return None
        ca = [x for x in ra if x not in rb]
        cb = [x for x in rb if x not in ra]
        if len(ca) != 1 or len(cb) != 1 or ca[0] == cb[0]:
            return None
        return tuple(sorted((ca[0], cb[0])))

    lines = []
    for sg in res.get("segments") or []:
        a, b = sg.get("a"), sg.get("b")
        if a not in pts or b not in pts:
            continue
        ma, mb = bool(pts[a].get("mid_of")), bool(pts[b].get("mid_of"))
        if ma and mb:
            verdict = "中点—中点（中位线）"
            ts = third_side(a, b)
            if ts:  # 确定性数值复核：平行且等于一半（中点构造下应恒成立，防脏数据）
                pa, pb = pts[a], pts[b]
                tx, ty = pts.get(ts[0]), pts.get(ts[1])
                if tx and ty:
                    vx, vy = pb["x"] - pa["x"], pb["y"] - pa["y"]
                    wx, wy = ty["x"] - tx["x"], ty["y"] - tx["y"]
                    # 平行用相对容差（sinθ 口径）：坐标 round 3 位，叉积误差随
                    # 边长放大，绝对 1e-3 在大坐标下会误报「图有误」（评审 Major）
                    cross = abs(vx * wy - vy * wx)
                    mag = math.hypot(vx, vy) * math.hypot(wx, wy)
                    par = cross < 1e-3 * max(mag, 1e-6)
                    half = abs((vx * vx + vy * vy) * 4
                               - (wx * wx + wy * wy)) < 1e-2 * max(
                        1.0, wx * wx + wy * wy)
                    if par and half:
                        verdict += f"，数值复核 {a}{b}∥{ts[0]}{ts[1]} 且 {a}{b}=½{ts[0]}{ts[1]}"
                    else:
                        verdict += f"，但 {a}{b} 与 {ts[0]}{ts[1]} 平行/一半复核不符，图有误"
        elif ma or mb:
            verdict = "已给点—中点（中线）"
        else:
            verdict = "已给点—已给点（边/对角线）"
        lines.append(f"{a}{b}：{role(a)}—{role(b)}，{verdict}")
    return ("线段身份：" + "；".join(lines)
            + "。画图讲解概念时，以此实况身份为准核对连线")


def describe(res: dict) -> str:
    """渲染契约 → 一句「学生此刻看到的」：颜色/数量与渲染同源（方案 A）。
    board_draw 成功时拼进返回指导语，老师报屏幕以此为准，不再凭 spec 臆想。"""
    if not isinstance(res, dict):
        return ""
    pt = res.get("plot_type")
    if pt == "stats":
        shape = res.get("shape")
        if shape == "pie":
            return "扇区：" + "、".join(
                f"「{s['label']}」{s.get('color_name') or '?'}"
                for s in res.get("slices") or [])
        if shape in ("bar", "line", "scatter"):
            field = "points" if shape == "scatter" else "values"
            parts = [f"系列「{s['name'] or '这组'}」{s.get('color_name') or '?'}"
                     f"（{len(s.get(field) or [])} 个{'点' if shape == 'scatter' else '值'}）"
                     for s in res.get("series") or []]
            if res.get("trend"):
                parts.append(f"回归线「{res['trend'].get('equation') or ''}」黄虚线")
            return "、".join(parts)
        if shape == "box":
            return "、".join(f"箱「{b.get('name')}」" for b in res.get("boxes") or [])
        if shape == "histogram":
            return (f"直方图 {len(res.get('categories') or [])} 个箱，浅白柱")
    if pt == "function":
        return "曲线：" + "、".join(
            f"{c.get('expr') or '?'}" for c in res.get("curves") or []) + "（颜色按调色板序）"
    if pt == "geometry":
        zh = {"points": "点", "segments": "线段", "circles": "圆",
              "polygons": "多边形", "angles": "角", "notes": "批注"}
        parts = [f"{n}{len(res.get(k) or [])}个" for k, n in zh.items() if res.get(k)]
        base = "、".join(parts) or "几何图（无元素）"
        if res.get("relations"):
            base += "；关系核验通过：" + "、".join(res["relations"])
        roles = _geo_seg_roles(res)
        # 长度实量回读（2026-11-19 单位向量超长实弹轮）：unitcircle 契约/渲染
        # 分毫不差，「比圈长」源于老师在 geometry 自写没归一的坐标且无长度可核
        # ——把每条线段实长与每个圆半径随实况报回去，「说话照此报」的纪律自然
        # 让老师发现「单位向量是 1」与实量 1.414 对不上（通用量回读，不硬编
        # 内容、不改画老师的图）
        coord = {p.get("label"): (p.get("x"), p.get("y")) for p in res.get("points") or []}
        lens = []
        for s in (res.get("segments") or [])[:8]:
            pa, pb = coord.get(s.get("a")), coord.get(s.get("b"))
            if (pa and pb and all(isinstance(v, (int, float)) for v in pa) and
                    all(isinstance(v, (int, float)) for v in pb)):
                v = round(math.hypot(pb[0] - pa[0], pb[1] - pa[1]), 3)
                lens.append(f"{s.get('a')}{s.get('b')}={v:g}")
        rad = [f"圆{c.get('label') or ''}半径={round(c['r'], 3):g}"
               for c in (res.get("circles") or [])[:2]
               if isinstance(c.get("r"), (int, float))]
        meas = "、".join(lens + rad)
        if meas:
            base += "；长度实量：" + meas + "（说话照此报）"
        return base + ("；" + roles if roles else "")
    if pt == "numberline":
        return (f"数轴：点 {len(res.get('points') or [])} 个、"
                f"区间 {len(res.get('intervals') or [])} 个")
    if pt == "diagram":
        zh = {"boxes": "框", "links": "连线", "slices": "层", "nodes": "节点",
              "parts": "段", "edges": "连线"}
        parts = [f"{n}{len(res.get(k) or [])}个" for k, n in zh.items() if res.get(k)]
        if res.get("root"):                        # tree：嵌套结构只报总数
            parts.append(f"共 {res.get('count') or 1} 个节点")
        return ("框图：" + "、".join(parts)) if parts else ""
    return ""


def _build_stats(spec: dict):
    shape = str(spec.get("shape") or "").strip().lower()
    if shape not in ("bar", "pie", "line", "scatter", "box", "histogram"):
        raise _ExprError('统计图要写 {"plot_type":"stats","shape":"bar|pie|line|scatter|box|histogram",'
                         '"categories":[...],"series":[{"name":...,"values":[...]}]}；'
                         "pie 用 slices:[{label,value}]，scatter 用 series.points"
                         '（可加 "trend":"lin"或"quad"画回归线），'
                         "box 用 series.values 原始数据，histogram 用 values+bins；"
                         "想指定颜色可给系列/扇区加 \"color\"："
                         + "、".join(n for _, n in PALETTE))
    if shape == "histogram":
        return _stats_histogram(spec)
    if shape == "box":
        return _stats_box(spec)
    if shape == "pie":
        slices = spec.get("slices") or []
        if not isinstance(slices, list) or not slices:
            raise _ExprError('饼图需要 slices：[{"label":"A","value":30}]')
        if len(slices) > _STATS_SLICES_MAX:
            raise _ExprError(f"饼图扇区最多 {_STATS_SLICES_MAX} 个")
        vals = [_num((s or {}).get("value"), "扇区 value") for s in slices]
        if any(v <= 0 for v in vals):
            raise _ExprError("饼图扇区 value 必须是正数")
        total = sum(vals)
        items, marks, a = [], [], -90.0
        for i, (s, v) in enumerate(zip(slices, vals)):
            frac = v / total
            a1 = a + frac * 360.0
            mid = math.radians((a + a1) / 2)
            lab = _named((s or {}).get("label"), "饼图扇区", i + 1, ex="「优秀」「及格」")
            hexc, cname = _series_color(s, i, f"饼图扇区「{lab}」")
            items.append({"label": lab, "value": v, "frac": round(frac, 4),
                          "a0": round(a, 3), "a1": round(a1, 3), "step": i + 1,
                          "color": hexc, "color_name": cname})
            marks.append({"name": lab,
                          "x": round(math.cos(mid) * 0.6, 4),
                          "y": round(math.sin(mid) * 0.6, 4), "step": i + 1})
            a = a1
        return {"plot_type": "stats", "shape": "pie", "slices": items,
                "marks": marks, "step_total": len(items)}
    series = spec.get("series") or []
    if not isinstance(series, list) or not series:
        raise _ExprError('统计图需要 series：[{"name":"一班","values":[1,2,3]}]')
    if len(series) > _STATS_SERIES_MAX:
        raise _ExprError(f"统计图系列最多 {_STATS_SERIES_MAX} 组")
    if shape in ("bar", "line"):
        cats = [_named(c, "统计类别", i + 1, ex="「一班」「2020年」")
                for i, c in enumerate(spec.get("categories") or [])]
        if not cats or len(cats) > _STATS_CAT_MAX:
            raise _ExprError(f"categories 要 1~{_STATS_CAT_MAX} 个短标签，"
                             '写成 ["一班","二班"] 这样')
        out_s, allv = [], [0.0]
        for si, s in enumerate(series):
            name = _label((s or {}).get("name"), "") or f"系列{si + 1}"
            hexc, cname = _series_color(s, si, f"统计系列「{name}」")
            vals = (s or {}).get("values")
            if not isinstance(vals, list) or len(vals) != len(cats):
                raise _ExprError(f"系列「{name}」的 values 个数要和 categories 一致（{len(cats)} 个）")
            nums = [_num(v, f"{name} 第 {i + 1} 个值") for i, v in enumerate(vals)]
            allv += nums
            out_s.append({"name": name, "values": nums,
                          "color": hexc, "color_name": cname})
        lo, hi = min(allv), max(allv)
        if hi - lo < 1e-9:
            hi = lo + 1
        pad = (hi - lo) * 0.08
        y_range = [round(lo - (pad if lo < 0 else 0), 3), round(hi + pad, 3)]
        marks = [{"name": cat, "x": float(i), "y": out_s[0]["values"][i],
                  "step": i + 1} for i, cat in enumerate(cats)]
        return {"plot_type": "stats", "shape": shape, "categories": cats,
                "series": out_s, "y_range": y_range,
                "marks": marks, "step_total": len(cats)}
    # scatter（v0.2.7 标注纪律：多系列必须真名 + 每系列至少一个点带业务含义标注——
    # 监督/无监督事故根因：讲稿说「点带分类标签」而图上 label 全空，讲与图两张皮）
    multi = len(series) >= 2
    out_s, xs_all, ys_all, pmarks = [], [], [], []
    step = 0
    for si, s in enumerate(series):
        raw_name = str((s or {}).get("name") or "").strip()
        if multi:
            name = _named(raw_name, "散点系列", si + 1, ex="「监督学习」「无监督学习」")
        elif raw_name and _PH_NAME_RE.match(raw_name[:_LABEL_MAX]):
            raise _ExprError(f"散点系列「{raw_name}」是占位名，改用讲解内容的真名字")
        else:
            name = raw_name[:_LABEL_MAX]
        hexc, cname = _series_color(s, si, f"散点系列「{name or '这组'}」")
        raw = (s or {}).get("points")
        if not isinstance(raw, list) or not raw:
            raise _ExprError(f'散点系列「{name}」需要 points：[[x,y] 或 {{"x":..,"y":..,"label":..}}]')
        if len(raw) > _SCATTER_PTS_MAX:
            raise _ExprError(f"散点每系列最多 {_SCATTER_PTS_MAX} 个")
        pts = []
        for p in raw:
            if isinstance(p, (list, tuple)) and len(p) == 2:
                x, y, lab = _num(p[0], "点 x"), _num(p[1], "点 y"), ""
            else:
                p = p or {}
                x = _num(p.get("x"), "点 x")
                y = _num(p.get("y"), "点 y")
                lab = str(p.get("label") or "").strip()[:_MARK_NAME_MAX]
                if lab and _PH_NAME_RE.match(lab):
                    raise _ExprError(f"散点标注「{lab}」是占位名：写点的业务含义"
                                     "（如「分类A」），天然无标签的点不用写")
            xs_all.append(x)
            ys_all.append(y)
            step += 1
            pts.append({"x": round(x, 4), "y": round(y, 4), "label": lab,
                        "step": step})
            if lab:
                pmarks.append({"name": lab, "x": round(x, 4), "y": round(y, 4),
                               "step": step})
        if not any(p["label"] for p in pts):
            raise _ExprError(f"散点系列「{name or '这组'}」没有一个点带标注："
                             "至少给一个代表点写 label（点的业务含义，如「分类A」），"
                             "图上要看得出这组点在讲什么")
        out_s.append({"name": name, "points": pts,
                      "color": hexc, "color_name": cname})
    # 系列级标记排前（point=1~S 指整组：前端放大闪烁+其余压暗，激光落系列重心），
    # 其后才是点级标记；总数控在 _MARKS_MAX 内
    smks = [{"name": s_["name"],
             "x": round(sum(p["x"] for p in s_["points"]) / len(s_["points"]), 4),
             "y": round(sum(p["y"] for p in s_["points"]) / len(s_["points"]), 4),
             "step": s_["points"][0]["step"], "series": n_ + 1}
            for n_, s_ in enumerate(out_s)] if multi else []
    marks = (smks + pmarks)[:_MARKS_MAX]
    ys_all = ys_all or [0.0]
    x_range = _pad_range(min(xs_all), max(xs_all))
    y_range = _pad_range(min(ys_all), max(ys_all))
    trend = None
    tk = str(spec.get("trend") or "").strip().lower()
    if tk:
        trend = _trend_line(tk, xs_all, ys_all, x_range)
    return {"plot_type": "stats", "shape": "scatter", "series": out_s,
            "x_range": x_range, "y_range": y_range, "trend": trend,
            "marks": marks, "step_total": step}


def _pad_range(lo, hi):
    if hi - lo < 1e-9:
        lo, hi = lo - 1, hi + 1
    pad = (hi - lo) * 0.08
    return [round(lo - pad, 4), round(hi + pad, 4)]


# ------------------------------------------------- 直方图 / 箱线图 / 回归线（四期扩容）

_HIST_VALUES_MAX = 60
_HIST_BINS = (2, 10)
_BOX_SERIES_MAX = 3
_BOX_VALUES_MAX = 20


def _quantile(vals, q):
    """已排序数据上的线性插值分位数（q=0..1）。"""
    if not vals:
        return 0.0
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q
    i = int(math.floor(pos))
    j = min(i + 1, len(vals) - 1)
    return vals[i] + (vals[j] - vals[i]) * (pos - i)


def _stats_histogram(spec: dict):
    """直方图：values=[原始数据]，bins=箱数（默认 6）；输出柱状同构的 categories/series。"""
    vals = spec.get("values")
    if not isinstance(vals, list) or len(vals) < 2:
        raise _ExprError('直方图需要原始数据 values：[12, 15, 12, 19, ...]（至少 2 个）')
    if len(vals) > _HIST_VALUES_MAX:
        raise _ExprError(f"直方图样本最多 {_HIST_VALUES_MAX} 个，先抽重点区间")
    nums = [_num(v, "样本值") for v in vals]
    try:
        nb = int(spec.get("bins") or 6)
    except (TypeError, ValueError, OverflowError):
        raise _ExprError("bins（箱数）要写整数") from None
    if not _HIST_BINS[0] <= nb <= _HIST_BINS[1]:
        raise _ExprError(f"bins 要在 {_HIST_BINS[0]}~{_HIST_BINS[1]} 之间")
    lo, hi = min(nums), max(nums)
    if hi - lo < 1e-9:
        raise _ExprError("样本值全相等，直方图没有意义")
    w = (hi - lo) / nb
    counts = [0] * nb
    for v in nums:
        k = min(int((v - lo) / w), nb - 1)
        counts[k] += 1
    cats = []
    for i in range(nb):
        cats.append(f"{lo + i * w:.4g}~{lo + (i + 1) * w:.4g}")
    marks = [{"name": cats[i], "x": float(i), "y": float(counts[i]), "step": i + 1}
             for i in range(nb)]
    y_range = [0, round(max(counts) * 1.15, 3)]
    return {"plot_type": "stats", "shape": "histogram", "categories": cats,
            "series": [{"name": "频数", "values": [float(c) for c in counts]}],
            "bin_edges": [round(lo + i * w, 4) for i in range(nb + 1)],
            "y_range": y_range, "marks": marks, "step_total": nb}


def _stats_box(spec: dict):
    """箱线图：series=[{name, values:[原始数据]}]（≤3 组，每组 2~20 个），服务端算五数概括。"""
    series = spec.get("series") or []
    if not isinstance(series, list) or not series:
        raise _ExprError('箱线图需要 series：[{"name":"甲班","values":[1,2,3,4]}]')
    if len(series) > _BOX_SERIES_MAX:
        raise _ExprError(f"箱线图最多 {_BOX_SERIES_MAX} 组")
    boxes, marks = [], []
    for si, s in enumerate(series):
        name = _label((s or {}).get("name"), "") or f"组{si + 1}"
        vals = (s or {}).get("values")
        if not isinstance(vals, list) or not (2 <= len(vals) <= _BOX_VALUES_MAX):
            raise _ExprError(f"「{name}」的 values 要写 2~{_BOX_VALUES_MAX} 个原始数据")
        vs = sorted(_num(v, f"{name} 第 {i + 1} 个值") for i, v in enumerate(vals))
        q1, med, q3 = _quantile(vs, 0.25), _quantile(vs, 0.5), _quantile(vs, 0.75)
        boxes.append({"name": name, "min": round(vs[0], 4), "q1": round(q1, 4),
                      "med": round(med, 4), "q3": round(q3, 4),
                      "max": round(vs[-1], 4), "n": len(vs), "step": si + 1})
        marks.append({"name": name, "x": float(si), "y": round(med, 4), "step": si + 1})
    allv = [v for bx in boxes for v in (bx["min"], bx["max"])]
    y_range = _pad_range(min(allv), max(allv))
    return {"plot_type": "stats", "shape": "box", "categories": [bx["name"] for bx in boxes],
            "boxes": boxes, "y_range": y_range, "marks": marks, "step_total": len(boxes)}


def _solve3(m, rhs):
    """3×3 高斯消元（二次回归正规方程）；奇异 → None。"""
    a = [row[:] + [rhs[i]] for i, row in enumerate(m)]
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-12:
            return None
        a[col], a[piv] = a[piv], a[col]
        for r in range(3):
            if r == col:
                continue
            f = a[r][col] / a[col][col]
            for c in range(col, 4):
                a[r][c] -= f * a[col][c]
    return [a[i][3] / a[i][i] for i in range(3)]


def _fmt_num(v):
    return f"{v:.4g}"


def _trend_line(kind, xs, ys, xr):
    """回归线：kind=lin（最小二乘）| quad（二次拟合）；输出画线端点与方程文案。"""
    n = len(xs)
    if kind not in ("lin", "linear", "quad", "quadratic"):
        raise _ExprError('回归线 trend 只写 "lin"（一次）或 "quad"（二次）')
    quad = kind.startswith("quad")
    if n < (3 if quad else 2):
        raise _ExprError(f"{'二次' if quad else '一次'}回归至少需要 {3 if quad else 2} 个散点")
    if quad:
        sx = [sum(v ** k for v in xs) for k in range(5)]
        sy = [sum(y * x ** k for x, y in zip(xs, ys)) for k in range(3)]
        # 正规方程：[Σx4 Σx3 Σx2; Σx3 Σx2 Σx; Σx2 Σx n]·[a,b,c] = [Σx²y, Σxy, Σy]
        m = [[sx[4], sx[3], sx[2]], [sx[3], sx[2], sx[1]], [sx[2], sx[1], sx[0]]]
        coef = _solve3(m, [sy[2], sy[1], sy[0]])
        if coef is None:
            raise _ExprError("二次回归算不出（点太共线），改用 trend=\"lin\"")
        a_, b_, c_ = coef
        f = lambda t: a_ * t * t + b_ * t + c_  # noqa: E731
        eq = f"y = {_fmt_num(a_)}x² + {_fmt_num(b_)}x + {_fmt_num(c_)}"
    else:
        sx_sum = sum(xs)
        sy_sum = sum(ys)
        sxy = sum(x * y for x, y in zip(xs, ys))
        sxx2 = sum(x * x for x in xs)
        den = n * sxx2 - sx_sum * sx_sum
        if abs(den) < 1e-12:
            raise _ExprError("所有点 x 相同，回不了归")
        a_ = (n * sxy - sx_sum * sy_sum) / den
        b_ = (sy_sum - a_ * sx_sum) / n
        f = lambda t: a_ * t + b_  # noqa: E731
        eq = f"y = {_fmt_num(a_)}x + {_fmt_num(b_)}"
    x1, x2 = xr[0], xr[1]
    return {"kind": "quad" if quad else "lin", "a": round(a_, 6), "b": round(b_, 6),
            "c": round(c_, 6) if quad else 0.0,
            "seg": [[round(x1, 4), round(f(x1), 4)], [round(x2, 4), round(f(x2), 4)]],
            "equation": eq, "step": 1}


# ------------------------------------------------- 树形 / 桑基 / 漏斗（四期新增层级与流向）

_TREE_NODES_MAX = 14
_TREE_DEPTH_MAX = 4
_SANKEY_LINKS_MAX = 12
_SANKEY_NODES_MAX = 10
_FUNNEL_MAX = 6


def _nomark(name, step):
    """自动布局图型（树/桑基/漏斗）没有数据坐标：指认走 item 高亮，前端不用激光坐标。"""
    return {"name": name, "x": None, "y": None, "item": name, "step": step}


def _diag_tree(spec: dict):
    """思维导图/知识树：nodes=[{id,text,parent}]，parent 留空或省略＝根；≤14 节点、≤4 层。"""
    nodes = spec.get("nodes") or []
    if not isinstance(nodes, list) or len(nodes) < 2:
        raise _ExprError('树形至少两个节点：[{"id":"a","text":"函数"},{"id":"b","text":"定义域","parent":"a"}]')
    if len(nodes) > _TREE_NODES_MAX:
        raise _ExprError(f"树形节点最多 {_TREE_NODES_MAX} 个，先讲主干")
    by, order = {}, []
    for i, nd in enumerate(nodes):
        nd = nd or {}
        nid = str(nd.get("id") or f"n{i + 1}").strip()[:8]
        if nid in by:
            raise _ExprError(f'节点 id「{nid}」重复')
        text = _named(nd.get("text"), "树节点", i + 1)
        by[nid] = {"name": text, "nid": nid, "parent": str(nd.get("parent") or "").strip(), "children": []}
        order.append(nid)
    for nid in order:
        p = by[nid]["parent"]
        if not p:
            continue
        if p not in by:
            raise _ExprError(f"节点「{by[nid]['name']}」的 parent「{p}」不是已定义节点 id")
        if p == nid:
            raise _ExprError(f"节点「{by[nid]['name']}」不能把自己当父节点")
        by[p]["children"].append(nid)
    roots = [nid for nid in order if not by[nid]["parent"]]
    if not roots:
        raise _ExprError("所有节点都写了 parent，互相指成了环——根节点的 parent 要留空或省略")
    if len(roots) > 1:
        raise _ExprError(f"树形只能一个根（现在有 {len(roots)} 个 parent 留空的节点），请挂到同一个主干下")

    def attach(nid, depth):
        if depth > _TREE_DEPTH_MAX:
            raise _ExprError(f"树形层级超 {_TREE_DEPTH_MAX} 层，主干再拆一张图")
        d = by[nid]
        out = {"name": d["name"], "depth": depth, "children": []}
        for c in d["children"]:
            out["children"].append(attach(c, depth + 1))
        return out

    tree = attach(roots[0], 0)
    marks, c = [], 0

    def walk(d):
        nonlocal c
        c += 1
        if c <= _MARKS_MAX:
            marks.append(_nomark(d["name"], c))
        for ch in d["children"]:
            walk(ch)
    walk(tree)
    if c != len(nodes):
        raise _ExprError(f"有 {len(nodes) - c} 个节点没挂在主干「{tree['name']}」下"
                         "（parent 链断了或互相指成环），检查一下 parent 写法")
    return {"plot_type": "diagram", "shape": "tree", "root": tree,
            "count": c, "marks": marks, "step_total": min(c, _STEP_MAX)}


def _diag_sankey(spec: dict):
    """桑基流向图：links=[{from,to,value}]（节点名自动集合），≤12 条流、≤10 个节点。"""
    links = spec.get("links") or []
    if not isinstance(links, list) or len(links) < 2:
        raise _ExprError('桑基至少两条流：[{"from":"入口","to":"合格","value":70},...]')
    if len(links) > _SANKEY_LINKS_MAX:
        raise _ExprError(f"桑基流边最多 {_SANKEY_LINKS_MAX} 条")
    names, out = [], []
    for lg in links:
        lg = lg or {}
        a = str(lg.get("from") or "").strip()[:_LABEL_MAX]
        b = str(lg.get("to") or "").strip()[:_LABEL_MAX]
        if not a or not b:
            raise _ExprError("每条流都要写 from 与 to 的节点名")
        if a == b:
            raise _ExprError(f"流「{a}」不能自环")
        v = _num(lg.get("value"), "流量 value")
        if v <= 0:
            raise _ExprError("流量 value 必须是正数")
        for nm in (a, b):
            if nm not in names:
                names.append(nm)
        out.append({"from": a, "to": b, "value": round(v, 4)})
    if len(names) > _SANKEY_NODES_MAX:
        raise _ExprError(f"桑基节点最多 {_SANKEY_NODES_MAX} 个（现在 {len(names)} 个）")
    marks = [_nomark(nm, i + 1) for i, nm in enumerate(names[:_MARKS_MAX])]
    return {"plot_type": "diagram", "shape": "sankey",
            "nodes": [{"name": nm} for nm in names], "links": out,
            "marks": marks, "step_total": len(out)}


def _diag_funnel(spec: dict):
    """漏斗图：slices=[{label,value}]（≤6 层，value 递减不强制，按给定顺序从上往下）。"""
    slices = spec.get("slices") or []
    if not isinstance(slices, list) or len(slices) < 2:
        raise _ExprError('漏斗至少两层：[{"label":"曝光","value":100},{"label":"成交","value":8}]')
    if len(slices) > _FUNNEL_MAX:
        raise _ExprError(f"漏斗最多 {_FUNNEL_MAX} 层")
    out, marks = [], []
    for i, s in enumerate(slices):
        s = s or {}
        v = _num(s.get("value"), "层 value")
        if v <= 0:
            raise _ExprError("漏斗层 value 必须是正数")
        lab = _named(s.get("label"), "漏斗层", i + 1, ex="「曝光」「成交」")
        out.append({"label": lab, "value": round(v, 4), "step": i + 1})
        if len(marks) < _MARKS_MAX:
            marks.append(_nomark(lab, i + 1))
    return {"plot_type": "diagram", "shape": "funnel", "slices": out,
            "marks": marks, "step_total": len(out)}


def _flow_node_item(nd, i):
    """流程节点宽容收编（2026-11-25 实弹语文课：diagram 两次被笼统拒收后
    老师整课弃画）：裸字符串当 text；label/name/title/content 别名字段归一进 text。"""
    if isinstance(nd, str):
        return {"id": f"n{i + 1}", "text": nd}
    if not isinstance(nd, dict):
        raise _ExprError(f'节点 {i + 1} 要写成 {{"id":"a","text":"审题"}} 或干脆只写文字')
    if not str(nd.get("text") or "").strip():
        for k in ("label", "name", "title", "content"):
            if str(nd.get(k) or "").strip():
                nd = dict(nd, text=nd[k])
                break
    return nd


def _flow_edge_item(eg, i, node_ids):
    """连线宽容收编：["a","b","标签"] 数组、"a-->b"/"a→b" 字符串、
    source/target/src/dst 别名都归一成 {from,to,label}。"""
    if isinstance(eg, (list, tuple)):
        if len(eg) < 2:
            raise _ExprError(f'连接线 {i + 1} 至少两个端点：["a","b"]')
        eg = {"from": eg[0], "to": eg[1], "label": eg[2] if len(eg) > 2 else ""}
    elif isinstance(eg, str):
        parts = [x.strip() for x in re.split(r"-{1,3}>|→|=>", eg) if x.strip()]
        if len(parts) < 2:
            raise _ExprError(f'连接线 {i + 1}「{eg[:20]}」看不懂：写 {{"from":"a","to":"b"}}')
        eg = {"from": parts[0], "to": parts[1], "label": parts[2] if len(parts) > 2 else ""}
    if not isinstance(eg, dict):
        raise _ExprError(f'连接线 {i + 1} 要写成 {{"from":"a","to":"b"}}')
    f = eg.get("from", eg.get("source", eg.get("src")))
    t = eg.get("to", eg.get("target", eg.get("dst")))
    if f is None or t is None:
        raise _ExprError(f'连接线 {i + 1} 缺端点：写 {{"from":"a","to":"b"}}，'
                         f"端点是节点 id（现有：{'、'.join(node_ids)}）")
    return {"from": f, "to": t, "label": eg.get("label")}


def _flow_ref(v, ids):
    """端点引用归一：数字按第几个节点解（1 基），其余按字符串 id。"""
    if isinstance(v, bool):
        return "?"
    if isinstance(v, (int, float)):
        n = int(v)
        return list(ids)[n - 1] if 1 <= n <= len(ids) else "?"
    return str(v or "").strip() or "?"


def _build_diagram(spec: dict):
    shape = str(spec.get("shape") or "flow").strip().lower()
    if shape == "tree":
        return _diag_tree(spec)
    if shape == "sankey":
        return _diag_sankey(spec)
    if shape == "funnel":
        return _diag_funnel(spec)
    if shape == "barmodel":
        parts = spec.get("parts") or []
        if not isinstance(parts, list) or not parts:
            raise _ExprError('线段图需要 parts：[{"label":"已行","value":3},{"label":"余",...}]')
        if len(parts) > _BAR_PARTS_MAX:
            raise _ExprError(f"线段图分段最多 {_BAR_PARTS_MAX} 段")
        vals = []
        for pt in parts:
            v = (pt or {}).get("value")
            vals.append(1.0 if v is None else _num(v, "分段 value"))
        if any(v <= 0 for v in vals):
            raise _ExprError("线段图分段 value 必须为正数")
        total_v = sum(vals)
        span0, span1, acc, out, marks = 4.0, 96.0, 0.0, [], []
        for i, pt in enumerate(parts):
            frac = vals[i] / total_v
            x0 = span0 + (span1 - span0) * acc
            x1 = span0 + (span1 - span0) * (acc + frac)
            acc += frac
            lab = _named((pt or {}).get("label"), "线段图分段", i + 1,
                         _NOTE_TEXT_MAX, ex="「已行路程」「剩余」")
            out.append({"x0": round(x0, 2), "x1": round(x1, 2), "label": lab,
                        "step": i + 1})
            marks.append({"name": lab,
                          "x": round((x0 + x1) / 2, 2), "y": 50.0,
                          "step": i + 1})
        return {"plot_type": "diagram", "shape": "barmodel", "parts": out,
                "total": str(spec.get("total") or "").strip()[:_NOTE_TEXT_MAX],
                "marks": marks, "step_total": len(out)}
    if shape != "flow":
        raise _ExprError('框图 shape 只支持 flow（默认）/barmodel（线段图）/tree（树形）/'
                         'sankey（流向）/funnel（漏斗）')
    nodes = spec.get("nodes") or []
    edges = spec.get("edges") or []
    if not isinstance(nodes, list) or len(nodes) < 2:
        raise _ExprError('流程图至少要 2 个节点：nodes:[{"id":"a","text":"审题"},...]')
    if len(nodes) > _DIAG_NODES_MAX:
        raise _ExprError(f"流程图节点最多 {_DIAG_NODES_MAX} 个：主干一张图，"
                         "某段细化再单独画一张")
    if not isinstance(edges, list) or len(edges) > _DIAG_EDGES_MAX:
        raise _ExprError(f"连接线最多 {_DIAG_EDGES_MAX} 条")
    W, H, NW = 360.0, 240.0, 150.0
    n = len(nodes)
    gap_min = 6.0
    # 评审 Major-2：节点高随个数自适应，保证末节点 y+NH ≤ H-10（n=8 时不被裁到画布外）
    NH = max(14.0, min(26.0, (H - 20.0 - (n - 1) * gap_min) / n))
    gap = max(gap_min, min(24.0, (H - 20.0 - n * NH) / (n + 1)))
    ids, out_nodes = {}, []
    for i, nd0 in enumerate(nodes):
        nd = _flow_node_item(nd0, i) or {}
        nid = str(nd.get("id") or f"n{i + 1}").strip()[:6]
        if nid in ids:
            raise _ExprError(f"节点 id「{nid}」重复")
        st = str(nd.get("shape") or "box").strip().lower()
        if st not in ("box", "diamond", "ellipse"):
            raise _ExprError(f'节点「{nid}」shape 只支持 box/diamond/ellipse')
        text = _named(nd.get("text"), "流程图节点", i + 1, ex="「审题」「整理条件」")
        y = 10.0 + i * (NH + gap)
        ids[nid] = i
        out_nodes.append({"id": nid, "text": text, "shape": st,
                          "x": round((W - NW) / 2, 1), "y": round(y, 1),
                          "w": NW, "h": NH, "step": i + 1})
    out_edges = []
    by_text = {}
    for nd_o in out_nodes:      # 连线端点写节点文字名的兜底映射（老师常用词不用 id）
        if nd_o["text"] in by_text:
            by_text[nd_o["text"]] = None   # 评审 Minor-3：同名歧义不兜底，逼显式 id
        else:
            by_text[nd_o["text"]] = nd_o["id"]
    for k, eg0 in enumerate(edges):
        eg = _flow_edge_item(eg0, k, list(ids))
        a, b = _flow_ref(eg.get("from"), ids), _flow_ref(eg.get("to"), ids)
        if a not in ids:
            a = by_text.get(a) or a        # None（同名歧义）/无匹配→原值落入拒收
        if b not in ids:
            b = by_text.get(b) or b
        if a not in ids or b not in ids:
            raise _ExprError(f"连接线 {a}→{b} 的端点必须是已定义节点 id（现有：{'、'.join(ids)}）")
        if a == b:
            raise _ExprError(f"连接线 {a}→{b} 不能自环")
        i, j = ids[a], ids[b]
        cx = W / 2
        y_bot = out_nodes[i]["y"] + NH
        y_top = out_nodes[j]["y"]
        lab = str(eg.get("label") or "").strip()[:_LABEL_MAX]
        if j == i + 1:                     # 紧邻向下：中轴直线
            path, arrow, lpos = [[cx, y_bot], [cx, y_top]], "down", [cx + 6, (y_bot + y_top) / 2]
        elif j > i:                        # 跨级向下：右侧折线
            xr_ = 332.0
            path = [[cx, y_bot], [xr_, y_bot], [xr_, y_top], [cx, y_top]]
            arrow, lpos = "down", [xr_ + 2, (y_bot + y_top) / 2]
        else:                              # 回跳（循环）：左侧折线
            xl_ = 28.0
            ys_m = out_nodes[i]["y"] + NH / 2
            yt_m = out_nodes[j]["y"] + NH / 2
            path = [[out_nodes[i]["x"], ys_m], [xl_, ys_m], [xl_, yt_m],
                    [out_nodes[j]["x"], yt_m]]
            arrow, lpos = "right", [xl_ - 2, (ys_m + yt_m) / 2]
        out_edges.append({"from": a, "to": b,
                          "path": [[round(v[0], 1), round(v[1], 1)] for v in path],
                          "arrow": arrow, "label": lab,
                          "label_pos": [round(lpos[0], 1), round(lpos[1], 1)],
                          "step": out_nodes[j]["step"]})
    marks = [{"name": nd["text"], "x": nd["x"] + nd["w"] / 2,
              "y": nd["y"] + nd["h"] / 2, "step": nd["step"]} for nd in out_nodes]
    return {"plot_type": "diagram", "shape": "flow", "nodes": out_nodes,
            "edges": out_edges, "marks": marks, "step_total": n}


# ---- mermaid 思路图（2026-11-09 用户任务：讲思路/拆原理用 mermaid，题面事实用普通绘图；
# 渲染引擎为 mermaid-js 官方项目，前端 vendor 10.6.1，服务端只保证送进去的是合法安全的 DSL）----
_MERMAID_CANON = {  # 首词小写 -> mermaid 认的正字（服务端纠大小写，不给前端甩解析错）
    "graph": "graph", "flowchart": "flowchart",
    "sequencediagram": "sequenceDiagram",
    "statediagram": "stateDiagram", "statediagram-v2": "stateDiagram-v2",
    "classdiagram": "classDiagram", "erdiagram": "erDiagram",
    "journey": "journey", "pie": "pie", "mindmap": "mindmap",
    "timeline": "timeline", "gitgraph": "gitGraph",
}
_MERMAID_LINES_MAX = 40    # 思路图复杂度上限：再长就该拆成多张图逐步讲
_MERMAID_LINE_MAX = 200    # 单行字符上限：节点文字要短，长解释走文字卡
_MERMAID_HEAD_RE = re.compile(r"^\s*([A-Za-z]+(?:-v2)?)\b")


def _build_mermaid(spec: dict):
    code = spec.get("code")
    if not isinstance(code, str) or not code.strip():
        raise _ExprError("mermaid 需要 code 字段：mermaid 图源文字，如 code="
                         '"graph TD\\n  A[读题] --> B[找条件]\\n  B --> C{哪个模型?}"')
    for k in ("step", "marks", "reveal"):
        if spec.get(k) is not None:
            raise _ExprError("mermaid 思路图不支持分步呈现（思路链整体即图），去掉该字段")
    lines = code.strip().splitlines()
    n_lines = len([ln for ln in lines if ln.strip()])
    if n_lines > _MERMAID_LINES_MAX:
        raise _ExprError(f"mermaid 最多 {_MERMAID_LINES_MAX} 行：思路太长拆成多张思路图逐张讲")
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if len(s) > _MERMAID_LINE_MAX:
            raise _ExprError(f"mermaid 单行太长（>{_MERMAID_LINE_MAX} 字符）：节点文字压短，长解释另发文字卡")
        low = s.lower()
        # 行首词分词判定（split 覆盖制表符等任意空白，防 click\t 绕过）；
        # %%{ 指令注释可挂同行尾，整行子串拒收；黑名单只拦事件属性/协议/危险标签，
        # 不禁全部 < 标签（<br/> 在 htmlLabels:false 下是无害纯文本，不得误伤）
        toks = low.split(None, 1)
        if (toks and toks[0] in ("click", "link")) or "%%{" in low:
            raise _ExprError("mermaid 不接受 click/link 交互或 %%{init} 配置注入：只画图本身")
        for bad in ("<script", "<iframe", "onload=", "onerror=", "onclick=",
                    "onmouseover=", "javascript:", "data:text/html"):
            if bad in low:
                raise _ExprError(f"mermaid 不接受 HTML/脚本内容（检出 {bad}）：节点里只写纯文字")
    m = _MERMAID_HEAD_RE.match(lines[0])
    head = m.group(1).lower() if m else ""
    canon = _MERMAID_CANON.get(head)
    if not canon:
        raise _ExprError("mermaid 首行要图型声明，支持 "
                         + " / ".join(sorted(set(_MERMAID_CANON.values())))
                         + "；如首行 graph TD、sequenceDiagram 或 mindmap")
    if m.group(1) != canon:  # 大小写纠成 mermaid 正字（sequencediagram→sequenceDiagram）
        lines[0] = lines[0].replace(m.group(1), canon, 1)
    return {"plot_type": "mermaid", "diagram": canon,
            "code": "\n".join(lines), "lines": n_lines}


_BUILDERS = {"function": _build_function, "numberline": _build_numberline,
             "geometry": _build_geometry, "stats": _build_stats,
             "diagram": _build_diagram, "polar": _build_polar,
             "unitcircle": _build_unitcircle, "timeline": _build_timeline,
             "mermaid": _build_mermaid}


def validate_plot(spec) -> tuple[bool, object]:
    """图形 DSL 入口校验。返回 (True, 渲染契约) 或 (False, 指导文案)。
    只产出纯数据，异常全部归一成大脑能照改的中文指导。"""
    if not isinstance(spec, dict):
        return False, "spec 要写成对象，含 plot_type 字段"
    try:
        size = len(json.dumps(spec, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        size = 0
    if size > _SPEC_JSON_MAX:
        return False, (f"图形描述太大（{size} 字符 > {_SPEC_JSON_MAX}）："
                      "一张图只画当前要讲的部分，元素拆少或分多张图")
    pt = str(spec.get("plot_type") or "").strip().lower()
    if pt not in _BUILDERS:
        # 贴图类意图是真实课堂高频错法（老师想贴课本原题图反复试 image）：
        # 通用枚举不告诉它替代路，这里定向给（通用契约指导，不含课程内容）
        if pt in ("image", "picture", "photo", "img", "图片", "插图", "照片"):
            return False, ("画不了贴图（黑板只画矢量图）：要看几何图形用 geometry "
                           "自己画点线形；要讲过程用 diagram(flow) 或 mermaid；要对比数量 "
                           "用 stats(bar)；课本原文/式子用 board_write 写成文字卡上板。")
        return False, ("plot_type 支持 function（函数曲线，可带 shades 阴影/tangents 切线）/ "
                      "numberline（数轴）/ geometry（点线几何）/ polar（极坐标）/ "
                      "unitcircle（单位圆三角函数线）/ timeline（时间轴）/ "
                      "stats（统计图，shape=bar|pie|line|scatter|box|histogram，scatter 可带 trend 回归线）/ "
                      "diagram（框图流程图，shape=flow|barmodel|tree|sankey|funnel）/ "
                      "mermaid（思路图：讲思路流程/拆原理时用，code 写 mermaid DSL，首行 graph TD 等，"
                      "细则见对应拒收指导），"
                      "写成 {\"plot_type\":\"function\",\"curves\":[{\"expr\":\"x^2\"}]} 这样")
    try:
        return True, _BUILDERS[pt](spec)
    except _ExprError as e:
        return False, str(e)
    except Exception as e:  # noqa: BLE001 兜底：解析器边角异常也不崩桥，回指导重试
        # 真因必须带出去（2026-11-25 实弹课：笼统一句「有异常请简化」不给错处，
        # 老师两次被拒后整课弃画；现在异常摘要直接进拒收文案与日志）
        return False, (f"图形描述写坏了（{type(e).__name__}: {str(e)[:60]}）："
                       '节点/连线/事件要写成对象数组，例：'
                       'nodes:[{"id":"a","text":"审题"}]，edges:[{"from":"a","to":"b"}]')


def spec_brief(spec) -> dict:
    """大脑画了什么的一张「收据」：类型 + 各列表元素条数 + 序列化长度。
    （八期降维课复盘：13 连发 board_draw 只 1 张上板，拒收原因与 spec 内容
    日志里全无——排查只能靠猜。此摘要进 debug_trace，拒收/成功都留痕，
    只存计数不存全文，防大 spec 灌爆日志。）"""
    if not isinstance(spec, dict):
        return {"plot_type": f"<{type(spec).__name__}>", "json_len": 0}
    brief: dict = {"plot_type": str(spec.get("plot_type") or "?")}
    shape = str(spec.get("shape") or "")
    if shape:
        brief["shape"] = shape
    elems = {}
    for k, v in spec.items():
        if k in ("plot_type", "shape"):
            continue
        if isinstance(v, list):
            if v:
                elems[k] = len(v)
        elif isinstance(v, dict) and v:
            elems[k] = len(v)
    if elems:
        brief["elems"] = elems
    code = spec.get("code")
    if isinstance(code, str) and code:
        brief["code_lines"] = len([ln for ln in code.splitlines() if ln.strip()])
    try:
        brief["json_len"] = len(json.dumps(spec, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        brief["json_len"] = -1
    return brief
