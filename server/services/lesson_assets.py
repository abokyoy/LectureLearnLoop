# -*- coding: utf-8 -*-
"""课级统一视觉资产（G2 课级资产统一轮 2026-11-19，用户裁定三件套）。

定位（四处落点收敛，业务规则总览二十二节）：一课一套资产 = 原理图 N 张 + 实验 M 个，
数量与内容由大模型起课规划决定；黑板投屏（老师边讲边推）与课文页只读卡片（学生随时
翻看）消费同一份数据——一处生成、处处看到，不再各存各的。
- 表 lesson_assets 是唯一真相（planned→generating→ready/error 状态机直接就是
  黑板资产清单面板的数据源，loading/✓ 如实反映进度）；
- principle 产物 = 分步动画舞台契约（复用 BE.build_stage_prompt +
  validate_scene_content("explain")，board_anim_step 推步链全量兼容）；
- lab 产物 = 自包含交互实验页契约（复用 MC.build_scene_prompt interactive 范式，
  含 2026-11-18 用户裁定的 Teachable Predict→Try→Explain 结构）；
- 实验内容由大模型针对课文重新设计（用户裁定：不复用现成微课页）。

生成时机（2026-11-19 用户裁定：起课全量自动生成）：plan_and_open 一次规划小外呼
→ 逐项落 planned 行 → 后台串行逐张生成。计费沿「按实际生成计量」：每次外呼真扣；
单张失败链内自动重试至多 2 次（2026-11-19 热修纪律同口径），单张终败标 error
不阻塞后面张（一课一毁不如一张一毁，面板如实显示 ✗ 可逐张重做）。

纪律：
- 用户隔离一切 SQL 带 user_id 双条件（PC/board_lesson 同铁律）；
- UNIQUE(user_id, asset_key, kind, aidx) 防并发规划双插双扣分；
- 归档镜像：principle ready 后 PC.put 旧轨留档（微课列表「导出到微课」入口不回归），
  回源以本表为准，PC 只是展示镜像；
- 素材落行（material 列截断存储）：重做/重启后再排产的原样事实源，零新查依赖。
"""
from __future__ import annotations

import json
import threading
import time

from database.db_adapter import IntegrityError
from logger_module import debug_logger as log

MAX_PRINCIPLES = 8       # 防抽风硬护栏（2026-11-25 用户裁定：数量由 AI 按教学需要自定，
# 规划提示词里软引导典型 3~6 张；8 只是截断异常规划的硬上限，不是目标数）
MAX_LABS = 1
_MATERIAL_MAX = 9000     # 素材截断入库上限（BE._LESSON_MAT_MAX 同定量）
_PLAN_MAT_MAX = 3000     # 规划小外呼只看前段素材即可定盘子
_TITLE_MAX = 24
_INTENT_MAX = 60
_PLAN_TIMEOUT = 120
# 生成超时 600s（2026-11-19 实弹：用户自备 glm-4.7 写万字画布页非流式 300.7s 撞线被掉，
# 同原理图思考模式 600s 裁定口径；flash 时代 300s 够用已失效）
_GEN_TIMEOUT = 600
_MAX_ATTEMPTS = 3        # 首轮 + 最多 2 次重试（2026-11-19 热修纪律）
_RETRY_WAIT = 4          # 重试轮间隔（429 限频窗口，daemon 线程可睡）
# generating 僵尸判定线（2026-11-26 实弹「一直生成中」修复）：有心跳后线程活着
# 的更新间隔 ≤ _GEN_TIMEOUT + _RETRY_WAIT，超出即无主（重启掉线程），可回收续产
_GEN_STALE_S = _GEN_TIMEOUT + 300
_KINDS = ("principle", "lab")
# Phase 1 双轨开关（Sitor 借鉴轮 2026-11-23，用户裁定）："ops"=纯数据剧本轨
# （board_ops 校验 + tb_ops.js 固定渲染器，DOM/JS 语法闸整退）；"canvas"=旧整页 HTML 轨。
# 存量产物不受影响：宿主按 content.ops 存在与否分流，与开关无关。
_PRINCIPLE_STYLE = "ops"


def _db():
    from routes_knowledge import get_kms
    return get_kms().db_manager.get_connection()


def _clean(s, n: int) -> str:
    return str(s or "").strip()[:n]


