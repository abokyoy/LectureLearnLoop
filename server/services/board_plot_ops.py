# -*- coding: utf-8 -*-
"""图卡 spec → ops 逐笔剧本转换器（表现统一轮，2026-11-24，用户裁定）。

定位：board_draw 的确定性渲染契约（board_plot.validate_plot 产物）转成
tb_ops.js 固定渲染器消费的规范化剧本，让右边图卡也用白板的逐笔手绘观感
——**纯确定性转换：不调 LLM、零等待、零费用**，画的内容与 ECharts 版同源
一份 spec，只是呈现改为笔画序列。

消费契约 = tb_ops.js doc() 的入参形状（board_ops normalize 同款，改一边必改
另一边）：{title, steps:[{caption}], ops:[{id,step,op,data}]}，viewBox 0 0
1000 600。本模块产出不经过 board_ops.validate——那是 LLM 剧本闸（steps
3~8、narration 必填、拒因要面向模型可读），确定性转换没有回灌重试语义，
字段合法性由本模块自证 + 单测锁形状。

播放协议（前端 renderFigure 消费，见 teacher_board.html ops_play 分支）：
- 剧本固定两步：step0=全部笔画（动画主体），step1=空步（终帧占位）；
- 新画当场 = mc-step 0 → 全部笔画逐笔动画（渲染器 120ms 错开）；
- 回看/冷启动 = mc-step 1 → 途经步瞬时重放 = 直接终帧，不重复画。

不可转（返回 None，调用方退回 TBCharts 静态呈现，不抛错不误伤）：
- stats/polar/unitcircle/mermaid/image：布局在图表库/第三方引擎手里，硬转=第二套布局引擎，违架构收敛；
- geometry 带 angles/ticks：弧记号参数复杂，第一轮保守退回（缺画比不转更糟）;
- board_draw 传了 reveal 分步：分步语义走 ECharts live 实例老路径（接线在 lecture_board）。
"""
from __future__ import annotations

import math

W, H = 1000, 600          # 与 board_ops/tb_ops 同值（viewBox 空间）
_MAX_OPS = 70             # 单图笔画上限：超过宁可退回静态（逐笔没完没了=观感灾难）
_PAD_X, _PAD_T, _PAD_B = 60, 40, 56   # 画框边距（底部留轴刻度数字）
_LIGHT = "#e8f1f8"        # shades/多边形填充的浅笔色（白板式淡彩）

# 逐笔图的颜色实况口径（八期方案 A 同源：颜色以画面真值为准，黑墨水线稿
# 就别报彩色；接进 board_draw 返回文案，替掉 ECharts 调色板描述）
LIVE_NOTE = ("黑板实况：此图逐笔画出，全图黑墨水线稿无彩色——口播别提颜色，"
             "指部位用方位词（左上/交点/顶点）。")


class _TooBig(Exception):
    pass


class _Ops:
    """剧本装配器：id 自动分配（a1..，满足渲染器 id 形状），只管追加与限额。"""

    def __init__(self):
        self.ops: list[dict] = []

    def _nid(self) -> str:
        return f"a{len(self.ops) + 1}"

    def line(self, x1, y1, x2, y2, arrow=0, w=3):
        self.ops.append({"id": self._nid(), "step": 0, "op": "line",
                         "data": {"x1": _r(x1), "y1": _r(y1), "x2": _r(x2),
                                  "y2": _r(y2), "arrow": arrow, "w": w}})

    def path(self, d: str, w=3, fill="none"):
        self.ops.append({"id": self._nid(), "step": 0, "op": "path",
                         "data": {"d": d, "w": w, "fill": fill}})

    def ellipse(self, cx, cy, rx, ry, w=3, fill="none"):
        self.ops.append({"id": self._nid(), "step": 0, "op": "ellipse",
                         "data": {"cx": _r(cx), "cy": _r(cy), "rx": _r(rx),
                                  "ry": _r(ry), "w": w, "fill": fill}})

    def text(self, x, y, t, size=22):
        s = str(t or "").strip()[:40]
        if not s:
            return
        self.ops.append({"id": self._nid(), "step": 0, "op": "text",
                         "data": {"x": _r(x), "y": _r(y), "t": s,
                                  "size": int(max(10, min(72, size)))}})

    def done(self, title="") -> dict:
        if len(self.ops) > _MAX_OPS or len(self.ops) < 2:
            return {}
        return {"title": str(title or "")[:20],
                "steps": [{"caption": ""}, {"caption": ""}],
                "ops": self.ops}


