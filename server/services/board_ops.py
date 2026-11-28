# -*- coding: utf-8 -*-
"""板书 ops 剧本契约与服务端校验（Sitor 借鉴轮 Phase 1，2026-11-23）。

定位（用户裁定方案 Phase 1）：原理图生成从「审整页 HTML」改为「审纯数据 ops 列表」。
ops = 原子画板动作序列（text/line/path/ellipse/math/erase 六型，Sitor 实弹同型收敛），
每个动作带 id + step 归属；前端 tb_ops.js 用自家固定渲染器逐笔 SVG 绘出——
LLM 不再写 JS，**DOM 引用闸/JS 语法闸在 ops 轨整体退役**（校验只做纯 JSON
结构校验：数值范围、类型、引用完整性），单动作坏了可重做、不废全剧。

坐标空间：viewBox 0 0 1000 600（黑板 5:3），所有坐标 x∈[0,1000] y∈[0,600]，
越界数值一律夹边（清洗而非拒绝：模型坐标抖动不该烧掉整次外呼）。

纪律：
- 校验失败一律抛 ValueError（拒因回灌重试链，lesson_assets _gen_row 同法），
  消息面向模型可读：带 ops[i]/id/op 定位；
- 可清洗项（颜色/字号/文本长度/坐标越界）不拒绝：颜色非 #hex 丢为默认、
  文本截断、坐标 clamp——只有结构性错误（缺必填/类型错/引用断链）才拒，
  与「可修复瑕疵逐步清洗跳步，不作废整页」的五期纪律同口径；
- erase 引用完整性硬拒（剧本自相矛盾必须让模型改）；
- normalize 输出即渲染器消费的唯一形状，前端 tb_ops.js 按此实现（改一边必改另一边）。
"""
from __future__ import annotations

import json
import math as _m
import re as _re

W, H = 1000, 600                 # 画布坐标空间（渲染器 viewBox 同值）
MAX_TITLE = 20
MIN_STEPS, MAX_STEPS = 3, 8
MAX_OPS = 160
MAX_OPS_PER_STEP = 40
MAX_D_LEN = 3000                 # path d 串上限（超长=模型发疯，拒）
MAX_TEXT_LEN = 40
MAX_RAW_LEN = 30000              # ops JSON 原文总长闸（canvas 轨 9000 字同位替代）
# checkpoint 检查点分叉（Sitor 借鉴轮 Phase 3）：关键步插单选题，学生屏上作答，
# 答对/答错各走一段分支板书。answer 只在服务端判分用，对外快照必须剥（_anim_pub）。
MAX_CK = 3                       # 全剧检查点数上限（ lecture 节奏：问得越少越像讲课）
CK_Q_MIN, CK_Q_MAX = 5, 60       # 题面长度
CK_OPT_MIN, CK_OPT_MAX = 2, 4    # 选项数
CK_OPT_LEN = 30                  # 单选项长度
CK_BRANCH_MAX = 10               # 每侧分支动作上限

_OP_KINDS = ("text", "line", "path", "ellipse", "math", "erase")
_NUM_RE_HINT = "M L C Q Z（绝对坐标数字）"

_ID_RE = _re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,15}$")
_HEX_RE = _re.compile(r"^#[0-9a-fA-F]{3}$|^#[0-9a-fA-F]{6}$")
_D_RE = _re.compile(r"^M[MLCQZmlcqz0-9,.\s\-]+$")
_CTRL_RE = _re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _num(v, lo, hi, field, clamp=True):
    """数值闸：非有限数 → ValueError；越界 → 夹边（默认）或拒。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{field} 必须是数字，收到 {type(v).__name__}")
    f = float(v)
    if _m.isnan(f) or _m.isinf(f):
        raise ValueError(f"{field} 不是有限数字")
    return min(max(f, lo), hi) if clamp else f


def _txt(s, n):
    """文本清洗：去控制字符、截断；非字符串/空 → ValueError。"""
    if not isinstance(s, str):
        raise ValueError("文本必须是字符串")
    t = _CTRL_RE.sub("", s).strip()[:n]
    if not t:
        raise ValueError("文本为空")
    return t


def _color(v, field):
    """颜色可清洗：非 #rgb/#rrggbb → None（渲染器用默认笔色）。"""
    if v is None:
        return None
    return v if isinstance(v, str) and _HEX_RE.match(v) else None

