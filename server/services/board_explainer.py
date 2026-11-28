# -*- coding: utf-8 -*-
"""黑板「原理图」按需生成（v0.2.8 Demo 轮，2026-11-09）。

方法论来源：开源项目 github.com/OneMoh/html-explainer（Agent Skill）。
调研结论（README/SKILL.md 实读）：该项目产出的是带配音的 MP4 讲解视频，
完整流水线含 TTS/逐帧渲染/ffmpeg——本模块**不搬视频链**，只移植它最核心、
也最适合本场景的方法论：「模型不生成像素，而是现写一份自包含 HTML/CSS 画面，
由浏览器渲染」——文字永远清晰、可复现、可改；配套纪律（一场景一焦点、
颜色只取 CSS 变量、系统字体栈、禁外链、节拍分步）本地化为提示词硬约束。

交付形态与微课 interactive 实验页同口径（架构收敛，复用而非另造）：
- 产物校验走 micro_course.validate_scene_content("interactive", raw)；
- 外链只警告不拦截，安全边界在渲染端 iframe sandbox（微课二期评审 C2 口径）；
- LLM 调用走 call_llm_for_user 显式 uid 计费链（微课页面生成同款），
  后台 daemon 线程 + 前端轮询状态（黑板备课 _run_generation 同模式，
  同步请求会长时间占线程波及全站轮询）。

作业注册表内存态 + 产物落库复用（成本优化轮 2026-11-10，用户裁定）：
- 同知识点永远复用：复用键 = 本课 lesson_key，库里有 done 产物 → 零外呼零扣分秒回；
- 「重新生成」（refresh）才再花钱：显式开思考 thinking="on" 深度重画，新版本行覆盖；
- 日常首次生成：不传 thinking，由 llm_provider_factory 场景策略表接管（白名单默认关）。
同一用户同时只允许一个在飞作业（防双击双扣分）；内存态重启即丢但库表仍在，
入口先查库（routes 层 /api/board/explain/latest）。
"""
from __future__ import annotations

import threading
import time
import uuid

import credits_service as cr
from llm_provider_factory import call_llm_for_user
from logger_module import debug_logger as log
from services import lecture_board as LB
from services import micro_course as MC
from services import principle_cache as PC

# ---------------------------------------------------------------- 常量
_LLM_TIMEOUT = 240          # 原理图输出比微课实验页更长：2026-11-09 实测 deepseek-flash 产 14k 字耗 154s，留量防贴脸超时
_LLM_TIMEOUT_REFRESH = 600  # refresh（thinking=on）放宽：非流式+开思考的长 HTML 生成整段时
                            # 间不吐字节，实弹铁证 2026-11-12 用户重画原理图 GLM 240s 无首字
                            # 节超时；关思考实测 44~57s 用 240 预算足够，只给思考模式单独扩容
_SCENE = "原理图生成"
_LAB_SCENE = "课文实验图生成"   # 图文结合轮（2026-11-12 A 方案）：课级交互实验台独立计量场景
_LESSON_MAT_MAX = 9000         # 课级产物素材上限：课文正文比板卡快照长，单独定量
_MAT_TEXT_MAX = 120          # 单张板卡正文截断
_MAT_CARDS_MAX = 30          # 进提示词的板卡上限（超取最新）
_MAT_SPEECH_MAX = 40         # 进提示词的老师旁白上限（超取最新）
_MAT_TOTAL_MAX = 6000        # 素材区总长上限（保板书优先，旁白截尾）

# ---------------------------------------------------------------- 作业注册表
_LOCK = threading.Lock()
_JOBS: dict = {}             # job_id -> 内部 dict（含 uid，对外回公开视图）


def _public(j: dict) -> dict:
    """对外视图：剥 uid/提示词等内部字段；done 才带产物。"""
    out = {"job_id": j["job_id"], "state": j["state"],
           "created_ts": j["created_ts"]}
    if j["state"] == "done":
        out.update({"title": j["title"], "html": j["html"],
                    "narration": j.get("narration") or "",
                    "warning": j.get("warning")})
    elif j["state"] == "failed":
        out["error"] = j.get("error") or "生成失败，请稍后再试"
    return out


def get_job(uid: str, job_id: str) -> dict | None:
    """按 id 查作业（跨用户不可见，返回公开视图；查无 None）。"""
    with _LOCK:
        j = _JOBS.get(job_id)
        if not j or j["uid"] != str(uid):
            return None
        return _public(j)


def running_job(uid: str) -> dict | None:
    """该用户是否有在飞黑板作业（前端进页/误关弹窗后找回用）。
    排除带 _ref 的课级作业（图文结合轮）：黑板找回不该拿到课文页产物作业。"""
    with _LOCK:
        for j in _JOBS.values():
            if j["uid"] == str(uid) and j["state"] == "generating" and "_ref" not in j:
                return _public(j)
    return None