def _r(v) -> float:
    return round(float(v), 1)


def _map_xy(xrng, yrng, y_up=True):
    """数学矩形 → 画框（留边距）线性映射，返回 (mx, my) 函数对。"""
    x0, x1 = float(xrng[0]), float(xrng[1])
    y0, y1 = float(yrng[0]), float(yrng[1])
    sx = (W - 2 * _PAD_X) / max(x1 - x0, 1e-9)
    sy = (H - _PAD_T - _PAD_B) / max(y1 - y0, 1e-9)

    def mx(x):
        return _PAD_X + (float(x) - x0) * sx

    def my(y):
        f = float(y)
        return (_PAD_T + (y1 - f) * sy) if y_up else (_PAD_T + (f - y0) * sy)
    return mx, my


def _nice_ticks(lo, hi, n=5):
    """等分刻度（白板风够用；不追 ECharts 的 nice-number 轴）。"""
    step = (hi - lo) / n
    return [lo + k * step for k in range(n + 1)]


def _fmt(v) -> str:
    a = abs(float(v))
    if a < 1e-9:
        return "0"
    s = f"{float(v):.4g}"
    return s


def _thin(pts, cap=60):
    """采样点列抽稀（首尾必留），控制 path d 串长度。"""
    if len(pts) <= cap:
        return pts
    idx = [round(k * (len(pts) - 1) / (cap - 1)) for k in range(cap)]
    return [pts[i] for i in sorted(set(idx))]


def _poly_d(pts, close=False):
    if not pts:
        return ""
    d = "M " + " ".join(f"{_r(p[0])},{_r(p[1])}" for p in pts)
    return d + (" Z" if close else "")


def _seg_path(pts):
    """折线点列 → 若干笔：多段时前段合成 path，末段单独 line 带箭头。"""
    if len(pts) == 2:
        return [("line", pts[0], pts[1])]
    return [("path", pts[:-1]), ("line", pts[-2], pts[-1])]


# ---------------------------------------------------------------- 函数图
def _from_function(res: dict, o: _Ops):
    # 契约残缺守门（防测试外的手滑调用）：只画轴没曲线=半张图，宁可退回静态
    if not res.get("curves"):
        return False
    xr, yr = res.get("x_range") or [0, 1], res.get("y_range") or [0, 1]
    mx, my = _map_xy(xr, yr)
    # 骨架：两轴（0 在界内画在 0 处，否则画框边）+ 刻度数字
    ax_y = my(0.0) if yr[0] <= 0 <= yr[1] else my(yr[0])
    ax_x = mx(0.0) if xr[0] <= 0 <= xr[1] else mx(xr[0])
    o.line(mx(xr[0]), ax_y, mx(xr[1]), ax_y, arrow=2, w=2)
    o.line(ax_x, my(yr[0]), ax_x, my(yr[1]), arrow=2, w=2)
    for t in _nice_ticks(xr[0], xr[1], 4):
        if abs(t) < 1e-9 and yr[0] <= 0 <= yr[1]:
            continue
        o.line(mx(t), ax_y - 5, mx(t), ax_y + 5, w=2)
        o.text(mx(t), ax_y + 22, _fmt(t), size=16)
    for t in _nice_ticks(yr[0], yr[1], 3):
        if abs(t) < 1e-9:
            continue
        o.line(ax_x - 5, my(t), ax_x + 5, my(t), w=2)
        o.text(ax_x - 30, my(t), _fmt(t), size=16)
    # 阴影区域（不等式/曲边面积）：闭合浅涂
    for sh in res.get("shades") or []:
        up = _thin(sh.get("upper") or [], 30)
        lo_ = _thin(sh.get("lower") or [], 30)
        pts = [[mx(x), my(y)] for x, y in up]
        pts += [[mx(x), my(y)] for x, y in reversed(lo_)]
        if len(pts) >= 3:
            o.path(_poly_d(pts, close=True), w=1, fill=_LIGHT)
            if sh.get("label"):
                o.text((mx(up[0][0]) + mx(up[-1][0])) / 2, my(up[0][1]) - 16,
                       sh["label"], size=18)
    # 曲线：一条 seg 一笔（抽稀后 ≤60 点）
    for cv in res.get("curves") or []:
        for seg in cv.get("segs") or []:
            pts = _thin(seg)
            if len(pts) >= 2:
                o.path(_poly_d([[mx(x), my(y)] for x, y in pts]))
    # 辅助线/切线：细线
    for g in res.get("guides") or []:
        o.line(mx(g["x1"]), my(g["y1"]), mx(g["x2"]), my(g["y2"]), w=2)
        if g.get("label"):
            o.text((mx(g["x1"]) + mx(g["x2"])) / 2 + 18,
                   (my(g["y1"]) + my(g["y2"])) / 2, g["label"], size=18)
    for t in res.get("tangents") or []:
        s = t.get("seg") or []
        if len(s) == 2:
            o.line(mx(s[0][0]), my(s[0][1]), mx(s[1][0]), my(s[1][1]), w=2)
    # 命名标记：小圈 + 名字（口播指认对象，必须画全）
    for m in res.get("marks") or []:
        if m.get("x") is None or m.get("y") is None:
            continue
        px, py = mx(m["x"]), my(m["y"])
        o.ellipse(px, py, 7, 7, w=2)
        o.text(px + 24, py - 18, m.get("name"), size=20)