# 起工在飞表（同键只允一个 worker 进规划；行落地后 rows() 闸接管，此处即卸）
_open_inflight: set = set()
_open_inflight_lock = threading.Lock()


# ---------------------------------------------------------------- 读侧（面板/课文页共用）

def rows(uid: str, asset_key: str) -> list:
    """该课资产行（含 content，投屏/展示取内容用）；按 kind、aidx 稳定排序。"""
    with _db() as conn:
        rs = conn.execute(
            "SELECT id, asset_key, kind, aidx, title, intent, material, subject, "
            "content_json, state, error_note, attempts FROM lesson_assets "
            "WHERE user_id = ? AND asset_key = ? ORDER BY kind, aidx",
            (str(uid), asset_key)).fetchall()
    out = []
    for r in rs:
        try:
            content = json.loads(r[8] or "{}")
        except (ValueError, TypeError):
            content = {}
        out.append({"id": int(r[0]), "asset_key": r[1], "kind": r[2], "aidx": int(r[3]),
                    "title": r[4] or "", "intent": r[5] or "", "material": r[6] or "",
                    "subject": r[7] or "通用", "content": content,
                    "state": r[9] or "planned", "error": r[10] or "",
                    "attempts": int(r[11] or 0)})
    return out


def list_view(uid: str, asset_key: str) -> list:
    """清单视图（面板轮询口径：不下发 content，只回状态与标题）。"""
    return [{"id": x["id"], "kind": x["kind"], "aidx": x["aidx"], "title": x["title"],
             "intent": x["intent"], "state": x["state"], "error": x["error"],
             "has_content": bool(x["content"])} for x in rows(uid, asset_key)]


def get_row(uid: str, asset_id: int) -> dict | None:
    """单行（归属校验：id+user_id 双条件，查无即 None）。"""
    with _db() as conn:
        r = conn.execute(
            "SELECT id, asset_key, kind, aidx, title, intent, material, subject, "
            "content_json, state, error_note, attempts FROM lesson_assets "
            "WHERE id = ? AND user_id = ?", (int(asset_id), str(uid))).fetchone()
    if not r:
        return None
    try:
        content = json.loads(r[8] or "{}")
    except (ValueError, TypeError):
        content = {}
    return {"id": int(r[0]), "asset_key": r[1], "kind": r[2], "aidx": int(r[3]),
            "title": r[4] or "", "intent": r[5] or "", "material": r[6] or "",
            "subject": r[7] or "通用", "content": content,
            "state": r[9] or "planned", "error": r[10] or "",
            "attempts": int(r[11] or 0)}


def _set_state(uid: str, asset_id: int, state: str, content=None, err: str = "",
               attempts_add: int = 0) -> None:
    """状态机回写：content=None 不动已有产物（error 轮保留旧内容供回看）。
    评审 M-3：本文件唯一铁律——一切写 SQL 带 user_id 双条件（防越权改他行）。"""
    with _db() as conn:
        if content is not None:
            conn.execute(
                "UPDATE lesson_assets SET state = ?, content_json = ?, error_note = ?, "
                "attempts = attempts + ?, updated_time = to_char(timezone('UTC', now()), "
                "'YYYY-MM-DD HH24:MI:SS') WHERE id = ? AND user_id = ?",
                (state, json.dumps(content, ensure_ascii=False, default=str),
                 err or None, attempts_add, int(asset_id), str(uid)))
        else:
            conn.execute(
                "UPDATE lesson_assets SET state = ?, error_note = ?, "
                "attempts = attempts + ?, updated_time = to_char(timezone('UTC', now()), "
                "'YYYY-MM-DD HH24:MI:SS') WHERE id = ? AND user_id = ?",
                (state, err or None, attempts_add, int(asset_id), str(uid)))


def _touch(uid: str, asset_id: int) -> None:
    """生成心跳（2026-11-26 实弹）：重试轮开头刷 updated_time，让 generating
    行的「多久没动」成为存活证据——僵尸判定线 _GEN_STALE_S 才有可靠参照。"""
    with _db() as conn:
        conn.execute(
            "UPDATE lesson_assets SET updated_time = to_char(timezone('UTC', now()), "
            "'YYYY-MM-DD HH24:MI:SS') WHERE id = ? AND user_id = ? AND state = 'generating'",
            (int(asset_id), str(uid)))


# ---------------------------------------------------------------- 规划