def _size(v, lo=10, hi=72):
    if v is None:
        return None
    return _num(v, lo, hi, "size")


def _validate_op_data(op: str, d: dict, i: int) -> dict:
    """各型 data 白名单校验，返回规范化 data（未知键忽略）。"""
    tag = f"ops[{i}]"
    if not isinstance(d, dict):
        raise ValueError(f"{tag} data 必须是对象")
    out: dict = {}
    if op in ("text", "math"):
        out["x"] = _num(d.get("x"), 0, W, f"{tag}.x")
        out["y"] = _num(d.get("y"), 0, H, f"{tag}.y")
        out["t"] = _txt(d.get("t"), MAX_TEXT_LEN)
        s = _size(d.get("size"))
        if s:
            out["size"] = s
        c = _color(d.get("c"), f"{tag}.c")
        if c:
            out["c"] = c
    elif op == "line":
        for k in ("x1", "y1", "x2", "y2"):
            out[k] = _num(d.get(k), 0, W if k.startswith("x") else H, f"{tag}.{k}")
        a = d.get("arrow")
        out["arrow"] = int(a) if a in (1, 2, 3) else 0   # 1起 2终 3双（位标）
        w = _size(d.get("w"), 1, 12)
        out["w"] = w or 3
        c = _color(d.get("c"), f"{tag}.c")
        if c:
            out["c"] = c
    elif op == "path":
        dstr = d.get("d")
        if not isinstance(dstr, str) or not dstr.strip():
            raise ValueError(f"{tag}.d 缺失或非字符串")
        dstr = dstr.strip()
        if len(dstr) > MAX_D_LEN:
            raise ValueError(f"{tag}.d 超 {MAX_D_LEN} 字符")
        if not _D_RE.match(dstr):
            raise ValueError(f"{tag}.d 只允许 {_NUM_RE_HINT} 与数字（禁 A/H/V/S/T 等）")
        out["d"] = dstr
        w = _size(d.get("w"), 1, 12)
        out["w"] = w or 3
        c = _color(d.get("c"), f"{tag}.c")
        if c:
            out["c"] = c
        f = d.get("fill")
        out["fill"] = "none" if f in (None, "none") or not isinstance(f, str) \
            else (f if _HEX_RE.match(f) else "none")
    elif op == "ellipse":
        out["cx"] = _num(d.get("cx"), 0, W, f"{tag}.cx")
        out["cy"] = _num(d.get("cy"), 0, H, f"{tag}.cy")
        out["rx"] = _num(d.get("rx"), 1, W, f"{tag}.rx", clamp=False)
        out["ry"] = _num(d.get("ry"), 1, H, f"{tag}.ry", clamp=False)
        if out["rx"] > W or out["ry"] > H:
            raise ValueError(f"{tag} 椭圆半径超出画布")
        w = _size(d.get("w"), 1, 12)
        out["w"] = w or 3
        c = _color(d.get("c"), f"{tag}.c")
        if c:
            out["c"] = c
        f = d.get("fill")
        out["fill"] = "none" if f in (None, "none") or not isinstance(f, str) \
            else (f if _HEX_RE.match(f) else "none")
    elif op == "erase":
        ids = d.get("ids")
        if not isinstance(ids, list) or not ids:
            raise ValueError(f"{tag}.ids 必须是非空数组")
        out["ids"] = [str(x)[:16] for x in ids][:MAX_OPS]
    return out