# ---------------------------------------------------------------- 数轴
def _from_numberline(res: dict, o: _Ops):
    if not (res.get("points") or res.get("intervals")):
        return False
    rng = res.get("range") or [-5, 5]
    mx, _ = _map_xy(rng, [0, 1])
    y0 = H / 2
    o.line(mx(rng[0]), y0, mx(rng[1]), y0, arrow=2)
    for iv in res.get("intervals") or []:
        a, b = iv.get("from"), iv.get("to")
        if a is None or b is None:
            continue
        o.line(mx(a), y0, mx(b), y0, w=6)
        if iv.get("label"):
            o.text((mx(a) + mx(b)) / 2, y0 - 34, iv["label"], size=20)
    for p in res.get("points") or []:
        v = p.get("v")
        if v is None:
            continue
        px = mx(v)
        o.ellipse(px, y0, 7, 7, w=2)
        lab = p.get("label") or _fmt(v)
        o.text(px, y0 - 30, lab, size=20)


# ---------------------------------------------------------------- 时间轴
def _from_timeline(res: dict, o: _Ops):
    if len(res.get("events") or []) < 2:
        return False
    rng = res.get("range") or [0, 1]
    mx, _ = _map_xy(rng, [0, 1])
    y0 = H / 2
    o.line(mx(rng[0]), y0, mx(rng[1]), y0, arrow=2)
    for e in res.get("events") or []:
        t = e.get("t")
        if t is None:
            continue
        px = mx(t)
        side = -1 if (e.get("side") or 1) >= 0 else 1   # side=1 在上（字离轴 44/70）
        o.ellipse(px, y0, 6, 6, w=2)
        o.line(px, y0, px, y0 + 26 * side, w=2)
        o.text(px, y0 + 46 * side, e.get("label"), size=20)
        if e.get("note"):
            o.text(px, y0 + 72 * side, e["note"], size=16)