def build_plan_prompt(material: str, subject: str, label: str) -> str:
    """本课素材 → 视觉规划小外呼提示词（数量与内容都由模型定，上限硬闸在解析侧）。"""
    return f"""你是学习软件的「AI 课程规划师」。学科：{subject}。本课主题：{label}。
请针对下面这节课，规划需要制作哪些课堂视觉资产：
- AI 课程（principle）：老师课堂上分步投影讲解的分步动画课件页（相当于本课的 PPT），一焦点一张；
- 交互实验（lab）：学生亲手拨参数、看图形/数值跟着变、把结论亲手验一遍的实验台页。

【规划纪律】
1. AI 课程按教学需要规划：一个核心焦点一张，典型 3~6 张；宁缺毋滥但不硬压数量——
   课文里有几个真正独立、值得分步动画讲透的原理，就规划几张；
2. 实验最多 {MAX_LABS} 个：内容里要有「参数→结果」的稳定规律才值得做实验；
   纯识记、情感、赏析类内容不要硬造实验（labs 给空数组是正常且诚实的规划）；
3. 每项给 title（不超过 12 字）与 intent（不超过 30 字：这张 AI 课程讲透什么 /
   这个实验让学生动手验什么）；
4. 只依据给定课文素材规划，不得虚构内容；重复主题合并成一项。

【输出格式】只输出一个 JSON 对象，不要任何解释或代码围栏：
{{"principles": [{{"title": "...", "intent": "..."}}], "labs": [{{"title": "...", "intent": "..."}}]}}

【课文素材】
{material[:_PLAN_MAT_MAX]}
"""


def _parse_plan(raw: str) -> list:
    """规划返回 → [(kind, title, intent)]；上限硬闸 + 去空去重；全无效抛 ValueError。"""
    from services import micro_course as MC
    obj = MC.extract_json_object(raw)
    if not isinstance(obj, dict):
        raise ValueError("规划返回不是 JSON 对象")
    items = []
    for kind, arr_key, cap in (("principle", "principles", MAX_PRINCIPLES),
                               ("lab", "labs", MAX_LABS)):
        arr = obj.get(arr_key)
        if not isinstance(arr, list):
            continue
        seen = set()
        n_kind = 0
        for x in arr:
            if not isinstance(x, dict):
                continue
            t = _clean(x.get("title"), _TITLE_MAX)
            i = _clean(x.get("intent"), _INTENT_MAX)
            if not t or t in seen:
                continue
            seen.add(t)
            items.append((kind, t, i))
            n_kind += 1
            if n_kind >= cap:
                break
    if not items:
        raise ValueError("规划结果无有效项")
    return items


# ---------------------------------------------------------------- 生成（逐张串行 worker）

def _gen_prompt(row: dict) -> tuple[str, str]:
    """按 kind 构 prompt（返回 (prompt, scene)）——两条链都是既有唯一实现的复用。"""
    mat = row["material"]
    if row["intent"]:
        mat = mat + "\n【本张聚焦】" + row["intent"] + "】"
    if row["kind"] == "principle":
        from services import board_explainer as BE
        if _PRINCIPLE_STYLE == "ops":
            return (BE.build_ops_prompt(label=row["title"] or "本课", material=mat,
                                        subject=row["subject"]),
                    "黑板板书剧本")
        return (BE.build_stage_prompt(label=row["title"] or "本课", material=mat,
                                      subject=row["subject"]),
                "黑板原理图舞台")
    from services import micro_course as MC
    return (MC.build_scene_prompt(
        subject=row["subject"], course_title=row["title"] or "本课",
        section={"title": row["title"] or "本课实验", "scene_type": "interactive",
                 "intent": row["intent"] or "围绕本课内容动手调参数、观察动态变化"},
        point_name=row["title"] or "", core_desc=row["intent"],
        outline_brief=f"1. [interactive] {row['title'] or '本课实验'}",
        notes_material=mat, errors_material=""),
        "课文实验图生成")


