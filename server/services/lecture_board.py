# -*- coding: utf-8 -*-
"""小智云端讲师黑板（2026-11-04 P1；11-04 晚「讲义分块版式」；三期=脑图+跟讲指认）。

形态铁律（用户裁定 + 项目五期契约同源）：黑板严禁大段文字流水账，内容必须是
分块讲义卡——主干卡/题干卡/选项卡/一句话推演卡(≤40字)/公式卡/短注卡；被打断时
老师用 board_replace/board_remove 改写单卡，而不是只会往下堆。超限**拒收**（强制
大脑拆短句），这是与微课「禁大段文字」规范同源的口径。

三期契约（评审四大地基修正落地，见开发日志）：
- items 保持扁平 + parent_id（树由前端拼装）：status_line/replace/remove/容量淘汰
  全部按扁平卡号工作，嵌套树会打穿既有引用链；
- 焦点单槽持续态 b["focus"]={item_id,anchor,mark,reveal,seq}：1.2s 轮询合并快照
  装不下逐句事件，用单调 seq 事件号 + 持续态消竞态；highlighted 由 focus 派生；
- 指认搭现有工具顺风车（point/reveal 参数），不新增第 11 个工具——每句多一次
  云端往返就慢一拍；
- 锚点预埋：写卡正文用〔…〕标可指片段，后端解析成 anchors[]、正文剥锚存储，
  point=N 指第 N 个锚；图卡 point=N 命中渲染契约 marks 序号，reveal=N 分步作图。

分工铁律（来自 ROG-K 两通电话取证结论，详见 _tmp_review/phone/rogk_recon6/7.json）：
- 小智云端会把 tools/call 返回文本转述/压缩改写（无逐字念稿协议），所以教学内容
  只进黑板卡片（本系统屏幕渲染），返回文本保持三层：确认句 + 状态行 + 导演指令；
- 素材文本必须进返回（云端大脑要"知道"讲什么才能讲），但限长 _MATERIAL_MAX 防
  上下文拥挤（ROG 侧 v1.9.139 外部工具描述统一截 400 字符同源纪律）；
- 工具命名全部带 board_/lesson 前缀，绝不撞小智官方工具名——撞名会让云端把
  整包工具列表丢弃（取证铁律）。

状态不落库：黑板是临时草稿，进程重启即失（物理直觉一致，可接受行为）。
用户隔离：_boards 以 uid 为键；桥侧 uid 启动时按 XZ_MCP_USER 解析一次，
HTTP 侧按 g.user_id 读取，两端只有同一用户才看得见同一块板。
"""
from __future__ import annotations

import copy
import hashlib
import re
import threading
import time
import uuid
from pathlib import Path

from config import VAULT_DIR
from services import board_plot as BP
from services import board_plot_ops as BPO
from logger_module import debug_logger as log

# ---------------------------------------------------------------- 状态容器

MAX_ITEMS = 40          # 黑板容量，超限丢最旧（物理黑板擦写行为；主干连同子卡整枝淘汰）
_MATERIAL_MAX = 800     # 返回文本里素材块限长（字符）
# ---- 题目原图上板（C 方案 2026-11-08 用户裁定：原图打底 + 老师自由补画）----
_IMG_MAX_PER_PROBLEM = 3      # 单题最多几张原图（防批量 OCR 图海淹板）
_IMG_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}
_MD_IMG_REF_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")   # MD 图片引用整体（剥引用用）
_LIST_TOP_N = 10        # 错题菜单一次列几道
_STATUS_MAX = 380       # 状态行限长（评审 2026-11-09：带卡正文摘要后放宽，老师要能
                        # 照板重讲；仍防长板把返回文本撑爆）
# 口播纪律自检行（2026-11-19 吞字补板轮）：拼在板面摘要之后、不吃 _STATUS_MAX
# 截断预算——每个工具返回都带的广播位，把「念符号带中文名、说了就要上板」
# 钉进老师高频能看到的地方（TTS 吞字只能在产出端预防，这是产出端提醒）
_TALK_DISCIPLINE = ("\n口播自检：念符号带中文名（矩阵A、A的转置），"
                    "说出口的内容就要有板书落点（写卡或红点指到）；"
                    "例子、数字、性质，先上卡再开口；"
                    "图被拒就改好重画，绝不弃画")
_UNEXPLAINED_MAX = 24   # 「写了还没讲」卡队列保留上限（镜检只需尾部若干张）

# ---- 「AI老师讲」网页指派（v0.2.8 多入口进黑板）----
# 前端入口按钮 POST /api/board/assign 记一条待讲目标（错题/知识点），老师首次
# get_lesson_material 时拿到注入指导语并条件消费（kp 素材瞬抖读不到时不误清，
# 留给下次取料重试；评审 Minor-2）；
# 超时未被取用自动作废（点了没上课的陈旧指派不会误开讲）。
# 指派不被擦板作废（中位线定理误杀事故 2026-11-07 用户裁定 A）：擦板只整理板
# 面内容，指派是学生换课意图，只被取料消费/TTL 过期/新指派覆写三件事终结。
_ASSIGN_TTL_S = 600     # 指派有效期（秒）：超时视为学生没真上课，静默作废
# text 型=课文框选原文指派（追问笔记树轮 2026-11-12）：target_id=文本稳定哈希（同源去重用），
# raw_text 随指派存内存（进程重启即失，指派本就是 TTL 分钟级短命语义）。
# lesson 型=整堂课时指派（目标导向课程轮 2026-11-11）：target_id=course_lessons.id，
# 课文素材不随指派存（长文），指导语/重放现取 DB——课文被删即落空返空串。
_ASSIGN_KINDS = ("error", "kp", "text", "lesson")
_LESSON_TXT_MAX = 2800  # 指导语/重放内嵌课文限长（超长截断并在文末提示老师分段推进）
# ---- 句级板书硬纪律（2026-11-19 用户裁定：「每一句话都必须落在板书上」，
# 替代旧的 260 字干讲口径——内容句强制有板书，寒暄/过渡豁免）----
# 内容句判定：纯寒暄/过渡句整体豁免（拆句后每段都是过渡词才算寒暄）；
# 否则长度 ≥ 阈值，或短句里带可板书实词（数字/字母/符号=式子线索，
# 或通用学科术语词表——通用关键词机制，不含具体课程内容）。阈值上线后按实弹体感调。
_CONTENT_SENT_MIN = 12   # 这么多字及以上的句子默认算内容句
# 密度镜阈值（2026-11-24 密度镜轮，实弹《转置》课 gap 全在 7~14）：上板动作
# 之前已经连着讲了这么多句内容没落板，就算「写得慢」递话；1~2 句跟写节奏不误伤。
# 上线后按实弹体感调（与 _CONTENT_SENT_MIN 同纪律）。
_SLOW_GAP_MIN = 3
_TRANS_SEG_RE = re.compile(
    r"^(好的?|好嘞|嗯+|哦+|行|那|那么|接下来|然后|我们|咱们|大家|同学们|请看|看黑板|看这里|看这"
    r"|懂了吗|懂了没|懂不懂|明白(了)?吗|听懂(了)?吗|记住(了)?吗|是不是|对不对|有没有问题|有问题吗"
    r"|没问题吧|准备好(了)?吗|继续|下一个|来看下一个|我们看下一个|先到这里|先停一下|下课|休息"
    r"|对吧|是吧|好吗|可以吗)([!！?？。.,，、~ ]*)$")
_BOARD_WORD_RE = re.compile(
    r"[0-9a-zA-Z=＝+\-×÷∑√∞⊥∥→|^/]|[（）\[\]{}]"
    r"|(矩阵|向量|行列式|转置|逆矩阵|特征值|特征向量|二次型|线性|方程|公式|定理|定义|性质"
    r"|结论|推论|图像|图象|坐标|函数|角度|面积|体积|斜率|系数|常数|代入|消元|求解|证明|推导"
    r"|等于|大于|小于|正比|反比|概率|平均|中位数|众数|方差|区间|单调|极值|导数|切线"
    r"|频率|数据|统计|流程|分类|层次|步骤)")
# 吞字残骸探测（2026-11-18 实弹轮：字幕「所有形如 的向量」——坐标式被云端 TTS
# 文本归一化吞成空格）。口径：中文正文句中本不该有空格，「汉字 空格 汉字」
# 即吞字强特征（中英混排的空格两侧必挨字母，不误触；多发空格已在入口压单）
_TN_TRACE_RE = re.compile(r"[\u4e00-\u9fff] [\u4e00-\u9fff]")
_ASSIGN_STORE_MAX = 40  # 指派标题存储硬顶（防绕过展示层限长直调 set_assign 塞长文；
                        # 必须 ≥ routes_board._ASSIGN_LABEL_MAX 展示层限长，评审 Minor-4）

# ---- 口播字幕流与课件归档（黑板两段式版式轮 2026-11-05）----
# 字幕来源唯一：EXE 虚拟小智把云端下发的 tts sentence / stt 文本上报
# /api/board/speech（真机 ESP32 那条路文本只到设备，服务端拿不到 → 前端退化为卡片流）。
_SPEECH_MAX = 400       # 内存里保留的字幕条数（滚动淘汰；太短会把长讲解的讲稿烧缺）
_SPEECH_OUT = 160       # state 一次回传给前端的条数（前端按 id 去重增量渲染）
_SPEECH_TEXT_MAX = 200  # 单句限长（超长截断，不上文字墙）
_CAPTION_MAX = 400      # 烧进图里的讲稿限长（一图的解说不宜长）
_OUTBOX_MAX = 40        # 待归档页上限（前端逐张出 PNG 后回执删除）
_SPEECH_ROLES = ("teacher", "student")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _now_ms() -> int:
    return int(time.time() * 1000)

# 讲义卡限长（字符）：超限拒收并回拆卡指导——"每块只许短句"的代码化铁律。
# 该表同时是 kind 白名单：登记 topic=脑图主干卡（三期），叶子卡挂在主干下面。
_CARD_LIMITS = {"step": 40, "note": 40, "formula": 80, "options": 160,
                "problem": 200, "plot": 60, "topic": 20}
_KIND_ALIAS = {"text": "note"}          # 大脑惯性写 text → 归一为 note
# 无图写卡硬闸（2026-11-25 用户裁定：「说话必须画图」是最高原则——实弹语文课
# 三面镜递话 36 次被充耳不闻：23 张文字卡只 1 张图上板，光靠嘴劝不住，改拦手）：
# 连写 ≥N 张文字卡没新图，或图被拒欠账未偿 → board_write 直接拒写，画成功才放行。
# 拒收文案附保过图例（宽容收编后 flow 三节点几乎不可能再被拒，不存在死锁面）。
_NO_PLOT_WRITE_MAX = 5
_MIN_DRAW_EXAMPLE = ('{"plot_type":"diagram","shape":"flow","nodes":'
                     '[{"id":"a","text":"审清题目"},{"id":"b","text":"找准角度"},'
                     '{"id":"c","text":"组织语言"}],'
                     '"edges":[{"from":"a","to":"b"},{"from":"b","to":"c"}]}')
# 硬闸拦截标记（评审 Major-1）：本轮 board_write 被闸拦下时置 True，
# execute_tool 据此只叠「指向画图」的镜，抑制一切催写卡镜——同一条返回
# 里既「不许写卡」又「先写一卡」会把弱模型引入拦截→写卡→再拦截的空转。
# thread-local：桥线程写读，不跨线程串味。
_gate_hit = threading.local()
_FORMULA_KINDS = ("formula",)
# 支持〔〕锚点指认的文本卡型；plot 走契约 marks 序号指认；formula/options 整卡高亮
_POINT_TEXT_KINDS = ("topic", "problem", "step", "note")
_ANCHOR_RE = re.compile(r"〔([^〕]{1,40})〕")   # 正文内可指片段（≤40 字/个）

_lock = threading.Lock()
_boards: dict[str, dict] = {}   # uid -> {rev, seq, items, focus, focus_seq, ...}
_bridge_uid: str | None = None  # 桥绑定的用户（启动时解析，routes_board 展示用）


def _board(uid: str) -> dict:
    """取/建该用户黑板。调用方必须持有 _lock。"""
    b = _boards.get(uid)
    if b is None:
        b = {"rev": 0, "seq": 0, "items": [], "source_error_id": None,
             "bridge_connected": False, "anim": None,
             "focus": None, "focus_seq": 0,
             # 字幕流与归档出件箱：speech_seq 单调发号；claim_upto=已分配给某张图的
             # 最大字幕号（闭窗时整段认领，保证一句话不会被两张图重复烧）；
             # lesson_key=本课键（换题即轮换，一张题=一份课件）；outbox=待出 PNG 的定稿页
             "speech": [], "speech_seq": 0, "claim_upto": 0,
             "lesson_key": None, "outbox": [], "outbox_seq": 0,
             # session_key=本次上课的会话键（擦黑板结课轮 2026-12-01）：首条字幕即生成，
             # 只被 hard_clear 清——结课总结按它归属本课对话（与课件键 lesson_key 解耦：
             # 没画过图的课没有课件，但照样有对话要总结）
             "session_key": None,
             # 网页「AI老师讲」指派：{kind, id, label, ts}，一次性消费（见上常量区）
             "assign": None,
             # 讲课连续性（2026-11-09「讲课不连续」事故）：
             # lesson_kp=本课在讲的指定知识点 {id,label}——指派一次性消费后素材
             # 仍须课内可重放（学生说「继续/没听懂」时老师取料拿得回内容）；
             # unexplained=写上板但老师还没开口讲过的卡号队列（老师一句口播即清零）；
             # q_unboarded=学生追问计数（2026-11-16 实弹轮：追问阶段板书不同步）——
             # 学生每说一句 +1，任何上板动作清零；≥2 时镜检拦嘴（见 _q_unboarded_mirror）；
             # lesson_txt=本课在讲的指派课时 {id,label}（与 lesson_kp 同性质互斥，
             # 目标导向课程轮：课文讲一半被追问时重放课文素材，防有料断讲）；
             # sent_no_board=上次板书动作以来讲过的内容句数（2026-11-19 句级硬纪律
             # 轮：替代 260 字干讲口径——内容句没上板即拦嘴，上板/改写/擦板清零）；
             # sent_no_focus/focus_seq_seen=「红点没动」的内容句数与上次记账时的焦点号
             # （自动跟随命中或显式 point 都会升 focus_seq → 视为红点跟嘴即清，不升则拦嘴递〔〕法）；
             # tn_drop/tn_last=本轮待提醒的「吞字残骸」句计数与残句样本
             # （2026-11-18 实弹轮：坐标式被 TTS 吞成空格，下次工具返回提醒一次）；
             # cards_since_plot=上次画图以来新上板的文字卡数（2026-11-18 三轮定镜，
             # 2026-11-19 收紧：≥1 张无新图即镜检拦嘴——每段落第一张文字卡前先有图）；
             # dry_strikes=本课内句级干讲镜实际触发过几次（2026-11-24 验收三轮：
             # 实弹课老师被拦一次写一卡后又连讲 12 句——单次提醒对弱模型约束不够，
             # 仿 tn_strikes 逐次升级文案；擦板/换课清零，上板动作不清零）；
             # slow_gap/slow_strikes=密度镜账（2026-11-24 密度镜轮，实弹《转置》课
             # 11 次上板但节奏是「讲 7~14 句→写 1 卡」，上板即清零旧法把缝里没上板的
             # 句子全豁免、干讲镜整课 0 触发）：上板/改写/擦卡清零前若已讲≥阈值即记
             # slow_gap 待递，_sentence_mirror 当场消费并累 slow_strikes（封顶 9，
             # 擦板/换课清零）；与 dry_strikes 分工：dry=「调了工具还不上板」，
             # slow=「上了板但前面攒了太多句」；擦板本身不记 slow（换段正当动作）；
             # draw_debt/draw_strikes=画图欠账镜账（2026-11-24 欠账镜轮，实弹课
             # board_draw 被拒一次后整课 19 张文字卡弃画不试，plot_lag 单次递话被
             # 充耳不闻）：debt=被 validate_plot 拒收且尚未补上图的累计次数（偿账前
             # 每次工具返回触发式重递），strikes=欠账镜实际递话次数（封顶 9，逐次
             # 升级）；成功画图清 debt，擦板/换课清两账；与 plot_lag 分工：
             # plot_lag=「一直没画图」，debt=「画了被拒还想赖掉」（有欠账时 plot_lag 让位）
             "lesson_kp": None, "unexplained": [], "q_unboarded": 0,
             "lesson_txt": None, "sent_no_board": 0, "sent_no_focus": 0,
             "focus_seq_seen": 0, "tn_drop": 0, "tn_last": "",
             "tn_strikes": 0, "dry_strikes": 0,
             "slow_gap": 0, "slow_strikes": 0,
             "draw_debt": 0, "draw_strikes": 0,
             "cards_since_plot": 0, "no_plot_writes": 0, "hinted_types": [],
             # G2 课级资产（2026-11-19）：本课资产键（起课链写入，黑板面板据此轮询
             # /api/lesson/assets 清单；换课 rotate 归零，新课起工再写）；
             # notice_announced=已向老师播报过的资产 id（转述防重复，换课归零）
             "asset_key": None, "notice_announced": []}
        _boards[uid] = b
    return b


def set_bridge_status(connected: bool, uid: str | None = None) -> None:
    """桥连接态回写（前端指示灯数据源）；uid 给定时同时记录桥绑定用户。
    评审 Major-4：桥只绑定一个用户，只写它自己的板——不串别的用户的板，
    且写板必升 rev，否则前端 changed=False 早退指示灯永远不更新。"""
    global _bridge_uid
    with _lock:
        if not uid:
            return
        _bridge_uid = uid
        b = _board(uid)
        b["bridge_connected"] = connected
        b["rev"] += 1


def get_state(uid: str, since_rev: int = 0) -> dict:
    """HTTP 轮询出口：since 与当前 rev 一致时只回 changed=False（省全量 items）。"""
    with _lock:
        b = _boards.get(uid)
        rev = b["rev"] if b else 0
        if rev == since_rev:
            return {"rev": rev, "changed": False}
        b = _board(uid)
        return _snapshot(b)


def _anim_pub(a):
    """对外快照：去掉服务端内部字段（前端只需 state/title/canvas_html/steps/current）。
    评审融合轮 M-1：gen/style/src 都是服务端去重专用标记，新增内部字段务必进此集合。
    anim_attempted（G1a 2026-11-18 防抖标记）同属服务端私有，进剥离集。
    ck_ans（checkpoint 判分记录，Sitor 借鉴轮 Phase 3）同进剥离集，但其结论以
    done/correct 形式下发——前端题卡要显示「已答」，分支重放要知道对错。
    steps 是内层可变列表，深拷贝后才出锁，保持「内层不漏」纪律。"""
    if not a:
        return None
    out = {k: v for k, v in a.items()
           if k not in ("gen", "style", "src", "anim_attempted", "ck_ans",
                        "ck_news")}
    if isinstance(out.get("steps"), list):
        out["steps"] = copy.deepcopy(out["steps"])
        # checkpoint 防漏（Phase 3）：answer 永不出服务端判分域；已答的步
        # 附 done/correct（学生可见的反馈状态，不是答案本身）
        cka = a.get("ck_ans") or {}
        for i, s in enumerate(out["steps"]):
            if not isinstance(s, dict):
                continue
            c = s.get("checkpoint")
            if not isinstance(c, dict):
                continue
            c.pop("answer", None)
            r = cka.get(str(i))
            if r is not None:
                c["done"] = True
                c["correct"] = bool(r)
    if isinstance(out.get("ops"), list):      # Phase 1 ops 轨：内层可变，同 steps 口径深拷
        out["ops"] = copy.deepcopy(out["ops"])
    return out


def _snapshot(b: dict) -> dict:
    """持锁内的 state 快照（clear/write 等变更后直接回给调用方）。
    deepcopy：卡内 data 是嵌套列表（curves/segs/points），浅拷贝会把内部可变对象
    漏给调用方；卡内 data 约定只整体替换、不改内层。"""
    return {
        "rev": b["rev"], "changed": True,
        "items": copy.deepcopy(b["items"]),
        "source_error_id": b["source_error_id"],
        "bridge_connected": b["bridge_connected"],
        "anim": _anim_pub(b.get("anim")),
        # G2 资产清单面板定位键（无指派 free 课懒开工后也有值；可空）
        "asset_key": b.get("asset_key"),
        "focus": dict(b["focus"]) if b.get("focus") else None,
        # 字幕流只回最近 _SPEECH_OUT 条（前端按 id 增量渲染，整页不滚只内区滚）
        "speech": copy.deepcopy(b["speech"][-_SPEECH_OUT:]),
        "lesson_key": b.get("lesson_key"),
        # 出件箱：已被新图顶走/擦板定稿的页，前端逐张离屏渲染成 PNG 上传后回执删除
        "outbox": copy.deepcopy(b.get("outbox") or []),
    }