def _gc_locked() -> None:
    """轻量回收：只留最近 20 条终态作业（防内存无界增长，Demo 级够用）。"""
    if len(_JOBS) <= 40:
        return
    done = sorted((j for j in _JOBS.values() if j["state"] != "generating"),
                  key=lambda j: j["created_ts"])
    for j in done[:max(0, len(done) - 20)]:
        _JOBS.pop(j["job_id"], None)


# ---------------------------------------------------------------- 素材序列化与提示词
def _material_lines(snap: dict) -> list:
    """板面快照 → 素材行（板书卡 + 图卡摘要；顺序即板面顺序）。"""
    lines = []
    for c in (snap.get("items") or [])[-_MAT_CARDS_MAX:]:
        kind = str(c.get("kind") or "")
        text = str(c.get("text") or "").strip()[:_MAT_TEXT_MAX]
        if kind == "plot":
            d = c.get("data") or {}
            names = "/".join(str(m.get("name") or "")
                             for m in (d.get("marks") or [])[:12]
                             if isinstance(m, dict) and m.get("name"))
            seg = f"- [图·{d.get('plot_type') or kind}] {text}"
            if d.get("title"):
                seg += f"（{d['title']}）"
            if names:
                seg += f" 图上标记：{names}"
            lines.append(seg[:200])
        elif text:
            anchor = "、".join(str(a) for a in (c.get("anchors") or [])[:6])
            seg = f"- [{kind}] {text}"
            if anchor:
                seg += f"（可指认短语：{anchor}）"
            lines.append(seg[:200])
    return lines


def _speech_lines(snap: dict) -> list:
    """老师旁白摘录（只取 teacher 行，学生的话不进素材）。"""
    return [str(s.get("text") or "").strip()[:_MAT_TEXT_MAX]
            for s in (snap.get("speech") or [])[-_MAT_SPEECH_MAX:]
            if s.get("role") == "teacher" and str(s.get("text") or "").strip()]


def build_prompt(snap: dict, assign_label: str = "") -> str:
    """课堂信息 → html-explainer 纪律化的生成提示词。

    输出契约复用微课 interactive 页 JSON（title/narration/html），
    这样 validate_scene_content("interactive") 可直接复用。
    """
    cards = _material_lines(snap)
    speech = _speech_lines(snap)
    mat = []
    if assign_label:
        mat.append(f"本课主题：{assign_label}")
    if cards:
        mat.append("板书内容（按板面顺序）：\n" + "\n".join(cards))
    body = "\n\n".join(mat)
    if len(body) > _MAT_TOTAL_MAX:
        body = body[:_MAT_TOTAL_MAX]
    if speech:
        tail = "\n\n老师课堂讲解摘录（辅助理解语境，可截断）：\n" + "\n".join(speech)
        room = max(0, _MAT_TOTAL_MAX - len(body))
        if room > 80:
            body += tail[:room]
    return f"""你是学习软件的「原理图」制作高手。请根据下面正在课堂上的内容，制作一页**自包含、可交互的 HTML 原理讲解页**，帮学生一眼看懂本课的核心原理。

【画面纪律】（源自开源项目 html-explainer 的方法论：模型不生成像素，而是写画面代码交给浏览器渲染——文字必须永远清晰、可复现）
1. 画面全部用 HTML/CSS/原生 JS 完成，禁止引用任何外部资源（无 CDN/网络字体/外链图片，沙箱环境离线渲染）；
2. 一场景一焦点：把原理拆成 3~6 个步骤逐步展开，每步只有一个视觉主角，配角不加高亮；视觉主角必须是真图形（内联 <svg>/<canvas>/CSS 图形）：讲曲线、区域、图形、结构就画出形，公式条、进度条、纯文字卡不算图；
3. 所有颜色定义为 CSS 变量（:root）再引用：明亮清爽的教学配色（浅色底、一个主色、一个强调色），禁止色值散落；
4. 只用系统字体栈：-apple-system, "Segoe UI", "Microsoft YaHei", sans-serif；
5. 动效只用 CSS transition/@keyframes + 原生 JS；页面必须至少含两种交互：步骤按钮（上一步/下一步/自动播放）+ 悬停标注或参数滑杆（让学生动手改一改、看图形/数值随它变）；JS 要写完整可运行的语法（语法错误会让整页静默只剩文字，图全部空白）；
6. 术语与板书严格一致：图上的点名（如「点A」）、概念名词（如「中位线」）直接沿用素材原文，不生造名词；
7. 只依据给定素材讲解，不得虚构事实；核心公式/结论必须作为清晰文字出现在画面上（可用 Unicode 符号，不许用外链公式渲染器）。

【输出格式】只输出一个 JSON 对象，不要任何解释或代码围栏：
{{"title": "不超过20字的原理图标题", "narration": "弹出本页时老师朗读的一句导语", "html": "完整 HTML 文档字符串（<!DOCTYPE html> 开头，内联全部样式与脚本）"}}
写 html 务必紧凑：不写注释、不留多余空行、选择器与变量名简短；总篇幅控制在 9000 字以内（硬上限 {MC.MAX_HTML_LEN} 字，超长整页作废）。

【课堂素材】
{body}
"""