def _gen_row(uid: str, asset_id: int, thinking: bool = False) -> dict | None:
    """单张生成（重试纪律同 2026-11-19 热修）：调用/校验任一异常算一轮失败，
    链内自动重试至多 2 次；全败 state=error（旧 content 保留可回看）。
    返回终态行 dict（供 worker 判是否自动投屏）；行不存在返回 None。"""
    from llm_provider_factory import call_llm_for_user
    from services import micro_course as MC
    row = get_row(uid, asset_id)
    if not row:
        return None
    last_err, last_kind = "", "callfail"
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        if attempt > 1:
            # 重试窗口内该行若被别的路径置终态（理论不发生：refresh 拒 generating），
            # 仍照跑——本链状态权威在 worker 自己，行级没有覆写者
            _touch(uid, asset_id)          # 心跳：线程活着每轮留证据
            time.sleep(_RETRY_WAIT)
        try:
            prompt, scene = _gen_prompt(row)
            if attempt > 1 and last_err:
                # 2026-11-20 用户裁定「提示词硬约束」路线：重试把上轮拒因原样
                # 回灌让模型自纠（实弹：glm-4.7 三呼全成功却被 DOM 闸三连拒，
                # 盲重试同一段提示词只是白烧 token——告知拒因它才可能改写法）。
                # 评审 m-2：校验拒（ValueError）才附 DOM 禁令；外呼异常（超时/
                # 429/网络）没有「上一版输出」可拒，中性话术防误导模型改错东西
                if last_kind == "reject":
                    prompt += ("\n\n【上一版输出被服务端校验拒绝，本次必须修正后重新输出】"
                               "拒因：" + last_err)
                    # 评审 W-1（Sitor 借鉴轮 Phase 1）：DOM 字面量禁令只对 canvas/lab
                    # 轨有意义；ops 轨是纯数据，回灌 JS 术语反而诱导弱模型往 JSON
                    # 字段里塞代码片段，白烧重试。
                    if not (row["kind"] == "principle" and _PRINCIPLE_STYLE == "ops"):
                        prompt += ("\n若拒因涉及 DOM 引用：document.getElementById / "
                                   'document.querySelector 括号里必须直接写字符串字面量，'
                                   "禁止定义接收 id 参数的助手函数再转取。")
                else:
                    prompt += ("\n\n【上一轮生成调用失败（网络/超时/限频），"
                               "本轮请正常输出完整 JSON】失败原因：" + last_err)
            raw = call_llm_for_user(uid, prompt, scene=scene, timeout=_GEN_TIMEOUT,
                                    thinking="on" if thinking else None)
            if row["kind"] == "principle":
                if _PRINCIPLE_STYLE == "ops":
                    # ops 轨：纯数据剧本校验（无 HTML 可审，external_ref_note 不适用）
                    from services import board_ops as BO
                    c = BO.validate(MC.extract_json_object(raw))
                    payload = {"title": c["title"] or row["title"],
                               "steps": c["steps"], "ops": c["ops"],
                               "style": "ops", "note": ""}
                else:
                    c = MC.validate_scene_content("explain", raw)
                    payload = {"title": c.get("title") or row["title"],
                               "canvas_html": c["canvas_html"], "steps": c["steps"],
                               "note": MC.external_ref_note(c["canvas_html"]) or ""}
            else:
                c = MC.validate_scene_content("interactive", raw)
                payload = {"title": c.get("title") or row["title"],
                           "html": c["html"], "narration": c.get("narration") or "",
                           "warning": MC.external_ref_note(c["html"]) or ""}
            _set_state(uid, asset_id, "ready", content=payload, attempts_add=attempt)
            log.log("xz_board", "asset_gen", "success",
                    {"uid": uid, "id": asset_id, "kind": row["kind"],
                     "attempt": attempt, "thinking": 1 if thinking else 0})
            _archive(uid, row, payload)
            return get_row(uid, asset_id)
        except Exception as e:  # noqa: BLE001 后台线程绝不外抛：逐轮留痕，终局才落状态
            last_err = str(e)[:200]
            # validate_scene_content 一律抛 ValueError（含畸形 JSON）=产物被拒；
            # 其余异常=外呼层失败（评审 m-2 分型依据）
            last_kind = "reject" if isinstance(e, ValueError) else "callfail"
            log.log("xz_board", "asset_gen", "error",
                    {"uid": uid, "id": asset_id, "err": last_err, "attempt": attempt})
    _set_state(uid, asset_id, "error", err=last_err[:120], attempts_add=_MAX_ATTEMPTS)
    return get_row(uid, asset_id)