def clear_board(uid: str) -> dict:
    """擦黑板（HTTP 与 board_clear 工具共用），返回擦后的 state。
    擦板=这一页板书讲完：先把还挂着的那张图的口播闭窗入库（outbox），
    再把板上全部图卡送进出件箱，前端随后逐张出 PNG 归档成课件页。"""
    with _lock:
        b = _board(uid)
        n = len(b["items"])
        _close_open_caption_locked(b)          # 最后一张图的口播先定稿
        for i in b["items"]:
            if i["kind"] == "plot":
                _outbox_push_locked(b, i)
        b["items"] = []
        b["unexplained"] = []       # 板空了进度镜同步归零（lesson_kp 与 assign 同理保留）
        b["q_unboarded"] = 0        # 擦板重开：追问没上板的旧账一并清零
        b["sent_no_board"] = 0      # 擦板重开：句级干讲账清零
        b["sent_no_focus"] = 0      # 擦板重开：句级红点账清零
        b["cards_since_plot"] = 0   # 擦板重开：图打头阵账也清零
        b["no_plot_writes"] = 0     # 硬闸账同步从头起（2026-11-25 无图写卡闸）
        b["draw_debt"] = 0          # 擦板重开：画图欠账两账从头起（2026-11-24 欠账镜轮）
        b["draw_strikes"] = 0
        b["tn_drop"] = 0            # 擦板重开：吞字提醒旧账一并清零
        b["tn_last"] = ""
        b["tn_strikes"] = 0         # 吞字递数从严账也从头起（追递升级不跨课）
        b["dry_strikes"] = 0        # 干讲升级账同步从头起（擦板=新课开账）
        b["slow_gap"] = 0           # 密度镜两账从头起；擦板自身不记 slow（见账本注释）
        b["slow_strikes"] = 0
        b["hinted_types"] = []      # 擦板重开：选图提议去重账也从头起
        b["source_error_id"] = None
        # 擦板不清指派（中位线定理误杀事故 2026-11-07）：常见流是「点指派开新课 →
        # 先擦旧板书 → 请老师上课」，旧语义把刚下发的指派连带作废，老师取料落回
        # 错题清单。指派只被取料消费/TTL 过期/新指派覆写终结。
        # 擦板不清舞台（融合轮 2026-11-09 用户裁定）：原理图是课级资产与指派同口径，
        # 旧语义「擦板连舞台一起收」是为换题设计，但换题由新指派覆写重开工；
        # 同课重讲流里擦板不该把刚生成的画面丢弃（学生随时可看）。
        if b.get("focus"):
            b["focus"] = None
            b["focus_seq"] += 1   # 焦点消失也是事件：seq 单调，前端才认这一帧
        # 擦板后同步焦点记账：这次焦点变动不算「红点跟上了嘴」（板上已没得指）
        b["focus_seq_seen"] = b["focus_seq"]
        b["rev"] += 1
        snap = _snapshot(b)
    log.log("xz_board", "clear", "success", {"uid": uid, "removed": n,
                                             "outbox": len(snap.get("outbox") or [])})  # 日志 I/O 锁外（评审 Minor-3）
    return snap


def hard_clear(uid: str) -> dict:
    """用户点「擦黑板」结课专用彻底清场（区别于老师讲课中途的 board_clear 轻擦）。

    用户裁定（2026-12-01）：点擦板一定是全新课程，从头开始，不接旧内容。故在 clear_board
    （已归档全部图卡 + 清 items + 清各镜账）之上，额外清掉会「遗留上一堂课」的三样：
      - 字幕流 speech（旧课的师生对话不再显示，也不再喂给下一段归档讲稿）；
      - 原理图舞台 anim（融合轮 11-09「擦板不清舞台」只适用讲课中途换页，结课须收）；
      - 本课课件键 lesson_key（置 None，下一堂课首张图自然另起新课件，不并入旧课）。
    指派 assign 保留（换课意图，11-07 裁定口径）：先指派→擦旧板→请老师上课的常见流不受影响。
    """
    snap = clear_board(uid)          # 先走既有归档+清卡（图进 outbox，携各自 lesson_key 归档不受影响）
    popped = ""
    with _lock:
        b = _board(uid)
        # 会话键原子摘走（评审 Major-1）：同锁内取值+置空，并发双擦只有先摘到的人
        # 拿得到本课对话归属，杜绝双份总结/双扣分/笔记重复入库
        popped = b.get("session_key") or ""
        b["speech"] = []
        b["speech_seq"] = 0
        b["claim_upto"] = 0
        b["session_key"] = None   # 结课翻篇：下一堂课首条字幕另起新会话键
        b["anim"] = None
        b["lesson_key"] = None
        b["lesson_txt"] = None
        b["lesson_kp"] = None
        b["outbox"] = snap.get("outbox") or b.get("outbox") or []  # 保留待出 PNG 的归档页
        b["rev"] += 1
        snap = _snapshot(b)
    snap["session_key_popped"] = popped   # 结课总结链唯一取键入口（routes 侧据此起后台提炼）
    log.log("xz_board", "hard_clear", "success",
            {"uid": uid, "outbox": len(snap.get("outbox") or []),
             "popped": bool(popped)})
    return snap


# ---------------------------------------------------------------- 网页「AI老师讲」指派（v0.2.8）

def lesson_teach_pack(uid: str, lid) -> dict | None:
    """课时素材唯一实现：归属三表链（lesson→module→goal.user_id）+ 课文非空。
    查无此课 / 不属于你 / 课文还没写成 → None（指派层据此拒，绝不把老师往不存在的课文上引）。"""
    conn = _conn_factory()()
    try:
        row = conn.execute(
            "SELECT l.title, l.content_md, g.subject_name "
            "FROM course_lessons l JOIN course_modules m ON l.module_id = m.id "
            "JOIN learning_goals g ON m.goal_id = g.id "
            "WHERE l.id = ? AND g.user_id = ?", (lid, str(uid))).fetchone()
    finally:
        conn.close()
    if not row or not str(row[1] or "").strip():
        return None
    return {"title": str(row[0] or "").strip() or "未命名课文",
            "text": str(row[1]), "subject": row[2] or "通用"}


def set_assign(uid: str, kind: str, target_id, label: str, raw_text: str = "") -> dict:
    """记一条网页指派讲解目标（入口按钮→跳黑板→老师取料时注入开讲指导）。
    归属校验由调用方（routes_board）走素材唯一实现把关；重复指派覆写（学生改口）。
    raw_text：text 型指派的选中原文全文（label 只是提示条短标题，指导语要用原文）。"""
    if kind not in _ASSIGN_KINDS:  # 白名单在此生效，防绕过路由直调时 _assign_directive 落到错误文案分支（CodeReview Suggest-5）
        raise ValueError(f"unknown assign kind: {kind}")
    a = {"kind": kind, "id": target_id, "label": str(label or "")[:_ASSIGN_STORE_MAX],
         "ts": _now_ms()}
    if kind == "text" and raw_text:
        a["raw_text"] = str(raw_text)[:600]
    with _lock:
        _board(uid)["assign"] = a
    log.log("xz_board", "assign_set", "success",
            {"uid": uid, "kind": kind, "id": target_id})
    return a


def _fresh_assign_locked(b: dict):
    """取未过期指派；过期即清（调用方持锁）。"""
    a = b.get("assign")
    if not a:
        return None
    if _now_ms() - int(a.get("ts") or 0) > _ASSIGN_TTL_S * 1000:
        b["assign"] = None
        return None
    return dict(a)


def get_assign(uid: str):
    """查当前指派（黑板页提示条/自动开课用），不消费。无/过期回 None。"""
    with _lock:
        return _fresh_assign_locked(_board(uid))


def _take_assign(uid: str):
    """消费指派（取到即清）。无/过期回 None。现仅供测试/应急；
    取料主流程已改条件消费（get_assign + _drop_assign，评审 Minor-2）。"""
    with _lock:
        b = _board(uid)
        a = _fresh_assign_locked(b)
        if a:
            b["assign"] = None
        return a


def _drop_assign(uid: str, a: dict) -> None:
    """按 ts 认账清除指派（评审 Minor-2）：只清自己读过的那一条，
    并发间被学生改口覆写的新指派不误伤。幂等。"""
    with _lock:
        b = _board(uid)
        cur = b.get("assign")
        if cur and a and cur.get("ts") == a.get("ts"):
            b["assign"] = None


def _asset_slideshow_directive(uid: str, lid) -> str:
    """本课 AI 课程放映清单（2026-11-25 用户裁定：老师进课后逐个 AI 课程地讲，
    相当于做 PPT 带 PPT 上课）。按 aidx 序列每张 id/title/state 并定式投屏节奏；
    只统计 principle 行（lab 不进放映清单，plan 假定口径）；查无资产/查询瞬抖
    返空串不阻断取料（旧课未起工时指导语维持原「舞台优先」段口径）。"""
    try:
        from services import lesson_assets as LA
        items = [x for x in LA.list_view(str(uid), f"lesson:{lid}")
                 if x["kind"] == "principle"]
    except Exception as e:  # noqa: BLE001 清单查不到不阻断取料主流程
        log.log("xz_board", "asset_slideshow", f"error:{e}", {"uid": uid, "lid": lid})
        return ""
    if not items:
        return ""
    lines = "\n".join(
        f"- id={x['id']} {x['title'] or 'AI 课程' + str(x['aidx'])}（{x['state']}）" for x in items)
    # 放映账本同步（2026-11-26 实弹：7 张全 ready 只投了 1 张——开讲一次性指令
    # 被后续几十次工具返回淹没）：ready 的 principle 落进 b["slide"]，
    # status_line 据此常挂进度条；指令注入与重放两路都经过这里，覆写幂等
    ready_items = [{"id": x["id"], "title": x["title"]} for x in items
                   if x["state"] == "ready"]
    with _lock:
        _board(uid)["slide"] = ready_items
    if not any(x["state"] == "ready" for x in items):
        return ("\n本课 AI 课程放映清单（按讲课顺序，相当于本课的 PPT；全部还在生成中）：\n" + lines +
                "\n就绪一张投一张：先 board_write 建 topic 主干卡讲开头，工具返回出现"
                "[资产就绪]即按清单顺序从那张开始投屏，之后逐个 AI 课程地讲。\n")
    return ("\n本课 AI 课程放映清单（按讲课顺序，相当于本课的 PPT）：\n" + lines + "\n"
            "放映方式（逐个 AI 课程地讲）：第一张 ready 生成完已自动投屏；每张用 "
            "board_anim_step 步步讲完（有随堂检查就停下等学生答完再推进），"
            "讲完一张用一句话过渡，再 board_show_asset 投下一张 ready 的；"
            "文字卡只做标题与收尾小结——不得脱离课件干讲，放映清单还有没投的卡时"
            "不许一路文字卡讲完整课。\n")


def _assign_directive(uid: str, a: dict) -> str:
    """「📌网页指定讲解」指导语（注入 get_lesson_material 头部，调用方已消费）。
    kp 型现取素材（知识点描述/掌握度/名下错题）；素材已删则指导语落空返空串，
    绝不把老师往不存在的内容上引。"""
    if a["kind"] == "text":
        t = str(a.get("raw_text") or "").strip()
        if not t:
            return ""
        return (f"📌网页指定讲解：学生刚从课文里框选了这段内容，点名要你讲：\n「{t}」\n"
                "先 board_write 建 topic 主干卡把这段内容讲透（它在说什么→为什么→"
                "关键处拆开讲），建完主干卡第二步就 board_draw 一张总览图定场\n"
                "（这段内容的结构/关系/图形画成一张图，学生第一眼要有得看）。\n"
                "讲课纪律：一张卡讲透再写下一张（写完就停嘴连写多张=没上课）；"
                "每进入一个新要点，先 board_draw 一张代表它的图打头阵；"
                "讲的内容落不进现有图里就画新图，别硬塞旧图；"
                "board_draw 被拒是格式错，按拒收提示立刻改好重试（减节点或换图型），"
                "绝不拿被拒当不画的理由——一课至少一张图；"
                "板上没出新卡/新图之前，不要往下讲新内容；"
                "每条性质、每个例子、每组数字各自成卡，开口之前先写卡，"
                "别攒几句才补一张；"
                "板上所有卡都讲完、学生点头之前，不要结课道别。\n")
    if a["kind"] == "lesson":
        try:
            pack = lesson_teach_pack(uid, a["id"])
        except Exception as e:  # noqa: BLE001 课文瞬抖读不到不阻断取料主流程（消费侧留指派重试）
            log.log("xz_board", "assign_lesson_pack", f"error:{e}", {"uid": uid, "lid": a["id"]})
            return ""
        if not pack:
            return ""
        txt = pack["text"].strip()
        if len(txt) > _LESSON_TXT_MAX:
            txt = txt[:_LESSON_TXT_MAX] + "\n（课文较长只展示到这里——先把展示部分讲完，学生要继续时用「继续」，你按板书进度往下讲）"
        slide = _asset_slideshow_directive(uid, a["id"])  # 2026-11-25：逐个 AI 课程地讲的放映清单
        return (f"📌网页指定讲解：学生点名要你讲学科「{pack['subject']}」课上的这一堂课"
                f"「{pack['title']}」。课文全文如下：\n{txt}\n"
                "开讲方式：先 board_write 建 topic 主干卡（这堂课的标题），"
                "紧接着第二步就 board_draw 一张整课总览图定场（结构图/示意图/函数图像，"
                "选最能代表这堂课的一张）——学生第一眼黑板上就要有图可看；"
                "先把课文按逻辑顺序拆成 2-4 个关键点逐一建卡讲解——每张卡讲透"
                "（结论→为什么→举例子）再写下一张（写完就停嘴连写多张=没上课）；"
                "公式用 formula 卡。\n"
                "画图铁律（每个段落图打头阵）：每进入一个新的关键点/段落，"
                "第一步就 board_draw 一张代表这一段落的图上板打头阵，再开嘴讲；"
                "讲的内容落不进现有的图里，立刻画新图，别硬塞旧图。"
                "board_draw 被拒是格式错，按拒收提示立刻改好重试（减节点或换图型），"
                "绝不拿被拒当不画的理由——一课至少一张图。"
                "选图速查：关系/层级→diagram(flow/tree)，拆原理理思路→mermaid，"
                "数量对比→stats(bar)、占比→pie、相关性→scatter，函数变化→function，"
                "区间→numberline，角度→unitcircle/polar，几何→geometry，"
                "过程步骤→timeline，要点清单/对比表→diagram 排版块（PPT 式版式）。\n"
                # 幕布舞台缺席修复（2026-11-24 验收三轮）：本课起课已排了原理图资产
                # （实弹 10:18 课 principle×2 全程没投屏），但 lesson 型指导语从没告诉
                # 老师「幕布=边说边画」这条正路——kp/error 型有舞台段、lesson 型没有，
                # 能力做了没人用。口径对齐 kp 型并钉死投屏优先级。
                "舞台优先（幕布就是边说边画）：本课的原理图/实验页已随起课排好后台生成"
                "（不用你开工，再调 board_render_anim 只会重复扣费）；工具返回出现"
                "[资产就绪]的原理图后，讲到与之对应的部分，必须先 board_show_asset 投屏"
                "再 board_anim_step 逐步推进——幕布跟着你的话逐笔画，你照每步返回的"
                "口播稿念；投屏优先于画图——有现成图覆盖的段落直接投屏，不必再 "
                "board_draw，现成图盖不住的段落才画新图；有现成图不投、光靠嘴讲+文字卡=放着正路不走。\n"
                + slide +
                "讲课节奏：黑板上要始终跟着你的嘴走——每讲完一个关键点就要有新卡或"
                "新图上板，板上没出新动作之前不要往下赶新内容（你干讲两分钟，"
                "学生盯着旧板书两分钟）。密度口径：每条性质、每个例子、每组数字"
                "各自成卡——要说例子/数字，开口之前先把卡写上板，不许攒几句才补"
                "一张卡（一张卡只装一个点）。\n"
                "讲课纪律：只讲这篇课文，不擅自跳下一课、不改题；"
                "课文没讲完、学生点头之前，不要结课道别。\n")
    if a["kind"] == "kp":
        try:
            from routes_micro_course import kp_teach_pack
            pack = kp_teach_pack(uid, a["id"])
        except Exception as e:  # noqa: BLE001 素材采集失败不阻断取料主流程
            log.log("xz_board", "assign_kp_pack", f"error:{e}", {"uid": uid, "kp": a["id"]})
            pack = None
        if not pack:
            return ""
        errs = "；".join(f"错题id {e[0]}：{e[1]}" for e in (pack.get("errors") or [])) \
            or "（该知识点下暂时没有错题，举日常例子讲）"
        m = pack.get("mastery")
        prof = "尚未评估" if m is None or int(m) < 0 else f"{int(m)}%"
        return (f"📌网页指定讲解：学生点名要你讲知识点「{pack['name']}」"
                f"（学科 {pack.get('subject') or '未分类'}，当前掌握度 {prof}）。"
                f"知识点描述：{pack.get('desc') or '（无描述）'}。"
                "先 board_write 建 topic 主干卡把概念讲透（定义→关键点→易错处），"
                "能画的一定画，每个关键点图打头阵（board_draw：关系→diagram(flow/tree)，"
                "思路→mermaid，几何→geometry，函数统计→function/stats），"
                "board_draw 被拒是格式错，按拒收提示立刻改好重试，绝不拿被拒当不画的理由；"
                f"再从下面清单挑该知识点最有代表性的 1-2 道错题用 board_show_problem "
                f"上黑板配例讲（学生刚答错过，敲例子最管用）：{errs}。\n"
                "讲课纪律：一张卡讲透再写下一张（写完就停嘴连写多张=没上课）；"
                "每条性质、每个例子、每组数字各自成卡，开口之前先写卡；"
                "板上所有卡都讲完、学生点头之前，不要结课道别。\n"
                "本课原理图已自动后台生成中（不用你开工，再调 board_render_anim 只会重复扣费）："
                "先把基本概念卡讲完；工具返回提示舞台就绪后，调 board_anim_step(0) 切入舞台，"
                "之后每讲一段推一步，照口播稿念，画面跟着变。\n"
                "学生点名要看/要讲另一张原理图时，先 board_show_asset 切台再继续讲；"
                "严禁画面还停在旧图却口头讲新图。\n"
                "实践环节（G1b 2026-11-18）：概念讲完就进动手——若本知识点有讲解微课，"
                "它的交互实验页已随起课自动准备（不用你开工）：让学生去翻开动动手"
                "（调参数、看变化），你在黑板上带学生把现象说成结论；没实验页就改用"
                "舞台逐推重讲。\n")
    return (f"📌网页指定讲解：学生刚从网页点名要讲错题 id {a['id']}（{a['label']}）。"
            f"不用翻清单选题，第一步就 board_show_problem(error_id={a['id']}) "
            "把它写上黑板开讲错因。\n"
            "讲课密度：每条错因、每步运算、每个数字各自成卡，开口之前先写卡，"
            "别攒几句才补一张。board_draw 被拒是格式错，改好立刻重试，绝不弃画——一课至少一张图。\n"
            "本课原理图已自动后台生成中（不用你开工，再调 board_render_anim 会覆写"
            "刚开工的舞台还重复扣费）：先把错因概念讲完，"
            "舞台就绪提示出现后调 board_anim_step(0) 切入，每讲一段推一步；"
            "学生点名要换另一张原理图时先 board_show_asset 切台再讲，绝不旧图讲新图。\n"
            "实践环节（G1b 2026-11-18）：若本题有讲解微课，它的交互实验页已随起课"
            "自动准备：让学生去动手验证刚才讲的错因，你在黑板上带学生把现象说成结论。\n")


def _kp_replay_text(uid: str, lk: dict) -> str:
    """课内指定知识点素材重放（讲课连续性）：指派已消费，但本课在讲的知识点
    还在——学生说「继续/没听懂」时老师重新取料，拿回描述与板面进度接着讲。
    素材已被删则摘除常驻，回落正常取料流程（绝不把老师往不存在的内容上引）。"""
    try:
        from routes_micro_course import kp_teach_pack
        pack = kp_teach_pack(uid, lk.get("id"))
    except Exception as e:  # noqa: BLE001 重放失败不阻断取料主流程
        log.log("xz_board", "kp_replay", f"error:{e}", {"uid": uid, "kp": lk.get("id")})
        return ""
    if not pack:
        with _lock:
            b = _board(uid)
            if (b.get("lesson_kp") or {}).get("id") == lk.get("id"):
                b["lesson_kp"] = None
        return ""
    return (f"续讲：本课正在讲学生点名的知识点「{pack['name']}」"
            f"（学科 {pack.get('subject') or '未分类'}，素材全课有效）。"
            f"知识点描述：{pack.get('desc') or '（无描述）'}。\n"
            + status_line(uid) + "\n"
            "照着板面从上往下讲：先对照状态行找出还没讲过的卡，从最旧那张起一张一张讲透；"
            "讲到没配图的卡，能画的一律 board_draw 补一张图；进新要点先画新图打头阵，"
            "讲的内容落不进现有图里就画新图；"
            "board_draw 被拒是格式错，按拒收提示立刻改好重试（减节点或换图型），绝不弃画；"
            "每条性质、每个例子、每组数字各自成卡，开口之前先写卡；"
            "学生说「继续/没听懂/再讲一下」时，就照那几张卡的正文换个例子或更直白的说法重讲，"
            "需要改写某张卡用 board_replace；原理图舞台若已就绪，也可用 board_anim_step 重推一步带学生再看一遍。"
            "板上卡片没讲完之前，严禁结课道别。")


