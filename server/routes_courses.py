# -*- coding: utf-8 -*-
"""目标导向学习（体系化课程）API 蓝图（2026-11-11）。

设计权威源：docs/superpowers/specs/2026-11-11-goal-driven-learning-design.md
- 五表：learning_goals / course_modules / course_lessons / course_tests / course_attempts；
- 响应统一 {success, data|error}（_ok/_err 现例），全部端点 @require_auth，
  所有 SQL 一律 user_id 双条件隔离；
- LLM 编排全部收敛在 services/course_service（_llm 单缝自动计费）；
  积分不足 → 402 + credits_insufficient（照 routes_notes 现例）；
  生成/校验失败 → 不落任何脏数据行（LLM 输出不可信原则）；
- 删除目标级联清五表关联行；practice_records / error_questions 是独立资产，不动（Spec §5）。
"""
from __future__ import annotations

import json

from flask import Blueprint, g, jsonify, request

from auth import require_auth
from config import load_config
import credits_service as cr
from logger_module import debug_logger as log
from routes_knowledge import get_kms, _ok, _err
from services import course_service as cs
from services import goal_gen_service as gs
from services import material_service as mats
from services import board_explainer as BE
from services import fsrs_service as F

courses_bp = Blueprint("courses", __name__)


def _conn():
    return get_kms().db_manager.get_connection()


def _open_lesson_assets(uid, lid):
    """AI 课程前置排产（2026-11-25 用户裁定：课文刚落库即同步起工，不等进课堂）：
    开 lesson:<lid> 资产链。素材取料与 lesson_assets.open_for_assign 的 lesson
    分支同源（lesson_teach_pack 唯一实现）；不复用 open_for_assign 本体——它
    成功/复用即 set_asset_key，会把正在上课的黑板资产键污染成这节还没进课堂的
    课文。必须在 content_md commit 之后调用（取料走独立连接读库）。daemon 线程
    串行生成，不阻塞本请求；plan_and_open 自带防抖（已有行 reused），进课 assign
    再调不会二次排产。任何失败只留痕，绝不影响课文接口本身。"""
    try:
        from services import lesson_assets as LA
        from services import lecture_board as LB
        pack = LB.lesson_teach_pack(str(uid), lid)
        if not pack:
            return
        LA.plan_and_open(str(uid), f"lesson:{lid}",
                         f"课文标题：{pack['title']}\n\n{pack['text']}",
                         pack.get("subject") or "通用", pack["title"])
    except Exception as e:  # noqa: BLE001 前置排产失败不炸课文链（进课时懒起工兜底）
        log.log_error("course", "asset_preactivate", e, {"lid": lid})


# ---------------------------------------------------------------- DB 私有函数（后续任务沿用）

def _goal_row(conn, goal_id, user_id):
    """按 id+user_id 双条件取目标行；不存在返回 None（越权同 404 语义）。

    study_hours/focus_mode 为 2026-11-17 资料×目标新列（老行为默认值 0/''，零回归）；
    study_minutes/course_kind 为 2026-11-24 新列：老行无分钟值时按 study_hours×60
    回退折算，对外统一只暴露 study_minutes（分钟，0=不限定）；
    coverage_gap（M3）解析为未覆盖清单 list（脏值降级空表，不炸读接口）。"""
    row = conn.execute(
        "SELECT id, subject_name, goal_text, status, study_minutes, study_hours, "
        "course_kind, focus_mode, created_time, "
        "coverage_gap FROM learning_goals WHERE id = ? AND user_id = ?",
        (goal_id, str(user_id))).fetchone()
    if not row:
        return None
    d = dict(zip(("id", "subject_name", "goal_text", "status", "study_minutes",
                  "study_hours", "course_kind", "focus_mode", "created_time",
                  "coverage_gap"), row))
    legacy_hours = int(d.pop("study_hours") or 0)
    d["study_minutes"] = int(d["study_minutes"] or 0) or legacy_hours * 60
    try:
        gap = json.loads(d["coverage_gap"] or "[]")
        d["coverage_gap"] = gap if isinstance(gap, list) else []
    except (TypeError, ValueError):
        d["coverage_gap"] = []
    return d


def _goal_materials(conn, goal_id):
    """目标关联资料（课程树「基于资料」徽章，§7.2）；LEFT JOIN 保留已删资料占位（§8）。"""
    rows = conn.execute(
        "SELECT gm.material_id, m.title, m.status FROM goal_materials gm "
        "LEFT JOIN materials m ON m.id = gm.material_id WHERE gm.goal_id = ? ORDER BY gm.material_id",
        (goal_id,)).fetchall()
    return [{"id": r[0], "title": r[1] or "资料已删除", "status": r[2] or "deleted"}
            for r in rows]


def _tree_rows(conn, goal_id, user_id):
    """课程树：模块（按 ord）→ 课文（按 ord）。跨用户 goal_id 查不到即空树。

    返回 (modules, progress)；progress = {done, total}（done 口径 status=='done'）。"""
    mods = []
    total = done = 0
    for mid, mord, mtitle, mdesc in conn.execute(
            "SELECT m.id, m.ord, m.title, m.description FROM course_modules m "
            "JOIN learning_goals g ON m.goal_id = g.id "
            "WHERE g.id = ? AND g.user_id = ? ORDER BY m.ord", (goal_id, str(user_id))).fetchall():
        lessons = []
        for (lid, lord, ltitle, ldesc, est, st, cmode, pscore, regen) in conn.execute(
                "SELECT id, ord, title, description, est_minutes, status, content_mode, "
                "pretest_score, regen_count FROM course_lessons WHERE module_id = ? ORDER BY ord",
                (mid,)).fetchall():
            lessons.append({"id": lid, "ord": lord, "title": ltitle, "description": ldesc,
                            "est_minutes": est, "status": st, "content_mode": cmode,
                            "pretest_score": pscore, "regen_count": regen})
            total += 1
            if st == "done":
                done += 1
        mods.append({"id": mid, "ord": mord, "title": mtitle, "description": mdesc,
                     "lessons": lessons})
    return mods, {"done": done, "total": total}


def subject_open_lesson_count(conn, user_id, subject_name) -> int:
    """该学科下未完成（status != 'done'）的课程课文数（学科删除防护用，Spec §9）。"""
    return conn.execute(
        "SELECT COUNT(1) FROM course_lessons l "
        "JOIN course_modules m ON l.module_id = m.id "
        "JOIN learning_goals g ON m.goal_id = g.id "
        "WHERE g.user_id = ? AND g.subject_name = ? AND l.status <> 'done'",
        (str(user_id), subject_name)).fetchone()[0]


# ---------------------------------------------------------------- 目标 API

@courses_bp.route("/api/course/goals", methods=["GET"])
@require_auth
def list_goals():
    rows = _conn().execute(
        "SELECT id, subject_name, goal_text, status, study_minutes, study_hours, "
        "course_kind, focus_mode, created_time "
        "FROM learning_goals WHERE user_id = ? ORDER BY id DESC", (str(g.user_id),)).fetchall()
    out = []
    for r in rows:
        d = dict(zip(("id", "subject_name", "goal_text", "status", "study_minutes",
                      "study_hours", "course_kind", "focus_mode", "created_time"), r))
        legacy_hours = int(d.pop("study_hours") or 0)
        d["study_minutes"] = int(d["study_minutes"] or 0) or legacy_hours * 60
        out.append(d)
    return _ok({"goals": out})


@courses_bp.route("/api/course/goals", methods=["POST"])
@require_auth
def create_goal():
    """创建学习目标并生成课程（2026-11-17 R10 裁定：带/不带资料统一异步）。

    入参一期超集：{subject_name(可 __personal__), goal_text, study_minutes, course_kind,
    focus_mode, material_ids, temp_uploads}（老 study_hours 小时入参兼容折算）；
    立即返回 {task_id}，前端轮询
    GET /api/course/goals/task/<id> 取真实阶段进度与结果（同 error_analyze 口径）。
    旧同步实现已收敛至 services.goal_gen_service（不留双轨）。"""
    body = request.get_json(silent=True) or {}
    try:
        p = gs.validate_params(str(g.user_id), body)
    except ValueError as e:
        return _err(str(e), 400)
    # 积分前置预检（§8，评审修R3；同微课 S-1 口径）：余额耗尽且无自备 Key → 受理即 402，
    # 不起白线程不转白资料（自备 Key 用户放行，计费链内部自有回落）
    pre = cr.precheck(str(g.user_id))
    if not pre["allowed"] and not cr.get_user_llm_config(g.user_id):
        return jsonify({"success": False, "error": "积分不足，无法生成课程",
                        "credits_insufficient": True, "credit_balance": pre["balance"]}), 402
    kms = get_kms()
    # 学科不存在则自动建档（目标归属学科是用户直觉操作，不设前置门槛；个人学习空间不建档）
    if p["subject"] != gs.PERSONAL and not kms.create_subject(p["subject"], user_id=g.user_id):
        conn = _conn()
        try:
            exists = conn.execute("SELECT 1 FROM user_subjects WHERE user_id=? AND subject_name=?",
                                  (str(g.user_id), p["subject"])).fetchone()
        finally:
            conn.close()
        if not exists:
            return _err("学科创建失败", 500)
    task_id = gs.start_generation(str(g.user_id), p)
    log.log("course", "goal_gen_accept", "success",
            {"uid": str(g.user_id), "task": task_id,
             "materials": len(p["material_ids"]) + len(p["temp_ids"]),
             "focus": p["focus_mode"], "minutes": p["study_minutes"],
             "kind": p["course_kind"]})
    return _ok({"task_id": task_id})