def _archive(uid: str, row: dict, payload: dict) -> None:
    """principle 产物镜像归档旧 principle_cache 轨（微课列表回看不回归）；
    实验页不新建归档（课文页常驻展示，微课实验另有自己的课内轨）。失败静默。"""
    if row["kind"] != "principle":
        return
    try:
        from services import principle_cache as PC
        kind, _, ref = str(row["asset_key"]).partition(":")
        pkind = kind if kind in ("kp", "error", "text", "lesson") else "stage"
        PC.put(str(uid), pkind, ref or row["asset_key"], dict(payload), mode="off")
    except Exception as e:  # noqa: BLE001
        log.log("xz_board", "asset_archive", "fail", {"uid": uid, "err": str(e)[:120]})


def _open_worker(uid: str, asset_key: str, material: str, subject: str,
                 label: str) -> None:
    """起课全链（后台 daemon）：规划小外呼（失败一次重试，再失败兜底单原理图）
    → 逐项落 planned 行 → 逐张串行生成 → 首张原理图 ready 自动投屏。"""
    from llm_provider_factory import call_llm_for_user
    items = None
    for round_ in (1, 2):
        try:
            raw = call_llm_for_user(uid, build_plan_prompt(material, subject, label),
                                    scene="课级视觉规划", timeout=_PLAN_TIMEOUT)
            items = _parse_plan(raw)
            break
        except Exception as e:  # noqa: BLE001 规划失败不烧大钱：两轮小呼后诚实兜底
            log.log("xz_board", "asset_plan", "error",
                    {"uid": uid, "key": asset_key, "round": round_, "err": str(e)[:160]})
    if not items:
        items = [("principle", _clean(label, _TITLE_MAX) or "本课", "")]  # 兜底 1 张
    # 落 planned 行（UNIQUE 撞车=并发对方已起工，本侧让路不重排产）
    created = []
    cnt = {"principle": 0, "lab": 0}
    for kind, title, intent in items:
        cnt[kind] += 1
        try:
            with _db() as conn:
                conn.execute(
                    "INSERT INTO lesson_assets (user_id, asset_key, kind, aidx, title, "
                    "intent, material, subject, state) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned')",
                    (str(uid), asset_key, kind, cnt[kind], title, intent,
                     material, subject))
                created.append((kind, cnt[kind]))
        except IntegrityError:
            log.log("xz_board", "asset_open", "race",
                    {"uid": uid, "key": asset_key, "kind": kind, "aidx": cnt[kind]})
            continue  # 评审 N-1：让位这一张（他人已排产），其余张照排，不留 planned 孤儿
    log.log("xz_board", "asset_open", "success",
            {"uid": uid, "key": asset_key,
             "items": [[k, i] for k, i in created]})
    projected = False
    for kind, aidx in created:
        with _db() as conn:
            r = conn.execute(
                "SELECT id FROM lesson_assets WHERE user_id = ? AND asset_key = ? "
                "AND kind = ? AND aidx = ?", (str(uid), asset_key, kind, aidx)
            ).fetchone()
        if not r:
            continue
        rid = int(r[0])
        _set_state(uid, rid, "generating")
        final = _gen_row(uid, rid)
        if (not projected and final and final["state"] == "ready"
                and final["kind"] == "principle"):
            projected = True
            try:  # 首张原理图自动投屏（老师进黑板就有）；失败不影响排产链
                from services import lecture_board as LB
                LB.project_asset(uid, rid, auto=True)
            except Exception as e:  # noqa: BLE001
                log.log("xz_board", "asset_project", "fail",
                        {"uid": uid, "id": rid, "err": str(e)[:120]})