# ---------------------------------------------------------------- 生成
# 逐笔书写纪律（Sitor 借鉴轮 Phase 0 2026-11-23，用户裁定：白板要有「正在写」的
# 临场感，不是整块闪现）。写法刻意选零行预算压力方案：pathLength=1 + 共享类 +
# CSS transition，收步时 querySelectorAll 批量置 strokeDashoffset=0——类选择器批量
# 操作是 _STEP_STAGE_RULES 第4条明文允许的写法，不碰 DOM 引用闸门（该纪律只进
# 原理图链，微课 explain 共享常量不动：单链实弹验证效果后再评估扩面）。
_STROKE_ANIM_RULE = (
    "7. 逐笔书写纪律（画面是被「画」出来的，不是闪现的）：本步新出现的每条 "
    "<path>/<line> 一律带 pathLength=\"1\" 和同一个类（如 class=\"dr s2\"），CSS 写 "
    ".dr{stroke-dasharray:1;stroke-dashoffset:1;transition:stroke-dashoffset .9s ease-out}；"
    "收到第 i 步时用 document.querySelectorAll('.s2').forEach(function(e){e.style.strokeDashoffset=0}) "
    "这类批量写法把本步的笔画逐条显现（用 transitionDelay 每条错开 100~200ms 模拟运笔），"
    "文字/标注用 opacity 淡入；禁止图形整块瞬间显示（display:none 直接切 block 不算绘出）；"
    "笔画总数少而精（≤40 笔），该显现的才显现，之前的步保持已画状态不回退。")

# 标题逐笔书写纪律（同轮 Phase 0）：宿主（teacher_board.html / learn_goals.html）用
# tb_glyphs.js 把笔画数据+__hw 渲染器注入舞台 srcdoc（sandbox 无 same-origin，
# iframe 内不可 fetch，只能宿主注入）；消费契约与 tb_glyphs.js 头注同口径，
# 改一边必改另一边。
_GLYPH_TITLE_RULE = (
    "8. 标题逐笔书写（像老师写黑板字一样把主标题一笔一笔写出来，不是整行闪现）："
    "宿主已向舞台注入 window.__hw(el, ch, delaySec) 逐笔渲染器；主标题每个字放进一个 "
    "class=\"tl\" 的空容器（先定好字号与占位），再批量书写："
    "var T='标题原文';document.querySelectorAll('.tl').forEach(function(el,k){"
    "if(!window.__hw||!__hw(el,T[k],k*0.5))el.textContent=T[k]});"
    "T 必须与 title 字段逐字一致（容器数=字数）；__hw 返回 false 时才降级为普通文字。")


def build_stage_prompt(*, label: str, material: str, subject: str = "通用") -> str:
    """原理图方法论 → 分步动画舞台画布契约（融合轮 2026-11-09 用户裁定）。

    输出形状与校验完全复用 MC.validate_scene_content("explain")：
    {title, canvas_html, steps[{caption, narration}]}——老师侧 board_anim_step
    推步/字幕/口播稿全链天然可用；画面纪律换用本文件上方 html-explainer
    方法论（用户实弹验证效果好于微课原提示词），舞台消息协议与硬规则
    直接引 MC 单文案常量，防口径漂移（同 _HTML_HARD_RULES_CORE 立法初衷）。
    """
    return f"""你是学习软件的「原理图」制作高手。请为课程主题「{label}」（学科：{subject}）制作一页**分步动画原理课堂**：画面由 HTML/CSS/JS 写成，讲解由分步字幕与口播稿驱动，学生跟着老师一句一句看原理展开。

【画面纪律】（源自 html-explainer 方法论：模型不生成像素，而是写画面代码交给浏览器渲染——文字必须永远清晰、可复现）
1. 一场景一焦点：把原理拆成 5~8 步逐步展开，每步只有一个视觉主角，配角不加高亮；
2. 所有颜色定义为 CSS 变量（:root）再引用：明亮清爽的教学配色（浅色底、一个主色、一个强调色），禁止色值散落；口播/字幕里提到的颜色必须与画面上该元素的真实颜色一致，画面里没有的颜色词绝不出口（指元素优先用形状/位置/名称）；
3. 只用系统字体栈：-apple-system, "Segoe UI", "Microsoft YaHei", sans-serif；
4. 术语与给定素材严格一致：图上的点名（如「点A」）、概念名词（如「中位线」）直接沿用素材原文，不生造名词；
5. 只依据给定素材讲解，不得虚构事实；核心公式/结论必须作为清晰文字出现在画面上（可用 Unicode 符号，不许用外链公式渲染器）；
6. 禁止大段文字！每步只配一句字幕（≤40字）与一句口播讲解（30~120字，像老师开口讲课，不得出现 $、反斜杠命令等读不出的符号），靠图形/动画/高亮讲透概念。
{_STROKE_ANIM_RULE}
{_GLYPH_TITLE_RULE}

【输出格式】只返回一个 JSON 对象，不要任何解释或代码围栏：
{{"title": "不超过20字的原理图标题", "canvas_html": "动画舞台（完整 HTML 文档）", "steps": [{{"caption": "一句话字幕", "narration": "一步讲解口播"}}]}}，steps 共 5~8 步；第 i 步的 narration 就是老师那句口播，canvas_html 收到第 i 步消息时画面必须做出与之对应的可见变化（指过去/亮起来/动起来）；可额外加学生可玩的悬停标注/参数滑杆（不得干扰分步主线）。

canvas_html 分步舞台规则：
{MC._STEP_STAGE_RULES}

canvas_html 硬性要求：
{MC._HTML_HARD_RULES_CORE}
6. canvas_html 总长不超过 250 行。
写 canvas_html 务必紧凑：不写注释、不留多余空行，总篇幅控制在 9000 字以内（硬上限 {MC.MAX_HTML_LEN} 字，超长整页作废）。

【课程素材】
{material[:_MAT_TOTAL_MAX]}
"""