@courses_bp.route("/api/course/goals/task/<task_id>", methods=["GET"])
@require_auth
def goal_task(task_id):
    """生成任务进度：{task:{status,stage,pct,...}}；done 附 goal/modules/progress，
    error 附原因（含积分不足标记）；非发起者/过期视同不存在（绑 user 防越权读）。"""
    t = gs.get_task(task_id, g.user_id)
    if t is None:
        return _err("任务不存在或已过期", 404)
    return _ok({"task": t})


@courses_bp.route("/api/course/goals/<int:goal_id>", methods=["DELETE"])
@require_auth
def delete_goal(goal_id):
    conn = _conn()
    try:
        if not _goal_row(conn, goal_id, g.user_id):
            return _err("目标不存在", 404)
        # 级联五表：attempts/tests 按 lesson/module/goal 归属删，再 lessons→modules→goal；
        # practice_records / error_questions 为独立学习资产，随目标删除不动（Spec §5）
        conn.execute("DELETE FROM course_attempts WHERE goal_id = ? AND user_id = ?",
                     (goal_id, str(g.user_id)))
        conn.execute(
            "DELETE FROM course_tests WHERE lesson_id IN (SELECT l.id FROM course_lessons l "
            "JOIN course_modules m ON l.module_id = m.id WHERE m.goal_id = ?)", (goal_id,))
        conn.execute("DELETE FROM course_tests WHERE module_id IN "
                     "(SELECT id FROM course_modules WHERE goal_id = ?)", (goal_id,))
        conn.execute(
            "DELETE FROM course_lessons WHERE module_id IN "
            "(SELECT id FROM course_modules WHERE goal_id = ?)", (goal_id,))
        conn.execute("DELETE FROM course_modules WHERE goal_id = ?", (goal_id,))
        conn.execute("DELETE FROM goal_materials WHERE goal_id = ?", (goal_id,))
        conn.execute("DELETE FROM learning_goals WHERE id = ? AND user_id = ?",
                     (goal_id, str(g.user_id)))
        conn.commit()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        return _err(f"删除失败: {e}", 500)
    finally:
        conn.close()
    return _ok({"deleted": True})


@courses_bp.route("/api/course/goals/<int:goal_id>/tree", methods=["GET"])
@require_auth
def goal_tree(goal_id):
    conn = _conn()
    try:
        goal = _goal_row(conn, goal_id, g.user_id)
        if not goal:
            return _err("目标不存在", 404)
        mods, progress = _tree_rows(conn, goal_id, g.user_id)
        materials = _goal_materials(conn, goal_id)
    finally:
        conn.close()
    return _ok({"goal": goal, "modules": mods, "progress": progress, "materials": materials})


@courses_bp.route("/api/course/goals/<int:goal_id>/attempts", methods=["GET"])
@require_auth
def goal_attempts(goal_id):
    """成绩历史列表（Spec §5；详情用 detail_json，骨架阶段先取列表行）。"""
    conn = _conn()
    try:
        if not _goal_row(conn, goal_id, g.user_id):
            return _err("目标不存在", 404)
        rows = conn.execute(
            "SELECT id, test_id, kind, lesson_title, score, created_time, detail_json "
            "FROM course_attempts WHERE goal_id = ? AND user_id = ? ORDER BY id DESC LIMIT 200",
            (goal_id, str(g.user_id))).fetchall()
    finally:
        conn.close()
    keys = ("id", "test_id", "kind", "lesson_title", "score", "created_time", "detail_json")
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        dj = d.pop("detail_json")
        try:
            d["detail"] = json.loads(dj) if dj else None
        except (TypeError, ValueError):
            d["detail"] = None  # 明细损坏不阻断列表（历史行降级只展示得分）
        out.append(d)
    return _ok({"attempts": out})


# ---------------------------------------------------------------- 判分落库链（Task 6，R3/R7）

def _resolve_kp_id(conn, user_id, subject, kp_name):
    """题目标 kp_name → 既有知识点 id（精确名 → 相似度阈值内 → 自动建档）。

    返回 (kp_id, created)。相似匹配复用公共函数 similarity_matcher.rank_matches，
    阈值与设页/智能难度同口径（config.similarity_min_score，默认 0.35）；
    建档行 core_description 固定标注来源，mastery_score 初始 50（中性）。

    个人学习空间（__personal__）一律不建档不匹配直接返 None（R7：不提取不入库）。"""
    name = (kp_name or "").strip()
    if not name or subject == gs.PERSONAL:
        return None, False
    row = conn.execute(
        "SELECT id FROM knowledge_points WHERE user_id=? AND subject_name=? AND point_name=?",
        (str(user_id), subject, name)).fetchone()
    if row:
        return row[0], False
    rows = conn.execute(
        "SELECT id, point_name, core_description FROM knowledge_points "
        "WHERE user_id=? AND subject_name=?",
        (str(user_id), subject)).fetchall()
    if rows:
        kps = [{"id": r[0], "point_name": r[1], "core_description": r[2] or ""} for r in rows]
        cfg = load_config()
        from similarity_matcher import rank_matches  # 延迟导入（embedding 依赖，同 routes_bridge 现例）
        ranked = rank_matches(question=name, knowledge_points=kps, cfg=cfg,
                              top_k=1, min_score=float(cfg.get("similarity_min_score", 0.35)))
        if ranked:
            return ranked[0]["id"], False
    cur = conn.execute(
        "INSERT INTO knowledge_points (user_id, subject_name, point_name, core_description, mastery_score) "
        "VALUES (?,?,?,?,50)",
        (str(user_id), subject, name, f"目标导向学习自动建档：{name}"))
    return cur.lastrowid, True