def plan_and_open(uid: str, asset_key: str, material: str, subject: str = "通用",
                  label: str = "") -> dict:
    """起课入口（同步部分只做快速闸，规划与生成都进后台线程，指派响应不阻塞）。

    防抖：同 asset_key 已有任何行（含 planned/generating）→ 复用不重新规划
    （A 裁定 2026-11-20 后键按内容定：指派课=稳定 kind:id，自由课=知识点命中或
    内容指纹，同课再进同键必复用；重做走 refresh_one 单张覆盖）；
    素材为空 → 不起工（没料连规划都不开，调用方静默，老师链不拦）。
    积分门：预检不过且未配自有 key → 不起工（auto_open_stage 同纪律）。"""
    uid = str(uid)
    if not _clean(material, _MATERIAL_MAX):
        log.log("xz_board", "asset_open", "skip",
                {"uid": uid, "key": asset_key, "reason": "no_material"})
        return {"started": False, "reason": "no_material"}
    if rows(uid, asset_key):
        return {"started": False, "reused": "exists"}
    # 在飞去重（2026-11-26 实弹反馈轮）：首次起工到 planned 行落地之间有几十秒规划
    # 窗口，rows() 闸看不到未提交的行——同键再点必双开 worker，双份规划外呼白烧
    # 配额（实弹日志 lesson:31625 四连击打爆 GLM 429）。内存闸只在行落地前把关。
    gate = (uid, asset_key)
    with _open_inflight_lock:
        if gate in _open_inflight:
            log.log("xz_board", "asset_open", "skip",
                    {"uid": uid, "key": asset_key, "reason": "opening"})
            return {"started": False, "reused": "opening"}
        _open_inflight.add(gate)
    import credits_service as cr
    try:
        pre = cr.precheck(uid)
        if not pre["allowed"] and not cr.get_user_llm_config(uid):
            log.log("xz_board", "asset_open", "skip",
                    {"uid": uid, "key": asset_key, "reason": "credits"})
            with _open_inflight_lock:
                _open_inflight.discard(gate)
            return {"started": False, "reason": "credits"}
    except Exception:  # noqa: BLE001 预检异常不拦路（render_anim 同口径）
        pass

    def _run():
        try:
            _open_worker(uid, asset_key, material[:_MATERIAL_MAX], subject, label)
        finally:  # 行已落地/规划终败都要放闸：后续重排交 rows() 闸与调用方重试
            with _open_inflight_lock:
                _open_inflight.discard(gate)

    threading.Thread(target=_run, daemon=True, name="xz-assets-open").start()
    return {"started": True}


def resume_stale(uid: str, asset_key: str) -> dict:
    """孤儿续产（2026-11-26 实弹「一直生成中」修复）：生成链跑在 daemon 线程，
    进程重启即掉——行永远留在 planned/generating，再进同键 plan_and_open 只回
    reused 不续产，手动重做又被 generating 占用闸拒（busy），死局无人救。本函数
    由清单/详情轮询搭便车触发：同键无在飞 worker 时——
    ① 超时僵尸 generating（心跳断 > _GEN_STALE_S）回收为 planned；
    ② 全部 planned 行接手串行补产（error 行不碰：那张一毁纪律归手动重做）。
    有在飞 worker（含 plan_and_open 规划链全程持闸）则静默跳过，绝不双烧。"""
    uid = str(uid)
    cut = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - _GEN_STALE_S))
    with _db() as conn:
        n_dead = conn.execute(
            "UPDATE lesson_assets SET state = 'planned', error_note = '服务重启中断，已自动续产' "
            "WHERE user_id = ? AND asset_key = ? AND state = 'generating' "
            "AND updated_time < ?", (uid, asset_key, cut)).rowcount
    if n_dead:
        log.log("xz_board", "asset_reclaim", "done",
                {"uid": uid, "key": asset_key, "n": n_dead})
    # rows() 自带 kind+aidx 稳定排序：续产顺序与首次排产一致
    pend = [x["id"] for x in rows(uid, asset_key) if x["state"] == "planned"]
    if not pend:
        return {"resumed": False}
    gate = (uid, asset_key)
    with _open_inflight_lock:
        if gate in _open_inflight:
            return {"resumed": False, "reason": "opening"}
        _open_inflight.add(gate)

    def _run():
        try:
            for rid in pend:
                if not _try_claim_generating(uid, rid):
                    continue    # 手动重做等路径已抢先占用，让路
                _gen_row(uid, rid)
        finally:
            with _open_inflight_lock:
                _open_inflight.discard(gate)

    threading.Thread(target=_run, daemon=True, name="xz-asset-resume").start()
    log.log("xz_board", "asset_resume", "started",
            {"uid": uid, "key": asset_key, "ids": pend})
    return {"resumed": True, "ids": pend}


def find_kp_by_text(uid: str, text: str):
    """按文本命中用户已有知识点（A 裁定 2026-11-20「按内容认课」的识别器）：
    point_name 作为子串出现在 text 里的都算命中，取**最长名**（最具体优先，
    防「矩阵变换」抢走「矩阵变换里翻转」的课）；名不足 2 字不参与防单字误命中。
    返回 (id, point_name) 或 None；查库失败按未命中（懒链退回内容指纹键，不炸课）。"""
    text = str(text or "")
    if not text.strip():
        return None
    try:
        with _db() as conn:
            rs = conn.execute(
                "SELECT id, point_name FROM knowledge_points WHERE user_id = ?"
                " ORDER BY LENGTH(point_name) DESC", (str(uid),)).fetchall()
    except Exception:  # noqa: BLE001 识别失败不拦起课
        return None
    for rid, name in rs:   # 降序扫：首个命中即最长名（最具体），早退
        n = str(name or "").strip()
        if len(n) >= 2 and n in text:
            return (int(rid), n)
    return None