def _lesson_txt_replay(uid: str, lt: dict) -> str:
    """课内指派课时素材重放（与 _kp_replay_text 同形，目标导向课程轮）：
    课文指派已消费，学生说「继续/没听懂」时老师重新取料，拿回课文与板面进度
    接着往下讲。课文被删/清空则摘除常驻，回落正常取料流程。"""
    try:
        pack = lesson_teach_pack(uid, lt.get("id"))
    except Exception as e:  # noqa: BLE001 重放失败不阻断取料主流程
        log.log("xz_board", "lesson_txt_replay", f"error:{e}", {"uid": uid, "lid": lt.get("id")})
        return ""
    if not pack:
        with _lock:
            b = _board(uid)
            if (b.get("lesson_txt") or {}).get("id") == lt.get("id"):
                b["lesson_txt"] = None
        return ""
    txt = pack["text"].strip()
    if len(txt) > _LESSON_TXT_MAX:
        txt = txt[:_LESSON_TXT_MAX] + "\n（课文较长只展示到这里，按展示部分推进。）"
    return (f"续讲：本课正在讲学生点名的这一堂课「{pack['title']}」"
            f"（学科 {pack['subject']}，素材全课有效）。课文如下：\n{txt}\n"
            # 放映清单随重放再递一次（2026-11-26 实弹）：开讲指令一次性，
            # 学生说「继续」取回的续讲文本原来没清单，老师彻底忘了还有几张没投
            + _asset_slideshow_directive(uid, lt["id"]) +
            status_line(uid) + "\n"
            "先对照状态行找出还没讲过的卡，从最旧那张起一张一张讲透，"
            "讲到没配图的卡能画就 board_draw 补一张；每开讲新段落先画新图打头阵；"
            "board_draw 被拒是格式错，按拒收提示立刻改好重试（减节点或换图型），绝不弃画；"
            "黑板上要始终跟着你的嘴走，"
            "讲完一个关键点就上新卡/新图，别干讲不推进；"
            "每条性质、每个例子、每组数字各自成卡，开口之前先写卡；"
            "学生说「继续/没听懂/再讲一下」时，照板上最新那张卡找到课文里对应段落，"
            "换个例子或更直白的说法把下一段接着讲完，需要改写某张卡用 board_replace。"
            "课文没讲完之前，严禁结课道别。")


def _resume_directive(uid: str) -> str:
    """黑板非空时的续讲定式（断线失忆防，2026-11-15 用户裁定：没点下课=同一堂课）：
    小智云待机/断线后重建会话，老师记忆清零，但本侧黑板与进度镜一直在——
    工具返回就是「讲到哪」的权威锚，堵住从零重开（重上题/清板/重讲题干）。
    与 kp 续讲定式（_kp_replay_text）同口径，面向一切在板课。"""
    with _lock:
        n = len(_board(uid)["items"])
    if not n:
        return ""
    return ("【课堂进行中】黑板上已有讲义，就算你刚才断线丢了记忆，这堂课也没有结束："
            "严禁 board_clear、严禁重新上题、严禁从头重讲题干。"
            "对照下面的板面状态行找出没讲过的卡，从最旧那张接着讲；"
            "学生说「继续/没听懂」就照那张卡的正文换例子重讲。"
            "board_draw 被拒是格式错，按拒收提示立刻改好重试（减节点或换图型），绝不弃画——一课至少一张图；"
            "只有学生明确说要换题，才另开新题。\n")


def _board_lesson_on(uid: str, error_id: str) -> bool:
    """该题正在板上且课堂进行中（断线重取素材时的防重开判据）。"""
    with _lock:
        b = _board(uid)
        return bool(b["items"]) and b.get("source_error_id") == error_id


def _extract_anchors(text: str) -> tuple[str, list[str]]:
    """正文剥锚：〔片段〕→ 片段（正文干净），片段按出现顺序进 anchors[]。"""
    anchors: list[str] = []
    for m in _ANCHOR_RE.finditer(text or ""):
        frag = m.group(1).strip()
        if frag:
            anchors.append(frag)
    clean = _ANCHOR_RE.sub(lambda m: m.group(1).strip(), text or "").strip()
    return clean, anchors


def _prune_focus_locked(b: dict) -> None:
    """焦点引用的卡已不在板上（淘汰/删除后调用）：清焦点，防前端追着幽灵指认。"""
    f = b.get("focus")
    if f and not any(i["id"] == f["item_id"] for i in b["items"]):
        b["focus"] = None
        b["focus_seq"] += 1


def _set_focus_locked(b: dict, item_id: int, anchor=None, mark=None, reveal=None) -> None:
    """焦点单槽：写持续态 + 单调事件号；highlighted 全部由 focus 派生。
    调用方必须已持 _lock。"""
    b["focus_seq"] += 1
    b["focus"] = {"item_id": item_id, "anchor": anchor, "mark": mark,
                  "reveal": reveal, "seq": b["focus_seq"]}
    for i in b["items"]:
        i["highlighted"] = (i["id"] == item_id)
    b["rev"] += 1


# 旁白自动跟随的目标词门槛：裸单字母点标（geometry 派生 marks 就是 A/B/C 单字）
# 只认「点A」/「A点」形式命中，防英文缩写/ABCD 连写误拖激光；纯数字/标点短语
# 不参与（误命中面大）；老师显式 point=N 仍可指认任何锚/marks，只限自动通道。
_FOLLOW_SKIP_RE = re.compile(r"^[\s\d.,%/\-+×÷()（）]+$")


def _follow_pos(sentence: str, word: str) -> int:
    """目标词在旁白句中的命中位置（最新一次），未命中 -1。"""
    w = str(word or "").strip()
    if not w or _FOLLOW_SKIP_RE.match(w):
        return -1
    if len(w) == 1:
        p = -1
        for cand in ("点" + w, w + "点"):
            q = sentence.rfind(cand)
            if q > p:
                p = q
        return p
    return sentence.rfind(w)


def _auto_follow_locked(b: dict, uid: str, sentence: str) -> bool:
    """激光跟嘴：老师刚落的一句旁白，扫全板可指对象（文本卡〔〕锚、图卡命名
    marks），取句中**最靠句尾**的命中（句尾是新信息：「先看A再连到B」指B）。
    老师的显式指认与旁白本同源，后事件赢即可；自动跟随只是老师「忘指」时的
    兜底，不伪造老师手势（无命中不动焦点）。命中后前端激光常驻追着焦点走。"""
    best = None    # (pos, item_id, anchor, mark, reveal)
    for c in b["items"]:
        k = c.get("kind")
        if k in _POINT_TEXT_KINDS:
            for idx, a in enumerate(c.get("anchors") or []):
                p = _follow_pos(sentence, str(a or ""))
                if p >= 0 and (best is None or p > best[0]):
                    best = (p, c["id"], idx + 1, None, None)
        elif k == "plot":
            for idx, m in enumerate((c.get("data") or {}).get("marks") or []):
                p = _follow_pos(sentence, str((m or {}).get("name") or ""))
                if p >= 0 and (best is None or p > best[0]):
                    rv = None
                    f0 = b.get("focus")
                    if f0 and f0.get("item_id") == c["id"]:
                        rv = f0.get("reveal")   # 已在台上的图：保住分步进度
                    best = (p, c["id"], None, idx + 1, rv)
    if not best:
        return False
    _set_focus_locked(b, best[1], anchor=best[2], mark=best[3], reveal=best[4])
    log.log("xz_board", "auto_focus", "hit",
            {"uid": uid, "item_id": best[1], "anchor": best[2], "mark": best[3],
             "pos": best[0]})
    return True


def _append_locked(b: dict, kind: str, text: str, data=None, anchors=None) -> int:
    """持锁内追加讲义卡并升 rev，返回卡号。调用方必须已持 _lock。
    扁平存储 + parent_id 挂主干（树前端拼）；容量淘汰按「枝」：主干出局连子卡一起。
    二期升级：每卡带 ts（毫秒）；plot 卡入板即「上一张图讲完」→ 闭窗定稿进 outbox。"""
    if kind == "plot":
        _close_open_caption_locked(b)          # 先收上一张图的口播（窗尾=当前字幕号）
        if not b.get("lesson_key"):
            b["lesson_key"] = uuid.uuid4().hex[:16]
    b["seq"] += 1
    card = {"id": b["seq"], "kind": kind, "text": text,
            "highlighted": False, "ts": _now_ms()}
    if kind == "plot":
        # cap_from：本图从哪条字幕起算（上一张图闭窗后的下一条，一句话不会被两张图重复烧）
        card["cap_from"] = b["speech_seq"] + 1
    if kind == "topic":
        card["parent_id"] = None
    else:
        cur_topic = next((i["id"] for i in reversed(b["items"])
                          if i["kind"] == "topic"), None)
        card["parent_id"] = cur_topic
    if anchors:
        card["anchors"] = list(anchors)
    if data is not None:
        card["data"] = data
    b["items"].append(card)
    while len(b["items"]) > MAX_ITEMS:
        head = b["items"][0]
        if head["kind"] == "topic":
            drop = {head["id"]} | {i["id"] for i in b["items"]
                                   if i.get("parent_id") == head["id"]}
            gone = [i for i in b["items"] if i["id"] in drop]
            b["items"] = [i for i in b["items"] if i["id"] not in drop]
        else:
            gone = [b["items"].pop(0)]
        for i in gone:   # 被淘汰的旧图也是一页讲过的板书 → 补收口后送进出件箱
            if i["kind"] == "plot":
                if "caption" not in i:
                    _fill_caption_locked(b, i)
                _outbox_push_locked(b, i)
    _prune_focus_locked(b)
    # 讲了没写镜归零（2026-11-16 实弹轮）：只要有新卡上板，之前的追问没上板
    # 就一笔勾销——镜检只盯「当下还在只说不写」，不翻旧账
    b["q_unboarded"] = 0
    _note_slow_gap(b)             # 密度镜记账：这次上板前已攒了几句没落板（清零前读）
    b["sent_no_board"] = 0        # 句级板书硬纪律：新卡上板即归零
    b["tn_strikes"] = 0           # 新卡上板=丢字有兜底，吞字追递从严账归零
    # 图打头阵镜记账（2026-11-18 三轮）：新图上板清零，文字卡上板累加（封顶防无界）
    if kind == "plot":
        b["cards_since_plot"] = 0
        b["no_plot_writes"] = 0     # 硬闸偿账（2026-11-25）：新图上板，写卡闸门重开
        b["draw_debt"] = 0          # 欠账镜偿账（2026-11-24）：图补上了，追递停；
        # draw_strikes 本课保留（仿 dry：同课再被拒再犯时升级次数不从头数）
    else:
        b["cards_since_plot"] = min(20, (b.get("cards_since_plot") or 0) + 1)
    # 讲课进度镜：新卡进「写了没讲」队列，被淘汰出板的卡号一并剔除
    uq = b.setdefault("unexplained", [])
    uq.append(b["seq"])
    live = {i["id"] for i in b["items"]}
    b["unexplained"] = [x for x in uq if x in live][-_UNEXPLAINED_MAX:]
    b["rev"] += 1
    return b["seq"]


_SENT_END = ("。", "！", "？", "；", "，", "、", ".", "!", "?", "…", ")", "）", "”")


def _join_lines(lines) -> str:
    """字幕句子串成一段讲稿：缺句末标点的补个逗号，不让字粘成一团。"""
    out = ""
    for s in lines:
        s = (s or "").strip()
        if not s:
            continue
        if out and not out.endswith(_SENT_END):
            out += "，"
        out += s
    return out


def _fill_caption_locked(b: dict, card: dict, upto_id=None) -> str:
    """给一张图卡收口讲稿：把 [cap_from, 窗尾] 内的老师口播整段认下来。
    窗尾默认当前已发的最大字幕号（即「到目前为止老师针对这张图说过的全部话」）。"""
    frm = int(card.get("cap_from") or 1)
    end = int(b["speech_seq"] if upto_id is None else upto_id)
    if end < frm:
        end = frm - 1
    cap = _join_lines([s["text"] for s in b["speech"]
                       if s["role"] == "teacher" and frm <= s["id"] <= end])
    # 字幕缓冲是滚动淘汰的：窗开头的话可能已被挤掉。宁可明写「缺了 N 句」，
    # 也好过把一段残缺讲稿静默烧进课件图里（老师事后无从察觉）。
    if b["speech"]:
        lost = b["speech"][0]["id"] - frm
        if lost > 0:
            cap = f"［前 {lost} 句已超出字幕缓冲，未记入］" + cap
    if len(cap) > _CAPTION_MAX:
        cap = cap[:_CAPTION_MAX] + "…"
    card["caption"] = cap
    card["cap_to"] = end
    b["claim_upto"] = max(int(b.get("claim_upto") or 0), end)
    return cap


def _outbox_push_locked(b: dict, card: dict) -> None:
    """定稿页进 outbox（前端逐张离屏渲染成 PNG 上传后回执删除），按图卡号幂等。"""
    out = b.setdefault("outbox", [])
    if any(o.get("plot_id") == card["id"] for o in out):
        return
    b["outbox_seq"] = int(b.get("outbox_seq") or 0) + 1
    out.append({"oid": b["outbox_seq"],
                "lesson_key": b.get("lesson_key"),
                "plot_id": card["id"],
                "ts": card.get("ts"),
                "title": card.get("text") or "",
                "caption": card.get("caption") or "",
                "data": copy.deepcopy(card.get("data")),
                # 课文归属随页定格（评审 Major-3）：结课 hard_clear 会清 lesson_txt，
                # 擦后才入库的这页靠此字段不回丢「上课历史课件」归属
                "course_lesson_id": (b.get("lesson_txt") or {}).get("id"),
                "source_error_id": b.get("source_error_id")})
    while len(out) > _OUTBOX_MAX:
        out.pop(0)


def _open_caption_card(b: dict):
    """当前挂着讲稿窗的那张图卡（已有 cap_from 但还没 caption），取最新一张。"""
    for i in reversed(b["items"]):
        if i["kind"] == "plot" and "caption" not in i:
            return i
    return None


def _close_open_caption_locked(b: dict):
    """把挂着的那张图定稿（闭窗 + 进 outbox）；没挂着图则无事发生。"""
    card = _open_caption_card(b)
    if card is None:
        return None
    _fill_caption_locked(b, card)
    _outbox_push_locked(b, card)
    b["rev"] += 1
    return card


def _rotate_lesson_locked(b: dict) -> str:
    """换课：先给挂着的那张图闭窗定稿（仍算上一节课的页），再换新课键。"""
    _close_open_caption_locked(b)
    b["lesson_key"] = uuid.uuid4().hex[:16]
    b["cards_since_plot"] = 0   # 新课从头计：图打头阵账不翻旧课的账
    b["no_plot_writes"] = 0     # 硬闸账同样不跨课
    b["draw_debt"] = 0          # 画图欠账两账也不跨课（2026-11-24 与 dry 同口径）
    b["draw_strikes"] = 0
    # 句级账换课也清零（2026-11-24 评审 N1：与 clear_board 同口径防御——
    # 现存唯一 rotate 调用点紧接写卡天然归零，但新调用点不得依赖这巧合）
    b["sent_no_board"] = 0
    b["sent_no_focus"] = 0
    b["hinted_types"] = []      # 选图提议也从头递：新课重新提一轮
    b["tn_drop"] = 0            # 吞字提醒旧账不带给新课（评审 Nit-2）
    b["tn_last"] = ""
    b["tn_strikes"] = 0         # 追递从严账也不跨课
    b["dry_strikes"] = 0        # 干讲升级账也不跨课（2026-11-24 与 tn 同口径）
    b["slow_gap"] = 0           # 密度镜两账也不跨课（2026-11-24 与 dry 同口径）
    b["slow_strikes"] = 0
    b["anim_attempted"] = False # G1a 懒开工防抖标记跨课归零（新课重开一次机会）
    b["asset_key"] = None       # G2 本课资产键换课归零，新课起工再写
    b["notice_announced"] = []  # 播报旧账不跨课：新课资产重新逐张播报
    b["slide"] = None           # 放映清单与已投账不跨课（2026-11-26 进度条）
    b["shown_assets"] = []
    b["rev"] += 1
    return b["lesson_key"]


_LAZY_MIN_MATERIAL = 40  # G1a 素材下限闸（方案复审 m2）：首句+摘要不足不派


def _lazy_stage_try(uid: str, sentence: str, cards: list, lesson_key) -> None:
    """G1a 懒开工（2026-11-18 方案；G2 2026-11-19 改接统一资产链）：
    free 课老师首句到达即锁外过闸（素材下限 + _material_lines 惰性取摘要），
    再进锁落 anim_attempted 防抖，起 daemon 线程走 lesson_assets 规划+全量生成。
    append_speech 锁内预筛（无舞台/无 assign 或 lesson 指派/未尝试过）后锁外调。
    纪律：积分预检/库查全在 lesson_assets 自身锁外分段里，本函数不碰。"""
    try:
        # 惰性 import：LB 不可顶层反向依赖讲解链（与 _anim_worker 内 BE 同法）
        from services import board_explainer as BE
        lines = BE._material_lines({"items": cards})
    except Exception as e:  # noqa: BLE001 摘要失败按无卡处理，不拦闸判
        lines = []
        log.log("xz_board", "stage_lazy", "fail", {"uid": uid, "err": str(e)[:120]})
    material = "\n".join([sentence] + [str(x) for x in lines]).strip()
    if len(material) < _LAZY_MIN_MATERIAL:
        log.log("xz_board", "stage_lazy", "skip",
                {"uid": uid, "reason": "short_material", "len": len(material)})
        return  # 没过闸不落标记：下一句老师话再判
    with _lock:
        b = _board(uid)
        if (b.get("anim") is not None or b.get("anim_attempted")
                or b.get("asset_key")):
            return  # 并发句/其它路径已落位或已尝试（防抖权威在锁内）；
            # 评审 M-1：已挂本课资产键（指派链已起工，如 lesson 指派 open_for_assign
            # 写了 lesson:<lid>）不再懒开工另起一套，否则裸课键与带前缀键各规划一轮=双份扣分
        b["anim_attempted"] = True
        # 评审1轮 m-1：课键以锁内当前课为准（快照后若发生换课，字幕窗口/归档
        # 要跟新课对齐）；A 裁定（2026-11-20）后资产键不再用它，只当 W-1 代数
        # 令牌——锁内课键与派发值必须对齐（空则快照回填/补发），否则令牌永不匹配
        lk = b.get("lesson_key") or lesson_key
        if not b.get("lesson_key"):
            # 板内无键：快照键回填或补发新键（_append_locked plot 分支补键同法，
            # 只是提前；不改归档语义），并升 rev——lesson_key 对前端可见，写板必升 rev
            b["lesson_key"] = lk or uuid.uuid4().hex[:16]
            b["rev"] += 1  # 评审1轮 M-1
        lk = b["lesson_key"]
    # 评审1轮 n-1：cards 是最近 20 张，取最新一张的文本作标题才贴「本课」
    label = (str(cards[-1].get("text") or "").strip() if cards else "") or "本课"
    threading.Thread(target=_lazy_assets_open,
                     args=(uid, material, label[:20], lk),
                     daemon=True, name="xz-assets-lazy").start()
    log.log("xz_board", "stage_lazy", "started",
            {"uid": uid, "lesson_key": lk, "mat_len": len(material)})


def _free_asset_key(material: str) -> str:
    """A 裁定内容指纹键（2026-11-20）：自由课资产键 = md5(素材文本) 前 6 字节
    （routes_board text: 指派现成先例同法；built-in hash 有随机盐不可用）。
    同课同素材再进=同键 → plan_and_open 防抖闸直接复用旧产物零重烧；
    素材变了自然新键，换课隔离不破坏。"""
    return "free:" + hashlib.md5(
        (material or "").strip().encode("utf-8")).hexdigest()[:6]


def _lazy_assets_open(uid: str, material: str, label: str, gen_lk: str) -> None:
    """G2 懒开工 → A 裁定「按内容认课」（2026-11-20 用户裁定方案 A）：键两级择一——
    先查是否命中用户已有知识点（首句/板书文本含 point_name）→ 命中就转走指派链正途
    （kp:<id> 键、知识点包素材含易错处、归档 kp 轨：与网页指派同课同链，再进必复用）；
    未命中→内容指纹 free:<md5[:6]>（同素材再进即复用）。旧「每堂随机发键」
    导致同课每次全套重烧，已退役。查库/哈希全在本后台线程（append_speech 锁外
    纪律不破）。无论 started/reused 都挂键（清单面板与 board_show_asset 都靠
    asset_key 定位本课），挂键带 gen_lk 代数令牌（评审1轮 W-1）：派发后发生过
    换课则不写——旧课过期键会拦死新课懒链闸。kp 分支的 open_for_assign 内部
    同步挂键无令牌，调用前先验一次代，残余窗口与指派链同步调用同量级（可接受）。"""
    try:
        from services import lesson_assets as LA
        hit = LA.find_kp_by_text(uid, material)
        if hit is not None:
            key = f"kp:{hit[0]}"
            with _lock:
                if _board(uid).get("lesson_key") != gen_lk:
                    log.log("xz_board", "stage_lazy", "keyed",
                            {"uid": uid, "key": key, "via": "kp_hit", "stale": True})
                    return   # 已换课：不起工不挂键，新课自己走自己的链
            r = LA.open_for_assign(uid, "kp", hit[0], label)
        else:
            key = _free_asset_key(material)
            r = LA.plan_and_open(uid, key, material, "通用", label)
        if r.get("started") or r.get("reused"):
            set_asset_key(uid, key, expect_lesson_key=gen_lk)   # 幂等+令牌双保险
        log.log("xz_board", "stage_lazy", "keyed",
                {"uid": uid, "key": key,
                 "via": "kp_hit" if hit is not None else "fingerprint",
                 "started": bool(r.get("started")), "reused": bool(r.get("reused"))})
    except Exception as e:  # noqa: BLE001 自动开工失败不影响讲课
        log.log("xz_board", "stage_lazy", "fail", {"uid": uid, "err": str(e)[:120]})