def _validate_checkpoint(c, tag):
    """checkpoint 基础字段（题/选项/正确答案索引）；分支 ops 延后到主线 id
    集建好后再验（_validate_branch）。返回的右/左分支原始数据供第二步消费。"""
    if not isinstance(c, dict):
        raise ValueError(f"{tag} 必须是对象")
    q = _txt(c.get("question"), CK_Q_MAX)
    if len(q) < CK_Q_MIN:
        raise ValueError(f"{tag}.question 太短（至少 {CK_Q_MIN} 字）")
    opts_raw = c.get("options")
    if not isinstance(opts_raw, list) or not (CK_OPT_MIN <= len(opts_raw) <= CK_OPT_MAX):
        raise ValueError(f"{tag}.options 必须是 {CK_OPT_MIN}~{CK_OPT_MAX} 项数组")
    opts = [_txt(o, CK_OPT_LEN) for o in opts_raw]
    ans = c.get("answer")
    if isinstance(ans, bool) or not isinstance(ans, int) or not (0 <= ans < len(opts)):
        raise ValueError(f"{tag}.answer 必须是选项的正确索引（0~{len(opts) - 1} 的整数）")
    return {"question": q, "options": opts, "answer": ans,
            "right_ops": c.get("right_ops"), "wrong_ops": c.get("wrong_ops")}


def _validate_branch(lst_raw, tag, seen):
    """分支动作：0~上限项，五型（禁 erase——分支互斥，引用语义复杂且无必要），
    id 与主线同局去重（seen 共享），data 走同一清洗闸。"""
    if lst_raw is None:
        return []
    if not isinstance(lst_raw, list) or len(lst_raw) > CK_BRANCH_MAX:
        raise ValueError(f"{tag} 必须是 ≤{CK_BRANCH_MAX} 项数组")
    out = []
    for i, o in enumerate(lst_raw):
        if not isinstance(o, dict):
            raise ValueError(f"{tag}[{i}] 必须是对象")
        oid = str(o.get("id") or "").strip()
        if not _ID_RE.match(oid):
            raise ValueError(f"{tag}[{i}].id 非法（字母开头、≤16 位、全局唯一）")
        if oid in seen:
            raise ValueError(f"{tag}[{i}].id 重复：{oid}")
        seen.add(oid)
        op = o.get("op")
        if op not in _OP_KINDS or op == "erase":
            raise ValueError(f"{tag}[{i}].op 只能是 text/line/path/ellipse/math（分支禁 erase）")
        out.append({"id": oid, "op": op,
                    "data": _validate_op_data(op, o.get("data"), i)})
    return out