def build_ops_prompt(*, label: str, material: str, subject: str = "通用") -> str:
    """ops 剧本提示词（Sitor 借鉴轮 Phase 1，用户裁定：生成从「审整页 HTML」改「审纯数据剧本」）。

    输出形状与校验契约见 board_ops.validate（改一边必改另一边）：本提示词的字段/
    范围/上限描述必须与服务端闸一致，否则模型按提示写却被闸拒只会白烧重试。
    不要求任何 HTML/JS——渲染器是 tb_ops.js 固定实现，逐笔动画/标题书写由它保证。
    """
    return f"""你是学习软件的「板书剧本」编写高手。请为课程主题「{label}」（学科：{subject}）写一份分步板书剧本：画面由一串原子绘画动作（ops）组成，老师逐边讲、板书逐边画，像真老师在黑板上一笔一笔写出来。

【剧本契约】只输出一个 JSON 对象，不要任何解释或代码围栏：
{{"title": "不超过20字的板书标题",
 "steps": [{{"caption": "一句话字幕（≤40字）", "narration": "一步口播讲解（30~120字，像老师开口讲课，不得出现 $、反斜杠命令等读不出的符号）",
   "checkpoint": {{"question": "考察概念的单选题（可省）", "options": ["选项2~4个，每个≤30字"], "answer": 正确选项索引,
     "right_ops": [{{"id": "分支动作id", "op": "动作类型", "data": {{动作参数}}}}],
     "wrong_ops": [同上]}}}},
 "ops": [{{"id": "动作编号", "step": 归属步号, "op": "动作类型", "data": {{动作参数}}}}]}}

【动作类型与参数】（坐标空间：x 0~1000，y 0~600，y 向下为正）：
- text: {{"x":中心x, "y":中心y, "t":"文字≤40字", "size":10~72可省, "c":"#hex可省"}} 写一个文字标注；
- math: {{"x", "y", "t": "如 L = BC/2", "size"可省}} 写一个公式（用 Unicode 符号，禁外链渲染器）；
- line: {{"x1","y1","x2","y2", "w":1~12可省, "arrow":0|1|2|3(1起点箭头 2终点箭头 3双), "c"可省}} 画线段/数轴/箭头；
- path: {{"d": "仅 M L C Q Z 与大数字串（禁 A H V S T）", "w", "c", "fill":"none或#hex"可省}} 画曲线/多边形；
- ellipse: {{"cx","cy","rx","ry", "w", "c", "fill"可省}} 画圆/椭圆；
- erase: {{"ids": ["已画动作的id"]}} 擦掉指定动作（只能引用本步或更早步、列表中已出现的 id）。

【剧本纪律】
1. steps 共 5~8 步；每个 op 的 step 在 0~步数-1 内；第 0 步是总览开局（画出主角图形），每步相对上一步有可见新变化；
2. id 规则：字母开头、只含字母数字下划线、≤16 位、全局唯一；每步新增 2~8 个动作，全剧总动作数 ≤80；
3. 强调手段就地把旧内容换笔色：先 erase 再重画同一图形（用 c 指定强调色）；文字标注用 text/math 落在图形旁，不要叠在图形上；
4. 一焦点一主角：同屏文字总数 ≤14 条，每步只讲一个概念；坐标布局先想好再写（图形居中偏左，标注走右侧/下方留白），禁止元素重叠成一团；
5. 颜色克制：主色交给渲染器默认，只在强调时用 c（如 "#c2410c"），全剧至多 3 种自定义色；
6. 标题不要用 ops 画——渲染器会自动把 title 逐笔写在顶部，你只需给好 title 字段；
7. 术语与给定素材严格一致，只依据素材讲解不得虚构；核心公式/结论必须作为 math/text 动作出现在画面上；
8. 第 i 步的 narration 就是老师那句口播，该步的 ops 必须把那句口播讲的内容画出来（声画同源）。
9. 颜色口径硬纪律：口播/字幕里说出的每一个颜色词（红/黄/蓝/绿…），必须与该元素在画面上的真实笔色一致——写了 c 的动作才是那个颜色，没写 c 的动作是默认深墨（黑墨水）笔色，别叫成其它颜色；画面里没有的颜色词绝不出口，指元素优先用形状/位置/名称（「这条箭头」「左边的圆」）。
10. checkpoint（检查点分叉，可省）：在关键步插入单道选择题考考学生，学生答对/答错后画面自动补一段板书。纪律：全剧最多 3 个 checkpoint；只考本步刚讲的核心概念，题面≤60字，答案必须能从板上画面推出；right_ops 是答对后补画的总结/对钩标记，wrong_ops 是答错后补写的纠错提示（如把易错点重写成正确形式），每侧 ≤10 个动作、类型同主线但禁用 erase、不要 step 字段（自动归本 checkpoint）；分支 id 也与主线全局唯一不撞；answer 是正确选项的 0 起索引，它只在后台判分，绝不把答案写进任何画在屏上的动作里。

【课程素材】
{material[:_MAT_TOTAL_MAX]}
"""


