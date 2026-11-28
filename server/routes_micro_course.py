# -*- coding: utf-8 -*-
"""微课生成蓝图（S1 知识点→微课，2026-10-30）。

流程（用户裁定方案：薄弱点驱动 / 单知识点粒度 / 两阶段逐页增量生成）：
- POST create：请求线程内解析锚定知识点、采集材料（_collect_* 依赖 g.user_id，
  禁止挪进后台线程）、积分预检与预估、登记课程行 → daemon 线程跑大纲+逐页生成，
  每页完成即落库 micro_scenes（前端轮询本表看进度，不依赖内存任务表）；
- 后台线程文本 LLM 走 call_llm_for_user（评审 S-1：显式 uid 计费链，
  绝不能用 call_llm——无请求上下文会落入不计费的 _call_legacy）；
- 失败纪律：单页 LLM 失败/校验非法 → 该页 failed 记 error_note，**绝不重发请求**
  （防已扣分重复消耗，业务规则 15.4 同口径）；InsufficientCreditsError → 余页
  全部置 failed 提示充值；服务重启打断 → 启动钩子把 generating 置 failed（评审 M-2）；
- 越权防线（评审 M-3）：所有读写 SQL 一律 user_id 双条件；整课操作与单页重生成
  以课程 status 行级更新 rowcount 判定互斥（generating/regenerating 期间拒绝）。
"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid

from flask import Blueprint, g, request

from auth import require_auth
from database.db_adapter import IntegrityError
from logger_module import debug_logger as log
import credits_service as cr
from llm_provider_factory import call_llm_for_user
from routes_knowledge import _ok, get_kms
from routes_bridge import _collect_point_notes_text, _collect_point_errors_text
from services import micro_course as MC
from services.weakness_report import extract_json_object

mc_bp = Blueprint("micro_course", __name__)

# 单页重生成/整课生成共用的课程忙状态集合
_BUSY_COURSE_STATUS = ("generating", "regenerating")
_EST_PAGES = 6  # 预估展示用页位（大纲实际 3~8 页，弹窗文案声明"约"）
_EST_PAGES_ERROR = 4  # 六期：错题深度讲解小课页位（大纲硬性 3~5 页，取中位预估）
# G1b 计费口径（2026-11-18 用户裁定）：纯自学链维持「翻开才计费」；AI 上课链
# 起课时实验页自动后台准备，费用按实际生成计量（两链同一 done 页幂等永不双扣）
_NOTE_INTERACTIVE = ("预计消耗为估算值，实际按用量计量；互动实验页翻开时才计费"
                     "（约 1 页正文的钱），不翻不扣；若让 AI 老师讲这节课，"
                     "实验会在起课时自动准备，费用按实际生成计量")


# ---------------------------------------------------------------- 内部工具

def _course_row(conn, course_key, uid):
    return conn.execute(
        "SELECT id, course_key, subject_name, title, source_type, source_ref, "
        "outline_json, status, error_note FROM micro_courses "
        "WHERE course_key = ? AND user_id = ?", (course_key, uid)).fetchone()


def _set_course_status(conn, course_key, uid, status, expect=None, title=None,
                       outline_json=None, error_note=None):
    """课程状态行级更新；expect 给定时以 status 条件更新防并发竞态（评审 M-3），
    返回是否命中（rowcount>0）。"""
    sets = ["status = ?", "updated_time = to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')"]
    args = [status]
    if title is not None:
        sets.append("title = ?")
        args.append(title)
    if outline_json is not None:
        sets.append("outline_json = ?")
        args.append(outline_json)
    if error_note is not None:
        sets.append("error_note = ?")
        args.append(error_note)
    sql = f"UPDATE micro_courses SET {', '.join(sets)} WHERE course_key = ? AND user_id = ?"
    args += [course_key, uid]
    if expect:
        sql += " AND status = ?"
        args.append(expect)
    cur = conn.execute(sql, args)
    conn.commit()
    return cur.rowcount > 0


def _recalc_course_status(conn, cid, uid):
    """按页终态汇总课程状态：全 done→ready；有 done 有 failed→partial；
    全 failed 或 0 页→failed（评审 R2-1：0 页早退也必须落库，否则在飞课永久卡 generating）。
    七期：standby（互动页待生成占位）不计入聚合——它是设计内的常驻态，不得拉低课程状态。"""
    rows = conn.execute(
        "SELECT status FROM micro_scenes WHERE course_id = ? "
        "AND course_id IN (SELECT id FROM micro_courses WHERE id = ? AND user_id = ?)",
        (cid, cid, uid)).fetchall()
    st = [r[0] for r in rows if r[0] != "standby"]
    if not st:
        conn.execute("UPDATE micro_courses SET status = 'failed', error_note = ?, updated_time = to_char(timezone('UTC', now()), "
                     "'YYYY-MM-DD HH24:MI:SS') WHERE id = ? AND user_id = ?",
                     ("生成被中断（未产出任何页），请回知识点页重新发起", cid, uid))
        conn.commit()
        return "failed"
    if all(s == "done" for s in st):
        final = "ready"
    elif any(s == "done" for s in st):
        final = "partial"
    else:
        final = "failed"
    conn.execute("UPDATE micro_courses SET status = ?, error_note = NULL, updated_time = to_char(timezone('UTC', now()), "
                 "'YYYY-MM-DD HH24:MI:SS') WHERE id = ? AND user_id = ?", (final, cid, uid))
    conn.commit()
    return final


def _sweep_non_terminal_pages(conn, cid, note):
    """把课程名下非终态页（generating/pending）置 failed（评审 R2-2）：
    课程状态收敛与页清扫必须成对执行，否则残页过不了重生成乐观锁、永久锁死。"""
    cur = conn.execute("UPDATE micro_scenes SET status='failed', error_note=? "
                       "WHERE course_id=? AND status IN ('generating','pending')", (note, cid))
    return cur.rowcount


def _resolve_anchor_kp(conn, uid, kp_id, error_ids):
    """锚定知识点：显式 kp_id 优先（校验归属）；否则从错题证据反查出现最多的
    knowledge_point_id（评审 A-1：薄弱点 point 节点无 kp_id 的分支）。"""
    if kp_id:
        row = conn.execute(
            "SELECT id, point_name, core_description, subject_name, mastery_score "
            "FROM knowledge_points WHERE id = ? AND user_id = ?", (kp_id, uid)).fetchone()
        return row
    if error_ids:
        marks = ",".join("?" * len(error_ids))
        row = conn.execute(
            f"SELECT knowledge_point_id, COUNT(1) c FROM error_questions "
            f"WHERE user_id = ? AND id IN ({marks}) "
            f"GROUP BY knowledge_point_id ORDER BY c DESC LIMIT 1",
            [uid] + list(error_ids)).fetchone()
        if row:
            return conn.execute(
                "SELECT id, point_name, core_description, subject_name, mastery_score "
                "FROM knowledge_points WHERE id = ? AND user_id = ?", (row[0], uid)).fetchone()
    return None


def _parse_ref(raw):
    """source_ref JSON 解析（非 dict/坏 JSON 一律当空 ref，三期评审 Minor-4 口径）。"""
    try:
        ref = json.loads(raw or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return ref if isinstance(ref, dict) else {}


def _int_ids(val):
    """ref.error_ids 清洗：只保留非 bool 整数（bool 是 int 子类，create 同口径）。"""
    return [x for x in (val or []) if isinstance(x, int) and not isinstance(x, bool)]


def _error_explain_pack(kms, uid, error_id):
    """错题深度讲解素材（六期）：单条错题行全信息 + 同题干历史答错次数，拼成讲稿素材块。
    返回 None（错题不存在或非本人）或 {'kp_id', 'text'}；显式 uid 参数不依赖 g，
    但只能在请求线程调用（kms 连接池短事务，同其余 _collect_* 纪律）。"""
    conn = kms.db_manager.get_connection()
    try:
        row = conn.execute(
            "SELECT pr.question_content, pr.user_answer, pr.options_json, "
            "eq.correct_answer, eq.explanation, eq.current_proficiency, eq.knowledge_point_id, "
            "eq.subject_name "
            "FROM error_questions eq JOIN practice_records pr "
            "ON eq.practice_record_id = pr.id AND pr.user_id = eq.user_id "  # 评审 M1：双条件纵深防御，防 FK 脏数据串用户
            "WHERE eq.id = ? AND eq.user_id = ?", (error_id, uid)).fetchone()
        if not row:
            return None
        wrong_n = conn.execute(
            "SELECT COUNT(1) FROM practice_records "
            "WHERE user_id = ? AND question_content = ? AND is_correct = 0",
            (uid, row[0] or "")).fetchone()[0]
    finally:
        conn.close()
    lines = [f"【题目】{row[0] or ''}"]
    try:
        opts = json.loads(row[2]) if row[2] else None
    except (json.JSONDecodeError, TypeError):
        opts = None
    if isinstance(opts, list) and opts:
        # 选项为纯字符串数组（与错题翻卡 optionsHtml 同源口径），字母标号 A./B./...
        lines.append("【选项】" + "；".join(f"{chr(65 + i)}. {o}" for i, o in enumerate(opts)))
    lines.append(f"【你的作答】{row[1] or '未作答'}")
    lines.append(f"【正确答案】{row[3] or ''}")
    if row[4]:
        lines.append(f"【题目解析】{row[4]}")
    prof = "尚未评估" if row[5] is None or int(row[5]) < 0 else f"{int(row[5])}%"
    lines.append(f"【答错记录】本题累计答错 {wrong_n} 次；当前熟练度 {prof}")
    # 黑板讲义卡拆分用（2026-11-04）：另拆出题干/选项结构字段，纯追加键不破既有消费方
    return {"kp_id": row[6], "subject": row[7], "text": "\n".join(lines),
            "stem": row[0] or "", "options": opts if isinstance(opts, list) else []}


def error_explain_pack(uid, error_id):
    """公开包装（2026-11-04 小智云端讲师黑板桥）：供 services/lecture_board 取错题素材，
    复用 _error_explain_pack 唯一实现（公共函数注册制，不另开 SQL）。显式 uid，不依赖 g。"""
    return _error_explain_pack(get_kms(), uid, error_id)


def kp_teach_pack(uid, kp_id):
    """黑板「AI老师讲」知识点定向素材（v0.2.8）：知识点本体（名称/描述/学科/掌握度）
    + 名下最近错题清单。查询口径与 _resolve_anchor_kp / 错题列表同源（公共函数注册制，
    不另开分叉 SQL）；显式 uid 不依赖 g，只能在请求线程调用。返回 None=无此点或非本人。"""
    conn = get_kms().db_manager.get_connection()
    try:
        row = conn.execute(
            "SELECT id, point_name, core_description, subject_name, mastery_score "
            "FROM knowledge_points WHERE id = ? AND user_id = ?", (kp_id, uid)).fetchone()
        if not row:
            return None
        errs = conn.execute(
            "SELECT eq.id, SUBSTRING(pr.question_content, 1, 40) "
            "FROM error_questions eq JOIN practice_records pr "
            "ON eq.practice_record_id = pr.id AND pr.user_id = eq.user_id "
            "WHERE eq.user_id = ? AND eq.knowledge_point_id = ? "
            "ORDER BY eq.id DESC LIMIT 5", (uid, kp_id)).fetchall()
    finally:
        conn.close()
    return {"name": row[1], "desc": row[2] or "", "subject": row[3],
            "mastery": row[4], "errors": [[e[0], (e[1] or "").strip()] for e in errs]}


def _gen_one_scene(uid, course_id, subject, course_title, section, scene_row_id, kp_row,
                   notes_text, errors_text, conn_factory, brief):
    """生成单页：置 generating → LLM → 校验 → done/failed。返回终态。
    任何失败只置该页 failed，绝不重发请求（防双扣分）。
    页行隔离用 course_id（内部主键，入口均已经过 _course_row 的 user_id 双条件校验；
    micro_scenes 表无 user_id 列）。评审 R1-4：DB 连接短事务，绝不跨 LLM 网络调用持有。"""
    conn = conn_factory()
    try:
        conn.execute("UPDATE micro_scenes SET status='generating', error_note=NULL "
                     "WHERE id=? AND course_id=?", (scene_row_id, course_id))
        conn.commit()
    finally:
        conn.close()
    prompt = MC.build_scene_prompt(
        subject=subject, course_title=course_title, section=section,
        point_name=kp_row[1], core_desc=kp_row[2] or "",
        outline_brief=brief, notes_material=notes_text or "",
        errors_material=errors_text or "")
    # LLM 阶段不占连接（池 max 有限，长持有会挤穿连接池波及全站）
    try:
        # 五期：explain/example 画布页单次输出约 13k 字（二期实测 8.9k 字用 67~87s），
        # 超时预算放宽到 300 防慢输出被掐；2026-11-18 用户裁定：interactive 实验页
        # 预算放宽到 2 万字/400 行（三段教学结构），超时同步扩到 420s；其余页型维持 180
        stype = section["scene_type"]
        raw = call_llm_for_user(uid, prompt, scene="微课页面生成",
                                timeout=(420 if stype == "interactive" else
                                         300 if stype in ("explain", "example") else 180))
        content = MC.validate_scene_content(
            stype, raw,
            html_cap=MC.MAX_INTERACTIVE_HTML_LEN if stype == "interactive" else None)
        ret, note = "done", None
        if stype == "interactive":
            # 二期评审 C2：外链只警告不置败（安全边界在渲染端 sandbox），
            # 警告写入 error_note 供前端展示，不影响 done 终态
            note = MC.external_ref_note(content.get("html", ""))
        elif stype in ("explain", "example"):
            # 五期：画布页舞台 HTML 同口径外链警告
            note = MC.external_ref_note(content.get("canvas_html", ""))
        cj = json.dumps(content, ensure_ascii=False)
    except cr.InsufficientCreditsError as e:
        ret, cj, note = "insufficient", None, f"积分不足（余额 {e.balance}），请充值后重新生成该页"
    except Exception as e:  # noqa: BLE001 单页失败不拖垮整课
        log.log_error("micro_course", "scene_gen", f"uid={uid} course={course_id} seq err={e}")
        ret, cj, note = "failed", None, str(e)[:200]
    conn = conn_factory()
    try:
        if ret == "done":
            conn.execute("UPDATE micro_scenes SET status='done', content_json=?, error_note=?, "
                         "updated_time=to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS') "
                         "WHERE id=? AND course_id=?",
                         (cj, note, scene_row_id, course_id))
        else:
            conn.execute("UPDATE micro_scenes SET status='failed', error_note=? "
                         "WHERE id=? AND course_id=?", (note, scene_row_id, course_id))
        conn.commit()
    finally:
        conn.close()
    return ret


def _run_generation(uid, course_key, kp_row, notes_text, errors_text, weakness_name,
                    error_mode=False):
    """后台 daemon 线程：大纲 → 逐页生成（每页完成即落库）。
    评审 R1-2/R1-4：全程短事务用完即还，兜底另开新连接（原连接可能已断，
    用坏连接盲写会把课程永久卡在 generating）。
    六期：error_mode=True 时走错题深度讲解大纲 prompt（errors_text 即错题素材块），
    逐页生成/收敛/清扫链路零改动复用。"""
    kms = get_kms()
    conn_factory = kms.db_manager.get_connection
    try:
        conn = conn_factory()
        try:
            row = _course_row(conn, course_key, uid)
            if not row:
                return
            cid, subject = row[0], kp_row[3]
        finally:
            conn.close()
        # Stage1 大纲（失败 → 整课 failed 并留原因，不重发）
        mv = _mastery_text(kp_row[4])
        if error_mode:
            oprompt = MC.build_error_outline_prompt(
                subject=subject, point_name=kp_row[1], core_desc=kp_row[2] or "",
                mastery_view=mv, error_material=errors_text or "")
        else:
            oprompt = MC.build_outline_prompt(
                subject=subject, point_name=kp_row[1], core_desc=kp_row[2] or "",
                mastery_view=mv, notes_material=notes_text or "",
                errors_material=errors_text or "")
            if weakness_name:
                oprompt += f"\n**特别聚焦：** 学生在薄弱点「{weakness_name}」上反复丢分，大纲须优先安排重讲与随堂题。"
        try:
            raw = call_llm_for_user(uid, oprompt, scene="微课大纲", timeout=180)
            parsed = extract_json_object(raw)
            outline = MC.validate_outline(parsed)
            # interactive 超页降级留痕（不作废已扣分的大纲，二期评审 Major）
            orig_st = [s.get("scene_type") for s in (parsed.get("sections") or []) if isinstance(s, dict)]
            new_st = [s["scene_type"] for s in outline["sections"]]
            if orig_st != new_st:
                log.log("micro_course", "outline_downgrade", "success",
                        {"uid": uid, "key": course_key, "from": orig_st, "to": new_st})
        except Exception as e:  # noqa: BLE001
            log.log_error("micro_course", "outline", f"uid={uid} key={course_key} err={e}")
            conn = conn_factory()
            try:
                _set_course_status(conn, course_key, uid, "failed", expect="generating",
                                   error_note=str(e)[:200])
            finally:
                conn.close()
            return
        # 大纲就绪：写标题 + 插页行（quiz 与其余页均绑锚定 kp_id，判分入池统一按它）
        conn = conn_factory()
        try:
            for i, sec in enumerate(outline["sections"]):
                # 七期（用户裁定）：互动实验页正文不随课生成——standby 占位，
                # 学生翻开该页才经 regenerate-scene 点亮（按需计费，不翻不扣）
                st0 = "standby" if sec["scene_type"] == "interactive" else "pending"
                conn.execute(
                    "INSERT INTO micro_scenes (course_id, seq, scene_type, kp_id, title, "
                    "status, content_json) VALUES (?, ?, ?, ?, ?, ?, '')",
                    (cid, i + 1, sec["scene_type"], kp_row[0], sec["title"], st0))
            conn.commit()
            # PG BIGSERIAL 回填：按 (course_id) 回读 id（同事务内本人数据，无竞态）
            rows = conn.execute("SELECT id FROM micro_scenes WHERE course_id=? ORDER BY seq", (cid,)).fetchall()
            scene_row_ids = [r[0] for r in rows]
            _set_course_status(conn, course_key, uid, "generating", expect="generating",
                               title=outline["title"], outline_json=json.dumps(outline, ensure_ascii=False))
        finally:
            conn.close()
        # Stage2 逐页生成
        brief = MC.outline_brief(outline["sections"])
        stopped = False
        for i, sec in enumerate(outline["sections"]):
            if sec["scene_type"] == "interactive":
                continue  # 七期：standby 页不烧 LLM，等用户翻开按需生成
            if stopped:
                conn = conn_factory()
                try:
                    conn.execute("UPDATE micro_scenes SET status='failed', error_note='前置积分不足，本页未生成' "
                                 "WHERE id=? AND course_id=?", (scene_row_ids[i], cid))
                    conn.commit()
                finally:
                    conn.close()
                continue
            final = _gen_one_scene(uid, cid, subject, outline["title"], sec,
                                   scene_row_ids[i], kp_row, notes_text, errors_text,
                                   conn_factory, brief)
            if final == "insufficient":
                stopped = True
        conn = conn_factory()
        try:
            _recalc_course_status(conn, cid, uid)
        finally:
            conn.close()
        log.log("micro_course", "generation_done", "success",
                {"uid": uid, "course_key": course_key, "pages": len(scene_row_ids)})
    except Exception as e:  # noqa: BLE001 后台线程兜底：新连接扫残页+按页终态统一收敛，不留 generating 孤儿（评审 R2-2）
        log.log_error("micro_course", "generation", f"uid={uid} key={course_key} err={e}")
        try:
            conn = conn_factory()
            try:
                row = _course_row(conn, course_key, uid)
                if row and row[7] in _BUSY_COURSE_STATUS:
                    _sweep_non_terminal_pages(conn, row[0], "生成被中断，可单独重生成该页")
                    # 无页→failed；有页→partial/ready（与正常收尾同一收敛口径，评审 R1-2）
                    _recalc_course_status(conn, row[0], uid)
            finally:
                conn.close()
        except Exception as e2:  # noqa: BLE001 写失败留痕，不静默吞掉
            log.log_error("micro_course", "generation_finalize", f"uid={uid} key={course_key} err={e2}")


def _mastery_text(score):
    """大纲 prompt 的掌握度描述（未评估哨兵 -1 不得说成 0 分，业务规则 3.3）。"""
    if score is None or int(score) < 0:
        return "尚未评估"
    return f"{int(score)}/100"


# ---------------------------------------------------------------- 端点

@mc_bp.route("/api/micro-course/estimate", methods=["GET"])
@require_auth
def estimate():
    """生成前积分预估（入口弹窗展示；与 create 同一函数计算，防口径漂移）。
    六期：mode=error 时按错题讲解小课页位预估（约 4 页）。"""
    pages = _EST_PAGES_ERROR if (request.args.get("mode") or "") == "error" else _EST_PAGES
    return _ok({"success": True, "estimated_credits": MC.estimate_credits(pages),
                "note": _NOTE_INTERACTIVE})


def _create_error_course(uid, error_id):
    """错题深度讲解课创建（六期）：单题锚定小课，复用整条微课生成链路。
    在飞去重按 (error_explain, error_ids) 口径，与 kp 课完全隔离互不误劫持；
    独立错题（kp 为 NULL，手动录入）同样支持（用户裁定补丁）：合成无锚 kp_row，
    知识点归纳由大纲线索①从题干自行收敛，quiz 判分前端回落错题轨 error-set-submit 挂原题。"""
    kms = get_kms()
    pack = _error_explain_pack(kms, uid, error_id)
    if not pack:
        return _ok({"success": False, "error": "该错题不存在或不属于你"})
    conn = kms.db_manager.get_connection()
    try:
        if pack["kp_id"]:
            kp_row = conn.execute(
                "SELECT id, point_name, core_description, subject_name, mastery_score "
                "FROM knowledge_points WHERE id = ? AND user_id = ?", (pack["kp_id"], uid)).fetchone()
            if not kp_row:
                return _ok({"success": False, "error": "该错题归属的知识点已删除，无法生成讲解"})
        else:
            # 无锚合成行：point_name 空串即「无知识点」形态开关（prompt 分支据此切换文案），
            # 学科取错题行自身归属；页行 kp_id 落 NULL（列本就可空）
            kp_row = (None, "", "", pack.get("subject") or "未分学科", None)
        for r in conn.execute("SELECT course_key, source_ref FROM micro_courses "
                              "WHERE user_id = ? AND status = 'generating'", (uid,)).fetchall():
            ref = _parse_ref(r[1])
            if ref.get("error_explain") and error_id in _int_ids(ref.get("error_ids")):
                return _ok({"success": True, "course_key": r[0], "reused": True,
                            "message": "这道错题的讲解正在生成中，已复用进度"})
        pre = cr.precheck(uid)
        if not pre["allowed"] and not cr.get_user_llm_config(uid):
            return _ok({"success": False, "error": "积分不足，无法生成错题讲解",
                        "credits_insufficient": True, "credit_balance": pre["balance"]})
        # 材料在请求线程内采集（_collect_*/_pack 依赖本人连接，后台线程不可调）；
        # 无锚课没有笔记可采（笔记挂知识点），置空即可
        notes_text = _collect_point_notes_text(kms, kp_row[0]) if kp_row[0] else None
        course_key = uuid.uuid4().hex[:16]
        try:
            conn.execute(
                "INSERT INTO micro_courses (course_key, user_id, subject_name, title, source_type, "
                "source_ref, status) VALUES (?, ?, ?, '', 'error', ?, 'generating')",
                (course_key, uid, kp_row[3],
                 json.dumps({"anchor_kp_id": kp_row[0], "error_ids": [error_id],
                             "error_explain": True}, ensure_ascii=False)))
            conn.commit()
        except IntegrityError:
            # 并发 create 撞 uq_mcourse_inflight：回滚复用已存在的在飞讲解课，绝不双开双扣分
            conn.rollback()
            for r in conn.execute("SELECT course_key, source_ref FROM micro_courses "
                                  "WHERE user_id = ? AND status = 'generating'", (uid,)).fetchall():
                ref = _parse_ref(r[1])
                if ref.get("error_explain") and error_id in _int_ids(ref.get("error_ids")):
                    return _ok({"success": True, "course_key": r[0], "reused": True,
                                "message": "这道错题的讲解正在生成中，已复用进度"})
            return _ok({"success": False, "error": "这道错题的讲解正在生成中，请稍后再试"})
    finally:
        conn.close()
    threading.Thread(
        target=_run_generation,
        args=(uid, course_key, tuple(kp_row), notes_text, pack["text"], "", True),
        daemon=True,
    ).start()
    log.log("micro_course", "create_error", "success",
            {"uid": uid, "course_key": course_key, "error_id": error_id, "kp_id": kp_row[0]})
    return _ok({"success": True, "course_key": course_key,
                "estimated_credits": MC.estimate_credits(_EST_PAGES_ERROR),
                "note": _NOTE_INTERACTIVE})


def _start_kp_course(uid, kp_id, err_ids, weakness_name):
    """kp 轨建课（create 端点与黑板备课命中已有知识点时共用同一实现，防口径漂移）。

    返回纯 dict 负载：请求上下文里 create() 用 _ok 包一层，黑板侧（MCP 工具与
    /api/board/prep）在服务层直接读 dict。只做锚定解析 + 素材采集 + 登记课程行 +
    派后台线程，全程不等 LLM，秒回不阻塞讲课。
    """
    err_ids = err_ids or []
    # bool 是 int 子类，true/false 不得混当整数 id（评审 Nit）
    if not isinstance(err_ids, list) or not all(
            isinstance(x, int) and not isinstance(x, bool) for x in err_ids):
        return {"success": False, "error": "参数格式不正确，请重新发起"}
    err_ids = err_ids[:60]
    if not kp_id and not err_ids:
        return {"success": False, "error": "请先从知识点或薄弱点入口发起生成"}
    if kp_id is not None:  # 非数字 kp_id 不得穿透成 500（评审 R1-3，与本模块错误契约一致）
        try:
            kp_id = int(kp_id)
        except (TypeError, ValueError):
            return {"success": False, "error": "参数格式不正确，请重新发起"}
    kms = get_kms()
    conn = kms.db_manager.get_connection()
    try:
        # 1) 锚定知识点（评审 A-1：无 kp_id 的 point 节点按错题证据反查）
        kp_row = _resolve_anchor_kp(conn, uid, int(kp_id) if kp_id else None, err_ids)
        if not kp_row:
            return {"success": False, "error": "无法定位薄弱点所属知识点，生成中止"}
        # 2) 在飞去重：同一用户同一知识点已有生成中的课 → 复用（同批量错题在飞去重纪律）
        for r in conn.execute("SELECT course_key, source_ref FROM micro_courses "
                              "WHERE user_id = ? AND status = 'generating'", (uid,)).fetchall():
            ref = _parse_ref(r[1])
            if ref.get("anchor_kp_id") == kp_row[0] and not ref.get("error_explain"):
                return {"success": True, "track": "kp", "course_key": r[0], "reused": True,
                        "message": "该知识点的微课正在生成中，已复用进度"}
        # 3) 积分预检（自备 Key 用户放行——_call_billed 内部自有回落；与录音闸同口径）
        pre = cr.precheck(uid)
        if not pre["allowed"] and not cr.get_user_llm_config(uid):
            return {"success": False, "error": "积分不足，无法生成微课",
                    "credits_insufficient": True, "credit_balance": pre["balance"]}
        # 4) 材料在请求线程内采集（_collect_* 依赖本人连接，后台线程不可调用）
        notes_text = _collect_point_notes_text(kms, kp_row[0])
        errors_text = _collect_point_errors_text(kms, kp_row[0], error_ids=err_ids or None)
        # 5) 登记课程行并派发后台线程；在飞去重靠部分唯一索引拦截并发双开（评审 R1-5）
        course_key = uuid.uuid4().hex[:16]
        try:
            conn.execute(
                "INSERT INTO micro_courses (course_key, user_id, subject_name, title, source_type, "
                "source_ref, status) VALUES (?, ?, ?, '', 'kp', ?, 'generating')",
                (course_key, uid, kp_row[3],
                 json.dumps({"anchor_kp_id": kp_row[0], "error_ids": err_ids,
                             "weakness_name": weakness_name}, ensure_ascii=False)))
            conn.commit()
        except IntegrityError:
            # 并发 create 撞 uq_mcourse_inflight：回滚并复用已存在的在飞课，绝不双开双扣分
            conn.rollback()
            for r in conn.execute("SELECT course_key, source_ref FROM micro_courses "
                                  "WHERE user_id = ? AND status = 'generating'", (uid,)).fetchall():
                ref = _parse_ref(r[1])
                if ref.get("anchor_kp_id") == kp_row[0] and not ref.get("error_explain"):
                    return {"success": True, "track": "kp", "course_key": r[0],
                            "reused": True,
                            "message": "该知识点的微课正在生成中，已复用进度"}
            return {"success": False, "error": "该知识点的微课正在生成中，请稍后再试"}
    finally:
        conn.close()
    threading.Thread(
        target=_run_generation,
        args=(uid, course_key, tuple(kp_row), notes_text, errors_text, weakness_name),
        daemon=True,
    ).start()
    log.log("micro_course", "create", "success",
            {"uid": uid, "course_key": course_key, "kp_id": kp_row[0], "err_ids": len(err_ids)})
    return {"success": True, "track": "kp", "course_key": course_key,
            "estimated_credits": MC.estimate_credits(_EST_PAGES),
            "note": _NOTE_INTERACTIVE}


@mc_bp.route("/api/micro-course/create", methods=["POST"])
@require_auth
def create():
    """发起微课生成。body: {kp_id?, weakness_name?, error_ids?, error_id?}。
    六期：error_id（单题）为错题深度讲解入口，与其余参数互斥，走独立分支。"""
    body = request.get_json(silent=True) or {}
    err_one = body.get("error_id")
    if err_one is not None:
        # 评审 m1：bool 是 int 子类，true/false 不得静默混当整数 id（与 error_ids 分支同口径）
        if isinstance(err_one, bool):
            return _ok({"success": False, "error": "参数格式不正确，请重新发起"})
        if not isinstance(err_one, int):
            try:
                err_one = int(err_one)
            except (TypeError, ValueError):
                return _ok({"success": False, "error": "参数格式不正确，请重新发起"})
    if err_one:
        return _create_error_course(str(g.user_id), err_one)
    return _ok(_start_kp_course(str(g.user_id), body.get("kp_id"),
                                body.get("error_ids") or [],
                                str(body.get("weakness_name") or "").strip()[:80]))


# ---------------------------------------------------------------- 黑板「请老师备课」（两段式轮 2026-11-05）
# 与 create 端点同一条生成链路（零改动复用 _run_generation），只多一个「自写主题」入口：
# 命中本账号已有知识点 → kp 轨（笔记/错题素材一并喂大纲）；命不中 → 无锚 prep 轨
# （与六期独立错题同一「合成锚行」先例），页面照常逐页生成，课件抽屉/导出天然共用。

_PREP_TOPIC_MAX = 80
_PREP_SUBJECT_MAX = 40


def _prep_token(topic: str) -> str:
    """主题指纹（prep 轨在飞去重键）：同一主题重复备课不双开双扣分。"""
    return hashlib.sha1(topic.encode("utf-8")).hexdigest()[:16]


def _find_topic_kp(conn, uid, topic, subject):
    """按主题名在本账号知识点里找锚（学科给了就先限学科，再不限学科兜一轮）。"""
    like = "%" + topic.strip("%_") + "%"
    sql = ("SELECT id FROM knowledge_points WHERE user_id = ? AND point_name LIKE ?"
           + (" AND subject_name = ?" if subject else "") + " ORDER BY id DESC LIMIT 1")
    args = (uid, like, subject) if subject else (uid, like)
    row = conn.execute(sql, args).fetchone()
    return row[0] if row else None


def prep_topic_course(uid, topic, subject=""):
    """黑板备课：按自写主题建一节待生成的课，秒回课程键（后台线程跑大纲+逐页）。

    返回纯 dict（同 _start_kp_course 口径，调用方自己包装响应）：
    {success, track('kp'|'prep'), course_key, reused?, estimated_credits?} 或 {success:False, error}。
    积分不足/主题空 → 拒收且不建课（与 create 同一闸门口径）。
    """
    topic = str(topic or "").strip()[:_PREP_TOPIC_MAX]
    subject = str(subject or "").strip()[:_PREP_SUBJECT_MAX]
    if not topic:
        return {"success": False, "error": "主题不能为空：说要备哪一节就好"}
    uid = str(uid)
    kms = get_kms()
    conn = kms.db_manager.get_connection()
    try:
        kp_id = _find_topic_kp(conn, uid, topic, subject)
    finally:
        conn.close()
    if kp_id:
        r = _start_kp_course(uid, kp_id, [], "")
        return r
    token = _prep_token(topic)
    conn = kms.db_manager.get_connection()
    try:
        # 在飞去重（软闸，与错题轨同法先扫一遍，回友好文案而非 500）
        for r in conn.execute("SELECT course_key, source_ref FROM micro_courses "
                              "WHERE user_id = ? AND status = 'generating'", (uid,)).fetchall():
            if _parse_ref(r[1]).get("topic_token") == token:
                return {"success": True, "track": "prep", "course_key": r[0], "reused": True,
                        "message": "这个主题已在备课中，已复用进度"}
        pre = cr.precheck(uid)
        if not pre["allowed"] and not cr.get_user_llm_config(uid):
            return {"success": False, "error": "积分不足，无法备课",
                    "credits_insufficient": True, "credit_balance": pre["balance"]}
        # 无锚合成行：id=None → 页行 kp_id 落 NULL（列本就可空），point_name=主题即标题线索
        kp_row = (None, topic, "", subject or "未分学科", None)
        course_key = uuid.uuid4().hex[:16]
        try:
            conn.execute(
                "INSERT INTO micro_courses (course_key, user_id, subject_name, title, source_type, "
                "source_ref, status) VALUES (?, ?, ?, '', 'prep', ?, 'generating')",
                (course_key, uid, kp_row[3],
                 json.dumps({"topic": topic, "topic_token": token,
                             "origin": "blackboard_prep"}, ensure_ascii=False)))
            conn.commit()
        except IntegrityError:
            # 撞 uq_mcourse_inflight（prep 轨按 topic_token 去重）：回滚复用已存在的在飞课
            conn.rollback()
            for r in conn.execute("SELECT course_key, source_ref FROM micro_courses "
                                  "WHERE user_id = ? AND status = 'generating'", (uid,)).fetchall():
                if _parse_ref(r[1]).get("topic_token") == token:
                    return {"success": True, "track": "prep", "course_key": r[0],
                            "reused": True, "message": "这个主题已在备课中，已复用进度"}
            return {"success": False, "error": "这个主题正在备课中，请稍后再试"}
    finally:
        conn.close()
    threading.Thread(
        target=_run_generation,
        args=(uid, course_key, kp_row, "", "", ""),
        daemon=True,
    ).start()
    log.log("micro_course", "prep_create", "success",
            {"uid": uid, "course_key": course_key, "topic": topic, "subject": kp_row[3]})
    return {"success": True, "track": "prep", "course_key": course_key, "topic": topic,
            "estimated_credits": MC.estimate_credits(_EST_PAGES),
            "note": _NOTE_INTERACTIVE}


@mc_bp.route("/api/micro-course/<course_key>", methods=["GET"])
@require_auth
def detail(course_key):
    """课程详情+全部页（前端轮询进度即打这里；user_id 双隔离，评审 M-3）。"""
    kms = get_kms()
    uid = str(g.user_id)
    conn = kms.db_manager.get_connection()
    try:
        row = _course_row(conn, course_key, uid)
        if not row:
            return _ok({"success": False, "error": "未找到该微课"})
        scenes = []
        for s in conn.execute(
                "SELECT id, seq, scene_type, kp_id, title, status, content_json, error_note, updated_time "
                "FROM micro_scenes WHERE course_id = ? ORDER BY seq", (row[0],)).fetchall():
            content = None
            if s[5] == "done" and s[6]:
                try:
                    content = json.loads(s[6])
                except json.JSONDecodeError:
                    content = None
            scenes.append({"seq": s[1], "scene_type": s[2], "kp_id": s[3], "title": s[4],
                           "status": s[5], "content": content, "error_note": s[7], "updated_time": s[8]})
        # 七期：大纲层互动页判断透传前端（worthy 分支：自动生成 vs 按钮手动），
        # 单页价供同屏积分提示；旧课 outline 无这两字段时缺省 false/空串（前端天然走按钮分支）
        try:
            ol = json.loads(row[6] or "{}")
        except (json.JSONDecodeError, TypeError):
            ol = {}
        if not isinstance(ol, dict):
            ol = {}
        return _ok({"success": True, "course": {
            "course_key": row[1], "subject_name": row[2], "title": row[3],
            "source_ref": row[5], "status": row[7], "error_note": row[8]},
            "interactive_worthy": ol.get("interactive_worthy") is True,
            "interactive_note": str(ol.get("interactive_note") or ""),
            "scene_unit_cost": MC.estimate_scene_cost(),
            "scenes": scenes})
    finally:
        conn.close()


@mc_bp.route("/api/micro-course/list", methods=["GET"])
@require_auth
def listing():
    """我的微课列表（按最近更新倒序，附页统计 + 锚定知识点名供反向跳转）。"""
    kms = get_kms()
    uid = str(g.user_id)
    conn = kms.db_manager.get_connection()
    try:
        rows = conn.execute(
            "SELECT c.course_key, c.subject_name, c.title, c.status, c.updated_time, "
            "(SELECT COUNT(1) FROM micro_scenes s WHERE s.course_id = c.id AND s.status <> 'standby'), "
            "(SELECT COUNT(1) FROM micro_scenes s WHERE s.course_id = c.id AND s.status = 'done'), "
            "c.source_ref "
            "FROM micro_courses c WHERE c.user_id = ? "
            "ORDER BY c.updated_time DESC LIMIT 50", (uid,)).fetchall()
        # source_ref 在 Python 侧解锚（JSON 列不做 SQL cast，兼容多库）
        refs = []
        kp_ids = set()
        for r in rows:
            try:
                ref = json.loads(r[7] or "{}")
            except json.JSONDecodeError:
                ref = {}
            if not isinstance(ref, dict):  # 三期评审 Minor-4：非 dict 合法 JSON 兜底
                ref = {}
            refs.append(ref)
            if isinstance(ref.get("anchor_kp_id"), int):
                kp_ids.add(ref["anchor_kp_id"])
        names = {}
        if kp_ids:
            marks = ",".join("?" * len(kp_ids))
            for kr in conn.execute(
                    "SELECT id, point_name FROM knowledge_points WHERE id IN (" + marks + ")",
                    tuple(kp_ids)).fetchall():
                names[kr[0]] = kr[1]
        items = []
        for r, ref in zip(rows, refs):
            kid = ref.get("anchor_kp_id")
            items.append({"course_key": r[0], "subject_name": r[1], "title": r[2],
                          "status": r[3], "updated_time": r[4], "pages": r[5], "pages_done": r[6],
                          "anchor_kp_id": kid, "kp_name": names.get(kid) if isinstance(kid, int) else None})
        return _ok({"success": True, "items": items})
    finally:
        conn.close()


@mc_bp.route("/api/micro-course/history", methods=["GET"])
@require_auth
def history():
    """某知识点的微课历史（入口管理：知识点页关联展示 + 再生成确认闸）。
    参数 kp_id 或 error_ids（逗号分隔整数）——与 create 同锚定口径（_resolve_anchor_kp）；
    六期：error_id（单题）时只返回该错题的讲解课（error_ids 口径隔离，不与知识点课串）。"""
    uid = str(g.user_id)
    err_one = request.args.get("error_id", type=int)
    if err_one:
        kms = get_kms()
        conn = kms.db_manager.get_connection()
        try:
            courses = []
            for r in conn.execute(
                    "SELECT c.course_key, c.title, c.status, c.updated_time, "
                    "(SELECT COUNT(1) FROM micro_scenes s WHERE s.course_id = c.id AND s.status <> 'standby'), "
                    "(SELECT COUNT(1) FROM micro_scenes s WHERE s.course_id = c.id AND s.status = 'done'), "
                    "c.source_ref "
                    "FROM micro_courses c WHERE c.user_id = ? "
                    "ORDER BY c.updated_time DESC LIMIT 500", (uid,)).fetchall():
                ref = _parse_ref(r[6])
                if not ref.get("error_explain") or err_one not in _int_ids(ref.get("error_ids")):
                    continue
                courses.append({"course_key": r[0], "title": r[1], "status": r[2],
                                "updated_time": r[3], "pages": r[4], "pages_done": r[5]})
            return _ok({"success": True, "courses": courses})
        finally:
            conn.close()
    kp_id = request.args.get("kp_id")
    if kp_id is not None:
        try:
            kp_id = int(kp_id)
        except (TypeError, ValueError):
            return _ok({"success": False, "error": "参数格式不正确"})
    try:
        err_ids = [int(x) for x in (request.args.get("error_ids") or "").split(",") if x.strip()]
    except ValueError:
        return _ok({"success": False, "error": "参数格式不正确"})
    err_ids = err_ids[:60]
    if not kp_id and not err_ids:
        return _ok({"success": False, "error": "缺少知识点锚定参数"})
    kms = get_kms()
    conn = kms.db_manager.get_connection()
    try:
        kp_row = _resolve_anchor_kp(conn, uid, kp_id or None, err_ids)
        if not kp_row:
            return _ok({"success": False, "error": "无法定位该知识点"})
        courses = []
        for r in conn.execute(
                "SELECT c.course_key, c.title, c.status, c.updated_time, "
                "(SELECT COUNT(1) FROM micro_scenes s WHERE s.course_id = c.id AND s.status <> 'standby'), "
                "(SELECT COUNT(1) FROM micro_scenes s WHERE s.course_id = c.id AND s.status = 'done'), "
                "c.source_ref "
                "FROM micro_courses c WHERE c.user_id = ? "
                "ORDER BY c.updated_time DESC LIMIT 500", (uid,)).fetchall():  # 三期评审 Minor-3：放宽截断上限，历史计数更接近全量
            try:
                ref = json.loads(r[6] or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(ref, dict):  # 三期评审 Minor-4：非 dict 合法 JSON 兜底
                continue
            if ref.get("anchor_kp_id") != kp_row[0]:
                continue
            if ref.get("error_explain"):  # 六期：错题讲解课按 error_id 口径单轨隔离，不混入知识点历史
                continue
            courses.append({"course_key": r[0], "title": r[1], "status": r[2],
                            "updated_time": r[3], "pages": r[4], "pages_done": r[5]})
        return _ok({"success": True, "anchor_kp": {"id": kp_row[0], "name": kp_row[1]},
                    "courses": courses})
    finally:
        conn.close()


@mc_bp.route("/api/micro-course/<course_key>/regenerate-scene", methods=["POST"])
@require_auth
def regenerate_scene(course_key):
    """单页重生成（同脑图"重新生成"语义：仅用户主动触发）。body: {seq}。
    七期评审 M-2/G1b 拆内核：路由只做 seq 解析，主体在 regen_scene_service。"""
    body = request.get_json(silent=True) or {}
    try:
        seq = int(body.get("seq"))
    except (TypeError, ValueError):
        return _ok({"success": False, "error": "seq 必须为整数"})
    return _ok(regen_scene_service(str(g.user_id), course_key, seq))


def regen_scene_service(uid: str, course_key: str, seq: int) -> dict:
    """单页重生成内核（G1b 公共函数注册制，方案审核 Q3/M2：抽自路由，
    前端 regenerate-scene 路由与黑板 AI 起课自动预备共用同一内核）。
    返回纯 dict（success/error），不含 _ok 双层包裹。
    纪律：_collect_*/_pack 依赖本人连接，只能在请求线程调用（后台线程不可）；
    评审1轮 n-3：uid 参数必须等于 g.user_id——_collect_point_notes_text 等
    内部按 g 过滤笔记归属，传他人 uid 会采到 g 名下的料（调用方须自证一致）。
    双重乐观锁防连点双跑（七期评审 M-2 只读前置、页锁+课锁）。"""
    kms = get_kms()
    uid = str(uid)
    conn = kms.db_manager.get_connection()
    try:
        row = _course_row(conn, course_key, uid)
        if not row:
            return {"success": False, "error": "未找到该微课"}
        if row[7] in _BUSY_COURSE_STATUS:
            return {"success": False, "error": "该微课正在生成中，请完成后再操作"}
        scene = conn.execute(
            "SELECT id, status, kp_id, scene_type, title FROM micro_scenes "
            "WHERE course_id = ? AND seq = ?", (row[0], seq)).fetchone()
        if not scene:
            return {"success": False, "error": "未找到该页"}
        sref = _parse_ref(row[5])
        kp_row = None
        if scene[2]:
            kp_row = conn.execute(
                "SELECT id, point_name, core_description, subject_name, mastery_score "
                "FROM knowledge_points WHERE id = ? AND user_id = ?", (scene[2], uid)).fetchone()
            if not kp_row:
                return {"success": False, "error": "本页归属知识点已删除，无法重生成"}
        elif sref.get("error_explain"):
            # 六期补丁：无知识点错题讲解课页行 kp_id=NULL，合成锚行继续重生成（学科用课行落库值）
            kp_row = (None, "", "", row[2] or "未分学科", None)
        elif sref.get("topic"):
            # 八期实弹揭 bug（2026-11-18）：黑板备课 prep 轨页行 kp_id 恒 NULL（建课时
            # 本就以主题合成锚行，无知识点归属），旧逻辑误落「知识点已删除」拒结，
            # 「翻开才生成」对整类 prep 课失效；此处与建课轨同法按主题合成锚行
            kp_row = (None, str(sref.get("topic") or "")[:80], "", row[2] or "未分学科", None)
        else:
            return {"success": False, "error": "本页归属知识点已删除，无法重生成"}
        # 七期评审 M-2：易失败的只读准备（坏 JSON 大纲解析、素材采集、无锚丢料拒结）
        # 全部前置到双重乐观锁之前——锁一旦提交后只剩派发线程，杜绝
        # 课程卡 regenerating/页卡 generating 且无人收尾的死态（影响面：每门课的按需生成）
        try:
            outline = json.loads(row[6]) if row[6] else {}
        except (json.JSONDecodeError, TypeError):  # 坏大纲 JSON 兜底单页重生成（与 detail 同容错口径）
            outline = {}
        # 大纲 sections 与页行同序插入，直接按 seq 取（评审：旧版按 title 匹配脆弱）
        sections = outline.get("sections") or []
        if 1 <= seq <= len(sections):
            section = sections[seq - 1]
        else:
            section = {"title": scene[4] or f"第 {seq} 页",
                       "scene_type": scene[3], "intent": "重新生成本页"}
        brief = MC.outline_brief(sections) if sections else ""
        # 材料在请求线程内采集（_collect_* 依赖 g.user_id）；六期：错题讲解课的单页重生成
        # 必须带回该题专属素材（否则错因诊断页会退化成泛讲知识点），普通课维持知识点口径
        notes_text = _collect_point_notes_text(kms, kp_row[0]) if kp_row[0] else None
        eids = _int_ids(sref.get("error_ids")) if sref.get("error_explain") else []
        errors_text = None
        if eids:
            pk = _error_explain_pack(kms, uid, eids[0])
            errors_text = (pk or {}).get("text")
            if not errors_text and not kp_row[0]:
                # 无锚课丢了专属素材就无事实来源，宁拒不空转（防烧积分生成跑题页）
                return {"success": False, "error": "该错题行已删除，无法重生成讲解页"}
        if not errors_text and kp_row[0]:
            errors_text = _collect_point_errors_text(kms, kp_row[0])
        # 双重乐观锁防连点双跑：页仅 done/failed/standby 可发起（七期：standby 互动页
        # 由此按需点亮，复用整套素材采集/双重锁/生成链路）；课程状态仍为刚读到的值才准改
        cur = conn.execute("UPDATE micro_scenes SET status='generating', error_note=NULL "
                           "WHERE id = ? AND status IN ('done', 'failed', 'standby')", (scene[0],))
        if cur.rowcount == 0:
            conn.commit()
            return {"success": False, "error": "该页正在生成中，请稍后再试"}
        if not _set_course_status(conn, course_key, uid, "regenerating", expect=row[7]):
            conn.execute("UPDATE micro_scenes SET status=? WHERE id = ?", (scene[1], scene[0]))
            conn.commit()
            return {"success": False, "error": "课程状态已变化，请刷新后重试"}
        cid, scene_row_id = row[0], scene[0]
    finally:
        conn.close()
    threading.Thread(target=_regen_scene_wrap,
                     args=(uid, course_key, cid, scene_row_id, section, tuple(kp_row),
                           notes_text, errors_text, brief, row[3] or ""),
                     daemon=True).start()
    return {"success": True, "course_key": course_key, "seq": seq}


def find_course_key_for_anchor(uid: str, kind: str, target_id):
    """G1b 映射地基（方案审核 Q3：course_lessons↔micro_courses 无现成映射，
    指派锚只能按锚点反查微课）：按指派锚定找本人最新一门非忙态微课的
    course_key；kp 课按 anchor_kp_id、错题课按 error_explain+error_ids（与
    courses 端点同口径双轨隔离）；text/lesson 无对应行 → None 不派。
    评审1轮 m-2：SQL 只过 kp/error 源轨——principle（原理图/舞台归档）与
    live 归档行数量大且永远匹配不上，不得让它们挤出 LIMIT 窗口。
    deprecated（G2 2026-11-19）：唯一生产调用方 _prereg_lab 已退役（实验并入
    课级统一资产规划），本函数仅剩测试引用，下版随 prereg 一并删。"""
    if kind not in ("kp", "error"):
        return None
    kms = get_kms()
    conn = kms.db_manager.get_connection()
    try:
        for r in conn.execute(
                # updated_time 秒级精度同秒不定，id（BIGSERIAL 插入序）做稳定次级键
                "SELECT course_key, status, source_ref FROM micro_courses "
                "WHERE user_id = ? AND source_type IN ('kp', 'error') "
                "ORDER BY updated_time DESC, id DESC LIMIT 200",
                (str(uid),)).fetchall():
            if r[1] in _BUSY_COURSE_STATUS or r[1] in ("failed",):
                continue
            ref = _parse_ref(r[2])
            if kind == "kp":
                if ref.get("error_explain"):
                    continue
                if ref.get("anchor_kp_id") == int(target_id):
                    return r[0]
            else:  # error：只命中错题讲解课轨（与六期隔离口径一致）
                if ref.get("error_explain") and int(target_id) in _int_ids(ref.get("error_ids")):
                    return r[0]
    finally:
        conn.close()
    return None


def prereg_interactive_for_course(uid: str, course_key: str) -> dict:
    """G1b 实验预生成入口（2026-11-18 用户裁定：AI 起课即后台自动准备交互实验）：
    找本课 standby 的 interactive 页，逐个走 regen_scene_service 同一内核派发。
    仅 standby 才派（方案审核 Q4：generating/done 直接跳过，避开忙态闸与并发
    双触发）；无 standby 页零成本返回；只能在请求线程调（内核纪律同上）。
    注：一页派发后课态转 regenerating，若同课多张实验页，后续页会被忙态闸
    拒（现大纲每课至多一张互动页，属正常护栏；被拒页留待翻开链自然点亮）。
    deprecated（G2 2026-11-19 用户裁定）：起课实验改由课级统一资产链
    （services/lesson_assets）针对课文重新规划设计，本预派钩子生产调用链
    已退役，仅剩测试引用，下版删（微课内 interactive 页本身属课程内容
    结构，照常由翻开/重生成链服务，不受影响）。"""
    kms = get_kms()
    conn = kms.db_manager.get_connection()
    try:
        row = _course_row(conn, course_key, str(uid))
        if not row:
            return {"dispatched": 0, "reason": "no_course"}
        if row[7] in _BUSY_COURSE_STATUS:
            return {"dispatched": 0, "reason": "busy"}
        seqs = [s[0] for s in conn.execute(
            "SELECT seq FROM micro_scenes WHERE course_id = ? "
            "AND scene_type = 'interactive' AND status = 'standby' ORDER BY seq",
            (row[0],)).fetchall()]
    finally:
        conn.close()
    if not seqs:
        return {"dispatched": 0, "reason": "no_standby"}
    n = 0
    errs = []
    for sq in seqs:
        r = regen_scene_service(str(uid), course_key, sq)
        if r.get("success"):
            n += 1
        else:
            errs.append(str(r.get("error") or "")[:60])
    log.log("micro_course", "lab_prereg", "info",
            {"uid": str(uid), "course_key": course_key, "dispatched": n,
             "refused": errs})
    return {"dispatched": n, "reason": "" if n else "refused", "refused": errs}


def _regen_scene_wrap(uid, course_key, cid, scene_row_id, section, kp_row,
                      notes_text, errors_text, brief, course_title=""):
    """单页重生成线程：复用 _gen_one_scene，收尾把课程状态从 regenerating 归位。
    课程标题随 prompt 下传，与整课生成同口径（评审 R1-10）。"""
    kms = get_kms()
    conn_factory = kms.db_manager.get_connection
    try:
        _gen_one_scene(uid, cid, kp_row[3], course_title, section, scene_row_id, kp_row,
                       notes_text, errors_text, conn_factory, brief)
    except Exception as e:  # noqa: BLE001
        log.log_error("micro_course", "regen", f"uid={uid} err={e}")
    finally:
        conn = conn_factory()
        try:
            row = _course_row(conn, course_key, uid)
            if row and row[7] == "regenerating":
                # 与整课生成同纪律：状态收敛与残页清扫成对执行（评审 R3），
                # 否则 _gen_one_scene 取池失败/终态写库抛错窗口留下的 generating 残页
                # 既过不了重生成乐观锁，也不满足重启清扫条件，UI 恒显"本页生成中…"
                _sweep_non_terminal_pages(conn, cid, "重生成被中断，可单独重生成该页")
                _recalc_course_status(conn, cid, uid)
        finally:
            conn.close()


@mc_bp.route("/api/micro-course/<course_key>/delete", methods=["POST"])
@require_auth
def delete(course_key):
    """删除微课（整课物理删除，含页；生成中禁止删除——用户裁定 MVP 无恢复站）。"""
    kms = get_kms()
    uid = str(g.user_id)
    conn = kms.db_manager.get_connection()
    try:
        row = _course_row(conn, course_key, uid)
        if not row:
            return _ok({"success": False, "error": "未找到该微课"})
        if row[7] in _BUSY_COURSE_STATUS:
            return _ok({"success": False, "error": "生成中的微课不可删除"})
        conn.execute("DELETE FROM micro_scenes WHERE course_id = ?", (row[0],))
        conn.execute("DELETE FROM micro_courses WHERE id = ? AND user_id = ?", (row[0], uid))
        conn.commit()
        log.log("micro_course", "delete", "success", {"uid": uid, "course_key": course_key})
        return _ok({"success": True})
    finally:
        conn.close()

# ---------------------------------------------------------------- 启动恢复（评审 M-2）

def init_micro_course_recovery(conn_factory):
    """服务启动钩子：上次进程中断时非终态页（generating/pending 残页）置 failed、
    课程按页终态统一收敛（与 _recalc_course_status 同口径，评审 R1-1/R1-8）。
    与 import_service.recover_tasks_on_startup 同语义（幂等、静默失败不阻断启动）。"""
    try:
        conn = conn_factory()
        try:
            # 逐课成对收敛：先扫非终态残页（含 pending，评审 R1-1），再按页终态归位；
            # 0 页在飞课（大纲 LLM 未返回即重启）同样被 _recalc 收敛为 failed（评审 R2-1）
            rows = conn.execute("SELECT id, user_id FROM micro_courses "
                                "WHERE status IN ('generating', 'regenerating')").fetchall()
            for r in rows:
                _sweep_non_terminal_pages(conn, r[0], "生成被服务重启打断，可单独重生成该页")
                _recalc_course_status(conn, r[0], str(r[1]))
            if rows:
                log.log("micro_course", "startup_recovery", "success", {"courses": len(rows)})
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 表未建等启动期异常不拖垮服务
        log.log_error("micro_course", "startup_recovery", str(e))