def validate(raw_obj: dict) -> dict:
    """ops 剧本对象（已从 LLM 原文提取）→ 规范化 {title, steps, ops}。
    任何结构性错误抛 ValueError（拒因供重试回灌）。"""
    from services import micro_course as MC
    obj = MC.extract_json_object(raw_obj) if isinstance(raw_obj, str) else raw_obj
    if not isinstance(obj, dict):
        raise ValueError("ops 剧本必须是 JSON 对象")
    if len(json.dumps(obj, ensure_ascii=False)) > MAX_RAW_LEN:
        raise ValueError(f"剧本总长超 {MAX_RAW_LEN} 字符")
    title = _txt(obj.get("title"), MAX_TITLE)

    steps_raw = obj.get("steps")
    if not isinstance(steps_raw, list) or not (MIN_STEPS <= len(steps_raw) <= MAX_STEPS):
        raise ValueError(f"steps 必须是 {MIN_STEPS}~{MAX_STEPS} 项数组")
    steps = []
    ck_pending = []          # (steps下标, ck基础字段, 分支原始) —— 分支延后验
    for i, s in enumerate(steps_raw):
        if not isinstance(s, dict):
            raise ValueError(f"steps[{i}] 必须是对象")
        cap = _txt(s.get("caption"), 40)
        nar = _txt(s.get("narration"), 160)
        if len(nar) < 5:
            raise ValueError(f"steps[{i}].narration 太短（至少 5 字）")
        entry = {"caption": cap, "narration": nar}
        c = s.get("checkpoint")
        if c is not None:
            if len(ck_pending) >= MAX_CK:
                raise ValueError(f"checkpoint 最多 {MAX_CK} 个")
            ck = _validate_checkpoint(c, f"steps[{i}].checkpoint")
            ck_pending.append((i, ck))
        steps.append(entry)

    ops_raw = obj.get("ops")
    if not isinstance(ops_raw, list) or not (3 <= len(ops_raw) <= MAX_OPS):
        raise ValueError(f"ops 必须是 3~{MAX_OPS} 项数组")
    ops = []
    seen: set[str] = set()
    per_step: dict[int, int] = {}
    for i, o in enumerate(ops_raw):
        if not isinstance(o, dict):
            raise ValueError(f"ops[{i}] 必须是对象")
        oid = str(o.get("id") or "").strip()
        if not _ID_RE.match(oid):
            raise ValueError(f"ops[{i}].id 非法（须字母开头、≤16 位、全局唯一）")
        if oid in seen:
            raise ValueError(f"ops[{i}].id 重复：{oid}")
        seen.add(oid)
        op = o.get("op")
        if op not in _OP_KINDS:
            raise ValueError(f"ops[{i}].op 必须是 {'/'.join(_OP_KINDS)}，收到 {op!r}")
        stp = o.get("step")
        if isinstance(stp, bool) or not isinstance(stp, int) or not (0 <= stp < len(steps)):
            raise ValueError(f"ops[{i}]（{oid}）.step 必须是 0~{len(steps) - 1} 的整数")
        per_step[stp] = per_step.get(stp, 0) + 1
        if per_step[stp] > MAX_OPS_PER_STEP:
            raise ValueError(f"step {stp} 动作超 {MAX_OPS_PER_STEP} 个")
        ops.append({"id": oid, "step": stp, "op": op,
                    "data": _validate_op_data(op, o.get("data"), i)})
    # checkpoint 分支：主线 id 集建好后验（与主线全局去重；右侧先验再左侧，
    # 同一 seen 串联——两分支间撞 id 同样拒）
    for i, ck in ck_pending:
        r = _validate_branch(ck["right_ops"], f"steps[{i}].checkpoint.right_ops", seen)
        w = _validate_branch(ck["wrong_ops"], f"steps[{i}].checkpoint.wrong_ops", seen)
        steps[i]["checkpoint"] = {"question": ck["question"], "options": ck["options"],
                                  "answer": ck["answer"],
                                  "right_ops": r, "wrong_ops": w}
    # erase 引用完整性（硬拒：剧本自相矛盾必须让模型改）
    erase_seen: set[str] = set()
    for o in ops:
        if o["op"] != "erase":
            erase_seen.add(o["id"])
            continue
        for ref in o["data"]["ids"]:
            if ref == o["id"]:
                raise ValueError(f"erase（{o['id']}）不能擦自己")
            if ref not in erase_seen:
                raise ValueError(
                    f"erase（{o['id']}）引用了不存在或后出现的 id：{ref}"
                    "（只能擦本步或之前步已画出的动作）")
    return {"title": title, "steps": steps, "ops": ops}


# ------------------------------------------------- 舞台实况：笔色真值（2026-11-24 用户验收：口播颜色说错）
# 八期方案 A「黑板实况」口径移植到 ops 轨：老师每推一步都拿到「此刻画面上真实存在
# 的笔色」，颜色以契约（op 的 c 字段）为准，不再凭口播稿臆想。没写 c 的动作走
# 渲染器默认笔色 --ink=#22324a（深墨，学生感知为黑墨水）；ink 口径与 tb_ops.js
# 的 ink()/var(--ink) 同源，改一边必改另一边。
DEFAULT_INK_NAME = "黑"          # 无 c 动作的实况叫法（口播说「黑色的线」算对）
_OP_SHAPE_ZH = {"line": "线段/箭头", "path": "曲线/图形", "ellipse": "圆/椭圆",
                "text": "文字标注", "math": "公式"}