def _has_material(snap: dict) -> bool:
    return bool((snap.get("items") or [])) or any(
        s.get("role") == "teacher" and str(s.get("text") or "").strip()
        for s in (snap.get("speech") or []))


def _cache_ref(uid: str):
    """复用键锚：本课 lesson_key（未建档课堂返回 None，库链路整体降级为旧行为）。"""
    try:
        return LB.get_lesson_key(str(uid))
    except Exception:  # noqa: BLE001 缓存只是加速路径，坏了不拦生成
        return None


def _pub_hit(hit: dict) -> dict:
    """库行 → 对外 done 视图（与 _public(done) 同形状 + seq/mode 版本信息）。"""
    c = hit["content"]
    return {"state": "done", "title": c.get("title") or hit.get("title") or "",
            "html": c.get("html") or "", "narration": c.get("narration") or "",
            "warning": c.get("warning") or "", "seq": hit["seq"],
            "mode": c.get("mode") or "off"}


def latest(uid: str) -> dict | None:
    """查库中本课最新原理图产物（重启后前端进页仍能秒出旧图）。无则 None。"""
    ref = _cache_ref(uid)
    if not ref:
        return None
    hit = PC.latest(str(uid), "lesson", ref)
    return _pub_hit(hit) if hit else None


def versions(uid: str) -> list:
    """本课历史版本档案 [{seq,title,mode,created_time}]（最新在前）；纯读库。"""
    ref = _cache_ref(uid)
    if not ref:
        return []
    return PC.versions(str(uid), "lesson", ref)


def view(uid: str, seq) -> dict | None:
    """看指定旧版产物（零外呼零扣分）：同 latest 的 done 视图；无则 None。"""
    ref = _cache_ref(uid)
    if not ref:
        return None
    hit = PC.get(str(uid), "lesson", ref, int(seq))
    return _pub_hit(hit) if hit else None


def promote(uid: str, seq) -> dict:
    """旧版设为当前版：库内拷贝成新版本（不碰 LLM、零扣分）；已是最新则 noop。"""
    ref = _cache_ref(uid)
    if not ref:
        return {"success": False, "error": "还没有本课，无历史版本"}
    r = PC.promote(str(uid), "lesson", ref, int(seq))
    log.log("xz_board", "explain_promote", "success" if r.get("success") else "fail",
            {"uid": str(uid), "seq": int(seq), "new_seq": r.get("seq"),
             "noop": bool(r.get("noop"))})
    return r