def grade_pack(user_id, subject, pack, answers, kind=None, goal_id=None, test_id=None,
               lesson_title=""):
    """题包判分 + 全链路落库（与 practice-submit/error-set-submit 同口径，禁止另发明）：

    逐题：kp 解析（建档失败不阻断，kp_id=None 仍写流水）→ save_practice_record
    （答错自动入池、同题不堆行由该函数内部处理）→ 错题行 'error' FSRS；
    整批：kp 按组折叠一次 'kp' FSRS（min rating + 实测正确率封顶）；
    传 goal_id/test_id/kind 时追加 course_attempts 一行；判分后失效脑图/学习路径缓存。

    返回 {score, per_question:[{stem, options, user_answer, correct_answer_index,
    is_correct, kp_name, explanation}], mode}。answers 非法抛 ValueError（路由层 400）。

    答案协议（题包提示与我不会轮 2026-11-12）：0~3 = 选项下标；-1 = 「我不会」——
    视为放弃作答，按错题走同一链路（FSRS 最低档/入薄弱点/入错题本），不另发明豁免。
    per_question.user_answer 保持原值（-1 可 JSON 落库回读）。
    """
    if not isinstance(answers, list) or len(answers) != len(pack):
        raise ValueError("answers 数量与题包不匹配")
    for a in answers:
        if isinstance(a, bool) or not isinstance(a, int) or not (a == -1 or 0 <= a <= 3):
            raise ValueError(f"答案选项非法: {a!r}")
    kms = get_kms()
    now = F.utcnow()  # 同一批共用时钟，保证状态机链式推演一致
    conn = _conn()
    per_question = []
    kp_groups = {}  # kp_id -> {ratings, correct, total}（整组折叠一次复习）
    memo = {}       # kp_name -> kp_id（同题包同名只解析一次）
    try:
        for q, ans in zip(pack, answers):
            opts = q["options"]
            ok = ans == q["answer_index"]
            rating = F.rating_from_practice(ok)
            kp_name = q.get("kp_name") or ""
            if kp_name in memo:
                kp_id = memo[kp_name]
            else:
                try:
                    kp_id, _created = _resolve_kp_id(conn, user_id, subject, kp_name)
                    conn.commit()
                except Exception as e:  # noqa: BLE001 建档失败不阻断落库（Spec R3）
                    kp_id = None
                    conn.rollback()
                    log.log_error("course", "grade_kp_resolve", e, {"kp": kp_name})
                memo[kp_name] = kp_id
            rec_id = None
            try:
                # ans=-1（我不会）不可下标进 opts（Python 负下标静默取末选项），记人话文本
                rec_id = kms.practice_manager.save_practice_record(
                    subject, kp_id, q["stem"], opts[ans] if ans >= 0 else "我不会", ok, str(user_id),
                    opts[q["answer_index"]], q.get("explanation", ""),
                    question_type="single", options=list(opts), difficulty_score=None)
            except Exception as e:  # noqa: BLE001 单题流水失败不中断整批（同 bridge 现例）
                log.log_error("course", "grade_persist", e, {"stem": q["stem"][:60]})
            if not ok and rec_id:
                try:
                    eid = kms.practice_manager.get_error_id_for_record(rec_id, str(user_id))
                    if eid:
                        F.apply_review("error", eid, str(user_id), rating, now=now)
                except Exception as e:  # noqa: BLE001
                    log.log_error("course", "grade_error_fsrs", e, {"rec": rec_id})
            if kp_id is not None:
                grp = kp_groups.setdefault(kp_id, {"ratings": [], "correct": 0, "total": 0})
                grp["ratings"].append(rating)
                grp["total"] += 1
                grp["correct"] += 1 if ok else 0
            per_question.append({"stem": q["stem"], "options": opts, "user_answer": ans,
                                 "correct_answer_index": q["answer_index"], "is_correct": ok,
                                 "kp_name": kp_name, "explanation": q.get("explanation", "")})
        # ---- kp 分组折叠更新（不共享事务：单条失败不污染已提交流水，同 error-set-submit m-1）----
        for kp_id, grp in kp_groups.items():
            if not grp["ratings"]:
                continue
            acc = grp["correct"] / grp["total"]
            try:
                F.apply_review("kp", kp_id, str(user_id), min(grp["ratings"]), now=now,
                               mastery_cap=round(100 * acc))
            except Exception as e:  # noqa: BLE001
                log.log_error("course", "grade_kp_fsrs", e, {"kp": kp_id})
        correct_count = sum(1 for p in per_question if p["is_correct"])
        score = correct_count / len(pack) if pack else 0.0
        if kind is not None and goal_id is not None and test_id is not None:
            conn.execute(
                "INSERT INTO course_attempts (user_id, goal_id, test_id, kind, lesson_title, score, detail_json) "
                "VALUES (?,?,?,?,?,?,?)",
                (str(user_id), goal_id, test_id, kind, lesson_title or "", score,
                 json.dumps({"per_question": per_question}, ensure_ascii=False)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    # 掌握度已变化：失效该学科脑图/学习路径缓存（同 routes_bridge 现例，不阻断）
    for fn in (kms.clear_mindmap_cache, kms.clear_learning_path_cache):
        try:
            fn(subject, user_id=str(user_id))
        except Exception:  # noqa: BLE001
            pass
    return {"score": score, "per_question": per_question, "mode": cs.decide_mode(score)}


# ---------------------------------------------------------------- 课文闭环端点（Task 7）

_L_KEYS = ("id", "module_id", "ord", "title", "description", "est_minutes", "status",
           "content_md", "content_mode", "pretest_score", "regen_count", "done_time",
           "goal_id", "subject_name", "toc_refs")


def _lesson_ctx(conn, lid, user_id):
    """课文 + 归属链（module/goal）一次性取出；user_id 双条件隔离，越权返回 None。

    toc_refs（M3 路线 C）：课文配对的清单编号 JSON 数组；老课文/全塞路线恒 ''。"""
    row = conn.execute(
        "SELECT l.id, l.module_id, l.ord, l.title, l.description, l.est_minutes, l.status, "
        "l.content_md, l.content_mode, l.pretest_score, l.regen_count, l.done_time, "
        "m.goal_id, g.subject_name, l.toc_refs "
        "FROM course_lessons l JOIN course_modules m ON l.module_id = m.id "
        "JOIN learning_goals g ON m.goal_id = g.id WHERE l.id = ? AND g.user_id = ?",
        (lid, str(user_id))).fetchone()
    return dict(zip(_L_KEYS, row)) if row else None


def _parse_refs(raw) -> list:
    """toc_refs JSON 字符串 → 编号列表（脏值降级空表，不阻断生成链）。"""
    try:
        v = json.loads(raw or "[]")
        return [str(x) for x in v] if isinstance(v, list) else []
    except (TypeError, ValueError):
        return []


def _mat_block_for_refs(refs, user_id, budget=0) -> str:
    """路线 C 资料摘录块（§5.2）：按 "资料id:条目号" 编号挂对应原文段落。

    资料已删/清单缺失/编号非法的条目静默跳过（§8 降级不阻断）；无摘录返空串，
    生成链行为与一期完全一致。
    2026-11-17 exam 强制配对（R13/R16）：题目型资料必附独立答案区，识别不到
    就当无答案并明令不得自编。**核心口径：无 exam 答案区时函数输出与现状
    逐字节一致**。budget>0 为题包链（前测/模块考：答案区前置防尾部截断，总长
    ≤budget）；budget=0 为课文链（摘录在前、答案区尾挂，总量 ≤12000 与课文
    prompt 现帽一致，答案区最低保 1000 字、极端时摘录截尾让位）。"""
    parts, seen, seen_mid = [], set(), set()
    answer_secs, exam_seen = [], False
    for ref in refs or []:
        if ref in seen:
            continue
        seen.add(ref)
        try:
            mid_s, n_s = str(ref).split(":", 1)
            mid, n = int(mid_s), int(n_s)
        except ValueError:
            continue
        m = mats.get_material(mid, str(user_id), with_text=True)
        if not m or m["status"] != "ready":
            continue
        if mid not in seen_mid:
            seen_mid.add(mid)
            text = m.get("text_md") or ""
            if mats.is_exam_material(m["title"], text):
                exam_seen = True
                ans = mats.find_answer_block(text)
                if ans:
                    answer_secs.append((m["title"], ans))
        seg = mats.excerpt_for_ref(m, n)
        if seg:
            parts.append(f"【{m['title']}·条目{n}】{seg}")
    joined = "\n\n".join(parts)
    if budget > 0:                      # 题包链（Major-2：答案区前置，不挤爆题干 ≤2500）
        if answer_secs:
            ans_all = "\n\n".join(a for _, a in answer_secs)[:2500]
            head = ("\n\n【参考答案区（试卷自带答案；answer_index 必须与此区一致；"
                    "区内查不到答案的题以题干原文为准，不得自编；对卷面答案确有"
                    "异议处标注「此答案存议」，不改判）】\n" + ans_all + "\n\n")
            return head + joined[:max(budget - len(head), 0)]
        return joined[:budget]
    block = joined                      # 课文链（默认 budget=0）
    if answer_secs:
        ans_all = "\n\n".join(
            f"【资料「{t}」·参考答案区（讲解结论必须与此区一致；区内找不到某题"
            f"答案时以题干原文为准，不得为该题自编答案；对卷面答案确有异议，"
            f"标注「此答案存议」，不改判）】\n{a}" for t, a in answer_secs)
        room = 12000 - len(block) - 2   # 课文资料块总帽（与 _build_md_prompt mat[:12000] 同口径）
        if room < 1000:                 # 极端挤条目（Major-5 写死）：按条目边界截尾让位，
            keep, acc, cur = 12000 - 1000 - 2, [], 0   # 答案区保底 1000（评审 Minor-2：
            for p in parts:                          # 不切半截摘录，条目整条保留）
                add = len(p) + (2 if acc else 0)
                if cur + add > keep:
                    break
                acc.append(p)
                cur += add
            block = "\n\n".join(acc)
            room = 1000
        block += "\n\n" + ans_all[:room]
    elif exam_seen:                     # R13：识别不到就当无答案，禁令写死防自编
        block += ("\n\n【说明：本试卷资料未识别到参考答案区，讲解与命题以题目原文"
                  "为准，不得自编标准答案】")
    return block


def _module_ctx(conn, mid, user_id):
    row = conn.execute(
        "SELECT m.id, m.goal_id, m.ord, m.title, m.description, g.subject_name "
        "FROM course_modules m JOIN learning_goals g ON m.goal_id = g.id "
        "WHERE m.id = ? AND g.user_id = ?", (mid, str(user_id))).fetchone()
    return dict(zip(("id", "goal_id", "ord", "title", "description", "subject_name"), row)) \
        if row else None


def _pub_questions(pack):
    """对外题包：剩 answer_index/explanation（答案与解析只在判分后回传）；
    hint 透传（题包提示轮：只帮读懂题目不含答案，旧题包无键降空串前端静默不渲染）。"""
    return [{"stem": q["stem"], "options": q["options"], "kp_name": q["kp_name"],
             "hint": q.get("hint") or ""} for q in pack]


def _modexam_weak_points(conn, goal_id, user_id, limit=10):
    """模块考薄弱点（2026-11-12 用户裁定：模块考结果驱动后续课文生成）。

    同目标下每个题包只取最近一次模块考 attempt，收集答错的知识点名（去重、
    最近一次作答优先，上限 limit）；明细损坏的行降级跳过，不阻断生成。"""
    rows = conn.execute(
        "SELECT a.detail_json FROM course_attempts a "
        "WHERE a.goal_id = ? AND a.kind = 'moduleexam' AND a.user_id = ? "
        "  AND a.id = (SELECT MAX(b.id) FROM course_attempts b "
        "             WHERE b.goal_id = a.goal_id AND b.kind = 'moduleexam' "
        "               AND b.user_id = a.user_id AND b.test_id = a.test_id) "
        "ORDER BY a.id DESC", (goal_id, str(user_id))).fetchall()
    seen, out = set(), []
    for dj in [r[0] for r in rows]:
        # 评审M-1：遍历也纳入保护，合法 JSON 但结构异常的行同样降级跳过
        try:
            for p in json.loads(dj)["per_question"]:
                kp = (p.get("kp_name") or "").strip()
                if kp and not p.get("is_correct") and kp not in seen:
                    seen.add(kp)
                    out.append(kp)
                    if len(out) >= limit:
                        return out
        except Exception:  # noqa: BLE001 单行明细损坏不影响其余薄弱点收集
            continue
    return out


def _merged_weak(conn, goal_id, user_id, pretest_wrong):
    """前测错题 + 模块考薄弱点合并去重（前测在前），供课文生成 prompt 素材。"""
    seen, out = set(), []
    for kp in [str(x or "").strip() for x in (pretest_wrong or [])] \
            + _modexam_weak_points(conn, goal_id, user_id):
        if kp and kp not in seen:
            seen.add(kp)
            out.append(kp)
    return out


def _get_or_make_pack(conn, kind, lesson_id, module_id, source_text, n, title, subject):
    """题包幂等取用：已有直接复用（不重烧积分），没有才生成并入库。返回 (test_id, pack)。"""
    col = "lesson_id" if lesson_id is not None else "module_id"
    ref = lesson_id if lesson_id is not None else module_id
    row = conn.execute(
        f"SELECT id, questions_json FROM course_tests WHERE {col} = ? AND kind = ? "  # noqa: B950 列名白名单内
        "ORDER BY id DESC LIMIT 1", (ref, kind)).fetchone()
    if row:
        return row[0], json.loads(row[1])
    pack = cs.generate_test_pack(kind, source_text, n, title=title, subject=subject)
    cur = conn.execute(
        "INSERT INTO course_tests (kind, lesson_id, module_id, questions_json) VALUES (?,?,?,?)",
        (kind, lesson_id, module_id, json.dumps(pack, ensure_ascii=False)))
    conn.commit()
    return cur.lastrowid, pack


def _pretest_source(ctx, user_id) -> str:
    """前测出题素材：标题+概要，路线 C 课文另挂 toc_refs 摘录（M3，§5.2 题包挂资料；
    exam 时答案区前置+预算内化，R16）。"""
    base = f"{ctx['title']}\n{ctx['description']}"
    block = _mat_block_for_refs(_parse_refs(ctx.get("toc_refs")), user_id, budget=6000)
    return base + (f"\n\n资料摘录：\n{block}" if block else "")


def _lesson_out(ctx):
    return {k: ctx[k] for k in ("id", "title", "description", "est_minutes", "status",
                                "content_md", "content_mode", "pretest_score", "regen_count",
                                "goal_id", "module_id", "subject_name")}


def _gen_guard(fn):
    """LLM 生成调用统一异常口径：402 积分 / 502 生成失败（与 create_goal 同式）。

    末路兼作兜底：provider 外呼失败常抛裸 Exception（如 DeepSeek HTTP 530），不在
    CourseError 继承链上；不兜则 Flask 回 HTML 500 错误页，前端 r.json() 炸
    「Unexpected token '<'」——任意非受控异常一律 JSON 502 带真实原因。"""
    try:
        return fn(), None
    except cr.InsufficientCreditsError as e:
        return None, (jsonify({"success": False, "error": str(e), "credits_insufficient": True,
                               "credit_balance": e.balance}), 402)
    except cs.CourseError as e:
        log.log_error("course", "gen_fail", e)
        return None, _err(f"生成失败: {e}", 502)
    except Exception as e:  # noqa: BLE001
        log.log_error("course", "gen_fail", e)
        return None, _err(f"生成失败: {e}", 502)


@courses_bp.route("/api/course/lessons/<int:lid>", methods=["GET"])
@require_auth
def lesson_detail(lid):
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
    finally:
        conn.close()
    if not ctx:
        return _err("课文不存在", 404)
    return _ok({"lesson": _lesson_out(ctx)})


@courses_bp.route("/api/course/lessons/<int:lid>/pretest", methods=["GET"])
@require_auth
def lesson_pretest_get(lid):
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        _, pack = _get_or_make_pack(conn, "pretest", lid, None,
                                    _pretest_source(ctx, g.user_id), 4,
                                    ctx["title"], ctx["subject_name"])
        tid = conn.execute("SELECT id FROM course_tests WHERE lesson_id=? AND kind='pretest' "
                           "ORDER BY id DESC LIMIT 1", (lid,)).fetchone()[0]
    except cr.InsufficientCreditsError as e:
        return jsonify({"success": False, "error": str(e), "credits_insufficient": True,
                        "credit_balance": e.balance}), 402
    except cs.CourseError as e:
        log.log_error("course", "pretest_pack", e, {"lid": lid})
        return _err(f"前测出题失败: {e}", 502)
    finally:
        conn.close()
    return _ok({"test_id": tid, "kind": "pretest", "questions": _pub_questions(pack),
                **cr.billing_for_response()})


@courses_bp.route("/api/course/lessons/<int:lid>/pretest", methods=["POST"])
@require_auth
def lesson_pretest_submit(lid):
    body = request.get_json(silent=True) or {}
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        subject = ctx["subject_name"]
        if body.get("reset"):
            # Spec §9 重新前测：删旧题包重新生成（attempt 历史保留）；旧课文保留，可再重生成
            conn.execute("DELETE FROM course_tests WHERE lesson_id = ? AND kind = 'pretest'", (lid,))
            conn.commit()
            tid, pack = _get_or_make_pack(conn, "pretest", lid, None,
                                          _pretest_source(ctx, g.user_id), 4,
                                          ctx["title"], subject)
            return _ok({"test_id": tid, "kind": "pretest", "questions": _pub_questions(pack),
                        "credits_note": "重新前测已再次消耗积分；交卷后成绩重定详略，旧课文保留",
                        **cr.billing_for_response()})
        row = conn.execute("SELECT id, questions_json FROM course_tests "
                           "WHERE lesson_id = ? AND kind = 'pretest' ORDER BY id DESC LIMIT 1",
                           (lid,)).fetchone()
        if not row:
            return _err("请先获取前测题目", 409)
        tid, pack = row[0], json.loads(row[1])
        try:
            res = grade_pack(g.user_id, subject, pack, body.get("answers") or [],
                             kind="pretest", goal_id=ctx["goal_id"], test_id=tid,
                             lesson_title=ctx["title"])
        except ValueError as e:
            return _err(str(e), 400)
        conn.execute("UPDATE course_lessons SET pretest_score = ? WHERE id = ?",
                     (res["score"], lid))
        # 状态机软前进：仅首次（new）推 pretested；已越过则不回退（重新前测场景）
        if ctx["status"] == "new":
            cs.advance_lesson(conn, lid, g.user_id, "pretested")
        ctx2 = _lesson_ctx(conn, lid, g.user_id)
        new_md = False
        if not ctx2["content_md"]:
            # 测完即出内容（一次请求，Spec §5）；已有课文不重生成不重烧积分
            # 2026-11-12 裁定：同目标模块考错题也作为薄弱点喂给生成
            wrong = _merged_weak(conn, ctx["goal_id"], g.user_id,
                                 [p["kp_name"] for p in res["per_question"] if not p["is_correct"]])
            md, err = _gen_guard(lambda: cs.generate_lesson_md(
                subject, ctx["title"], ctx["description"], res["mode"], wrong,
                material_block=_mat_block_for_refs(_parse_refs(ctx.get("toc_refs")), g.user_id)))
            if err:
                # 判分链（attempts/practice/FSRS）已由 grade_pack 自行提交，无法回滚：
                # 成绩与 pretested 状态照常落库，重试时走 POST /generate 补生成，
                # 避免重交前测造成重复判分与 FSRS 二次叠加（评审 Major-1）
                conn.commit()
                resp, code = err
                j = dict(resp.get_json() or {})
                j["success"] = False
                j["error"] = ("前测已判分并记录；课文生成失败：" + str(j.get("error") or "")
                              + "。请重新进入课文重试生成")
                return jsonify(j), code
            conn.execute("UPDATE course_lessons SET content_md = ?, content_mode = ? WHERE id = ?",
                         (md, res["mode"], lid))
            if ctx2["status"] in ("new", "pretested"):
                cs.advance_lesson(conn, lid, g.user_id, "content_ready")
            new_md = True
        conn.commit()
        if new_md:
            _open_lesson_assets(g.user_id, lid)   # 课文落库即排产 AI 课程（2026-11-25 裁定）
        out = _lesson_out(_lesson_ctx(conn, lid, g.user_id))
    except cr.InsufficientCreditsError as e:
        # reset 分支重新出题走 LLM：积分不足同样 402（其余路径不烧积分）
        return jsonify({"success": False, "error": str(e), "credits_insufficient": True,
                        "credit_balance": e.balance}), 402
    except cs.CourseError as e:
        log.log_error("course", "pretest_submit", e, {"lid": lid})
        return _err(f"前测处理失败: {e}", 502)
    finally:
        conn.close()
    log.log_success("course", "pretest_submit", {"lid": lid, "score": res["score"]})
    return _ok({"score": res["score"], "per_question": res["per_question"], "mode": res["mode"],
                "lesson": out, **cr.billing_for_response()})


@courses_bp.route("/api/course/lessons/<int:lid>/regenerate", methods=["POST"])
@require_auth
def lesson_regenerate(lid):
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        if not ctx["content_md"]:
            return _err("课文尚未生成，请先完成前测", 400)
        if ctx["regen_count"] >= 3:
            return _err("重生成次数已达上限（3 次）", 400)
        mode = ctx["content_mode"] or cs.decide_mode(ctx["pretest_score"] or 0.0)
        # 错题概念取最近一次前测 attempt（按题包归属到本课文）
        wrong = []
        arow = conn.execute(
            "SELECT a.detail_json FROM course_attempts a JOIN course_tests t ON a.test_id = t.id "
            "WHERE t.lesson_id = ? AND a.kind = 'pretest' AND a.user_id = ? ORDER BY a.id DESC LIMIT 1",
            (lid, str(g.user_id))).fetchone()
        if arow:
            wrong = [p["kp_name"] for p in json.loads(arow[0])["per_question"] if not p["is_correct"]]
        wrong = _merged_weak(conn, ctx["goal_id"], g.user_id, wrong)  # 模块考薄弱点一并喂给生成
        md, err = _gen_guard(lambda: cs.generate_lesson_md(
            ctx["subject_name"], ctx["title"], ctx["description"], mode, wrong,
            material_block=_mat_block_for_refs(_parse_refs(ctx.get("toc_refs")), g.user_id)))
        if err:
            return err
        conn.execute("UPDATE course_lessons SET content_md = ?, regen_count = regen_count + 1 "
                     "WHERE id = ?", (md, lid))
        conn.commit()
        _open_lesson_assets(g.user_id, lid)   # 重生成新课文同样即排产（旧产物 plan_and_open 防抖 reused，交付说明已告知边界）
        out = _lesson_out(_lesson_ctx(conn, lid, g.user_id))
    finally:
        conn.close()
    log.log_success("course", "lesson_regen", {"lid": lid, "regen": out["regen_count"]})
    return _ok({"lesson": out, **cr.billing_for_response()})


@courses_bp.route("/api/course/lessons/<int:lid>/generate", methods=["POST"])
@require_auth
def lesson_generate_retry(lid):
    """前测已判分但课文生成失败后的补生成：不重复判分、不计重生成上限（评审 Major-1）。"""
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        if ctx["content_md"]:
            return _err("课文已在，如需更换版本请使用重生成", 400)
        if ctx["status"] != "pretested":
            return _err("无可补生成：请先完成前测", 409)
        mode = cs.decide_mode(ctx["pretest_score"] or 0.0)
        wrong = []
        arow = conn.execute(
            "SELECT a.detail_json FROM course_attempts a JOIN course_tests t ON a.test_id = t.id "
            "WHERE t.lesson_id = ? AND a.kind = 'pretest' AND a.user_id = ? ORDER BY a.id DESC LIMIT 1",
            (lid, str(g.user_id))).fetchone()
        if arow:
            try:
                wrong = [p["kp_name"] for p in json.loads(arow[0])["per_question"] if not p["is_correct"]]
            except Exception:  # noqa: BLE001 明细损坏降级为无薄弱点，不阻断补生成
                wrong = []
        wrong = _merged_weak(conn, ctx["goal_id"], g.user_id, wrong)  # 模块考薄弱点一并喂给生成
        md, err = _gen_guard(lambda: cs.generate_lesson_md(
            ctx["subject_name"], ctx["title"], ctx["description"], mode, wrong,
            material_block=_mat_block_for_refs(_parse_refs(ctx.get("toc_refs")), g.user_id)))
        if err:
            return err
        conn.execute("UPDATE course_lessons SET content_md = ?, content_mode = ? WHERE id = ?",
                     (md, mode, lid))
        cs.advance_lesson(conn, lid, g.user_id, "content_ready")
        conn.commit()
        _open_lesson_assets(g.user_id, lid)   # 补生成落库同样即排产 AI 课程
        out = _lesson_out(_lesson_ctx(conn, lid, g.user_id))
    finally:
        conn.close()
    log.log_success("course", "lesson_generate_retry", {"lid": lid, "mode": mode})
    return _ok({"lesson": out, **cr.billing_for_response()})


# ---------------------------------------------------------------- 课文图文结合（G2 退役 2026-11-19）
# 旧「课文页手动生成原理图/实验」两展示位链已退役：课级产物统一收敛到 lesson_assets
# （起课全量自动生成 + 黑板投屏消费同一份），前端改读 /api/lesson/assets/detail。
# 下方两个 HTTP 入口关闭（保留路由返回 410 诚实告知，防旧缓存页 500）；
# BE.start_for_lesson 服务函数保留标注 deprecated，下版随旧链一并删除。

@courses_bp.route("/api/course/lessons/<int:lid>/visual", methods=["GET"])
@require_auth
def lesson_visual(lid):
    """[deprecated · G2 已退役] 旧课级产物状态读接口；入口关闭，改走 /api/lesson/assets/detail。"""
    return _err("该入口已退役：请使用课级资产清单接口 /api/lesson/assets", 410)


@courses_bp.route("/api/course/lessons/<int:lid>/visual/<kind>", methods=["POST"])
@require_auth
def lesson_visual_gen(lid, kind):
    """[deprecated · G2 已退役] 旧手动开工入口关闭：课级资产改由起课统一自动生成，
    单张重做走 /api/lesson/assets/refresh。"""
    return jsonify({"success": False,
                    "error": "手动生成已退役：本课资产起课时自动生成，如需重做请在卡片上点「重做这张」"}), 410


@courses_bp.route("/api/course/lessons/<int:lid>/postquiz", methods=["GET"])
@require_auth
def lesson_postquiz_get(lid):
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        if not ctx["content_md"]:
            return _err("请先生成课文", 409)
        tid, pack = _get_or_make_pack(conn, "postquiz", lid, None,
                                      ctx["content_md"][:6000], 4, ctx["title"], ctx["subject_name"])
    except cr.InsufficientCreditsError as e:
        return jsonify({"success": False, "error": str(e), "credits_insufficient": True,
                        "credit_balance": e.balance}), 402
    except cs.CourseError as e:
        log.log_error("course", "postquiz_pack", e, {"lid": lid})
        return _err(f"后练出题失败: {e}", 502)
    finally:
        conn.close()
    return _ok({"test_id": tid, "kind": "postquiz", "questions": _pub_questions(pack),
                **cr.billing_for_response()})


@courses_bp.route("/api/course/lessons/<int:lid>/postquiz", methods=["POST"])
@require_auth
def lesson_postquiz_submit(lid):
    body = request.get_json(silent=True) or {}
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        if not ctx["content_md"]:
            return _err("请先生成课文", 409)
        row = conn.execute("SELECT id, questions_json FROM course_tests "
                           "WHERE lesson_id = ? AND kind = 'postquiz' ORDER BY id DESC LIMIT 1",
                           (lid,)).fetchone()
        if not row:
            return _err("请先获取课后练习题", 409)
        try:
            res = grade_pack(g.user_id, ctx["subject_name"], json.loads(row[1]), body.get("answers") or [],
                             kind="postquiz", goal_id=ctx["goal_id"], test_id=row[0],
                             lesson_title=ctx["title"])
        except ValueError as e:
            return _err(str(e), 400)
        status = ctx["status"]
        if status in ("content_ready", "learned"):
            # 后练完成 → learned；done 留给 complete 端点（Task 12，读完+练完用户点完成）
            status = cs.advance_lesson(conn, lid, g.user_id, "learned")
        conn.commit()
    finally:
        conn.close()
    return _ok({"score": res["score"], "per_question": res["per_question"],
                "lesson_status": status, **cr.billing_for_response()})


@courses_bp.route("/api/course/lessons/<int:lid>/read", methods=["POST"])
@require_auth
def lesson_read(lid):
    conn = _conn()
    try:
        if not _lesson_ctx(conn, lid, g.user_id):
            return _err("课文不存在", 404)
        try:
            status = cs.advance_lesson(conn, lid, g.user_id, "learned")
        except cs.CourseError as e:
            return _err(str(e), 409)
        conn.commit()
    finally:
        conn.close()
    return _ok({"status": status})


@courses_bp.route("/api/course/modules/<int:mid>/exam", methods=["GET"])
@require_auth
def module_exam_get(mid):
    conn = _conn()
    try:
        mctx = _module_ctx(conn, mid, g.user_id)
        if not mctx:
            return _err("模块不存在", 404)
        lessons = conn.execute(
            "SELECT title, description, toc_refs FROM course_lessons WHERE module_id = ? ORDER BY ord",
            (mid,)).fetchall()
        source = "\n".join(f"- {t}: {d}" for t, d, _tr in lessons)
        # 模块考同样挂资料（M3 路线 C）：模块内全部课文 toc_refs 并集去重
        refs = []
        for _t, _d, tr in lessons:
            refs += [r for r in _parse_refs(tr) if r not in refs]
        block = _mat_block_for_refs(refs, g.user_id, budget=6000)
        if block:
            source += "\n\n资料摘录：\n" + block
        tid, pack = _get_or_make_pack(conn, "moduleexam", None, mid, source, 8,
                                      mctx["title"], mctx["subject_name"])
    except cr.InsufficientCreditsError as e:
        return jsonify({"success": False, "error": str(e), "credits_insufficient": True,
                        "credit_balance": e.balance}), 402
    except cs.CourseError as e:
        log.log_error("course", "exam_pack", e, {"mid": mid})
        return _err(f"模块考出题失败: {e}", 502)
    finally:
        conn.close()
    return _ok({"test_id": tid, "kind": "moduleexam", "questions": _pub_questions(pack),
                **cr.billing_for_response()})


@courses_bp.route("/api/course/modules/<int:mid>/exam", methods=["POST"])
@require_auth
def module_exam_submit(mid):
    body = request.get_json(silent=True) or {}
    conn = _conn()
    try:
        mctx = _module_ctx(conn, mid, g.user_id)
        if not mctx:
            return _err("模块不存在", 404)
        row = conn.execute("SELECT id, questions_json FROM course_tests "
                           "WHERE module_id = ? AND kind = 'moduleexam' ORDER BY id DESC LIMIT 1",
                           (mid,)).fetchone()
        if not row:
            return _err("请先获取模块考试题", 409)
        try:
            res = grade_pack(g.user_id, mctx["subject_name"], json.loads(row[1]),
                             body.get("answers") or [],
                             kind="moduleexam", goal_id=mctx["goal_id"], test_id=row[0],
                             lesson_title=mctx["title"])
        except ValueError as e:
            return _err(str(e), 400)
    finally:
        conn.close()
    # 模块考不改变课文状态（Spec §7：done 前也可考，只作参考）
    return _ok({"score": res["score"], "per_question": res["per_question"],
                **cr.billing_for_response()})


# ---------------------------------------------------------------- 扩展课程 + 课内问答（Task 11）

def _subj_disp(goal) -> str:
    """提示词展示学科名：__personal__ 哨兵换「个人学习」（禁喂内部值给模型）。"""
    return "个人学习" if goal["subject_name"] == gs.PERSONAL else goal["subject_name"]


def _append_modules(conn, goal_id, mods) -> None:
    """追加模块落库（ord 续排，已有行不动）；课文项可带 toc_refs（M3 补齐链）。

    extend_goal 与 complete_coverage 共用（公共函数注册制，禁复制实现）。
    调用方负责 commit/rollback。"""
    mord = conn.execute("SELECT COALESCE(MAX(ord), 0) + 1 FROM course_modules "
                        "WHERE goal_id = ?", (goal_id,)).fetchone()[0]
    for i, m in enumerate(mods):
        cur = conn.execute(
            "INSERT INTO course_modules (goal_id, ord, title, description) VALUES (?,?,?,?)",
            (goal_id, mord + i, m["title"], m["description"]))
        mid_new = cur.lastrowid
        for lo, l in enumerate(m["lessons"], 1):
            conn.execute(
                "INSERT INTO course_lessons (module_id, ord, title, description, est_minutes, "
                "toc_refs) VALUES (?,?,?,?,?,?)",
                (mid_new, lo, l["title"], l["description"], l["est_minutes"],
                 json.dumps(l.get("toc_refs") or [], ensure_ascii=False)))


@courses_bp.route("/api/course/goals/<int:goal_id>/extend", methods=["POST"])
@require_auth
def extend_goal(goal_id):
    body = request.get_json(silent=True) or {}
    action = (body.get("action") or "").strip()
    if action not in ("add_module", "add_lesson"):
        return _err("action 须为 add_module 或 add_lesson", 400)
    conn = _conn()
    try:
        goal = _goal_row(conn, goal_id, g.user_id)
        if not goal:
            return _err("目标不存在", 404)
        mctx = None
        if action == "add_lesson":
            mid = body.get("module_id")
            if not mid:
                return _err("add_lesson 需要 module_id", 400)
            mctx = _module_ctx(conn, mid, g.user_id)
            if not mctx or mctx["goal_id"] != goal_id:
                return _err("模块不存在", 404)
        # 现有标题全量收集（去重约束交给服务层校验，此处只提供事实）
        existing = [r[0] for r in conn.execute(
            "SELECT title FROM course_modules WHERE goal_id = ? ORDER BY ord", (goal_id,)).fetchall()]
        existing += [r[0] for r in conn.execute(
            "SELECT l.title FROM course_lessons l JOIN course_modules m ON l.module_id = m.id "
            "WHERE m.goal_id = ? ORDER BY m.ord, l.ord", (goal_id,)).fetchall()]
    finally:
        conn.close()
    ext, err = _gen_guard(lambda: cs.generate_course_extension(
        goal["goal_text"], _subj_disp(goal), existing, action,
        mctx["title"] if mctx else ""))
    if err:
        return err
    # 单事务追加落库：ord 续排，已有行一律不动（追加不覆盖，Spec §5）
    conn = _conn()
    try:
        if action == "add_module":
            _append_modules(conn, goal_id, ext["modules"])
        else:
            lo0 = conn.execute("SELECT COALESCE(MAX(ord), 0) + 1 FROM course_lessons "
                               "WHERE module_id = ?", (mctx["id"],)).fetchone()[0]
            for i, l in enumerate(ext["lessons"]):
                conn.execute(
                    "INSERT INTO course_lessons (module_id, ord, title, description, est_minutes) "
                    "VALUES (?,?,?,?,?)", (mctx["id"], lo0 + i, l["title"], l["description"], l["est_minutes"]))
        conn.commit()
        goal = _goal_row(conn, goal_id, g.user_id)
        mods, progress = _tree_rows(conn, goal_id, g.user_id)
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.log_error("course", "extend_persist", e, {"uid": str(g.user_id), "goal": goal_id})
        return _err(f"扩展落库失败: {e}", 500)
    finally:
        conn.close()
    log.log_success("course", "extend_goal", {"uid": str(g.user_id), "goal": goal_id, "action": action})
    return _ok({"goal": goal, "modules": mods, "progress": progress,
                **cr.billing_for_response()})


@courses_bp.route("/api/course/goals/<int:goal_id>/complete-coverage", methods=["POST"])
@require_auth
def complete_coverage(goal_id):
    """严格档一键补齐未覆盖考点（R8，§6）：走 extend 生成追加不覆盖，新课文 toc_refs
    只允许引用缺口编号（validate 锁定，每轮严格递减）；补完后重对账回写 coverage_gap，
    仍有残余则清单保留继续可点。同步生成（前端按钮态），积分续生成明示（R8 裁定）。"""
    conn = _conn()
    try:
        goal = _goal_row(conn, goal_id, g.user_id)
        if not goal:
            return _err("目标不存在", 404)
        gaps = goal["coverage_gap"]
        if not gaps:
            return _err("没有待补齐的未覆盖考点", 400)
        # 单节课不变量（2026-11-24 裁定，评审修M2）：补齐不新增模块，
        # 只往唯一模块追加连讲课（取该模块 id+title 供 add_lesson 链使用）
        single_mod = None
        if goal.get("course_kind") == cs.KIND_SINGLE:
            r = conn.execute("SELECT id, title FROM course_modules WHERE goal_id = ? "
                             "ORDER BY ord LIMIT 1", (goal_id,)).fetchone()
            single_mod = {"id": r[0], "title": r[1]} if r else None
        existing = [r[0] for r in conn.execute(
            "SELECT title FROM course_modules WHERE goal_id = ? ORDER BY ord", (goal_id,)).fetchall()]
        existing += [r[0] for r in conn.execute(
            "SELECT l.title FROM course_lessons l JOIN course_modules m ON l.module_id = m.id "
            "WHERE m.goal_id = ? ORDER BY m.ord, l.ord", (goal_id,)).fetchall()]
    finally:
        conn.close()
    ref_valid = {str(x.get("ref")) for x in gaps if x.get("ref")}
    if single_mod:
        ext, err = _gen_guard(lambda: cs.generate_course_extension(
            goal["goal_text"], _subj_disp(goal), existing, "add_lesson",
            single_mod["title"], gap_items=gaps, ref_valid=ref_valid))
    else:
        ext, err = _gen_guard(lambda: cs.generate_course_extension(
            goal["goal_text"], _subj_disp(goal), existing, "add_module",
            gap_items=gaps, ref_valid=ref_valid))
    if err:
        return err
    conn = _conn()
    try:
        if single_mod:
            lord = conn.execute("SELECT COALESCE(MAX(ord), 0) + 1 FROM course_lessons "
                                "WHERE module_id = ?", (single_mod["id"],)).fetchone()[0]
            for i, l in enumerate(ext["lessons"]):
                conn.execute(
                    "INSERT INTO course_lessons (module_id, ord, title, description, "
                    "est_minutes, toc_refs) VALUES (?,?,?,?,?,?)",
                    (single_mod["id"], lord + i, l["title"], l["description"],
                     l["est_minutes"], json.dumps(l.get("toc_refs") or [], ensure_ascii=False)))
        else:
            _append_modules(conn, goal_id, ext["modules"])
        # 重对账：全课 toc_refs 并集 vs 缺口清单，残余写回 coverage_gap（全覆盖则清空）
        covered = set()
        for (tr,) in conn.execute(
                "SELECT l.toc_refs FROM course_lessons l "
                "JOIN course_modules m ON l.module_id = m.id WHERE m.goal_id = ?", (goal_id,)):
            covered.update(_parse_refs(tr))
        remaining = [x for x in gaps if str(x.get("ref")) not in covered]
        conn.execute("UPDATE learning_goals SET coverage_gap = ? WHERE id = ? AND user_id = ?",
                     (json.dumps(remaining, ensure_ascii=False), goal_id, str(g.user_id)))
        conn.commit()
        goal = _goal_row(conn, goal_id, g.user_id)
        mods, progress = _tree_rows(conn, goal_id, g.user_id)
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.log_error("course", "complete_coverage_persist", e, {"goal": goal_id})
        return _err(f"补齐落库失败: {e}", 500)
    finally:
        conn.close()
    log.log_success("course", "complete_coverage",
                    {"uid": str(g.user_id), "goal": goal_id,
                     "before": len(gaps), "after": len(remaining)})
    return _ok({"goal": goal, "modules": mods, "progress": progress,
                **cr.billing_for_response()})


@courses_bp.route("/api/course/lessons/<int:lid>/chat", methods=["POST"])
@require_auth
def lesson_chat(lid):
    body = request.get_json(silent=True) or {}
    question = str(body.get("question") or "").strip()
    if not question:
        return _err("question 不能为空", 400)
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
    finally:
        conn.close()
    if not ctx:
        return _err("课文不存在", 404)
    if not ctx["content_md"]:
        return _err("课文学完正文后才能提问", 400)
    answer, err = _gen_guard(lambda: cs.generate_lesson_chat(
        ctx["subject_name"], ctx["title"], ctx["content_md"], body.get("history") or [], question))
    if err:
        return err
    return _ok({"answer": answer, **cr.billing_for_response()})


# ---------------------------------------------------------------- 课文追问笔记树（追问笔记树轮 2026-11-12）
# 节点只增/改不删（用户裁定「学习笔记本」定位）；锚定策略=文本内容匹配（anchor_text），
# 服务端不改 content_md；parent_id 组树在内存链上取父链上下文，嵌套查询不下 SQL。

_NOTE_ANCHOR_MAX = 600
_NOTE_QUESTION_MAX = 2000
_NOTE_ANSWER_MAX = 20000
_NOTE_LESSON_MAX = 500      # 单课节点上限（防失控）
_NOTE_PARENT_WALK_MAX = 50  # 父链上溯步数硬顶（防脏数据环链死循环）


def _note_pub(row):
    return {"id": row["id"], "lesson_id": row["lesson_id"], "parent_id": row["parent_id"],
            "anchor_text": row["anchor_text"], "question": row["question"],
            "answer_md": row["answer_md"], "created_time": row["created_time"]}


def _note_get(conn, nid, user_id):
    """按 id+user_id 双条件取节点行；无则 None（越权同 404 语义）。"""
    row = conn.execute(
        "SELECT id, lesson_id, parent_id, anchor_text, question, answer_md, created_time "
        "FROM lesson_notes WHERE id = ? AND user_id = ?", (nid, str(user_id))).fetchone()
    return dict(zip(("id", "lesson_id", "parent_id", "anchor_text", "question",
                     "answer_md", "created_time"), row)) if row else None


@courses_bp.route("/api/course/lessons/<int:lid>/notes", methods=["GET"])
@require_auth
def lesson_notes_list(lid):
    """本课笔记平铺列表（前端组树）；纯读库零外呼。"""
    conn = _conn()
    try:
        if not _lesson_ctx(conn, lid, g.user_id):
            return _err("课文不存在", 404)
        rows = conn.execute(
            "SELECT id, lesson_id, parent_id, anchor_text, question, answer_md, created_time "
            "FROM lesson_notes WHERE lesson_id = ? AND user_id = ? ORDER BY id",
            (lid, str(g.user_id))).fetchall()
    finally:
        conn.close()
    cols = ("id", "lesson_id", "parent_id", "anchor_text", "question", "answer_md", "created_time")
    return _ok({"notes": [_note_pub(dict(zip(cols, r))) for r in rows]})


@courses_bp.route("/api/course/lessons/<int:lid>/notes", methods=["POST"])
@require_auth
def lesson_note_create(lid):
    """追问：生成回答并落库返回节点。body {parent_id?, anchor_text, question}。

    生成失败（含空回答）不落脏行（LLM 输出不可信原则，同课内问答口径）；
    parent_id 非法/不属于本课/超上限 → 400，越权同拒。"""
    body = request.get_json(silent=True) or {}
    question = str(body.get("question") or "").strip()[:_NOTE_QUESTION_MAX]
    if not question:
        return _err("question 不能为空", 400)
    anchor = str(body.get("anchor_text") or "").strip()
    if len(anchor) > _NOTE_ANCHOR_MAX:
        return _err(f"锚定原文超长（≤{_NOTE_ANCHOR_MAX}字）", 400)
    parent_id = body.get("parent_id")
    if parent_id is not None and (isinstance(parent_id, bool)
                                  or not isinstance(parent_id, int) or parent_id < 1):
        return _err("parent_id 非法", 400)
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        if not ctx["content_md"]:
            return _err("课文生成正文后才能追问", 400)
        cnt = conn.execute("SELECT COUNT(*) FROM lesson_notes WHERE lesson_id = ? AND user_id = ?",
                           (lid, str(g.user_id))).fetchone()[0]
        if cnt >= _NOTE_LESSON_MAX:
            return _err(f"本课笔记已达上限 {_NOTE_LESSON_MAX} 条", 400)
        # 父链上下文：沿 parent_id 上溯最多 3 层（硬顶 50 步防环），逐条截断交服务层
        parent_ctx, walk, seen = [], 0, set()
        if parent_id is not None:
            p = _note_get(conn, parent_id, g.user_id)
            if not p or p["lesson_id"] != lid:
                return _err("父节点不存在或不属于本课", 400)
            while p is not None and walk < _NOTE_PARENT_WALK_MAX:
                if len(parent_ctx) < cs._FOLLOW_PARENT_MAX:
                    parent_ctx.append({"q": p["question"], "a": p["answer_md"]})
                walk += 1
                if p["parent_id"] is None or p["parent_id"] in seen:
                    break
                seen.add(p["parent_id"])
                p = _note_get(conn, p["parent_id"], g.user_id)
    finally:
        conn.close()
    answer, err = _gen_guard(lambda: cs.generate_followup_chat(
        ctx["subject_name"], ctx["title"], ctx["content_md"], anchor, question, parent_ctx))
    if err:
        return err
    answer = (answer or "")[:_NOTE_ANSWER_MAX]  # 落库前统一截断，与 PUT 编辑口径一致，防超长答案存进去后编辑保存永远 400（CodeReview Warn-3）
    conn = _conn()
    try:
        # 课级 advisory xact lock 串行化「查上限→插入」，防并发双过校验白扣积分（CodeReview Warn-4）
        conn.execute("SELECT pg_advisory_xact_lock(?)", (lid,))
        cnt2 = conn.execute("SELECT COUNT(*) FROM lesson_notes WHERE lesson_id = ? AND user_id = ?",
                            (lid, str(g.user_id))).fetchone()[0]
        if cnt2 >= _NOTE_LESSON_MAX:
            conn.rollback()
            return _err(f"本课笔记已达上限 {_NOTE_LESSON_MAX} 条", 400)
        cur = conn.execute(
            "INSERT INTO lesson_notes (user_id, lesson_id, parent_id, anchor_text, question, answer_md) "
            "VALUES (?,?,?,?,?,?) RETURNING id",
            (str(g.user_id), lid, parent_id, anchor, question, answer))
        conn.commit()
        row = _note_get(conn, cur.fetchone()[0], g.user_id)
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.log_error("course", "note_create", e, {"uid": str(g.user_id), "lid": lid})
        return _err(f"笔记落库失败: {e}", 500)
    finally:
        conn.close()
    log.log_success("course", "note_create",
                    {"uid": str(g.user_id), "lid": lid, "nid": row["id"], "parent": parent_id})
    return _ok({"note": _note_pub(row), **cr.billing_for_response()})


@courses_bp.route("/api/course/notes/<int:nid>", methods=["PUT"])
@require_auth
def lesson_note_update(nid):
    """编辑节点问答内容（锚跟问题走，anchor_text 不可改）；仅本人节点，越权 404。"""
    body = request.get_json(silent=True) or {}
    patch = {}
    if "question" in body:
        q = str(body.get("question") or "").strip()
        if not q or len(q) > _NOTE_QUESTION_MAX:
            return _err("question 非法（空或超2000字）", 400)
        patch["question"] = q
    if "answer_md" in body:
        a = str(body.get("answer_md") or "").strip()
        if len(a) > _NOTE_ANSWER_MAX:
            return _err(f"answer_md 超长（≤{_NOTE_ANSWER_MAX}字）", 400)
        patch["answer_md"] = a
    if not patch:
        return _err("question/answer_md 至少给一个", 400)
    conn = _conn()
    try:
        if not _note_get(conn, nid, g.user_id):
            return _err("笔记不存在", 404)
        sets = ", ".join(f"{k} = ?" for k in patch)
        conn.execute(f"UPDATE lesson_notes SET {sets} WHERE id = ? AND user_id = ?",
                     (*patch.values(), nid, str(g.user_id)))
        conn.commit()
        row = _note_get(conn, nid, g.user_id)
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.log_error("course", "note_update", e, {"uid": str(g.user_id), "nid": nid})
        return _err(f"笔记更新失败: {e}", 500)
    finally:
        conn.close()
    log.log_success("course", "note_update", {"uid": str(g.user_id), "nid": nid,
                                              "fields": list(patch)})
    return _ok({"note": _note_pub(row)})


# ---------------------------------------------------------------- 提取确认 + 完成（Task 12，R4）

@courses_bp.route("/api/course/lessons/<int:lid>/extract", methods=["POST"])
@require_auth
def lesson_extract(lid):
    """从课文提取知识点候选（不入库）：解包口径同 routes_bridge 现例，
    入库确认走现有 POST /api/knowledge/confirm（前端确认后调用）。"""
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
    finally:
        conn.close()
    if not ctx:
        return _err("课文不存在", 404)
    if not ctx["content_md"]:
        return _err("请完成课文后再提取知识点", 400)
    if ctx["subject_name"] == gs.PERSONAL:
        # R7 裁定：个人学习目标的知识点不入库（无学科可归），提取链整体关闭
        return _err("个人学习目标的课文不支持提取知识点入库；如需收藏请在学习笔记中记录", 400)
    kms = get_kms()
    try:
        result = kms.extract_and_process_knowledge_points(
            ctx["subject_name"], ctx["content_md"], user_id=str(g.user_id))
    except cr.InsufficientCreditsError as e:
        return jsonify({"success": False, "error": str(e), "credits_insufficient": True,
                        "credit_balance": e.balance}), 402
    except Exception as e:  # noqa: BLE001 提取链异常不阻断语义
        log.log_error("course", "extract", e, {"lid": lid})
        return _err(f"知识点提取失败: {e}", 500)
    points = []
    for p in (result or {}).get("processed_points") or []:
        if not isinstance(p, dict):
            continue
        # processed_points 元素是包装结构 {extracted_point, similar_points, match_status}，
        # 真实字段在 extracted_point 内层（routes_bridge 同口径）
        ep = p.get("extracted_point")
        if not isinstance(ep, dict):
            ep = p
        points.append({
            "name": (ep.get("point_name") or ep.get("concept_name") or ep.get("name") or "").strip(),
            "description": (ep.get("core_description") or ep.get("core_definition") or ep.get("description") or "").strip(),
            "category": ep.get("category") or "核心概念",
            "importance": ep.get("importance") or "中等",
            "match_status": p.get("match_status") or "",
            "similar_count": len(p.get("similar_points") or []),
        })
    points = [pt for pt in points if pt["name"]]
    if not points:
        return _err("未能从课文提取到有效知识点", 400)
    return _ok({"points": points, **cr.billing_for_response()})


_EXTRACT_NAME_MAX = 120   # 提取历史单条名长（防绕过展示层塞长文）
_EXTRACT_ITEMS_MAX = 50   # 单次回写条数硬顶（一次提取几十条已够，防滥用）


@courses_bp.route("/api/course/lessons/<int:lid>/extracts", methods=["GET"])
@require_auth
def lesson_extracts_list(lid):
    """本课提取历史（画图硬纪律轮 2026-11-18：用户裁定「提过要看得见，
    不重复白耗提取积分」）：右栏「提取过」块数据源，新提的在前。"""
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        rows = conn.execute(
            "SELECT point_name, created_time FROM lesson_extracts "
            "WHERE user_id = ? AND lesson_id = ? ORDER BY id DESC LIMIT 200",
            (str(g.user_id), lid)).fetchall()
    finally:
        conn.close()
    return _ok({"items": [{"name": r[0], "time": r[1] or ""} for r in rows]})


@courses_bp.route("/api/course/lessons/<int:lid>/extracts", methods=["POST"])
@require_auth
def lesson_extracts_log(lid):
    """入库成功后回写提取历史：{items:[{name}]}。同名幂等跳过（UNIQUE 三元组），
    空名/超长名清洗后丢弃；归属双条件隔离，越权 404。"""
    body = request.get_json(silent=True) or {}
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        return _err("items 必须为非空列表", 400)
    names = []
    for it in items[:_EXTRACT_ITEMS_MAX]:
        nm = str((it or {}).get("name") if isinstance(it, dict) else it or "").strip()
        nm = nm[:_EXTRACT_NAME_MAX]
        if nm and nm not in names:
            names.append(nm)
    if not names:
        return _err("没有有效名称可记", 400)
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        added = 0
        for nm in names:
            cur = conn.execute(
                "INSERT INTO lesson_extracts (user_id, lesson_id, point_name) "
                "VALUES (?, ?, ?) ON CONFLICT (user_id, lesson_id, point_name) DO NOTHING",
                (str(g.user_id), lid, nm))
            added += cur.rowcount
        conn.commit()
    finally:
        conn.close()
    log.log("course", "extract_log", "success",
            {"lid": lid, "names": len(names), "added": added})
    return _ok({"added": added})


@courses_bp.route("/api/course/lessons/<int:lid>/complete", methods=["POST"])
@require_auth
def lesson_complete(lid):
    """标记本课完成（R4：读完+后练交卷才能 done）；done 重复请求幂等。"""
    conn = _conn()
    try:
        ctx = _lesson_ctx(conn, lid, g.user_id)
        if not ctx:
            return _err("课文不存在", 404)
        if ctx["status"] == "done":
            return _ok({"status": "done", "done_time": ctx["done_time"]})
        if ctx["status"] != "learned":
            return _err("请先完成课后小练习再标记完成", 409)
        arow = conn.execute(
            "SELECT 1 FROM course_attempts a JOIN course_tests t ON a.test_id = t.id "
            "WHERE t.lesson_id = ? AND a.kind = 'postquiz' AND a.user_id = ? LIMIT 1",
            (lid, str(g.user_id))).fetchone()
        if not arow:
            return _err("需要至少一次课后小练习交卷记录才能标记完成", 409)
        try:
            status = cs.advance_lesson(conn, lid, g.user_id, "done")
        except cs.CourseError as e:
            return _err(str(e), 409)
        conn.commit()
        out = _lesson_ctx(conn, lid, g.user_id)
    finally:
        conn.close()
    log.log_success("course", "lesson_complete", {"lid": lid, "uid": str(g.user_id)})
    return _ok({"status": status, "done_time": out["done_time"]})