# ---------------------------------------------------------------- 几何
def _from_geometry(res: dict, o: _Ops):
    if res.get("angles") or res.get("ticks"):
        return False          # 弧记号第一轮不转（缺画比退回更糟）
    vw = res.get("view") or {}
    try:
        xr = [vw["xmin"], vw["xmax"]]
        yr = [vw["ymin"], vw["ymax"]]
    except (KeyError, TypeError):
        return False
    mx, my = _map_xy(xr, yr)
    named = {p["label"]: (mx(p["x"]), my(p["y"])) for p in res.get("points") or []
             if p.get("label")}
    if not named:
        return False
    for pg in res.get("polygons") or []:
        pts = [[mx(v["x"]), my(v["y"])] for v in pg.get("pts") or []]
        if len(pts) >= 3:
            o.path(_poly_d(pts, close=True),
                   fill=_LIGHT if pg.get("fill") else "none")
            if pg.get("label"):
                cx = sum(p[0] for p in pts) / len(pts)
                cyv = sum(p[1] for p in pts) / len(pts)
                o.text(cx, cyv, pg["label"], size=20)
    for c in res.get("circles") or []:
        o.ellipse(mx(c["cx"]), my(c["cy"]),
                  abs(mx(c["cx"] + c["r"]) - mx(c["cx"])),
                  abs(my(c["cy"] + c["r"]) - my(c["cy"])))
        if c.get("label"):
            o.text(mx(c["cx"]), my(c["cy"] - c["r"]) - 20, c["label"], size=18)
    for s in res.get("segments") or []:
        a, b = named.get(s.get("a")), named.get(s.get("b"))
        if a and b:
            o.line(a[0], a[1], b[0], b[1])
    for dm in res.get("dims") or []:
        o.line(mx(dm["x1"]), my(dm["y1"]), mx(dm["x2"]), my(dm["y2"]),
               arrow=3, w=2)
        if dm.get("label"):
            o.text(mx(dm["lx"]), my(dm["ly"]), dm["label"], size=18)
    for nt in res.get("notes") or []:
        o.text(mx(nt["x"]), my(nt["y"]), nt.get("text"), size=18)
    for lab, (px, py) in named.items():    # 点名最后落笔（先有骨架再落字）
        o.ellipse(px, py, 5, 5, w=2)
        o.text(px + 16, py - 16, lab, size=20)


# ---------------------------------------------------------------- 流程图（360x240 屏系 y 下正，等比 ×2.5 居中）
def _from_flow(res: dict, o: _Ops):
    if not res.get("nodes"):
        return False
    sc, ox = 2.5, 50.0   # 360x240 → 1000x600：等比 2.5，水平居中留白

    def mx(x):
        return ox + float(x) * sc

    def my(y):
        return float(y) * sc

    byid = {}
    for nd in res.get("nodes") or []:
        x, y, w, h = mx(nd["x"]), my(nd["y"]), nd["w"] * sc, nd["h"] * sc
        cx, cy = x + w / 2, y + h / 2
        byid[nd["id"]] = (cx, cy)
        st = nd.get("shape")
        if st == "ellipse":
            o.ellipse(cx, cy, w / 2, h / 2)
        elif st == "diamond":
            o.path(_poly_d([[cx, y], [x + w, cy], [cx, y + h], [x, cy]],
                           close=True))
        else:
            o.path(_poly_d([[x, y], [x + w, y], [x + w, y + h], [x, y + h]],
                           close=True))
        o.text(cx, cy, nd.get("text"), size=20)
    for eg in res.get("edges") or []:
        pts = [[mx(v[0]), my(v[1])] for v in eg.get("path") or []]
        if len(pts) < 2:
            continue
        for item in _seg_path(pts):
            if item[0] == "path":
                o.path(_poly_d(item[1]), w=2)
            else:
                o.line(item[1][0], item[1][1], item[2][0], item[2][1],
                       arrow=2, w=2)
        lab = str(eg.get("label") or "").strip()
        lp = eg.get("label_pos")
        if lab and lp:
            o.text(mx(lp[0]), my(lp[1]), lab, size=16)


_BUILDERS = {"function": _from_function, "numberline": _from_numberline,
             "timeline": _from_timeline, "geometry": _from_geometry}


def spec_to_ops(res: dict):
    """validate_plot 渲染契约 → 逐笔剧本 {title,steps,ops}；不可转返回 None。

    返回值即 card.data["ops_play"]：前端 renderFigure 见到它就用 tb_ops
    固定渲染器在画面列沙箱 iframe 里播放（新画 mc-step 0 逐笔、回看 mc-step 1
    终帧），ECharts 分支原样保留兜底。"""
    if not isinstance(res, dict):
        return None
    pt = res.get("plot_type")
    title = ""
    if pt == "diagram":
        if res.get("shape") != "flow":
            return None
        fn = _from_flow
    else:
        fn = _BUILDERS.get(pt)
        if fn is None:
            return None
    o = _Ops()
    try:
        if fn(res, o) is False:
            return None
    except _TooBig:
        return None
    except Exception:      # noqa: BLE001 转换永不炸主流程：坏了退回 ECharts 静态
        return None
    return o.done(title) or None