def start(uid: str, refresh: bool = False) -> dict:
    """开一页原理图作业（点击即调）。返回 {success, job|error, reused?}。

    板上没内容 → 拒收（不开工不扣分）；已有在飞作业 → 直接复用（防双开双扣分）；
    非 refresh 且库中有同课 done 产物 → 挂成 done job 秒回（规则 2：永远复用，零成本）；
    refresh → 开思考深度重画（规则 1，多花积分、更慢），成功写新版本行。
    素材取当前快照定格进提示词（生成期间继续上课不改已发出的请求）。
    """
    uid = str(uid)
    run = running_job(uid)  # 快速短路；权威判定在下方持锁处（防 check-then-act 竞态）
    if run:
        return {"success": True, "job": run, "reused": True}
    ref = _cache_ref(uid)
    if not refresh and ref:
        hit = PC.latest(uid, "lesson", ref)
        if hit:
            c = hit["content"]
            job = {"job_id": "cache-" + uuid.uuid4().hex[:12], "uid": uid,
                   "state": "done", "created_ts": int(time.time() * 1000),
                   "title": c.get("title") or "", "html": c.get("html") or "",
                   "narration": c.get("narration") or "",
                   "warning": c.get("warning") or "", "error": None}
            with _LOCK:
                _JOBS[job["job_id"]] = job
                _gc_locked()
            log.log("xz_board", "explain_cache_hit", "success",
                    {"uid": uid, "seq": hit["seq"], "mode": c.get("mode") or "off"})
            return {"success": True, "job": _public(job), "reused": "cache"}
    snap = LB.get_state(uid)
    a = LB.get_assign(uid) or {}
    label = a.get("label") or ""
    if not _has_material(snap):
        return {"success": False,
                "error": "黑板上还没有本课内容：先请老师开讲，再点「原理图」"}
    prompt = build_prompt(snap, label)
    mode = "on" if refresh else "off"
    job = {"job_id": uuid.uuid4().hex[:16], "uid": uid, "state": "generating",
           "created_ts": int(time.time() * 1000), "title": None, "html": None,
           "narration": None, "warning": None, "error": None}
    with _LOCK:
        # 查在飞 + 挂新 job 同一次持锁完成：并发双击不会各起一线程双扣分；
        # 只认黑板自身作业（排除带 _ref 的课级链，评审 Major-1：防跨轨劫持——
        # 课文页在飞时黑板复用会拿到基于课文正文而非板书快照的产物）
        for x in _JOBS.values():
            if x["uid"] == uid and x["state"] == "generating" and "_ref" not in x:
                return {"success": True, "job": _public(x), "reused": True}
        _JOBS[job["job_id"]] = job
        _gc_locked()
    threading.Thread(target=_run, args=(job["job_id"], uid, prompt, mode, ref),
                     daemon=True, name="board-explain").start()
    log.log("xz_board", "explain_start", "success",
            {"uid": uid, "job": job["job_id"], "prompt_len": len(prompt),
             "mode": mode})
    return {"success": True, "job": _public(job)}


def _finish(job_id: str, **fields) -> None:
    with _LOCK:
        j = _JOBS.get(job_id)
        if j:
            j.update(fields)


def _run(job_id: str, uid: str, prompt: str, mode: str = "off",
         cache_ref=None, pc_kind: str = "lesson", scene: str = _SCENE) -> None:
    """后台线程：LLM → interactive 校验 → 外链警告 → 终态 → 产物落库。
    任何失败只置 failed 不重发（微课纪律：防双扣分）；无请求上下文故走显式 uid 计费链。
    mode="on"（重新生成）显式开思考；mode="off" 显式关思考（与场景策略表同口径，
    显式传参不依赖表命中，测试桩/调用方行为可预测）。
    pc_kind/scene：归档轨道与计量场景（黑板链默认 "lesson"/原理图；课文页走
    "course_lesson" 与实验台场景，两轨互不串，图文结合轮 2026-11-12）。"""
    raw = ""
    try:
        raw = call_llm_for_user(uid, prompt, scene=scene, timeout=(
            _LLM_TIMEOUT_REFRESH if mode == "on" else _LLM_TIMEOUT),
            thinking=mode)
        obj = MC.validate_scene_content("interactive", raw)
        warn = MC.external_ref_note(obj.get("html") or "")
        # 先归档再置 done（同 board_lesson 评审 M-3「先落盘再记账」）：轮询到 done 的
        # 那一刻库行必已在——否则前端「秒回旧图」与测试断言都会撞进写库窗口
        if cache_ref:
            try:
                PC.put(uid, pc_kind, cache_ref,
                       {"title": obj.get("title") or "", "html": obj.get("html") or "",
                        "narration": obj.get("narration") or "",
                        "warning": warn or ""}, mode=mode)
            except Exception as e:  # noqa: BLE001 落库失败不影响本次交付
                log.log("xz_board", "explain_cache_put", "fail",
                        {"uid": uid, "job": job_id, "err": str(e)[:120]})
        _finish(job_id, state="done", title=obj.get("title"),
                html=obj.get("html"), narration=obj.get("narration"),
                warning=warn)
        log.log("xz_board", "explain_done", "success",
                {"uid": uid, "job": job_id, "html_len": len(obj.get("html") or ""),
                 "warn": bool(warn), "mode": mode})
    except cr.InsufficientCreditsError as e:
        _finish(job_id, state="failed", error=str(e) or "积分不足")
        log.log("xz_board", "explain_done", "fail",
                {"uid": uid, "job": job_id, "reason": "credits"})
    except Exception as e:  # noqa: BLE001 生成失败不影响黑板主流程
        msg = str(e) or ""
        # 截断真因直接透传（畸形轮 2026-11-17）：「再点一次」对容量不足是
        # 误导——重跑照样在同一处砍断，用户反复白等；文案本身已可读
        if "截断" in msg:
            user_err = msg[:100]
        elif isinstance(e, ValueError):
            user_err = "模型返回的内容不完整或不合格式，再点一次试试"
        else:
            user_err = f"生成失败：{msg[:80]}"
        _finish(job_id, state="failed", error=user_err)
        log.log("xz_board", "explain_done", "fail",
                {"uid": uid, "job": job_id, "err": msg[:120],
                 "raw_head": (raw or "")[:80], "raw_tail": (raw or "")[-80:]})