def open_for_assign(uid: str, kind: str, target_id, label: str = "",
                    raw_text: str = "") -> dict:
    """指派起课统一入口（routes_board 四分支唯一调用）：按 kind 取素材 → plan_and_open。
    素材取料与 auto_open_stage 原分支同源（kp_teach_pack/error_explain_pack/
    lesson_teach_pack/raw_text），取不到料 → 静默不起工，讲课照常。"""
    uid = str(uid)
    asset_key = f"{kind}:{target_id}"
    subject, material = "通用", ""
    try:
        if kind == "kp":
            from routes_micro_course import kp_teach_pack
            pack = kp_teach_pack(uid, target_id)
            if pack:
                subject = pack.get("subject") or "通用"
                errs = "；".join(f"{e[1]}" for e in (pack.get("errors") or [])[:3])
                material = (f"知识点「{pack['name']}」：{pack.get('desc') or ''}"
                            + (f"。学生易错处：{errs}" if errs else ""))
        elif kind == "error":
            from services import lecture_board as LB
            pack = LB._lesson_pack_text(uid, str(target_id))
            if pack:
                material = pack["text"]
                subject = pack.get("subject") or "通用"
        elif kind == "text":
            material = _clean(raw_text, 600)
        elif kind == "lesson":
            from services import lecture_board as LB
            pack = LB.lesson_teach_pack(uid, target_id)
            if pack:
                material = f"课文标题：{pack['title']}\n\n{pack['text']}"
                subject = pack.get("subject") or "通用"
                label = label or pack["title"]
    except Exception as e:  # noqa: BLE001 取料失败不影响指派主流程
        log.log("xz_board", "asset_open", "error",
                {"uid": uid, "key": asset_key, "err": str(e)[:120]})
        return {"started": False, "reason": "material_error"}
    if not (material or "").strip():
        log.log("xz_board", "asset_open", "skip",
                {"uid": uid, "key": asset_key, "reason": "no_material"})
        return {"started": False, "reason": "no_material"}
    r = plan_and_open(uid, asset_key, material, subject, label)
    if r.get("started") or r.get("reused"):
        # A 裁定补洞（2026-11-20）：复用旧产物也必须挂黑板资产键——否则换课后
        # 重进同一堂课时清单面板空白、board_show_asset 切图找不到图（有产物看不见）
        try:
            from services import lecture_board as LB
            LB.set_asset_key(uid, asset_key)   # 黑板面板据此定位本课清单
        except Exception:  # noqa: BLE001
            pass
    return r


def _try_claim_generating(uid: str, asset_id: int) -> bool:
    """原子占用：仅当该行非 generating 时置 generating（评审 M-2 双开双扣防线，
    micro_course 课程行级互斥同法）；用 rowcount 判是否抢到。"""
    with _db() as conn:
        cur = conn.execute(
            "UPDATE lesson_assets SET state = 'generating', "
            "updated_time = to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS') "
            "WHERE id = ? AND user_id = ? AND state <> 'generating'",
            (int(asset_id), str(uid)))
        return cur.rowcount == 1


def refresh_one(uid: str, asset_id: int, deep: bool = False) -> dict:
    """单张「重做」：原子占用拒双开（评审 M-2：双点/双页并发不再双份生成双扣）；
    深度重做开思考（BE 同口径）。旧 content 保留到新内容覆盖（失败回 error 时旧图仍在库里，不毁已有资产）。"""
    uid = str(uid)
    if not get_row(uid, asset_id):
        return {"started": False, "reason": "missing"}
    if not _try_claim_generating(uid, int(asset_id)):
        return {"started": False, "reason": "busy"}

    def _w():
        _gen_row(uid, int(asset_id), thinking=deep)

    threading.Thread(target=_w, daemon=True, name="xz-asset-refresh").start()
    log.log("xz_board", "asset_refresh", "started",
            {"uid": uid, "id": int(asset_id), "deep": 1 if deep else 0})
    return {"started": True}