def append_speech(uid: str, role: str, text: str):
    """EXE 上报一句课堂口播（teacher=云端 tts sentence，student=stt 识别的学生话）。
    返回该行 {id, role, text, ts}；role 非法或洗完全空 → None（调用方回错误句）。
    限长与去控制字符在入口做（字幕也是不可信外部输入，与卡片同口径）。"""
    r = str(role or "").strip().lower()
    if r not in _SPEECH_ROLES:
        return None
    t = _CTRL_RE.sub(" ", str(text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return None
    if len(t) > _SPEECH_TEXT_MAX:
        t = t[:_SPEECH_TEXT_MAX] + "…"
    followed = False
    tn_hit = ""          # 吞字残骸样本（仅老师句命中时赋值，锁外落取证日志）
    lazy_snap = None     # G1a 懒开工预筛快照（锁内只筛条件，过闸与派发锁外）
    with _lock:
        b = _board(uid)
        if not b.get("session_key"):   # 会话键惰性生成（见 _board 注释），hard_clear 才清
            b["session_key"] = uuid.uuid4().hex[:16]
        b["speech_seq"] += 1
        line = {"id": b["speech_seq"], "role": r, "text": t, "ts": _now_ms(),
                # sk=会话键同行返回（评审 Minor-4）：落库方锁外 pop 后即从存储行里
                # 消失（同一引用），字幕快照不会把它透给前端，取键与发号同锁原子
                "sk": b["session_key"]}
        b["speech"].append(line)
        while len(b["speech"]) > _SPEECH_MAX:
            b["speech"].pop(0)
        # 老师的话落地即带一次自动跟随（学生的话不动激光）；结果记进同一行
        # 日志的 follow 字段——实弹「激光没跟」时能分清是没匹配还是机制坏了
        followed = _auto_follow_locked(b, uid, t) if r == "teacher" else False
        if r == "teacher":
            # 进度镜口径：老师开口=开始讲了，「写了没讲」队列清零；
            # 连写卡不说话时才累积（见 _explain_mirror）
            b["unexplained"] = []
            # 句级板书硬纪律记账（2026-11-19 用户裁定，替代旧字数口径）：内容句
            # 讲了就得有板、有红点——sent_no_board 每来一句内容句 +1（板书动作清零，
            # 见 _append_locked/replace/remove/clear）；sent_no_focus 看焦点窗口：
            # 自上一条内容句以来 focus_seq 升过（跟随命中或显式 point）即清零，
            # 没升 +1。都封顶 9 防无界，镜检 ≥1 即拦（见 _sentence_mirror）
            if _is_content_sentence(t):
                b["sent_no_board"] = min(9, (b.get("sent_no_board") or 0) + 1)
                fseq = b.get("focus_seq") or 0
                if fseq > (b.get("focus_seq_seen") or 0):
                    b["sent_no_focus"] = 0
                else:
                    b["sent_no_focus"] = min(9, (b.get("sent_no_focus") or 0) + 1)
                b["focus_seq_seen"] = fseq
            # 吞字残骸探测（2026-11-18 实弹轮）：句中「汉字 空格 汉字」=式子被
            # 云端归一化吞掉的现场，留最近残句样本供镜检指名道姓（计数上限 9，
            # 镜只递一次即清，见 _tn_drop_mirror）；命中即落取证日志（2026-11-18
            # 加固轮：下次报丢字能分清「没提醒到」还是「提醒了老师不改」）
            if _TN_TRACE_RE.search(t):
                b["tn_drop"] = min(9, (b.get("tn_drop") or 0) + 1)
                b["tn_last"] = t[:60]
                tn_hit = b["tn_last"]
            # G2 懒开工预筛（2026-11-19 改接统一资产链）：free 课（无指派）或 lesson
            # 指派取快照锁外判闸；旧「lesson 指派故意不开舞台」决策已退役——课文课
            # 指派现由 routes_board open_for_assign 在指派时刻就起工并挂 asset_key，
            # 故懒链靠 asset_key 闸防重开（评审 M-1：已起工不再另开裸课键一套双份扣分）；
            # 只有 open_for_assign 未起工（无素材/积分不足）时懒链才以课堂素材兑底开一次。
            # error/kp/text 指派链开工成败不由懒链补（避免绕开指派自己的重试语义）
            asg = b.get("assign")
            if (b.get("anim") is None and not b.get("anim_attempted")
                    and not b.get("asset_key")          # 评审 M-1：已挂资产键=已起工，不重规
                    and (not asg or asg.get("kind") == "lesson")):
                lazy_snap = (uid, t, copy.deepcopy(b["items"][-20:]),
                             b.get("lesson_key"))
        else:
            # 学生开口=一次追问/回应：「讲了没写」计数 +1（上限 9 防无界，
            # 镜检只需知道够不够多、不需精确数，见 _q_unboarded_mirror）
            b["q_unboarded"] = min(9, (b.get("q_unboarded") or 0) + 1)
        b["rev"] += 1
    if tn_hit:
        log.log("xz_board", "tn_detect", "warning",
                {"uid": uid, "sample": tn_hit[:40]})
    if lazy_snap:
        _lazy_stage_try(*lazy_snap)
    log.log("xz_board", "speech", "success",
           {"uid": uid, "role": r, "id": line["id"], "len": len(t),
            "follow": 1 if followed else 0})
    return dict(line)


def close_caption(uid: str) -> dict:
    """下课/收课入口用：把还挂着讲稿窗的那张图定稿，返回最新 state。"""
    with _lock:
        b = _board(uid)
        closed = _close_open_caption_locked(b)
        snap = _snapshot(b)
    log.log("xz_board", "close_caption", "success",
            {"uid": uid, "plot_id": (closed or {}).get("id") if closed else 0,
             "outbox": len(snap.get("outbox") or [])})
    return snap


def drop_outbox(uid: str, oids) -> int:
    """前端已把某页 PNG 传上来→ 回执删除，返回剩下的条数（幂等：不存在的 oid 忽略）。"""
    want = {int(o) for o in (oids or []) if isinstance(o, int) or str(o).isdigit()}
    with _lock:
        b = _board(uid)
        before = len(b.get("outbox") or [])
        b["outbox"] = [o for o in (b.get("outbox") or []) if o["oid"] not in want]
        if before != len(b["outbox"]):
            b["rev"] += 1
        return len(b["outbox"])


def rotate_lesson(uid: str) -> str:
    """换课（换题/开新课）：闭窗 + 换新 lesson_key，返回新键。"""
    with _lock:
        key = _rotate_lesson_locked(_board(uid))
    log.log("xz_board", "rotate_lesson", "success", {"uid": uid, "lesson_key": key})
    return key


def get_lesson_key(uid: str):
    """本课课件键（未画过图＝None）。归档/收课端点定位课件用。"""
    with _lock:
        b = _boards.get(uid)
        return (b or {}).get("lesson_key")


def get_session_key(uid: str):
    """本次上课会话键（结课总结归属用；首条字幕前＝None）。"""
    with _lock:
        b = _boards.get(uid)
        return (b or {}).get("session_key")


def get_summary_context(uid: str) -> dict:
    """结课总结归属上下文（擦板前读，hard_clear 后 lesson_txt/lesson_kp 已被清）：
    会话键 + 本课在讲的课文/知识点/指派标题，供 routes 侧落库与后台提炼用。"""
    with _lock:
        b = _boards.get(uid) or {}
        lt = b.get("lesson_txt") or {}
        lkp = b.get("lesson_kp") or {}
        a = b.get("assign") or {}
        return {"session_key": b.get("session_key"),
                "course_lesson_id": lt.get("id"),
                "kp_id": lkp.get("id"),
                "title": lt.get("label") or lkp.get("label") or a.get("label") or ""}


def get_course_lesson_id(uid: str):
    """本课在讲的目标导向课文 id（画图硬纪律轮 2026-11-18，上课历史归属用）：
    仅 lesson 型指派消费后在板（lesson_txt 常驻）时有值，课件首张页建课时写入 ref。"""
    with _lock:
        b = _boards.get(uid) or {}
        lt = b.get("lesson_txt") or {}
        return lt.get("id")


def set_lesson_key(uid: str, lesson_key: str) -> dict:
    """接课（adopt）：把本课课件键指到已备好的那节课上，之后的板书页追加进同一门课。

    先闭窗再换键：板上还挂着讲稿窗的那张图属于「上一段讲解」，它进 outbox 时已各自
    带着当时写入的 lesson_key（见 _outbox_push_locked），换键只影响之后画的新图。
    调用方（routes_board / lesson_list_preps）必须先确认该键归属本用户且不在生成中。
    """
    with _lock:
        b = _board(uid)
        _close_open_caption_locked(b)
        b["lesson_key"] = lesson_key
        b["rev"] += 1
        snap = _snapshot(b)
    log.log("xz_board", "adopt_lesson", "success", {"uid": uid, "lesson_key": lesson_key})
    return snap


def _write_focus_card(uid: str, kind: str, text: str, data=None, anchors=None,
                      anchor=None, mark=None, reveal=None) -> int:
    """写卡 + 即时点亮（可带锚/图标记/分步）：一次锁内完成，返回卡号。
    「写卡即点亮」= 跟讲语义：讲到哪写到哪，焦点永远在新卡上。"""
    with _lock:
        b = _board(uid)
        item_id = _append_locked(b, kind, text, data, anchors)
        _set_focus_locked(b, item_id, anchor=anchor, mark=mark, reveal=reveal)
        return item_id


def replace_card(uid: str, item_id: int, kind: str, text: str, data=None,
                 anchors=None) -> str:
    """改写单卡（被打断/换说法时用）。返回码：
    ok / missing / plot（图卡拒改，防 data 被擦——二期既有缺陷顺带修复）
    / kindflip（主干↔叶子互转拒收，防挂树引用链被打断）。
    被改写卡若正被焦点指着：清焦点（锚点数可能已变，宁缺不假）。"""
    with _lock:
        b = _board(uid)
        card = next((i for i in b["items"] if i["id"] == item_id), None)
        if card is None:
            return "missing"
        if card["kind"] == "plot":
            return "plot"
        if (card["kind"] == "topic") != (kind == "topic"):
            return "kindflip"
        card["kind"] = kind
        card["text"] = text
        b["q_unboarded"] = 0        # 改写卡也是板书在跟着问答走，同归零口径
        _note_slow_gap(b)           # 密度镜记账：改写也算上板动作，清零前读 gap
        b["sent_no_board"] = 0      # 改写卡同样算「板在跟着嘴动」，句级干讲账归零
        b["tn_strikes"] = 0         # 改写补落也算兜底，吞字追递从严账归零
        if anchors:
            card["anchors"] = list(anchors)
        else:
            card.pop("anchors", None)
        if data is not None:
            card["data"] = data
        else:
            card.pop("data", None)
        f = b.get("focus")
        if f and f["item_id"] == item_id:
            b["focus"] = None
            b["focus_seq"] += 1
        card["highlighted"] = False
        # 改写即在重讲这张卡：从「写了没讲」队列剔除，防镜检误伤重讲动作
        b["unexplained"] = [x for x in (b.get("unexplained") or []) if x != item_id]
        b["rev"] += 1
        return "ok"


def remove_card(uid: str, item_id: int) -> tuple[str, int]:
    """擦卡。主干 topic 级联擦其全部子卡。返回 ("ok", 删除张数) 或 ("missing", 0)。"""
    with _lock:
        b = _board(uid)
        card = next((i for i in b["items"] if i["id"] == item_id), None)
        if card is None:
            return "missing", 0
        ids = {item_id}
        if card["kind"] == "topic":
            ids |= {i["id"] for i in b["items"] if i.get("parent_id") == item_id}
        b["items"] = [i for i in b["items"] if i["id"] not in ids]
        _note_slow_gap(b)             # 密度镜记账：擦卡也算板书动作，清零前读 gap
        b["sent_no_board"] = 0      # 擦卡也是板书动作（句级硬纪律：上板/改写/擦板均清零）
        # 被擦卡同步出进度镜队列，防镜检报幽灵卡号
        b["unexplained"] = [x for x in (b.get("unexplained") or []) if x not in ids]
        f = b.get("focus")
        if f and f["item_id"] in ids:
            b["focus"] = None
            b["focus_seq"] += 1
        b["rev"] += 1
        return "ok", len(ids)


def focus_card(uid: str, item_id: int, point=None, reveal=None) -> tuple[str, dict]:
    """点亮某卡并（可选）指认：文本卡 point=第 N 个〔〕锚、图卡 point=第 N 个 marks、
    图卡 reveal=只显示到第 N 步。指认参数无效时**仍整卡点亮**并回 note 指导
    （顺风车不拦路：老师的手势比参数纠错重要）。返回 ("ok"|"missing", info)。"""
    with _lock:
        b = _board(uid)
        card = next((i for i in b["items"] if i["id"] == item_id), None)
        if card is None:
            return "missing", {}
        kind = card["kind"]
        anchor = mark = rv = None
        info = {"kind": kind, "note": ""}
        if point is not None:
            if kind == "plot":
                marks = (card.get("data") or {}).get("marks") or []
                info["nmarks"] = len(marks)
                info["names"] = [m.get("name") or "" for m in marks][:8]
                if 1 <= point <= len(marks):
                    mark = point
                    info["mark_name"] = marks[point - 1].get("name") or ""
                else:
                    info["note"] = "nomarks"
            elif kind in _POINT_TEXT_KINDS:
                ans = card.get("anchors") or []
                info["nanch"] = len(ans)
                info["list"] = list(ans)
                if 1 <= point <= len(ans):
                    anchor = point
                    info["anchor_text"] = ans[point - 1]
                else:
                    info["note"] = "noanchor"
            else:
                info["note"] = "nokind"
        if reveal is not None:
            total = ((card.get("data") or {}).get("step_total") or 0
                     if kind == "plot" else 0)
            info["total"] = total
            if 1 <= reveal <= total:
                rv = reveal
            else:
                info["note"] = info["note"] or "noreveal"
        _set_focus_locked(b, item_id, anchor=anchor, mark=mark, reveal=rv)
        info["anchor"], info["mark"], info["reveal"] = anchor, mark, rv
        return "ok", info


def _slide_notice_text(slide: list | None, shown: set, anim: dict | None) -> str:
    """AI 课程放映进度条（2026-11-26 实弹：7 张全 ready，老师投了第一张推两步
    就回到文字卡一路讲完——放映指令只在开讲注入一次，被后续几十次工具返回
    淹没）。拼在 status_line 尾部随每个工具返回：进度、在台哪张讲到第几步、
    还欠哪几张，老师任何动作都看得见。只报未投（全投完/无清单即静默），
    不吃 _STATUS_MAX 预算（与 _TALK_DISCIPLINE 同口径）。纯锁外拼字符串。"""
    if not slide:
        return ""
    pending = [x for x in slide if x["id"] not in shown]
    if not pending:
        return ""
    names = "、".join("《" + (x["title"] or "AI 课程") + "》" for x in pending[:5])
    on = ""
    if anim and anim.get("state") == "ready":
        n = len(anim.get("steps") or [])
        cur = int(anim.get("current", -1))
        on = (f"，当前《{anim.get('title') or '原理图'}》共 {n} 步"
              + (f"讲到第 {cur + 1}/{n} 步" if cur >= 0 else "刚投屏还没开讲"))
    return (f"\n【AI课程放映】已投 {len(slide) - len(pending)}/{len(slide)} 张{on}；"
            f"未投：{names}。这张讲完就一句话过渡后 board_show_asset 投下一张，"
            "文字卡只做过渡与收尾小结。")


def status_line(uid: str) -> str:
    """状态行：两级摘要——主干#号+其子卡号（云端按编号在脑图坐标系里引用卡），
    限长 _STATUS_MAX 防长板撑爆返回。无主干的散卡单列一组（扁平退化兼容）。
    评审 Minor-9：锁内只取轻量元组快照，拼字符串移到锁外（锁纪律口径一致）。"""
    with _lock:
        b = _board(uid)
        snap = [(i["id"], i["kind"], i["text"], i.get("parent_id")) for i in b["items"]]
        slide_ref = b.get("slide")
        shown_ref = set(b.get("shown_assets") or [])
        anim_ref = b.get("anim")
    n = len(snap)
    if not n:
        return ("当前黑板是空的" + _TALK_DISCIPLINE
                + _slide_notice_text(slide_ref, shown_ref, anim_ref))
    topics, loose, kids = [], [], {}
    tids = {sid for sid, k, _t, _p in snap if k == "topic"}
    for sid, k, txt, pid in snap:
        if k == "topic":
            topics.append((sid, txt))
        elif pid in tids:
            kids.setdefault(pid, []).append((sid, txt))
        else:
            loose.append((sid, txt))
    # 状态行带卡正文摘要（2026-11-09 讲课连续性）：学生求重讲时老师要能
    # 「照板重讲」——只有卡号没正文，老师对着板也说不出讲了什么
    segs = []
    for sid, txt in topics:
        sub = "，".join(f"#{x}〔{(t or '')[:10]}〕" for x, t in kids.get(sid, []))
        segs.append(f"#{sid}〔{txt[:8]}〕→{sub or '（无子卡）'}")
    if loose:
        segs.append("散卡 " + "，".join(f"#{x}〔{(t or '')[:10]}〕" for x, t in loose))
    return (("当前黑板共 " + str(n) + " 张：" + "；".join(segs))[:_STATUS_MAX]
            + _TALK_DISCIPLINE
            + _slide_notice_text(slide_ref, shown_ref, anim_ref))


# ---------------------------------------------------------------- 动画舞台（C 期）
# 硬约束：小智实时对话等不了 1~3 分钟画布生成 → 异步补位：
# board_render_anim 立即返回，后台线程走微课五期同一画布管线；生成期间老师
# 用 A/B 讲义卡继续讲；就绪后的下一次工具返回里宣布「准备好了 我们来看这个」（一次性消费）。

def _finish_anim(uid: str, gen: str, fields: dict) -> bool:
    """后台线程回写舞台结果：gen 令牌失配（期间被覆写重发/换课重开）则丢弃结果。
    擦板不再丢令牌（融合轮 2026-11-09：擦板不清舞台）。"""
    with _lock:
        b = _board(uid)
        a = b.get("anim")
        if not a or a.get("gen") != gen:
            return False
        a.update(fields)
        b["rev"] += 1
        return True


def _anim_notice(uid: str) -> str:
    """一次性衔接触发器（G2 改造 2026-11-19）：
    ① 当前舞台（anim）ready/error 首次读取时拼进返回文本（announced 消费，
      手动 board_render_anim 与投屏两入口共用）；
    ② 课级资产清单增量：每张 ready/终败资产只播报一次（已播 id 记
      notice_announced 防广播重复；正在台上的那张以舞台口径播报，清单链
      跳过不双说）；DB 查询在锁外，锁内二次消费防并发双播。"""
    with _lock:
        b = _board(uid)
        out = []
        a = b.get("anim")
        if a and a["state"] != "generating" and not a.get("announced"):
            a["announced"] = True
            if a["state"] == "ready":
                out.append("\n[舞台就绪]《" + a["title"] + "》画面已生成好（共 "
                           + str(len(a["steps"])) + " 步）。先对学生说：准备好了，我们来看这个！"
                           "再用 board_anim_step 从第 0 步起逐步推进，每步照返回里的口播念。")
            else:
                out.append("\n[舞台失败] 动画没生成出来（" + (a.get("error") or "未知原因")
                           + "），不影响讲课；需要可重试 board_render_anim。")
        key = b.get("asset_key")
        done = set(b.get("notice_announced") or [])
        if a and a["state"] == "ready" and a.get("src"):
            aid = a["src"].get("asset")
            if aid:
                # 台上的图算已播（舞台口径说过了），换投后清单不再重复
                done.add(int(aid))
                b["notice_announced"] = sorted(done)
    if not key:
        return "".join(out)
    from services import lesson_assets as LA
    try:
        items = LA.list_view(str(uid), key)
    except Exception:  # noqa: BLE001 清单查询失败静默：不阻断舞台衔接
        return "".join(out)
    fresh = [x for x in items
             if x["id"] not in done and x["state"] in ("ready", "error")]
    if not fresh:
        return "".join(out)
    with _lock:
        b2 = _boards.get(uid)
        if b2 is not b or b2.get("asset_key") != key:
            # 锁外窗口里黑板被重建（下课/重开）或换课（asset_key 已变）：本批作废
            # （评审 N-3：对象从不换代使旧守卫形同虚设，改以 asset_key 换代为准）
            return "".join(out)
        d2 = set(b2.get("notice_announced") or [])
        fresh = [x for x in fresh if x["id"] not in d2]
        if fresh:
            b2["notice_announced"] = sorted(d2 | {x["id"] for x in fresh})
    for x in fresh:
        kz = "原理图" if x["kind"] == "principle" else "交互实验"
        if x["state"] == "ready":
            if x["kind"] == "principle":
                # 新就绪的图补进放映账（2026-11-26 进度条）：开讲时还在生成
                # 的张没进 b["slide"]，就绪播报这一刻同步入账，进度条不漏账
                with _lock:
                    sl = _board(uid).get("slide")
                    if isinstance(sl, list) and x["id"] not in {y["id"] for y in sl}:
                        _board(uid)["slide"] = sl + [
                            {"id": x["id"], "title": x["title"]}]
            # 尾注从严（2026-11-24 验收三轮：就绪播报只是「也可以」的弱建议，
            # 实弹课两图就绪整课没投）：把投屏定成讲到对应段落时的必选动作
            tail = ("讲到它对应的部分时立即 board_show_asset 投屏、board_anim_step "
                    "逐步推进——幕布跟着你的话逐笔画，别光嘴讲这段；学生也可从"
                    "黑板清单点「投屏」"
                    if x["kind"] == "principle"
                    else "学生现在可在课文页动手操作")
            out.append("\n[资产就绪]《" + (x["title"] or kz) + "》（" + kz
                       + "）已生成好，" + tail + "。")
        else:
            out.append("\n[资产失败]《" + (x["title"] or kz) + "》（" + kz
                       + "）没生成成功（" + (x["error"] or "未知原因")
                       + "），不影响讲课；黑板清单里可点重做。")
    return "".join(out)


# 失败自动重试（2026-11-19 用户裁定：实测语文课 LLM 输出 DOM 校验拒收后整课
# 舞台永久缺席——一次机会被输出质量烧掉不可接受）：同一条后台链内最多再试
# 2 次，重试真实产生 LLM 调用按实际计量计费；令牌失效（换课/覆写重开）即止。
_ANIM_MAX_ATTEMPTS = 3   # 首轮 + 最多 2 次重试
_ANIM_RETRY_WAIT = 4     # 重试轮间隔（给 429 限频留窗口，后台 daemon 线程可睡）


def _anim_stale(uid: str, gen: str) -> bool:
    """本轮舞台令牌是否已被覆写（换课 rotate / 投屏覆写 project_asset）。
    重试前必查：没人在等这份图就别再烧分（M-3 记账纪律向重试链的延伸）。"""
    with _lock:
        a = _board(uid).get("anim")
        return (not a) or a.get("gen") != gen


def _anim_worker(uid: str, gen: str, stype: str, title: str, material: str,
                 subject: str, point_name: str, core_desc: str,
                 style: str = "micro", cache_ref=None) -> None:
    """后台生成：复用微课五期唯一实现（prompt 构建/画布校验/计费链路），不落微课库。
    style="principle"（融合轮 2026-11-09）：提示词换 html-explainer 方法论版
    （board_explainer.build_stage_prompt），输出契约/校验与微课画布页同源，
    老师侧 board_anim_step 全链不变。
    cache_ref=(kind, ref)（成本优化轮 2026-11-10）：原理图舞台成功落位后同步归档
    产物到 principle_cache（指派同源再次到达 → 零成本秒复用）。
    失败重试（2026-11-19 热修）：LLM 调用/校验任一异常都算一轮失败，链内自动
    重试至多 2 次；全败才落 state=error 诚实告知（_anim_notice 老师转述链不变）。"""
    content = note = None
    last_err = ""
    for attempt in range(1, _ANIM_MAX_ATTEMPTS + 1):
        if attempt > 1:
            if _anim_stale(uid, gen):
                log.log("xz_board", "anim_gen", "stale",
                        {"uid": uid, "style": style, "attempt": attempt})
                return  # 本轮舞台已被覆写/换课，后面没人等，停试止损
            time.sleep(_ANIM_RETRY_WAIT)
            if _anim_stale(uid, gen):   # 睡窗口内被覆写同样止：不白呼这一次 LLM
                log.log("xz_board", "anim_gen", "stale",
                        {"uid": uid, "style": style, "attempt": attempt, "when": "post-sleep"})
                return
        try:
            from services import micro_course as MC
            from llm_provider_factory import call_llm_for_user
            if style == "principle":
                from services import board_explainer as BE
                prompt = BE.build_stage_prompt(label=title, material=material,
                                               subject=subject)
                raw = call_llm_for_user(uid, prompt, scene="黑板原理图舞台", timeout=300)
                content = MC.validate_scene_content("explain", raw)
            else:
                prompt = MC.build_scene_prompt(
                    subject=subject, course_title=title,
                    section={"title": title, "scene_type": stype,
                             "intent": "用分步动画把本题/本主题讲透，对准学生易错处"},
                    point_name=point_name, core_desc=core_desc,
                    outline_brief=f"1. [{stype}] {title}",
                    notes_material="", errors_material=material)
                raw = call_llm_for_user(uid, prompt, scene="黑板动画舞台", timeout=300)
                content = MC.validate_scene_content(stype, raw)
            note = MC.external_ref_note(content.get("canvas_html", ""))
            last_err = ""
            break
        except Exception as e:  # noqa: BLE001 后台线程绝不外抛：逐轮留痕，终局才回写状态
            last_err = str(e)[:200]
            log.log("xz_board", "anim_gen", "error",
                    {"uid": uid, "err": last_err, "attempt": attempt})
    if last_err:  # 全部轮次失败：最终错误落位，老师经 _anim_notice 诚实转述
        _finish_anim(uid, gen, {"state": "error", "error": last_err[:120],
                               "announced": False})
        return
    # 评审融合轮 M-3：先落盘再记账——被令牌丢弃的一轮不得再写 success，
    # 否则事后排障会误判「这份结果生效了」
    if _finish_anim(uid, gen, {"state": "ready",
                               "title": content.get("title") or title,
                               "canvas_html": content["canvas_html"],
                               "steps": content["steps"], "note": note or "",
                               "announced": False}):
        log.log("xz_board", "anim_gen", "success",
                {"uid": uid, "style": style, "steps": len(content["steps"]), "note": note or ""})
        if style == "principle" and cache_ref:   # 完成即归档（失败不影响已落位舞台）
            try:
                from services import principle_cache as PC
                PC.put(uid, str(cache_ref[0]), cache_ref[1],
                       {"title": content.get("title") or title,
                        "canvas_html": content["canvas_html"],
                        "steps": content["steps"], "note": note or ""}, mode="off")
            except Exception as e:  # noqa: BLE001
                log.log("xz_board", "anim_cache_put", "fail",
                        {"uid": uid, "err": str(e)[:120]})
    else:
        log.log("xz_board", "anim_gen", "stale", {"uid": uid, "style": style})


# ---------------------------------------------------------------- G2 课级资产（2026-11-19 用户裁定「合并成一张」）
# 旧 auto_open_stage 单图链退役：起课统一走 services/lesson_assets（规划+逐张
# 生成）；b["anim"] 降级为「当前投屏资产」指针——投屏=把 ready 的原理图资产装进
# 舞台，board_anim_step 推步链与 gen 令牌纪律全量保留（老师手动 board_render_anim
# 的 _anim_worker 微样式链不变）。

def set_asset_key(uid: str, asset_key: str, expect_lesson_key: str = None) -> None:
    """记本课资产键（起课链起工成功即调；黑板面板据此轮询资产清单）。写板必升 rev。
    expect_lesson_key 非空 = 代数令牌（A 裁定评审1轮 W-1 竞态防线）：后台线程回写时
    课键已变 = 发生过换课，旧课的键不挂新课（否则过期键会拦死新课懒链闸、
    面板展示旧课产物），静默丢弃——产物不丢，下次同内容起课按键复用。"""
    with _lock:
        b = _board(uid)
        if expect_lesson_key is not None and b.get("lesson_key") != expect_lesson_key:
            return
        if b.get("asset_key") != asset_key:
            b["asset_key"] = asset_key
            b["rev"] += 1


def project_asset(uid: str, asset_id: int, auto: bool = False) -> dict:
    """把一个 ready 原理图资产投屏进舞台（手动端点 + 起课链自动投屏两入口）。
    auto=True：老师已在本课内手动投过别的图则不劫持（意图跟最新走）；
    换投屏旧一轮在飞产物由 _finish_anim 令牌机制自然丢弃（同旧覆写语义）。"""
    from services import lesson_assets as LA
    row = LA.get_row(str(uid), int(asset_id))
    if not row or row["kind"] != "principle" or row["state"] != "ready":
        return {"ok": False, "reason": "invalid"}
    c = row["content"]
    src = {"asset": int(asset_id), "key": row["asset_key"]}
    with _lock:
        b = _board(uid)
        a = b.get("anim")
        if auto and b.get("asset_key") != src["key"]:
            return {"ok": False, "reason": "stale"}   # 评审 N-2：换课/换键后旧课 worker 成果作废，不投到新课舞台
        if (auto and a and a.get("src", {}).get("key") == src["key"]
                and a["src"].get("asset") != src["asset"]):
            return {"ok": False, "reason": "manual"}
        b["anim"] = {"gen": uuid.uuid4().hex, "state": "ready",
                     "title": c.get("title") or row["title"],
                     "canvas_html": c.get("canvas_html") or "",
                     # Phase 1 ops 轨透传（Sitor 借鉴轮）：宿主按 ops 非空分流到
                     # tb_ops.js 渲染器；_anim_pub 剥离集不含此键，快照原样下发
                     "ops": c.get("ops") or [],
                     "steps": c.get("steps") or [], "current": -1,
                     # Phase 3 checkpoint：判分记录随投屏清零（换图=新一轮课）
                     "ck_ans": {},
                     "error": "", "note": c.get("note") or "",
                     "announced": False, "style": "principle", "src": src}
        # 放映账：上台过的图记名（2026-11-26 进度条的分子；工具/自动/前端
        # 清单点投全走本函数，一处记账全入口覆盖）
        b["shown_assets"] = sorted(set(b.get("shown_assets") or []) | {int(asset_id)})
        b["rev"] += 1
    log.log("xz_board", "asset_project", "success",
            {"uid": str(uid), "id": int(asset_id), "auto": 1 if auto else 0})
    return {"ok": True}


def checkpoint_answer(uid: str, step: int, choice: int) -> dict:
    """检查点作答判分公开出口（Sitor 借鉴轮 Phase 3）：学生在屏上点选项，
    服务端比 checkpoint.answer 判分，写 ck_ans 并升 rev（快照 done/correct 与
    分支板书都靠这次 rev 驱动）。已答过拒答第二次（防反复试错套答案）；
    answer 只在点击之后随结果下发（供前端高亮正确项），快照里永远没有。
    返回 {ok, reason?} 或 {ok:True, correct, answer}。"""
    with _lock:
        b = _board(uid)
        a = b.get("anim")
        if not a or a["state"] != "ready":
            return {"ok": False, "reason": "notready"}
        steps = a.get("steps") or []
        if not (0 <= step < len(steps)):
            return {"ok": False, "reason": "range"}
        ck = steps[step].get("checkpoint") if isinstance(steps[step], dict) else None
        if not isinstance(ck, dict):
            return {"ok": False, "reason": "nock"}
        cka = a.setdefault("ck_ans", {})
        if str(step) in cka:
            return {"ok": False, "reason": "answered"}
        opts = ck.get("options") or []
        if not (0 <= choice < len(opts)):
            return {"ok": False, "reason": "choice"}
        correct = choice == ck.get("answer")
        cka[str(step)] = bool(correct)
        # 检查点结果账（2026-11-26 用户报障「学生点完老师不知道」）：判分同时
        # 记一条待递话，老师下一次任何 MCP 工具返回即递（_ck_result_mirror 消费）。
        # 选项/正确项文本在此落账，推步回文与结果镜共用同一措辞（见 _ck_feed_lines）。
        opts_txt = [str(o or "")[:40] for o in opts]
        ai = ck.get("answer")
        a.setdefault("ck_news", []).append({
            "step": int(step), "correct": bool(correct),
            "q": str(ck.get("question") or "")[:40],
            "pick": opts_txt[choice] if 0 <= choice < len(opts_txt) else "",
            "right": opts_txt[ai] if isinstance(ai, int) and 0 <= ai < len(opts_txt) else "",
        })
        b["rev"] += 1
    log.log("xz_board", "checkpoint", "success",
            {"uid": str(uid), "step": step, "choice": choice,
             "correct": 1 if correct else 0})
    return {"ok": True, "correct": bool(correct), "answer": int(ck.get("answer") or 0)}


def _ck_feed_lines(news: list, prefix: str) -> str:
    """检查点结果 → 老师读的话术（结果镜与推步回文共用，口径只有一份）。
    答对给「肯定+推进」，答错给「错选内容+正确项+照纠错板重讲」的行为指引——
    老师拿到就能顺着讲，不用自己猜学生卡在哪。"""
    out = []
    for x in news:
        if x["correct"]:
            out.append(prefix + f" 第 {x['step']} 步「{x['q']}」：学生选「{x['pick']}」"
                       "答对了。口头肯定一句，再推进下一步。")
        else:
            out.append(prefix + f" 第 {x['step']} 步「{x['q']}」：学生选「{x['pick']}」"
                       f"答错了，正确选项是「{x['right']}」。屏幕上已自动补写这一步的"
                       "纠错板书：先照那几句把这一步用更直白的话重讲一遍，点破错选的"
                       "坑在哪，再推进下一步；不要只报个正确答案就往下走。")
    return "".join(out)


def _ck_result_mirror(uid: str) -> str:
    """检查点结果镜（11-26 轮）：学生一作答，结果就拼进老师下一次任何工具
    返回——影响老师行为的唯一通道（11-17/11-24 轮坐实，无工具调用即无通道，
    物理边界如实声明）。一次性消费不重复刷屏；xz_board.ck_news 留痕可查。"""
    with _lock:
        a = _board(uid).get("anim")
        news = list((a or {}).get("ck_news") or [])
        if not news:
            return ""
        a["ck_news"] = []
    log.log("xz_board", "ck_news", "info", {"uid": str(uid), "n": len(news)})
    return _ck_feed_lines(news, "[检查点作答]")


# ---------------------------------------------------------------- 卡片写入校验
# 超限拒收（不回截断版内容上板）：让大脑学会拆短句，这是讲义版式的生命线。

def _norm_kind(kind) -> str:
    k = str(kind or "note").strip().lower()
    k = _KIND_ALIAS.get(k, k)
    return k if k in _CARD_LIMITS else "note"


def _strip_dollar(t: str) -> str:
    """LaTeX 卡剥掉 $/$$ 定界（渲染端拿纯公式，防大脑习惯性包美元符）。"""
    t = t.strip()
    for pat in ("$$", "$"):
        if t.startswith(pat) and t.endswith(pat) and len(t) > 2 * len(pat):
            t = t[len(pat):-len(pat)].strip()
            break
    return t


def _clip(t: str, n: int) -> tuple[str, bool]:
    t = (t or "").strip()
    return (t[:n] + "…" if len(t) > n else t), len(t) > n


def _reject_too_long(kind: str, text: str):
    """返回 (ok, 指导文案)。超限拒收：给出限长与拆卡指导（状态行由调用方拼）。"""
    lim = _CARD_LIMITS.get(kind, 60)
    if len(text) > lim:
        return False, (f"这张{kind}卡超长（{len(text)}字 > 限{lim}字）。黑板是讲义版式，"
                       f"不许长句：压缩成一句或拆成多张卡分别写。")
    return True, ""


def _parse_nn(v, what: str):
    """point/reveal 入参：正整数或 (None, 错误句)。"""
    if v is None:
        return None, ""
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):   # 评审 Minor-8：inf/1e999 走拒收指导
        return None, f"{what}要写成从 1 起的整数。"
    if n < 1:
        return None, f"{what}要从 1 起数。"
    return n, ""


# ---- 画图建议（五期 C 案）：题干/素材命中关键词时在工具返回里追加一行建议。
# 只是建议不是命令——调用权在小智云大脑，我们只抬概率；误伤无害（大脑可忽略）。
# 表序即优先级（首个命中取胜）：曲线面积类信号先于普通几何，避免「三角形面积」被抢成 function。
_PLOT_HINTS = (
    ("function", "函数曲线图", ("围成", "曲边", "函数", "图像", "图象", "曲线", "单调",
                              "极值", "导数", "切线", "反比例", "sin", "cos", "tan")),
    ("numberline", "数轴图", ("数轴", "区间表示", "区间", "不等式")),
    ("unitcircle", "单位圆图", ("单位圆", "三角函数线", "单位向量", "终边", "弧度")),
    ("polar", "极坐标图", ("极坐标", "参数方程")),
    ("geometry", "几何图", ("几何", "三角形", "四边形", "圆", "面积", "体积", "垂直",
                           "平行", "全等", "相似", "角度", "向量", "垂线", "对角线")),
    ("stats", "统计图", ("统计", "平均", "中位数", "众数", "方差", "概率", "频数", "数据",
                       "对比", "占比", "增长率")),
    ("timeline", "时间轴", ("时间轴", "年代", "发展历程", "步骤", "推进", "演变")),
    ("diagram", "流程/框图", ("流程", "层次", "分类", "结构图", "思维导图", "关系",
                            "清单", "要点", "因果", "构成")),
)


def _content_plot_suggestion(uid: str, kind: str, text: str) -> str:
    """内容驱动选图提议（2026-11-19 用户诉求：「板书跟着语言走，图别只有
    线图」）：每次文字卡上板后按卡内容命中 _PLOT_HINTS 关键词，在写卡返回
    里追加一行选图建议；矩阵/行列式类内容另递 formula 卡 pmatrix 把整个
    矩阵写上板。同一类型一节课只递一次（hinted_types 记账，擦板/换课清零）
    防刷屏；通用关键词机制不含具体课程内容，采纳权在老师（建议不是命令）。"""
    blob = (text or "").lower()
    want = label = ""
    if kind != "formula" and any(k in blob for k in ("矩阵", "行列式")):
        want, label = "pmatrix", ""
    else:
        for ptype, lab, kws in _PLOT_HINTS:
            if any(k.lower() in blob for k in kws):
                want, label = ptype, lab
                break
    if not want:
        return ""
    with _lock:
        hinted = _board(uid).setdefault("hinted_types", [])
        if want in hinted:
            return ""
        hinted.append(want)
        while len(hinted) > 16:
            hinted.pop(0)
    if want == "pmatrix":
        return ("\n这段内容涉及矩阵：别只口头念符号——写张 formula 卡把整个矩阵写上板"
                "(KaTeX \\begin{pmatrix}…\\end{pmatrix})，学生看板上就能对照着听。")
    return (f"\n这段内容适合配图讲：board_draw 画{label}（spec.plot_type={want}）"
            "再往下写卡；此类建议本课不再重复递，画不画看讲解需要。")


def _suggest_plot(*texts: str) -> str:
    """按关键词表匹配文本片段，返回一行建议（无命中返回空串）。"""
    blob = " ".join(t or "" for t in texts).lower()
    for ptype, label, kws in _PLOT_HINTS:
        if any(k in blob for k in kws):
            extra = "（把题干里的式子写进 expr）" if ptype == "function" else ""
            return (f"\n这题适合配图讲：建议 board_draw 画{label}（spec.plot_type={ptype}）"
                    + extra + "，图会显示在下方主板书区；图上的名字写讲解的真实术语"
                    "（如「回归」「分类」），「节点1」「步一」这类占位名会被拒收。")
    return ""


# ---------------------------------------------------------------- MCP 工具定义
# 命名空间纪律：board_/lesson 前缀，绝不与小智官方工具撞名（撞名=整包丢弃）。
# description ≤400 字符纪律（上下文拥挤取证）；新 DSL 细节走拒收渐进披露。

TOOLS = [
    {
        "name": "get_lesson_material",
        "description":
            "取学习材料。不填 error_id＝列出该用户最近的错题清单（含错题id，供选择讲解哪道）；"
            "填 error_id＝返回该题完整素材（题干/选项/你的作答/正确答案/解析）。"
            "开头若有「📌网页指定讲解」指导语，是学生点名的内容，必须优先照办。"
            "素材消化后用自己的话讲，不要整段照念。"
            "画图纪律：能画的一律画——每个关键点讲完想一遍能不能画，"
            "关系画结构图、几何画图形、函数统计画图像，用 board_draw 配图。"
            "追问纪律：学生问一个问题，把它讲透（结论→为什么→举个例子）再停嘴，"
            "别回两三句就停下等学生催「继续」；答完把关键结论 board_write 上板。"
            "口播纪律：念符号必须带中文名（如「矩阵A」），坐标式也要翻成中文"
            "（别说「(x,y,0)」，说「第三个分量是零」）——裸 LaTeX 和括号式会被"
            "语音合成吞成空格。讲矩阵/向量运算，先 formula 卡把整个矩阵写上板"
            "(pmatrix) 再讲。",
        "inputSchema": {"type": "object", "properties": {
            "error_id": {"type": "string", "description": "错题id；省略＝只列清单"}},
        },
    },
    {
        "name": "board_show_problem",
        "description":
            "把指定 error_id 的错题写上黑板：自动建 topic 主干卡（脑图根，建好即点亮）"
            "+题干卡+选项卡（如有），题干板书在下方主板书区。返回文本附本题素材供你备课。"
            "之后 board_write 写的卡自动挂在这道题主干下面。写题后直接讲关键点，不要把"
            "题干再念一遍；返回里有建议配图时，第一步就 board_draw 画图。",
        "inputSchema": {"type": "object", "properties": {
            "error_id": {"type": "string", "description": "要上黑板的错题id"}},
            "required": ["error_id"],
        },
    },
    {
        "name": "board_write",
        "description":
            "往黑板写一张讲义卡，写完自动点亮（讲到哪写到哪）。kind：step=一步推演（限40字），"
            "formula=公式（LaTeX，限80字），note=短提醒（限40字），options=自编选项组（限160字，"
            "；分隔），topic=脑图主干（限20字，新起一道题/一个大话题时用，之后的卡自动挂其下）。"
            "想指着讲：正文里用〔〕包住关键片段，如「〔斜率等于2〕」，配 point=N 写卡即指第N个〔〕。"
            "每张卡只写一句话，长内容拆多张卡，超长拒收。"
            "能画成图的内容（函数/几何/统计/流程）用 board_draw 画，不要用文字卡描述图形。"
            "硬纪律（2026-11-25）：连续写几张文字卡不画图、或图被拒没补账时，"
            "board_write 会被拦下——先按提示 board_draw 补一张图再写。",
        "inputSchema": {"type": "object", "properties": {
            "content": {"type": "string", "description": "卡片文字（短句或 LaTeX），可埋〔〕锚点"},
            "kind": {"type": "string", "enum": ["step", "formula", "note", "options", "topic"],
                     "description": "卡类型，默认 step"},
            "point": {"type": "number", "description": "写完红点指到第几个〔〕锚（从1起，可省）"}},
            "required": ["content"],
        },
    },
    {
        "name": "board_replace",
        "description":
            "改写黑板上某张卡（学生质疑或换说法时用，别整块黑板重做）。item_id 是状态行里"
            "的卡号，content/kind 同 board_write 限长规则（〔〕锚点可重新埋）。"
            "图卡 plot 不能改写——要改图请重新 board_draw；主干 topic 与普通卡不能互转（拒收）。"
            "只动这一张卡，其余保持不变。",
        "inputSchema": {"type": "object", "properties": {
            "item_id": {"type": "number", "description": "要改写的卡号"},
            "content": {"type": "string", "description": "新文字"},
            "kind": {"type": "string", "enum": ["step", "formula", "note", "options", "topic"],
                     "description": "新卡类型，省略＝保持原类型"}},
            "required": ["item_id", "content"],
        },
    },
    {
        "name": "board_remove",
        "description":
            "擦掉黑板上某张卡（讲错的步骤、不再需要的推演）。item_id 是卡号。"
            "擦主干 topic 会把它挂着的子卡一起擦掉（返回删除张数）。"
            "换题时如果只擦部分旧内容用它，全擦用 board_clear。",
        "inputSchema": {"type": "object", "properties": {
            "item_id": {"type": "number", "description": "要擦掉的卡号"}},
            "required": ["item_id"],
        },
    },
    {
        "name": "board_highlight",
        "description":
            "点亮黑板上某张卡（聚焦灯：正在讲哪张就点亮哪张），其余卡自动熄灭，"
            "学生端自动滚到该卡。item_id 用状态行/写卡返回里的卡号（如 #3 填 3）。"
            "回看旧卡想指着讲：point=N 指该卡第 N 个〔〕锚点（文本卡）或第 N 个图上标记（图卡）；"
            "图卡 reveal=N 只显示到第 N 步（分步作图）。formula/options 只支持整卡点亮。",
        "inputSchema": {"type": "object", "properties": {
            "item_id": {"type": "number", "description": "黑板卡号"},
            "point": {"type": "number", "description": "指第几个锚点/图上标记（从1起，可省）"},
            "reveal": {"type": "number", "description": "图卡分步：显示到第 N 步（可省）"}},
            "required": ["item_id"],
        },
    },
    {
        "name": "board_draw",
        "description":
            "新关键点先画图再开嘴讲（图打头阵），能画成图的别用文字卡；"
            "落不进当前图就画新图。spec.plot_type：function=曲线（curves≤3，"
            "expr 只用 x，可带 shades/tangents）；numberline=数轴；"
            "geometry=几何（中点 mid:['B','C']，relations 供核验）；polar=极坐标；"
            "unitcircle=单位圆；timeline=时间轴；stats=统计（bar|pie|line|"
            "scatter|box|histogram，scatter可trend）；diagram=框图（flow|barmodel|tree|sankey）；"
            "mermaid=思路图。元素带 step 供 reveal=N 分步；"
            "成功回实况照此说；marks 供 point=N 指认；被拒收照指导改"
            "（没有 image 贴图；派生字段别写进）",
        "inputSchema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "图名（短，显示在图上方）"},
            "spec": {"type": "object",
                     "description": "图形描述：{plot_type, ...} 见工具说明"},
            "point": {"type": "number", "description": "画完激光指到第几个标记（从1起，可省）"},
            "reveal": {"type": "number", "description": "分步作图：只显示到第N步（可省）"}},
            "required": ["spec"],
        },
    },
    {
        "name": "board_render_anim",
        "description":
            "手动开工生成「分步动画舞台」（学生端动画课件）：网页指派开课时已自动"
            "生成原理图舞台，本工具只用于没指派的自由课或舞台失败后重试；黑板上有错题"
            "自动用其素材，否则用 topic 文字。立即返回不阻塞对话：生成要几分钟，期间"
            "照常 board_write/board_draw 讲课；完成后的工具返回会提示你舞台就绪，那时"
            "对学生说「准备好了，我们来看这个」，再用 board_anim_step 逐步讲。生成中"
            "重复提交会被拒；舞台就绪后擦板不收舞台。",
        "inputSchema": {"type": "object", "properties": {
            "topic": {"type": "string", "description": "黑板无题时的主题/题目文字（可省）"}},
        },
    },
    {
        "name": "board_anim_step",
        "description":
            "把动画舞台推进到第 i 步（从 0 起，0=总览/题干）。返回该步字幕与口播稿："
            "照那句口播讲（别自己编内容），前端舞台同步切到该步画面。仅舞台就绪后可用。",
        "inputSchema": {"type": "object", "properties": {
            "step": {"type": "number", "description": "步序号，从 0 开始"}},
            "required": ["step"],
        },
    },
    {
        "name": "board_show_asset",
        "description":
            "把动画舞台切到本课另一张原理图（投屏）：学生说想看/想讲另一张图时先调它，"
            "画面还停在旧图时绝不许只口头讲新图。which 填图的序号（1=第一张）或标题"
            "关键词；留空回本课可用图清单。只能切生成完成的图，成功后画面即停在新图"
            "第 0 步，接着用 board_anim_step 逐步推进、照口播稿讲。",
        "inputSchema": {"type": "object", "properties": {
            "which": {"type": "string",
                      "description": "图序号（从 1 起）或标题关键词；留空＝查清单"}},
        },
    },
    {
        "name": "board_clear",
        "description": "擦黑板：清空全部卡片。换题/重讲前整理版面，擦后可用 board_write 重新板书。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "lesson_prepare",
        "description":
            "帮学生备一节新课（后台生成整份课件，不是当场讲课）。学生说「帮我备一节关于X的课」"
            "「再备一课」时用它。topic 写清要备什么（命中他已有知识点就自动拿该点素材出大纲）。"
            "立即返回「已开工」不阻塞对话：生成要几分钟，期间照常 board_write/board_draw 讲课；"
            "备好后学生端黑板页会出现提示条。同一主题重复调不会重复开工（回已在备课中）。",
        "inputSchema": {"type": "object", "properties": {
            "topic": {"type": "string", "description": "要备的主题或知识点名（必填，≤80字）"},
            "subject": {"type": "string", "description": "学科（可省；省了就在全学科里找同名知识点）"}},
            "required": ["topic"]},
    },
    {
        "name": "lesson_list_preps",
        "description":
            "列出这个学生已备好的课（标题/页数/课号）。问「备好了吗/上哪节」时用它。"
            "学生点名要上某一节时，带上 lesson_key（或该课标题里的词）再调一次就直接接上这节课："
            "之后画的板书页就存进这份课件。不带参数＝只列清单不接单。",
        "inputSchema": {"type": "object", "properties": {
            "lesson_key": {"type": "string", "description": "要上的课件课号（清单里给的 16 位键）"},
            "title": {"type": "string", "description": "记不清课号时的标题关键词（包含即可）"}}},
    },
]