# ---------------------------------------------------------------- 课文级视觉产物（图文结合轮 2026-11-12，用户裁定 A 方案）
# 课文页两个常驻展示位（原理图/交互实验）的后端链：与黑板 start() 同纪律——
# 有 done 产物零成本秒回、同槽位防双开、refresh 才深度重画、产物进 principle_cache。
# 归档轨 ("course_lesson", f"{lid}:{kind}") 与黑板 "lesson" 轨完全隔离，互不劫持；
# 在飞去重按「同用户+同课文同类型」细粒度判定（原理图与实验互不阻塞，
# 区别于黑板的全局限一单：展示位天然一课两槽）。
LESSON_VIS_KINDS = ("principle", "lab")   # 公开：路由层遍历展示位/校验 kind 用
_LESSON_PC_KIND = "course_lesson"


def _lesson_ref(lid, kind: str) -> str:
    return f"{int(lid)}:{kind}"


def lesson_latest(uid: str, lid, kind: str) -> dict | None:
    """该课文该类最新 done 产物视图（进页直显；纯读库零外呼零扣分）。无则 None。"""
    hit = PC.latest(str(uid), _LESSON_PC_KIND, _lesson_ref(lid, kind))
    return _pub_hit(hit) if hit else None


def build_lesson_prompt(ctx: dict, kind: str) -> str:
    """课文标题+概要+正文 → 原理图/交互实验生成提示词。

    输出契约与 build_prompt 同形（interactive JSON，validate_scene_content
    直接复用）；事实源只有课文本身，术语/结论沿课文原文。素材截进
    _LESSON_MAT_MAX（课级单独定量，比黑板快照宽）。"""
    body = (f"课文标题：{ctx.get('title') or ''}\n"
            f"学科：{ctx.get('subject_name') or ''}\n"
            f"课文概要：{ctx.get('description') or '（无）'}\n\n"
            f"课文正文（Markdown 原文，讲解事实的唯一来源）：\n"
            f"{str(ctx.get('content_md') or '')[:_LESSON_MAT_MAX]}")
    fmt = ("【输出格式】只输出一个 JSON 对象，不要任何解释或代码围栏：\n"
           '{"title": "不超过20字的标题", "narration": "打开本页时朗读的一句导语", '
           '"html": "完整 HTML 文档字符串（<!DOCTYPE html> 开头，内联全部样式与脚本）"}\n'
           f"写 html 务必紧凑：不写注释、不留多余空行、选择器与变量名简短；"
           f"总篇幅控制在 9000 字以内（硬上限 {MC.MAX_HTML_LEN} 字，超长整页作废）。")
    if kind == "lab":
        return f"""你是学习软件的「交互实验」制作高手。请根据下面这篇课文，制作一页**自包含、可动手操作的 HTML 实验台**：学生拨动参数就能立刻看到图形/数值/状态跟着变，在做实验中把课文的核心概念亲手验一遍。

【实验纪律】
1. 画面全部用 HTML/CSS/原生 JS 完成，禁止引用任何外部资源（无 CDN/网络字体/外链图片，沙箱环境离线渲染）；
2. 设 2~4 个可调参数（滑杆/数字输入/开关），每个参数必须有肉眼可见的对应反馈（曲线、数值表或示意动画），参数范围要有意义、防无意义极值；页面至少有一处真图形（<svg> 或 <canvas>）随参数联动，只有数值与文字不算实验台；JS 要写完整可运行的语法（语法错误会让绘图脚本静默不执行，画布全白）；
3. 每个实验配一句「观察要点」，用课文里的概念直接说人话；术语与课文原文严格一致，不生造名词；
4. 所有颜色定义为 CSS 变量（:root）再引用：明亮清爽的教学配色（浅色底、一个主色、一个强调色），禁止色值散落；只用系统字体栈 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif；
5. 只依据给定课文讲解，不得虚构事实；核心结论必须作为清晰文字出现在页面上（可用 Unicode 符号，不许用外链公式渲染器）。

{fmt}

【课文素材】
{body}
"""
    return f"""你是学习软件的「原理图」制作高手。请根据下面这篇课文，制作一页**自包含、可交互的 HTML 原理讲解页**，帮学生一眼看懂这篇课文的核心原理。

【画面纪律】（源自 html-explainer 方法论：模型不生成像素，而是写画面代码交给浏览器渲染——文字必须永远清晰、可复现）
1. 画面全部用 HTML/CSS/原生 JS 完成，禁止引用任何外部资源（无 CDN/网络字体/外链图片，沙箱环境离线渲染）；
2. 一场景一焦点：把原理拆成 3~6 个步骤逐步展开，每步只有一个视觉主角，配角不加高亮；视觉主角必须是真图形（内联 <svg>/<canvas>/CSS 图形）：讲曲线、区域、图形、结构就画出形，公式条、进度条、纯文字卡不算图；JS 要写完整可运行的语法（语法错误会让整页静默只剩文字，图全部空白）；
3. 所有颜色定义为 CSS 变量（:root）再引用：明亮清爽的教学配色（浅色底、一个主色、一个强调色），禁止色值散落；
4. 只用系统字体栈：-apple-system, "Segoe UI", "Microsoft YaHei", sans-serif；
5. 动效只用 CSS transition/@keyframes + 原生 JS；页面必须至少含两种交互：步骤按钮（上一步/下一步/自动播放）+ 悬停标注或参数滑杆；
6. 术语与课文严格一致：图上的概念名词直接沿用课文原文，不生造名词；
7. 只依据给定课文讲解，不得虚构事实；核心公式/结论必须作为清晰文字出现在画面上（可用 Unicode 符号，不许用外链公式渲染器）。

{fmt}

【课文素材】
{body}
"""