# 纯色锚点（RGB），就近命名；白/黑/灰另走明度带（不列锚点避免歧义）
_COLOR_ANCHORS = (("红", 220, 60, 50), ("橙", 235, 140, 50), ("黄", 230, 200, 60),
                  ("绿", 60, 180, 90), ("青", 60, 190, 210), ("蓝", 50, 100, 215),
                  ("紫", 150, 80, 200), ("粉", 240, 130, 165), ("棕", 140, 90, 50))


def hex_color_name(raw) -> str:
    """#hex → 中文色名（就近锚点；白/黑/灰走明度带）；解析不了回「自定义」。"""
    s = str(raw or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return "自定义"
    try:
        r, g, b = (int(s[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return "自定义"
    if min(r, g, b) > 190 and max(r, g, b) > 220:
        return "白"
    if max(r, g, b) < 80:
        return "黑"
    if max(r, g, b) - min(r, g, b) < 28:
        return "灰"
    best, bd = "红", None
    for name, ar, ag, ab in _COLOR_ANCHORS:
        d = (r - ar) ** 2 + (g - ag) ** 2 + (b - ab) ** 2
        if bd is None or d < bd:
            best, bd = name, d
    return best


def live_colors(ops, upto: int) -> tuple:
    """主线 ops 重演到第 upto 步（含）此刻画面上看得见的内容（erase 按列表序重演，
    与渲染器回退重放同口径）→ (人读句子, 实况颜色名集)。
    checkpoint 分支补笔不计（答后才自动补画，不属老师口播时的画面）。"""
    live: list = []
    for o in ops or []:
        if not isinstance(o, dict):
            continue
        st = o.get("step")
        if isinstance(st, bool) or not isinstance(st, int) or st > upto:
            continue
        kind = o.get("op")
        if kind == "erase":
            ids = set((o.get("data") or {}).get("ids") or [])
            live = [x for x in live if x.get("id") not in ids]
        elif kind in _OP_SHAPE_ZH:
            live.append(o)
    cnt: dict = {}
    for o in live:
        d = o.get("data") or {}
        nm = hex_color_name(d.get("c")) if d.get("c") else DEFAULT_INK_NAME
        k = (o.get("op"), nm)
        cnt[k] = cnt.get(k, 0) + 1
    names = {nm for (_, nm) in cnt}
    parts = []
    for (kind, nm), c in sorted(cnt.items()):
        disp = "黑墨水·默认笔色" if nm == DEFAULT_INK_NAME else nm + "色"
        parts.append(f"{_OP_SHAPE_ZH[kind]}×{c}（{disp}）")
    return "、".join(parts), names


# 只捕「颜色词+实体」搭配（红色箭头/蓝线/紫色的圈…），避免「红包/黑白棋」类误伤
_NARR_COLOR_RE = _re.compile(
    r"(红|橙|黄|绿|青|蓝|紫|粉|棕|黑|白|灰)(?:色)?(?:的)?"
    r"(箭头|线段|线|圆|椭圆|曲线|图形|框|点|文字|标注|标签|柱|折线)")


def narr_color_clash(narr, present: set) -> list:
    """口播稿里「X色+实体」搭配但实况颜色集中没有 X → 可疑色词列表（升序去重）。
    只做提醒不做拒收：拦嘴不如递实况给老师自己改口（八期方案 A 同款指导语路子）。"""
    return sorted({m.group(1) for m in
                   _NARR_COLOR_RE.finditer(str(narr or "")) if m.group(1) not in present})