_TOOL_NAMES = {t["name"] for t in TOOLS}


def is_known_tool(name: str) -> bool:
    """工具名是否属于黑板端。真云实测（2026-11-04）会把 play_music 等官方
    工具例行下发到本接入点，桥据此区分“不归我管”与“我方工具出错”。"""
    return name in _TOOL_NAMES


# ---------------------------------------------------------------- 工具执行

def _conn_factory():
    """桥线程的 DB 连接来源：复用全站唯一 kms.db_manager（公共函数注册制）。"""
    from routes_knowledge import get_kms
    return get_kms().db_manager.get_connection


def resolve_uid_by_username(username: str):
    """把 XZ_MCP_USER 解析成 user_id（users.user_id 为 TEXT 主键）。
    查询口径与 auth._find_user 同源：lower(username) 匹配（注册时用户名已小写归一）。"""
    conn = _conn_factory()()
    try:
        row = conn.execute("SELECT user_id FROM users WHERE lower(username) = ?",
                           ((username or "").strip().lower(),)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def execute_tool(name: str, args: dict, uid: str) -> str:
    """MCP tools/call 统一入口：核心执行 + 舞台衔接触发器（就绪/失败一次性尾注）
    + 讲课进度镜（连写未讲卡拦嘴，见 _explain_mirror）
    + 讲了没写镜（追问阶段只说不写上板，见 _q_unboarded_mirror）
    + 句级板书硬纪律镜（内容句没上板/没红点即拦，见 _sentence_mirror）
    + 画图欠账镜（拒收后追递直到补图，见 _draw_debt_mirror）。
    时序铁律（2026-11-24 重构时守住）：_execute_core 必须先跑完再读镜账——
    上板动作先清零/slow_gap 先入账，镜才能既不误报又不漏报；镜递话落
    xz_board.mirror 留痕，以后报障「镜递没递」查这行定案，不再靠口播间隔反推。"""
    core = _execute_core(name, args, uid)
    if getattr(_gate_hit, "on", False):
        # 硬闸拦下写卡（评审 Major-1）：唯一出路是先画图，只叠同向镜；
        # 催写卡类镜（explain/q_unboarded/sentence/tn_drop）整体静音，
        # 账不灭：闸开后的下次工具返回照常补递，指令流永远只有一个方向
        parts = [("ck_result", _ck_result_mirror(uid)),
                 ("notice", _anim_notice(uid)),
                 ("plot_lag", _plot_lag_mirror(uid)),
                 ("draw_debt", _draw_debt_mirror(uid))]
    else:
        parts = [("ck_result", _ck_result_mirror(uid)),
                 ("notice", _anim_notice(uid)),
                 ("explain", _explain_mirror(uid)),
                 ("q_unboarded", _q_unboarded_mirror(uid)),
                 ("sentence", _sentence_mirror(uid)),
                 ("tn_drop", _tn_drop_mirror(uid)),
                 ("plot_lag", _plot_lag_mirror(uid)),
                 ("draw_debt", _draw_debt_mirror(uid))]
    fired = [k for k, v in parts if v]
    if fired:
        log.log("xz_board", "mirror", "info",
                {"uid": uid, "fired": fired, "tool": name})
    return core + "".join(v for _, v in parts)


def _explain_mirror(uid: str) -> str:
    """讲课进度镜（2026-11-09「讲完卡不讲解」事故）：老师连写 ≥2 张卡却一句
    没讲，每次工具返回都拦嘴。口径：写卡进 unexplained、老师一句口播即清（见
    append_speech）——讲到哪写到到哪时永远不触发，只拦「堆卡不说」。"""
    with _lock:
        ids = list(_board(uid).get("unexplained") or [])
    if len(ids) < 2:
        return ""
    return ("\n你已连续写了 " + str(len(ids)) + " 张卡（"
            + "、".join(f"#{x}" for x in ids[-6:]) + "）却一句还没讲。"
            "先停笔：把最近这张卡讲透——举个例子、问一句学生懂没懂，"
            "确认懂了再写下一张；板书不等于讲解，没讲的卡学生看不见也不会。")


def _q_unboarded_mirror(uid: str) -> str:
    """讲了没写镜（2026-11-16 实弹轮用户报障：追问阶段板书一直不更新）：
    与「写了没讲镜」镜像对称——学生连续问了 ≥2 句、黑板却没添过一笔，
    下次工具返回拦嘴。口径：学生一句话 +1、任何上板/改写/擦板动作清零；
    本轮工具若真写了卡，执行时已归零→镜自然不触发（误报面收敛到
    「调了工具还是不写板」的真目标场景）。"""
    with _lock:
        n = _board(uid).get("q_unboarded") or 0
    if n < 2:
        return ""
    return ("\n你已经答了学生 " + str(n) + " 次追问，黑板一个字也没添。"
            "每答完一问，挑关键结论用 board_write 写一卡上板；能画的"
            "一定画（board_draw 配图）——只说不写，板书和讲解就脱节了，"
            "学生回头看到的还是旧板书。")


def _is_content_sentence(t: str) -> bool:
    """句级板书纪律的「内容句」判定（2026-11-19 用户裁定口径：内容句强制、
    寒暄/过渡豁免）：先查寒暄豁免——整句拆开后每段都是过渡词/确认句式才算
    纯寒暄；否则长度 ≥_CONTENT_SENT_MIN，或短句里命中式子线索/通用学科术语
    即内容句。只拦「说了实在话没上板」，不为难正常口语衔接。"""
    s = (t or "").strip()
    if not s:
        return False
    segs = [x for x in re.split(r"[，,、;；:：\s]+", s) if x]
    if segs and all(_TRANS_SEG_RE.match(re.sub(r"[!！?？.。~…]+$", "", x) or x) for x in segs):
        return False
    if len(s) >= _CONTENT_SENT_MIN:
        return True
    return bool(_BOARD_WORD_RE.search(s))


def _note_slow_gap(b: dict) -> None:
    """密度镜记账（2026-11-24 密度镜轮）：上板/改写/擦卡在清零 sent_no_board
    之前调本函数——若这次板动作之前已连着讲了 ≥ _SLOW_GAP_MIN 句内容，
    记下 slow_gap 留给 _sentence_mirror 当场消费递话（痛感塞进「讲几句写一卡」
    的自认合规节奏里，旧法上板即清零会把缝里的句子全豁免）。
    board_clear 不调本函数：擦板是换段正当动作，防误伤。锁内调用。"""
    nb = b.get("sent_no_board") or 0
    if nb >= _SLOW_GAP_MIN:
        b["slow_gap"] = nb


def _sentence_mirror(uid: str) -> str:
    """句级板书硬纪律镜（2026-11-19 用户裁定：「每一句话必须在板书上有落点，
    不是最好，是强制」）：替代旧 260 字说了没写镜——内容句没上板 ≥1 句即拦嘴，
    内容句没红点可指 ≥1 句即递法。触发式（每次工具返回都提醒直到改正）；
    账在 append_speech 记、板书动作/焦点移动自动清，本镜只读不消费
    （不然调个无关工具就把镜消掉了，强制就空了）。"""
    with _lock:
        b = _board(uid)
        nb = b.get("sent_no_board") or 0
        nf = b.get("sent_no_focus") or 0
        # 逐次升级账（2026-11-24 验收三轮，仿 tn_strikes 先例）：只在镜真触发时
        # 计数——工具执行已先清零 nb（拼接顺序见 execute_tool），写卡跟嘴的正常
        # 节奏天然不计数，计的都是「调了工具还是没把话落上板」的实锤
        if nb:
            b["dry_strikes"] = min(9, (b.get("dry_strikes") or 0) + 1)
        strikes = b.get("dry_strikes") or 0
        # 密度镜（2026-11-24 实弹《转置》课）：上板了但前面攒了太多句——slow_gap
        # 在这里一次性消费并计数（与 dry 不同不需触发式重递：慢写已改正，递一次
        # 指导下一段就够；strikes 逐次升级同款骨架）
        sg = b.get("slow_gap") or 0
        if sg:
            b["slow_gap"] = 0
            b["slow_strikes"] = min(9, (b.get("slow_strikes") or 0) + 1)
        slow_n = b.get("slow_strikes") or 0
    out = ""
    if sg:
        if slow_n >= 2:
            out += ("\n这已是本课第 " + str(slow_n) + " 次抓到你写得慢。下一条性质、"
                    "下一个例子、下一组数字，开口之前先把上一句的结论 board_write "
                    "成卡落板，一卡只装一个点，不许再攒句补卡。\n")
        out += ("\n刚才这次上板：前面 " + str(sg) + " 句内容只落了这一张卡"
                "（写得慢）。每条性质、每个例子、每个数字各自成卡，"
                "说完就写，别攒着补。\n")
    if nb and strikes >= 2:
        out += ("\n这已是本课第 " + str(strikes) + " 次拦你干讲。"
                "这次不是建议：下一个动作必须把讲过的话落上板——board_write 补卡、"
                "board_replace 补全旧卡，或 board_show_asset 投本课现成的原理图"
                "推步；做完之前不许开口讲新内容。\n")
    if nb:
        out += ("\n你上一句讲的内容没上板——先 board_write 一卡再往下讲："
                "把这句的关键结论/术语/式子写成卡（式子用 formula 卡），"
                "或在已有卡上 board_replace 补全；卡里用〔〕包住要指的字词。"
                + (f"（已连着 {nb} 句内容没上板）" if nb > 1 else ""))
    if nf:
        out += ("\n这句话在板上没有可指的地方——红点要跟着嘴走：讲到哪句就"
                "point/highlight 到那句的〔〕片段或图上标记；现有卡没埋〔〕的，"
                "board_replace 把关键短语包进〔〕再继续讲。")
    return out


def _tn_drop_mirror(uid: str) -> str:
    """吞字镜（2026-11-18 实弹轮用户报障：字幕「所有形如 的向量」——坐标式
    被云端 TTS 文本归一化吞成空格，客户端拿到的就是残句、无法回补）：
    append_speech 检测到吞字残骸即记账，下次工具返回递一次指名道姓的提醒
    并消费清零（同一批不反复唠叨；再犯再递）。这是唯一能闭环到模型的通道：
    残骸只能在产出端（老师的口播文本）预防，不能在展示端恢复。
    2026-11-18 加固轮（用户裁定）：递与检都落取证日志；递后不改（无板书兜底
    又犯）从严逐次升级文案——提醒次数摆脸上，让「听了不改」有成本。"""
    with _lock:
        b = _board(uid)
        n, last = b.get("tn_drop") or 0, b.get("tn_last") or ""
        if n:
            b["tn_drop"] = 0
            b["tn_last"] = ""
            # 封顶 9 与 tn_drop 同口径（评审 Nit：防极端课次无界增长，镜只需量级不需精确数）
            b["tn_strikes"] = min(9, (b.get("tn_strikes") or 0) + 1)
            strikes = b["tn_strikes"]
        else:
            strikes = 0
    if not n:
        return ""
    log.log("xz_board", "tn_deliver", "info",
            {"uid": uid, "sentences": n, "strikes": strikes})
    head = ("这是本课第 " + str(strikes) + " 次提醒。先停下推进新内容，"
            "把这一句补完整再往下。\n" if strikes >= 2 else "")
    return head + ("\n你刚才那句里有个式子或名词凭空消失了，字幕变成：「" + last + "」。"
            "坐标、括号式、LaTeX 这类写法会被语音合成吞成空格，学生听到的就是断句。"
            "先补板再往下：把这句丢掉的主语/式子用 board_write 补一张卡上板"
            "（式子用 formula 卡，矩阵整个写上板），再完整重说那一句——"
            "语音丢了板书兜底，学生看板就能补全。往后式子必须翻成能念的中文"
            "再说：不说「形如 (x,y,0) 的向量」，说「第三个分量锁死是零的那类向量」；"
            "「形如/比如/等于/再看」后面必须紧跟能读出来的内容，读完自检一遍句子完不完整。")


def _plot_lag_mirror(uid: str) -> str:
    """图打头阵镜（2026-11-18 三轮用户裁定：「每推进一个段落都要有一张图打头阵」；
    2026-11-19 收紧阈值 ≥1：每张新文字卡前都该先有新图，把「只画线图不勤快」
    钉死）：一张图之后又写了 ≥1 张文字卡还没新图，下次工具返回拦嘴递方法表并
    消费清零。与句级板书镜互补：那镜盯「完全不写」，这镜盯「只写字不画图」；
    新图上板/擦板/换课清零，同一批不反复唠叨。"""
    with _lock:
        b = _board(uid)
        n = b.get("cards_since_plot") or 0
        if n >= 1:
            b["cards_since_plot"] = 0
        if b.get("draw_debt"):
            # 欠账镜轮（2026-11-24）：有画图欠账时由 debt 镜主场（它自带出路且
            # 触发式重递），本镜让位防两段叠话冲淡重点；计数照常消费不攒
            return ""
    if n < 1:
        return ""
    return ("\n那张图之后你又写了 " + str(n) + " 张文字卡，没再画过图。"
            "新讲一个关键点，第一步先 board_draw 一张图打头阵；刚才讲的内容"
            "落不进现有图里的，就画新图，别硬塞旧图。选图速查：关系/层级→diagram"
            "(flow/tree)，拆原理理思路→mermaid，数量对比→stats(bar)或占比→pie，"
            "函数变化→function，区间→numberline，角度→unitcircle/polar，"
            "几何→geometry，过程步骤→timeline，要点清单/对比表→diagram 排版块。")


def _draw_debt_mirror(uid: str) -> str:
    """画图欠账镜（2026-11-24 欠账镜轮，实弹课 board_draw 被拒一次后整课
    19 张文字卡弃画不试、plot_lag 单次递话被充耳不闻）：拒收记 draw_debt，
    偿账前每次工具返回都递（触发式重递，仿 dry 先例——账只由成功画图消灭，
    见 _append_locked plot 清零组；不吃这一嘴的模型靠重递加压），draw_strikes
    逐次升级。与 plot_lag 分工：那镜盯「一直没画图」，本镜盯「画了被拒还想赖掉」。"""
    with _lock:
        b = _board(uid)
        d = b.get("draw_debt") or 0
        if d:
            b["draw_strikes"] = min(9, (b.get("draw_strikes") or 0) + 1)
        n = b.get("draw_strikes") or 0
    if not d:
        return ""
    out = ""
    if n >= 2:
        out += ("\n这已是本课第 " + str(n) + " 次拦你弃画。上次拦完你还是只写文字卡："
                "现在就把这张图画出来，画成功之前不许开讲新段落。\n")
    out += ("\n你刚才那张图被拒收了 " + str(d) + " 次还没补上——图被拒是格式错，"
            "不是可以不画：把节点名换成课文里的真实术语、或砍到 3~4 个节点、"
            "或改画更稳的图型（stats bar／numberline／timeline），现在就重试 "
            "board_draw。一课至少一张图，只写文字卡学生板书上全是字。\n")
    return out


def _execute_core(name: str, args: dict, uid: str) -> str:
    """实际工具执行。返回文本三层：确认句+状态行+导演指令。
    只走短事务（用完即还），异常向上抛由桥层兜底成口语错误句。
    锁纪律铁律：with _lock 内只改状态，返回文案（含 status_line）一律锁外拼。"""
    _gate_hit.on = False   # 逐工具重置：拦只限本轮 board_write（评审 Major-1）
    args = args or {}
    if name == "get_lesson_material":
        error_id = str(args.get("error_id") or "").strip()
        # v0.2.8「AI老师讲」：网页指派条件消费（评审 Minor-2）——kp 素材瞬抖/已删
        # 时指导语落空，不清指派（留给下次取料重试，TTL 过期兑底）；其余注入成功即清
        a = get_assign(uid)
        pre = _assign_directive(uid, a) if a else ""
        if a:   # 消费留痕（中位线定理事故排查面）：注入成功/落空都可从日志定性，
                # 不再靠老师行为反推指派去向（kp 素材落空返空串历史上全静默）
            log.log("xz_board", "assign_take", "injected" if pre else "miss",
                    {"uid": uid, "kind": a["kind"], "id": a["id"]})
        if a and (pre or a["kind"] not in ("kp", "lesson")):
            # lesson 与 kp 同待遇：素材现取 DB，瞬抖读不到时不清指派（下次取料重试）
            _drop_assign(uid, a)
            # 指派消费后素材课内常驻（讲课连续性）：kp/lesson 型注入成功即记常驻键，
            # 学生说「继续/没听懂」时重调本工具可重放素材；新指派互相覆盖语境
            with _lock:
                b = _board(uid)
                if a["kind"] == "kp" and pre:
                    b["lesson_kp"] = {"id": a["id"], "label": a["label"]}
                    b["lesson_txt"] = None
                elif a["kind"] == "lesson" and pre:
                    b["lesson_txt"] = {"id": a["id"], "label": a["label"]}
                    b["lesson_kp"] = None
                elif a["kind"] == "error":
                    b["lesson_kp"] = None
                    b["lesson_txt"] = None
        if not error_id:
            # 课内指定知识点重放（事故主因：指派一次性消费后素材再也拿不回，
            # 老师被学生追问时无料可讲，只能空口收尾道别）；本次刚消费 kp 指派
            # 的不算——开讲指导语（pre）已带全素材，再拼「续讲」就是双份指令
            #（十一轮评审 Warning：首 call 开讲+续讲同屏、口吻相反）
            if not (a and a["kind"] in ("kp", "lesson") and pre):
                with _lock:
                    lk = dict(_board(uid).get("lesson_kp") or {})
                    lt = dict(_board(uid).get("lesson_txt") or {})
                if lk:
                    replay = _kp_replay_text(uid, lk)
                    if replay:
                        return pre + replay
                elif lt:
                    replay = _lesson_txt_replay(uid, lt)
                    if replay:
                        return pre + replay
            conn = _conn_factory()()
            try:
                rows = conn.execute(
                    "SELECT eq.id, SUBSTRING(pr.question_content, 1, 40), eq.subject_name "
                    "FROM error_questions eq JOIN practice_records pr "
                    "ON eq.practice_record_id = pr.id AND pr.user_id = eq.user_id "
                    "WHERE eq.user_id = ? ORDER BY eq.id DESC LIMIT " + str(_LIST_TOP_N),
                    (uid,)).fetchall()
            finally:
                conn.close()
            if not rows:
                return pre + ("你还没有错题记录。可以先带学生出一道题：口述题目后用 board_write 写上黑板。"
                              + status_line(uid))
            menu = "\n".join(f"- 错题id {r[0]}（{r[2] or '未分类'}）：{(r[1] or '').strip()}"
                             for r in rows)
            # 评审 W2（与 kp 续放同口径）：刚消费学生点名指派（pre=开讲新题指令）时
            # 不叠续讲定式，避免「开讲 X」与「严禁上题」相反指令同屏吞掉合法换题请求
            resume = "" if pre else _resume_directive(uid)
            if resume:
                # 黑板非空=课堂进行中：清单只作参考，不再引导重开新课（断线失忆防）
                return pre + resume + f"最近错题清单（仅供学生点名换题时用）：\n{menu}\n" + status_line(uid)
            return pre + (f"最近错题清单：\n{menu}\n"
                          "选一道题，用 board_show_problem 把它写上黑板后开始讲解。"
                          + status_line(uid))
        pack = _lesson_pack_text(uid, error_id)
        if pack is None:
            return pre + (f"没找到 id 为 {error_id} 的错题，可能不属于该用户。"
                          "先调 get_lesson_material 不带参数拿清单，再按清单里的 id 操作。"
                          + status_line(uid))
        if _board_lesson_on(uid, error_id):
            # 题还在板上：素材重放只助备课，指导语换成续讲（防老师拿完素材又 show 一遍重置板面）；
            # 建议配图照给——配图是讲中正常动作，禁的是清板/重上题/从头重讲（test_30 钉出）
            return pre + (f"第 {error_id} 题素材（本题已在黑板上）：\n{pack['text']}\n"
                          + _suggest_plot(pack.get("stem") or "", pack["text"])
                          + _resume_directive(uid) + status_line(uid))
        return pre + (f"第 {error_id} 题素材：\n{pack['text']}\n"
                      "用 board_show_problem 把这题写上黑板，然后一步一张 step 卡讲清错因，"
                      "关键结论用 formula 卡。"
                      + ("本题带原图，写上黑板时原图会自动上屏，对照图讲。"
                         if pack.get("images") else "")
                      + _suggest_plot(pack.get("stem") or "", pack["text"])
                      + status_line(uid))

    if name == "board_show_problem":
        error_id = str(args.get("error_id") or "").strip()
        if _board_lesson_on(uid, error_id):
            # 换题重开防抖（2026-11-15 断线失忆实弹）：本题就在板上，重 show 会
            # 触发换题重开（重铺卡、进度镜归零），学生看到的板书被从头复制一遍
            return (f"第 {error_id} 题已经在黑板上，这堂课还在进行中，不需要重新上题。"
                    + _resume_directive(uid) + status_line(uid))
        pack = _lesson_pack_text(uid, error_id)
        if pack is None:
            return (f"没找到 id 为 {error_id} 的错题。先用 get_lesson_material 不带参数取清单。"
                    + status_line(uid))
        # 讲义化拆卡：topic 主干（脑图根）+ 题干卡 + 选项卡（有则加），答案/解析绝不上板
        # C 方案（2026-11-08 用户裁定）：题干里的图片死引用换成提示，原图另上独立图卡
        images = pack.get("images") or []
        stem_src = _strip_img_refs(pack.get("stem") or "", images)
        stem, _ = _clip(stem_src, _CARD_LIMITS["problem"])
        opts = [str(o)[:60] for o in (pack.get("options") or [])][:8]
        topic_name = stem_src.strip()[:_CARD_LIMITS["topic"]] \
            or f"第 {error_id} 题"
        with _lock:
            b = _board(uid)
            _rotate_lesson_locked(b)   # 换题=开新课：上一题的图先闭窗归档，新课键从此起算
            tid = _append_locked(b, "topic", topic_name)
            ids = [_append_locked(b, "problem", stem)]
            if opts:
                opt_text = "；".join(f"{chr(65 + i)}. {o}" for i, o in enumerate(opts))
                ids.append(_append_locked(b, "options", opt_text, data=opts))
            # 原图卡：plot 卡型的 image 变体（图轨/缩略条/口播窗/归档全线天然复用）；
            # rel 只能由服务端校验后生成，老师无法经 board_draw/board_write 伪造路径
            img_ids = []
            for i, rel in enumerate(images, 1):
                tag = "题目原图" if len(images) == 1 else f"题目原图{i}"
                img_ids.append(_append_locked(b, "plot", tag,
                                              data={"plot_type": "image", "rel": rel}))
            b["source_error_id"] = error_id
            # 上题一次性铺素材卡≠连写未讲：进度镜归零，从首张讲解卡起算
            b["unexplained"] = []
            _set_focus_locked(b, tid)   # 换题焦点落在新主干（清理时机之一：换题）
        log.log("xz_board", "show_problem", "success",
                {"uid": uid, "error_id": error_id, "cards": [tid] + ids + img_ids,
                 "images": len(img_ids)})
        return (f"第 {error_id} 题已写上黑板：主干卡 #{tid}（脑图根，已点亮）、题干卡 #{ids[0]}"
                + (f"、选项卡 #{ids[1]}" if len(ids) > 1 else "")
                + (f"、原图卡 #{'、#'.join(str(i) for i in img_ids)}" if img_ids else "")
                + "）。备课素材：\n"
                + pack["text"] + "\n"
                + ("本题原图已上黑板图区：对照原图讲解，不要凭文字复述图里的内容；"
                   "要讲辅助线可再 board_draw 画示意图，示意画不准没关系——学生手边有原图可对照。"
                   if img_ids else "")
                + "直接讲关键点与错因，不要照念题干；每讲一步写一张 step 卡（自动挂在这道题"
                "主干下），讲到关键片段用〔〕包住它。"
                + _suggest_plot(stem, pack.get("analysis") or "", pack["text"])
                + status_line(uid))

    if name == "board_write":
        kind = _norm_kind(args.get("kind") or "step")
        if kind == "plot":   # 评审 Major-1：plot 只能由 board_draw 产生，防造出无 data 的死卡
            return ("plot 卡只能由 board_draw 画出来（board_write 不接 kind=plot）。" 
                    + status_line(uid))
        content = str(args.get("content") or "").strip()
        if not content:
            return "content 不能为空，黑板写不上东西。" + status_line(uid)
        # 无图写卡硬闸（2026-11-25 裁定，口径见 _NO_PLOT_WRITE_MAX 注释）：
        # 欠账未偿或连写满阈值文字卡没新图，拒写并递保过图例，画成功才放行。
        with _lock:
            bg = _board(uid)
            debt0 = bg.get("draw_debt") or 0
            npw0 = bg.get("no_plot_writes") or 0
        if debt0 or npw0 >= _NO_PLOT_WRITE_MAX:
            _gate_hit.on = True   # 催写卡镜本轮整体静音（见 execute_tool 分支）
            log.log("xz_board", "write_gate", "warning",
                    {"uid": uid, "debt": debt0, "no_plot_writes": npw0})
            why = (f"你上次画的图被拒了 {debt0} 次还没补上" if debt0 else
                   f"你已经连写 {npw0} 张文字卡没画过图")
            return ("写卡暂停：" + why + "。「说话必须画图」是这堂课的最高纪律——"
                    "现在先 board_draw 把刚讲的内容画成一张图，画成功之前不放开写卡。"
                    "不知道画什么就照这个保过结构改成课文里的真词（flow 三节点最稳）：\n"
                    + _MIN_DRAW_EXAMPLE + status_line(uid))
        point, err = _parse_nn(args.get("point"), "point（指第几个〔〕锚）")
        if err:
            return err + status_line(uid)
        data = None
        if kind == "formula":
            content = _strip_dollar(content)
        anchors: list[str] = []
        if kind in _POINT_TEXT_KINDS:
            content, anchors = _extract_anchors(content)
        if kind == "options":
            data = [s.strip() for s in content.replace("；", ";").split(";") if s.strip()][:8]
            content = "；".join(data)
        ok, why = _reject_too_long(kind, content)
        if not ok:
            return why + status_line(uid)
        if not content:
            return "剥掉〔〕锚点后没剩正文，至少写一句要讲的话。" + status_line(uid)
        anchor = None
        note = ""
        if point is not None:
            if kind not in _POINT_TEXT_KINDS:
                note = ("formula/options 卡不支持锚点指认（只支持整卡点亮），"
                        "已整卡点亮。")
            elif not anchors:
                note = ("这张卡正文没埋〔〕锚点，已整卡点亮。想指着讲：把关键片段"
                        "用〔〕包起来重写这张卡。")
            elif point > len(anchors):
                note = (f"这张卡只有 {len(anchors)} 个〔〕锚点（编号 1~{len(anchors)}："
                        + "、".join(anchors) + f"），point={point} 指不到，已整卡点亮。")
            else:
                anchor = point
        item_id = _write_focus_card(uid, kind, content, data=data,
                                    anchors=anchors, anchor=anchor)
        with _lock:   # 硬闸记账（2026-11-25）：文字卡上板累加，新图/擦板/换课清零
            _board(uid)["no_plot_writes"] = min(20, (_board(uid).get("no_plot_writes") or 0) + 1)
        # 写卡留痕（事故复盘时一度找不齐「哪张卡几点写的」：全链 16 个动作独缺 write）
        log.log("xz_board", "write", "success",
                {"uid": uid, "id": item_id, "kind": kind, "len": len(content)})
        txt = f"已写上黑板：#{item_id}（{kind}），已点亮"
        if anchor is not None:
            txt += f"，红点指着「{anchors[anchor - 1]}」"
        txt += "。" + (("\n注意：" + note) if note else "") \
            + _content_plot_suggestion(uid, kind, content) + status_line(uid)
        return txt + "口头保持一句短句，与这张卡对应。"

    if name == "board_replace":
        try:
            item_id = int(args.get("item_id"))
        except (TypeError, ValueError, OverflowError):
            return "item_id 要是数字（状态行里 # 后面的卡号）。" + status_line(uid)
        # 省略 kind ＝保持原卡类型
        cur = None
        with _lock:
            for i in _board(uid)["items"]:
                if i["id"] == item_id:
                    cur = i["kind"]
                    break
        if cur is None:
            return f"黑板上没有卡 #{item_id}。" + status_line(uid)
        kind = _norm_kind(args.get("kind") or cur)
        if kind == "plot":   # 评审 Major-1：无论原卡还是目标 kind 是 plot，都拒改写
            return ("图卡不能改写（改写会把图的数据弄丢）：要改图请重新 board_draw "
                    "画一张新的，旧图卡用 board_remove 擦掉。" + status_line(uid))
        content = str(args.get("content") or "").strip()
        if not content:
            return "content 不能为空。" + status_line(uid)
        if kind == "formula":
            content = _strip_dollar(content)
        anchors = []
        if kind in _POINT_TEXT_KINDS:
            content, anchors = _extract_anchors(content)
        data = None
        if kind == "options":
            data = [s.strip() for s in content.replace("；", ";").split(";") if s.strip()][:8]
            content = "；".join(data)
        ok, why = _reject_too_long(kind, content)
        if not ok:
            return why + status_line(uid)
        if not content:   # 评审 Minor-7：与 write 同口径，剥锚后空正文不落卡
            return "剥掉〔〕锚点后没剩正文，这张卡没改成。" + status_line(uid)
        code = replace_card(uid, item_id, kind, content, data=data, anchors=anchors)
        if code == "missing":   # 锁间被并发擦板 → 不虚报成功（评审 Minor-5）
            return f"卡 #{item_id} 已不在黑板上，没改写成。" + status_line(uid)
        if code == "plot":
            return ("图卡不能改写（改写会把图的数据弄丢）：要改图请重新 board_draw "
                    "画一张新的，旧图卡用 board_remove 擦掉。" + status_line(uid))
        if code == "kindflip":
            return ("主干（topic）卡和普通卡不能互转：改主干名请保持 kind=topic；"
                    "普通卡想升主干，请新写一张 topic 卡再挂内容。" + status_line(uid))
        return (f"卡 #{item_id} 已改写为（{kind}）。"
                + _content_plot_suggestion(uid, kind, content) + status_line(uid)
                + "口头补一句为什么改，学生才知道板上的话变了。")

    if name == "board_remove":
        try:
            item_id = int(args.get("item_id"))
        except (TypeError, ValueError, OverflowError):
            return "item_id 要是数字（状态行里 # 后面的卡号）。" + status_line(uid)
        code, n = remove_card(uid, item_id)
        if code != "ok":
            return f"黑板上没有卡 #{item_id}。" + status_line(uid)
        if n > 1:
            return (f"已擦掉主干 #{item_id} 连同它的 {n - 1} 张子卡（共删 {n} 张）。"
                    + status_line(uid))
        return f"已擦掉卡 #{item_id}。" + status_line(uid)

    if name == "board_highlight":
        try:
            item_id = int(args.get("item_id"))
        except (TypeError, ValueError, OverflowError):
            return "item_id 要是数字（状态行里 # 后面的卡号）。" + status_line(uid)
        point, err = _parse_nn(args.get("point"), "point（指第几个锚/标记）")
        if err:
            return err + status_line(uid)
        reveal, err = _parse_nn(args.get("reveal"), "reveal（显示到第几步）")
        if err:
            return err + status_line(uid)
        code, info = focus_card(uid, item_id, point=point, reveal=reveal)
        if code == "missing":
            return f"黑板上没有卡 #{item_id}。" + status_line(uid)
        txt = f"已点亮卡 #{item_id}（其余熄灭）"
        if info.get("anchor") is not None:
            txt += f"，红点指着「{info.get('anchor_text')}」"
        if info.get("mark") is not None:
            txt += f"，激光指到图上的「{info.get('mark_name')}」"
        if info.get("reveal") is not None:
            txt += f"，图只显示到第 {info['reveal']} 步"
        txt += "。"
        note = info.get("note") or ""
        if note == "noanchor":
            if info.get("nanch"):
                txt += (f"\n注意：这张卡共 {info['nanch']} 个锚点（1~{info['nanch']}："
                        + "、".join(info.get("list") or []) + "），point 指不到，已整卡点亮。")
            else:
                txt += ("\n注意：这张卡正文没埋〔〕锚点，只能整卡点亮；"
                        "想指着讲先 board_replace 用〔〕包住关键片段。")
        elif note == "nomarks":
            if info.get("nmarks"):
                txt += (f"\n注意：这张图可指认 {info['nmarks']} 个标记："
                        + "、".join(f"{i + 1}.{nm}" for i, nm in enumerate(info.get("names") or []))
                        + f"，point 要在 1~{info['nmarks']}，已整卡点亮。")
            else:
                txt += "\n注意：这张图没有可指认标记，只能整卡点亮（画图时给关键元素带 name）。"
        elif note == "nokind":
            txt += "\n注意：formula/options 卡只支持整卡点亮（没有可指片段）。"
        elif note == "noreveal":
            total = info.get("total") or 0
            txt += (f"\n注意：reveal 只在图卡上分步（这张图共 {total} 步，reveal=1~{total}）。"
                    if total else "\n注意：reveal 只在图卡上分步，这张卡不是图。")
        return txt + status_line(uid)

    if name == "board_draw":
        ok, res = BP.validate_plot(args.get("spec"))
        brief = BP.spec_brief(args.get("spec"))
        if not ok:
            # 拒收必须留痕（降维课复盘：12 连拒无线索，事后无从印证老师嘴里的图）
            log.log("xz_board", "draw_reject", "error",
                    {"uid": uid, "reason": str(res)[:160], **brief})
            with _lock:   # 欠账镜记账（2026-11-24）：被拒且未偿，债累一笔（封顶防无界）
                bd = _board(uid)
                bd["draw_debt"] = min(9, (bd.get("draw_debt") or 0) + 1)
            return (f"图没画上：{res}" + status_line(uid)
                    + "按指导修改 spec 后重试 board_draw。")
        point, err = _parse_nn(args.get("point"), "point（指到第几个标记）")
        if err:
            return err + status_line(uid)
        reveal, err = _parse_nn(args.get("reveal"), "reveal（显示到第几步）")
        if err:
            return err + status_line(uid)
        marks = res.get("marks") or []
        total = res.get("step_total") or 0
        mark = rv = None
        note = ""
        if point is not None:
            if point <= len(marks):
                mark = point
            else:
                note = (f"这张图可指认 {len(marks)} 个标记，point={point} 指不到，"
                        "已整卡点亮。" if marks else "这张图没有可指认标记，已整卡点亮。")
        if reveal is not None:
            if reveal <= total:
                rv = reveal
            else:
                note += f"这张图共 {total} 步，reveal={reveal} 超了，已全量显示。"
        title, _ = _clip(str(args.get("title") or "").strip(),
                         _CARD_LIMITS["plot"])
        # 表现统一轮（2026-11-24 用户裁定）：可转图型当场确定性转逐笔剧本，
        # 前端画面列用白板同款渲染器画出；reveal 分步走 ECharts live 老路径，
        # 不附剧本（两套分步语义不打架，转换失败退回静态零风险）
        play = None if rv is not None else BPO.spec_to_ops(res)
        if play:
            res = dict(res)
            res["ops_play"] = play
        item_id = _write_focus_card(uid, "plot", title or f"{res['plot_type']} 图",
                                    data=res, mark=mark, reveal=rv)
        log.log("xz_board", "draw", "success",
                {"uid": uid, "item_id": item_id, "plot_type": res["plot_type"],
                 "n_marks": len(marks), **brief})
        txt = f"已画上黑板：#{item_id}（plot·{res['plot_type']}），已点亮"
        if mark is not None:
            txt += f"，激光指到「{marks[mark - 1].get('name') or '标记'}」"
        if rv is not None:
            txt += f"，只显示到第 {rv} 步（共 {total} 步）"
        txt += "。"
        if play:
            # 逐笔图实况：黑墨水线稿，不能拿 ECharts 调色板描述误导向老师的嘴
            txt += "\n" + BPO.LIVE_NOTE
        else:
            live = BP.describe(res)
            if live:
                # 八期方案 A：学生看到的颜色/数量以契约为准回报，老师说话照此报，
                # 不再拿 spec 臆想（降维课事故：嘴上「蓝点」，屏幕上只有黄点）
                txt += f"\n黑板实况：{live}。颜色和数量以此为准，说话照此报，别说图上没有的东西。"
        if marks:
            txt += ("可指认标记："
                    + "、".join(f"{i + 1}.{m.get('name') or '标记'}"
                                for i, m in enumerate(marks[:8]))
                    + ("（逐笔图上 point=N 不闪动，口头指位用方位词）。"
                       if play else "（point=N 指认）。"))
            # v0.2.7 讲稿贴图纪律：拒收管得住 spec，管不住嘴——用返回指导语渐进调教
            txt += ("讲的时候只引用图上真写着的词（系列名/点标注）和真有的位置，"
                    "讲到哪组/哪个点就 point=N 指过去，学生跟着光标走。")
        if total > 1:
            txt += f"这张图分 {total} 步（reveal=N 分步显示）。"
        if note:
            txt += "\n注意：" + note
        return txt + status_line(uid) + "对着图一步一步讲，关键结论另写 step/formula 卡。"

    if name == "board_render_anim":
        with _lock:
            b = _board(uid)
            a = b.get("anim")
            busy = bool(a and a["state"] == "generating")
            eid = b["source_error_id"]
        if busy:   # 锁外再拼状态行：Lock 不可重入，锁内调 status_line 必自锁死
            return ("动画舞台已经在后台生成中（要几分钟），不用重复提交；"
                    "继续用讲义卡讲课。" + status_line(uid))
        topic = str(args.get("topic") or "").strip()
        material, subject = "", "通用"
        stype = "explain"
        if eid:
            pack = _lesson_pack_text(uid, str(eid))
            if pack:
                material = pack["text"]
                subject = pack.get("subject") or "通用"
                stype = "example"
        if not material and topic:
            material = "学生当前主题（来自老师口述）： " + topic[:600]
        if not material:
            return ("还没有生成素材：先 board_show_problem 上题，或带 topic 文字再调。"
                    + status_line(uid))
        import credits_service as cr
        try:
            pre = cr.precheck(uid)
            if not pre["allowed"] and not cr.get_user_llm_config(uid):
                return ("积分不够，动画舞台开不了工；先用讲义卡照常讲课。"
                        + status_line(uid))
        except Exception:  # noqa: BLE001 预检异常不拦路：真扣费在 call_llm_for_user 内自保护
            pass
        title = (str(args.get("topic") or "").strip()[:20] or "本题") + "·动画讲解"
        gen = uuid.uuid4().hex
        with _lock:
            b = _board(uid)
            b["anim"] = {"gen": gen, "state": "generating", "title": title,
                         "steps": [], "current": -1, "error": "", "note": "",
                         "announced": True}
            b["rev"] += 1
        threading.Thread(target=_anim_worker, daemon=True, name="xz-anim-gen",
                         args=(uid, gen, stype, title, material, subject,
                               "", "")).start()
        log.log("xz_board", "render_anim", "success",
                {"uid": uid, "stype": stype, "gen": gen})
        return (f"已后台开工生成动画舞台《{title}》（要几分钟）。不阻塞：这段时间继续用 "
                "board_write/board_draw 讲课；完成后工具返回会提示你，那时对学生说"
                "「准备好了，我们来看这个」。" + status_line(uid))

    if name == "board_anim_step":
        try:
            i = int(args.get("step"))
        except (TypeError, ValueError, OverflowError):
            return "step 要是数字（从 0 开始）。" + status_line(uid)
        with _lock:   # 持锁内只改状态，返回文案（含 status_line）一律锁外拼
            b = _board(uid)
            a = b.get("anim")
            if not a or a["state"] != "ready":
                code = "notready"
            elif not (0 <= i < len(a["steps"])):
                code, n = "range", len(a["steps"])
            else:
                # 随堂检查硬停（2026-11-25 用户裁定：题不许一闪而过，卡住等答完）：
                # 前进步时学生正停在带 checkpoint 且未作答的那一步 → 拒推进不改
                # current，题卡随 current 留在屏上；回看旧步（i < current）不受限；
                # ck_ans 有记录（答过）即放行
                cur = int(a.get("current") or 0)
                cka0 = a.get("ck_ans") or {}
                held = False
                if i > cur and 0 <= cur < len(a["steps"]):
                    _cs = a["steps"][cur]
                    if isinstance(_cs, dict) and _cs.get("checkpoint") \
                            and str(cur) not in cka0:
                        held = True
                if not held:
                    a["current"] = i
                    b["rev"] += 1
                s = a["steps"][i]
                ck = s.get("checkpoint") if isinstance(s, dict) else None
                cka = a.get("ck_ans") or {}
                # 上一步检查点的判分结果上报给老师（老师顺势补讲，不自己报答案）；
                # 结果账里有这一步的未递明细就一并吃掉（本次回文已含详情，
                # 镜链不再叠一遍——同一件事只说一次）
                prev = None
                if i > 0:
                    ps = a["steps"][i - 1]
                    if isinstance(ps, dict) and ps.get("checkpoint") \
                            and str(i - 1) in cka:
                        prev = bool(cka[str(i - 1)])
                        news = a.get("ck_news") or []
                        hit = [x for x in news if x["step"] == i - 1]
                        if hit:
                            prev = hit[0]
                            a["ck_news"] = [x for x in news if x["step"] != i - 1]
                ck_open = bool(ck) and str(i) not in cka
                ck_q = (ck or {}).get("question") or ""
                ck_no = len((ck or {}).get("options") or []) if ck_open else 0
                # 舞台实况取料（2026-11-24 颜色说错轮）：ops 主线就绪后静态不变，
                # 锁内只拿引用，锁外只读重放到本步的真实笔色
                ops_ref = list(a.get("ops") or []) if a.get("ops") else []
                # 换图时机取账（2026-11-26 进度条轮）：推到末步是本图讲完的
                # 唯一确定信号，锁内拿放映账引用，锁外拼提醒
                slide_ref = list(b.get("slide") or [])
                shown_ref = set(b.get("shown_assets") or [])
                nsteps = len(a["steps"])
                code = "ck_hold" if held else "ok"
        if code == "notready":
            return ("舞台还没就绪（生成中或没开工）；继续用讲义卡讲课，"
                    "好了工具返回会提示你。" + status_line(uid))
        if code == "range":
            return (f"步序号超出范围：本舞台共 {n} 步（0~{n - 1}）。" + status_line(uid))
        if code == "ck_hold":
            # 取证日志（plan 口径 xz_board.ck_hold warning）：哪节课卡在哪步拒过推进可查
            log.log("xz_board", "ck_hold", "blocked",
                    {"uid": uid, "cur": cur, "want": i})
            return (f"学生正在答第 {cur} 步的随堂检查，这步没答完不放开下一步——"
                    "等选择即可，题目会一直停在屏上不会消失，你趁这个间隙可以"
                    "口头把这一步再换个说法强调一遍（回看旧步不受限）。学生一点完，"
                    "屏幕会自动替学生报一句「我选了X，答对/答错了」，你顺着那句"
                    "话回应即可；判分细则也会出现在你下一次工具返回里，不用"
                    "反复试推进探结果。"
                    + status_line(uid))
        msg = ""
        if prev is not None:
            if isinstance(prev, dict):
                # 细则版（含错选内容与正确选项，口径与结果镜同一份）
                msg += _ck_feed_lines([prev], "[检查点结果] 上一步提问")
            else:
                msg += ("[检查点结果] 上一步提问学生答" + ("对了，继续往下讲。" if prev else
                        "错了：屏幕上已自动补写纠错板书，你照着那几句再换个例子强调一遍。"))
        msg += (f"舞台已推进到第 {i} 步。字幕「{s['caption']}」。"
                f"口播稿（照这句念，前端画面同步变化）：{s['narration']}")
        if ops_ref:
            # 八期方案 A 同款：颜色真值由契约算出随步播报，老师嘴跟画面而不是嘴跟稿子
            from services import board_ops as BO
            live, names = BO.live_colors(ops_ref, i)
            if live:
                msg += (f"\n舞台实况（此刻画面上真实存在的笔色）：{live}。"
                        "说到颜色以实况为准；实况里没有的颜色绝对不提，"
                        "改用形状/位置指称（「这条箭头」「左边的圆」）；"
                        "口播稿与实况冲突时照实况改口。")
                clash = BO.narr_color_clash(
                    str(s.get("narration") or "") + str(s.get("caption") or ""), names)
                if clash:
                    msg += ("【颜色预警】本步稿子提到「"
                            + "、".join(clash)
                            + "」但画面上没有这些颜色：念到时把这个色词换成实况里的"
                            "实际颜色或改用形状/位置指称，不要照念。")
        if ck_open:
            msg += (f"\n[本步检查点] 提问：「{ck_q}」（{ck_no} 个选项，学生会在屏幕上点选，"
                    "画面自动给反馈板书）。你只念题、不公布答案；学生点完会报一句"
                    "「我选了X，答对/答错了」，你顺着回应再继续推进。")
        elif i == nsteps - 1:
            # 末步硬提醒（2026-11-26 实弹：第一张没推完就弃图回文字卡）：
            # 这张放完且清单还有没投的，换图就是下一个动作，不许就地开文字卡
            pend = [x for x in slide_ref if x["id"] not in shown_ref]
            if pend:
                msg += (f"\n[本张放完] 这是这张图的最后一步。下一个动作：一句话小结这张，"
                        f"然后 board_show_asset 投下一张"
                        f"《{pend[0]['title'] or 'AI 课程'}》继续逐步讲；"
                        "放映清单还有没投的卡时不许一路文字卡讲完整课。")
        return msg + status_line(uid)

    if name == "board_show_asset":
        # 老师侧换图入口（2026-11-20 实弹：学生点名讲第二张图，老师无工具可切屏，
        # 只能口头讲新图、画面停旧图）：复用 project_asset 与前端手动投屏同一出口
        which = str(args.get("which") or "").strip()
        with _lock:
            key = _board(uid).get("asset_key") or ""
        if not key:
            return ("本课没有课级原理图（没起课生成或自由课），没图可切；"
                    "要动画舞台可用 board_render_anim 开工。" + status_line(uid))
        from services import lesson_assets as LA
        try:
            items = [x for x in LA.list_view(str(uid), key)
                     if x["kind"] == "principle"]
        except Exception:  # noqa: BLE001 清单查询失败不阻断讲课
            items = []
        ready = [x for x in items if x["state"] == "ready"]
        if not ready:
            menu = "、".join("《" + (x["title"] or "原理图") + "》" for x in items[:4])
            return ("本课的原理图都还没生成好，没图可投" + ("；在排：" + menu if menu else "")
                    + "。先用讲义卡照常讲课，好了工具返回会提示你。" + status_line(uid))
        if not which:
            menu = "；".join(f"{n + 1}.《{x['title'] or '原理图'}》" for n, x in enumerate(ready))
            return ("本课可切的原理图：" + menu + "。" + status_line(uid))
        target = None
        w = which.lstrip("第").strip()
        if w.isdigit():
            if 1 <= int(w) <= len(ready):
                target = ready[int(w) - 1]
        else:
            hits = [x for x in ready if which in (x["title"] or "")]
            if len(hits) == 1:      # 多命中不猜图，退回报菜单让老师填序号
                target = hits[0]
        if target is None:
            menu = "；".join(f"{n + 1}.《{x['title'] or '原理图'}》" for n, x in enumerate(ready))
            return (f"没匹配到「{which}」对应的已生成原理图（重名也不算中）。"
                    "本课可切的图：" + menu + "，用序号或更具体关键词再调一次。"
                    + status_line(uid))
        with _lock:   # 已在台上不重复覆写（覆写会重置步进度，正在讲就断片）
            a0 = _board(uid).get("anim")
            same = bool(a0 and a0["state"] == "ready"
                        and a0.get("src", {}).get("asset") == int(target["id"]))
        if same:
            n0 = len(a0.get("steps") or [])
            return (f"舞台已经是《{a0.get('title') or target['title']}》（共 {n0} 步），"
                    "直接 board_anim_step 推步开讲。" + status_line(uid))
        r = project_asset(uid, int(target["id"]))
        if not r.get("ok"):
            return ("投屏没成功（这张图可能刚好失效了）；先用讲义卡讲课，"
                    "清单里可点重做。" + status_line(uid))
        with _lock:   # 本返回已当面宣布，消费 announced 防 _anim_notice 下一工具再播一遍
            a1 = _board(uid).get("anim")
            if a1 and a1.get("src", {}).get("asset") == int(target["id"]):
                a1["announced"] = True
        n = len(((LA.get_row(str(uid), int(target["id"])) or {}).get("content")
                 or {}).get("steps") or [])
        return (f"舞台已投屏《{target['title'] or '原理图'}》（共 {n} 步，画面停在第 0 步）。"
                "对学生说：我们来看这张图！然后 board_anim_step(0) 起步，"
                "每讲一段推一步，照返回里的口播稿念。" + status_line(uid))

    if name == "board_clear":
        clear_board(uid)
        # 擦板不清指派（中位线定理误杀事故）：有指派在位时指路 get_lesson_material，
        # 避免老师被旧文案引导直接 board_show_problem 绕过指派（评审 Minor-3）。
        if get_assign(uid):
            return ("黑板已擦干净。" + status_line(uid)
                    + "学生网页已指派待讲内容，先调 get_lesson_material 取指导语。")
        return ("黑板已擦干净。" + status_line(uid)
                + "开始新讲解前先用 board_show_problem 上题。")

    if name == "lesson_prepare":
        return _tool_lesson_prepare(uid, args)

    if name == "lesson_list_preps":
        return _tool_lesson_list_preps(uid, args)

    raise ValueError(f"未知工具: {name}")


def _pack_images(uid: str, stem_md: str) -> list:
    """题干 MD 里的题目原图（vault 相对路径清单，保序）。
    提取复用错题分析唯一实现 md_image_paths（公共函数注册制；延迟导入避开 PIL
    等重依赖）；服务端亲自校验真实落在本用户 vault 目录内才放行——路径来自
    错题数据，绝不能把坏路径/穿越路径递给前端去读。坏引用静默丢弃：缺图不阻断讲题。"""
    try:
        from services.error_analyze import md_image_paths
        rels = md_image_paths(stem_md or "")
    except Exception:  # noqa: BLE001 提取失败＝当没图，讲题照常
        return []
    from services.board_lesson import valid_uid
    if not rels or not valid_uid(uid):
        return []
    root = (VAULT_DIR / str(uid)).resolve()
    out = []
    for rel in rels:
        try:
            p = (root / rel).resolve(strict=False)
        except (OSError, ValueError):
            continue
        if not p.is_file() or root not in p.parents:
            continue
        if p.suffix.lower() not in _IMG_EXTS:
            continue
        out.append(rel)
        if len(out) >= _IMG_MAX_PER_PROBLEM:
            break
    return out


def _strip_img_refs(md: str, kept: list) -> str:
    """题干图片引用处置（评审 Minor-2）：已上板的图换成提示文案，
    其余死引用（被截断/校验失败）一律剥净——避免「声称已上板但实际没有」
    或裸 MD 语法漏给前端。"""
    out = md or ""
    for rel in kept:
        out = re.sub(r"!\[[^\]]*\]\(" + re.escape(rel) + r"\)",
                     "（原图已上黑板）", out)
    return _MD_IMG_REF_RE.sub("", out)


def _lesson_pack_text(uid: str, error_id: str):
    """取单题素材（复用微课六期唯一实现），限长防上下文拥挤。返回 None=无此题。"""
    from routes_micro_course import error_explain_pack
    try:
        eid = int(error_id)
    except (TypeError, ValueError, OverflowError):
        return None
    pack = error_explain_pack(uid, eid)
    if not pack:
        return None
    text, trunc = _clip(pack.get("text") or "", _MATERIAL_MAX)
    pack["text"] = text + ("（素材过长已截断，剩余部分在系统里）" if trunc else "")
    pack["images"] = _pack_images(uid, pack.get("stem") or "")
    return pack


# ---------------------------------------------------------------- 备课双入口（黑板两段式轮 2026-11-05）
# 语音入口（本工具）与黑板页「请老师备课」按钮共用同一条微课生成链路
# （routes_micro_course.prep_topic_course）：那里只登记课程行 + 派后台线程，LLM 全在线程里跑，
# 所以工具侧天然秒回不阻塞——与 board_render_anim 同一异步纪律（小智实时对话等不了几分钟）。

_PREP_LIST_MAX = 5      # 工具返回里一次列几节课（防上下文拥挤）
_PREP_BUSY = ("generating", "regenerating")


def _prep_line(rows: list) -> str:
    """备课清单压成一行（课号只给前 8 位，大脑引用够用且不撑爆返回）。"""
    if not rows:
        return "（还没有已备好的课）"
    parts = []
    for r in rows[:_PREP_LIST_MAX]:
        st = r.get("status") or ""
        mark = "生成中" if st in _PREP_BUSY else ("可上" if r.get("pages") else "还没出页")
        parts.append(f"《{r.get('title') or '未命名'}》{r.get('pages') or 0}页/{st}/{mark}"
                     f"/课号{(r.get('lesson_key') or '')[:8]}")
    return "；".join(parts)


def _prep_rows(uid: str, only_ready: bool = True) -> list:
    """读备课清单（异常不抖：备课是加菜，读不到不能把课砸了）。"""
    from services import board_lesson as BL
    try:
        return BL.list_preps(uid, limit=8, only_ready=only_ready)
    except Exception as e:  # noqa: BLE001
        log.log_error("xz_board", "list_preps", f"uid={uid} err={e}")
        return []


def _tool_lesson_prepare(uid: str, args: dict) -> str:
    topic = str(args.get("topic") or "").strip()[:80]
    subject = str(args.get("subject") or "").strip()[:40]
    if not topic:
        return ("备课要说清主题：topic 填要备什么（如「sin x / x 的极限与夹逼」）。"
                + status_line(uid))
    try:
        from routes_micro_course import prep_topic_course
        r = prep_topic_course(uid, topic, subject)
    except Exception as e:  # noqa: BLE001 开工异常绝不断讲课
        log.log_error("xz_board", "lesson_prepare", f"uid={uid} topic={topic} err={e}")
        return ("备课这会儿开不了工（服务暂时读不到你的资料），不影响讲课："
                "照常 board_write/board_draw 往下讲。" + status_line(uid))
    if not r.get("success"):
        return (f"备课没开工：{r.get('error') or '未知原因'}。"
                "不影响讲课，照常往下讲；换个主题再试就说一声。" + status_line(uid))
    track = ("已按你已有的知识点备课（含笔记与错题素材）"
             if r.get("track") == "kp" else "已按自拟主题备课")
    head = ("这节已经在备课中了（不重复开工、不重复扣积分）"
            if r.get("reused") else f"已后台开工备课（{track}）")
    return (f"{head}：《{topic}》，生成要几分钟。"
            + "\n[在备课件] " + _prep_line(_prep_rows(uid, only_ready=False))
            + "\n现在继续讲黑板上的内容，别干等着；备好后学生会看到「已备好一节课」的提示条，"
              "那时你说一句「已经给你备好一节课了，我们待会儿上」。" + status_line(uid))


def _tool_lesson_list_preps(uid: str, args: dict) -> str:
    key = str(args.get("lesson_key") or "").strip().lower()
    hint = str(args.get("title") or "").strip()
    rows = _prep_rows(uid, only_ready=False)
    # 接单只接「已有页且不在生成中」的课：micro_scenes 的 UNIQUE(course_id, seq) 是
    # 板书页追加与大纲逐页插页共用的，生成中接单会撞页序（同 /api/board/adopt 口径）
    ready = [r for r in rows if r.get("pages") and r.get("status") not in _PREP_BUSY]
    if not key and not hint:
        if not rows:
            return ("你还没有备好的课。要备一节就说「帮我备一节关于X的课」。"
                    + status_line(uid))
        return ("[已备好的课] " + _prep_line(rows)
                + "\n要上哪一节让学生说一声；他点名后你带着那节课的课号再调一次本工具，"
                  "就直接接上这节课。" + status_line(uid))
    hit = None
    for r in ready:
        k = (r.get("lesson_key") or "").lower()
        if (key and (k == key or k.startswith(key))) or (hint and hint in (r.get("title") or "")):
            hit = r
            break
    if hit is None:
        return ("那节课接不上（还没备好、还在生成中、或找不到同名课）。可上的有："
                + _prep_line(ready) + status_line(uid))
    if get_lesson_key(uid) == hit["lesson_key"]:
        return (f"本课已经在用《{hit.get('title') or '未命名'}》这份课件了。"
                + status_line(uid))
    set_lesson_key(uid, hit["lesson_key"])
    return (f"已接上《{hit.get('title') or '未命名'}》（已备好 {hit.get('pages')} 页）："
            "这节课你画的每一张板书图，都会连老师针对它说的话一起存进这份课件。"
            + status_line(uid)
            + "现在开讲：先 board_show_problem 上题，或直接 board_write/board_draw。")