def start_for_lesson(uid: str, ctx: dict, kind: str, refresh: bool = False) -> dict:
    """[deprecated · G2 2026-11-19] 课级产物链已收敛到 lesson_assets（起课统一自动生成），
    HTTP 入口 `/api/course/lessons/<lid>/visual[/<kind>]` 已关闭；本函数暂保留供旧单测直调，
    下版随旧链一并删除，勿再接新调用。

    开一单课文级原理图/交互实验（课文页展示位点击即调）。

    与 start() 同纪律：库有 done 产物→秒回 reused="cache"（零成本）；
    同槽位（uid+lid+kind）在飞→复用防双击双扣分；refresh→开思考深度重画。
    课文正文未生成→拒收（不开工不扣分）。ctx 由调用方做过归属校验。
    """
    if kind not in LESSON_VIS_KINDS:
        return {"success": False, "error": "未知的视觉产物类型"}
    uid = str(uid)
    if not str(ctx.get("content_md") or "").strip():
        return {"success": False, "error": "这篇课文还没有正文：先生成课文，再来配图"}
    ref = _lesson_ref(ctx["id"], kind)
    if not refresh:
        hit = PC.latest(uid, _LESSON_PC_KIND, ref)
        if hit:
            c = hit["content"]
            job = {"job_id": "cache-" + uuid.uuid4().hex[:12], "uid": uid,
                   "state": "done", "created_ts": int(time.time() * 1000),
                   "title": c.get("title") or "", "html": c.get("html") or "",
                   "narration": c.get("narration") or "",
                   "warning": c.get("warning") or "", "error": None}
            with _LOCK:
                _JOBS[job["job_id"]] = job
                _gc_locked()
            log.log("course", "lesson_visual_cache_hit", "success",
                    {"uid": uid, "ref": ref, "seq": hit["seq"]})
            return {"success": True, "job": _public(job), "reused": "cache"}
    prompt = build_lesson_prompt(ctx, kind)
    mode = "on" if refresh else "off"
    job = {"job_id": uuid.uuid4().hex[:16], "uid": uid, "state": "generating",
           "created_ts": int(time.time() * 1000), "title": None, "html": None,
           "narration": None, "warning": None, "error": None, "_ref": ref}
    scene = _SCENE if kind == "principle" else _LAB_SCENE
    with _LOCK:
        # 同槽位在飞去重（查+挂在一次持锁内，同黑板纪律）
        for x in _JOBS.values():
            if x["uid"] == uid and x["state"] == "generating" and x.get("_ref") == ref:
                return {"success": True, "job": _public(x), "reused": True}
        _JOBS[job["job_id"]] = job
        _gc_locked()
    threading.Thread(target=_run,
                     args=(job["job_id"], uid, prompt, mode, ref),
                     kwargs={"pc_kind": _LESSON_PC_KIND, "scene": scene},
                     daemon=True, name="lesson-visual").start()
    log.log("course", "lesson_visual_start", "success",
            {"uid": uid, "job": job["job_id"], "ref": ref, "mode": mode,
             "prompt_len": len(prompt)})
    return {"success": True, "job": _public(job)}
