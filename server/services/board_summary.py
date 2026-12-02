# -*- coding: utf-8 -*-
"""擦黑板结课总结（擦黑板结课轮 2026-12-01，用户诉求）。

用户点「擦黑板」= 一堂课彻底结束：把这次上课的完整对话（board_speech 落库）交给
大模型，产出两样东西——
1. 课堂提纲：这堂课按教学脉络讲了什么（存 board_summaries.outline_md，黑板「本课
   课件」抽屉与课文页可见）；
2. 重点问题笔记：学生课上提的问题 + 老师讲解要点，整理后落库——
   - 目标导向课文（有 course_lesson_id）→ 逐条写 lesson_notes（锚「课堂总结」），
     回到课文页追问笔记树即可翻到；
   - 自由/错题课（无课文）→ 在该学科知识库建一条知识点，命名「…·课堂总结」，
     正文含提纲与问答要点（用户裁定 A）。

设计纪律：
- 黑板服务刻意不落库（临时草稿），对话持久化只在 HTTP 边界做（本模块），核心
  lecture_board 保持零 DB 依赖不变；
- 总结在后台线程跑，绝不阻塞擦板即时清场；LLM/写库失败降级为 status=error，
  不影响擦板本身；
- 一切 SQL 带 user_id 双条件（同 board_lesson 纪律）。
"""
from __future__ import annotations

import datetime as dt
import json
import re

from logger_module import debug_logger as log

_TRANSCRIPT_MAX = 12000     # 喂给模型的对话记录上限（超长保尾部，讲课越后越关键）
_QUESTION_CAP = 20          # 一次最多整理几个问题（防长课爆量）
_KNOWN_ROLES = ("teacher", "student")
_PENDING_TIMEOUT_S = 900    # pending 超时兜底（评审 Minor-6）：后台线程随进程退出
                            # 断掉时读取侧降级展示，抽屉不会永远「正在分析…」（不落库）


def _db():
    from routes_knowledge import get_kms
    return get_kms().db_manager.get_connection()


# ---------------------------------------------------------------- 对话落库

def persist_line(uid: str, lesson_key: str, seq, role: str, text: str) -> None:
    """把一句课堂口播落库（HTTP 侧调用，best-effort：失败只记日志，绝不打断上报）。
    seq 用内存字幕发号，同 (uid, lesson_key) 内幂等唯一（重复上报靠 UNIQUE 索引兜底）。"""
    lk = str(lesson_key or "")
    if not lk:   # 无会话键不落库（评审 Minor-4）：不留 lesson_key='' 的孤儿行
        return
    role = str(role or "").strip().lower()
    if role not in _KNOWN_ROLES:
        return
    try:
        seq_i = int(seq)
    except (TypeError, ValueError):
        return
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO board_speech (user_id, lesson_key, seq, role, text) "
                "VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                (str(uid), lk, seq_i, role, str(text or "")))
            conn.commit()
    except Exception as e:  # noqa: BLE001 落库失败不影响讲课
        log.log("board_summary", "persist_line", "fail",
                {"uid": uid, "lk": lk, "seq": seq, "err": str(e)[:120]})


def load_conversation(uid: str, lesson_key: str) -> list[dict]:
    """取本课完整对话（按发号升序）。lesson_key 空则回空（无课键无从归属）。"""
    if not lesson_key:
        return []
    with _db() as conn:
        rows = conn.execute(
            "SELECT role, text FROM board_speech WHERE user_id = ? AND lesson_key = ? "
            "ORDER BY seq ASC", (str(uid), str(lesson_key))).fetchall()
    return [{"role": r[0], "text": r[1]} for r in rows]


def resolve_subject(uid: str, course_lesson_id, kp_id) -> str:
    """总结挂哪个学科：课文→goals 链反查；知识点→kp 自带；都查不到→通用。
    自由/错题课用户裁定挂该学科知识库，学科名取不到时不阻断（回退通用）。"""
    try:
        with _db() as conn:
            if course_lesson_id:
                row = conn.execute(
                    "SELECT g.subject_name FROM course_lessons l "
                    "JOIN course_modules m ON m.id = l.module_id "
                    "JOIN learning_goals g ON g.id = m.goal_id "
                    "WHERE l.id = ? AND g.user_id = ?",
                    (int(course_lesson_id), str(uid))).fetchone()
                if row and row[0]:
                    return str(row[0])
            if kp_id:
                row = conn.execute(
                    "SELECT subject_name FROM knowledge_points "
                    "WHERE id = ? AND user_id = ?", (int(kp_id), str(uid))).fetchone()
                if row and row[0]:
                    return str(row[0])
    except Exception as e:  # noqa: BLE001 学科归属是锦上添花，失败不阻断总结
        log.log("board_summary", "resolve_subject", "fail",
                {"uid": uid, "err": str(e)[:120]})
    return "通用"


# ---------------------------------------------------------------- 总结存储

def save_pending(uid: str, lesson_key: str, course_lesson_id, subject: str, title: str) -> None:
    """擦板即时登记一条 pending 总结行（同课重结覆盖重置为 pending）。"""
    with _db() as conn:
        conn.execute(
            "INSERT INTO board_summaries (user_id, lesson_key, course_lesson_id, "
            "subject_name, title, status) VALUES (?,?,?,?,?,'pending') "
            "ON CONFLICT (user_id, lesson_key) DO UPDATE SET "
            "course_lesson_id=excluded.course_lesson_id, subject_name=excluded.subject_name, "
            "title=excluded.title, status='pending', outline_md='', questions_json='[]', "
            "error_note=NULL, updated_time=to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')",
            (str(uid), str(lesson_key), course_lesson_id, subject or "通用", title or ""))
        conn.commit()


def save_result(uid: str, lesson_key: str, outline_md: str, questions: list[dict]) -> None:
    with _db() as conn:
        conn.execute(
            "UPDATE board_summaries SET outline_md=?, questions_json=?, status='ready', "
            "error_note=NULL, updated_time=to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS') "
            "WHERE user_id=? AND lesson_key=?",
            (outline_md or "", json.dumps(questions or [], ensure_ascii=False),
             str(uid), str(lesson_key)))
        conn.commit()


def save_error(uid: str, lesson_key: str, note: str) -> None:
    try:
        with _db() as conn:
            conn.execute(
                "UPDATE board_summaries SET status='error', "
                "error_note=?, updated_time=to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS') "
                "WHERE user_id=? AND lesson_key=?",
                (str(note or "")[:200], str(uid), str(lesson_key)))
            conn.commit()
    except Exception:  # noqa: BLE001
        pass


def get_summary(uid: str, lesson_key: str) -> dict | None:
    """读一条总结（含 pending/ready/error 三态）。pending 超时降级为 error 回显
    （评审 Minor-6：daemon 线程随进程重启断掉时前端不至于无限「生成中」）。"""
    if not lesson_key:
        return None
    with _db() as conn:
        row = conn.execute(
            "SELECT title, subject_name, course_lesson_id, outline_md, questions_json, "
            "status, error_note, updated_time FROM board_summaries "
            "WHERE user_id=? AND lesson_key=?",
            (str(uid), str(lesson_key))).fetchone()
    if not row:
        return None
    try:
        qs = json.loads(row[4] or "[]")
        if not isinstance(qs, list):
            qs = []
    except Exception:  # noqa: BLE001
        qs = []
    status = row[5] or "pending"
    note = row[6] or ""
    if status == "pending":
        try:
            upd = dt.datetime.strptime(str(row[7] or ""), "%Y-%m-%d %H:%M:%S")
            if (dt.datetime.utcnow() - upd).total_seconds() > _PENDING_TIMEOUT_S:
                status, note = "error", "总结任务超时未回（可能服务重启打断），板书归档不受影响。"
        except ValueError:
            pass
    return {"title": row[0] or "", "subject": row[1] or "", "course_lesson_id": row[2],
            "outline_md": row[3] or "", "questions": qs,
            "status": status, "error_note": note}


# ---------------------------------------------------------------- 大模型提炼

_SYS = (
    "你是学习笔记助手。给你一段 AI 老师与学生上课的完整对话记录（标注 [老师]/[学生]）。"
    "请输出本节课的总结，严格返回 JSON，不要任何解释性文字或代码围栏："
    '{"outline": ["按讲课顺序排列的提纲条目，每条一句话，3~10 条"], '
    '"questions": [{"q": "学生提出的问题原文（提炼通顺）", "a": "老师讲解的要点，1~3 句"}]}。'
    "questions 只收录学生真正提出的疑问，没有就返回空数组；同一问题重复问只记一次。"
)


def _transcript(conversation: list[dict]) -> str:
    lines = []
    for c in conversation:
        tag = "老师" if c.get("role") == "teacher" else "学生"
        t = str(c.get("text") or "").strip()
        if t:
            lines.append(f"[{tag}] {t}")
    text = "\n".join(lines)
    if len(text) > _TRANSCRIPT_MAX:
        text = "…（前文省略）\n" + text[-_TRANSCRIPT_MAX:]
    return text


def _parse(raw: str) -> tuple[str, list[dict]]:
    """从模型返回里抠出 JSON（容错：剥代码围栏、取首个花括号块）。失败抛异常。"""
    s = str(raw or "").strip()
    s = re.sub(r"^```(?:json)?|```$", "", s, flags=re.MULTILINE).strip()
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b <= a:
        raise ValueError("no json object in model output")
    obj = json.loads(s[a:b + 1])
    outline = obj.get("outline") or []
    if isinstance(outline, list):
        outline_md = "\n".join("- " + str(x).strip() for x in outline if str(x).strip())
    else:
        outline_md = str(outline)
    qs = obj.get("questions") or []
    out = []
    if isinstance(qs, list):
        for q in qs[:_QUESTION_CAP]:
            if isinstance(q, dict) and str(q.get("q") or "").strip():
                out.append({"q": str(q["q"]).strip(), "a": str(q.get("a") or "").strip()})
    return outline_md, out


def build_and_store(uid: str, lesson_key: str, conversation: list[dict],
                    course_lesson_id, subject: str, title: str) -> None:
    """后台线程入口：提炼 → 落笔记/知识点 → 写回总结。任何异常降级 error，不外抛。"""
    try:
        if not conversation:
            save_result(uid, lesson_key, "", [])
            return
        from llm_provider_factory import call_llm_for_user
        prompt = _SYS + "\n\n【本课对话记录】\n" + _transcript(conversation)
        # 后台线程无请求上下文，必须显式 uid 计费入口（仓库铁律：直接 call_llm
        # 会落进不计费的 _call_legacy，评审 Blocker-1，同 routes_micro_course 口径）
        raw = call_llm_for_user(str(uid), prompt, scene="课堂结课总结")
        outline_md, questions = _parse(raw)
        _write_notes(uid, course_lesson_id, subject, title, outline_md, questions)
        save_result(uid, lesson_key, outline_md, questions)
        log.log("board_summary", "done", "success",
                {"uid": uid, "lk": lesson_key, "outline_len": len(outline_md),
                 "questions": len(questions), "lesson": bool(course_lesson_id)})
    except Exception as e:  # noqa: BLE001 总结失败不影响擦板
        save_error(uid, lesson_key, str(e))
        log.log("board_summary", "fail", "warning",
                {"uid": uid, "lk": lesson_key, "err": str(e)[:160]})


def _write_notes(uid: str, course_lesson_id, subject: str, title: str,
                 outline_md: str, questions: list[dict]) -> None:
    """把总结落到用户可见处：课文→lesson_notes；自由/错题课→学科知识库知识点。"""
    if course_lesson_id:
        if not questions:
            return
        with _db() as conn:
            for q in questions:
                # anchor_text 置空（评审 Nit-10）：「课堂总结」不在课文正文里，填了
                # 必然锚不中而被归进「未定位（锚点失效）」面板误导用户；空锚走节末内联
                conn.execute(
                    "INSERT INTO lesson_notes (user_id, lesson_id, parent_id, anchor_text, "
                    "question, answer_md) VALUES (?,?,NULL,'',?,?)",
                    (str(uid), int(course_lesson_id), q["q"], q["a"]))
            conn.commit()
        return
    # 无课文：建/刷新一条「课堂总结」知识点挂到该学科
    body = outline_md or ""
    if questions:
        qa = "\n".join(f"问：{q['q']}\n答：{q['a']}" for q in questions)
        body = (body + "\n\n【课堂问答】\n" + qa).strip()
    if not body:
        return
    name = (str(title or "").strip() or "自由课") + " · 课堂总结"
    subj = str(subject or "").strip() or "通用"
    with _db() as conn:
        row = conn.execute(
            "SELECT id FROM knowledge_points WHERE user_id=? AND subject_name=? AND point_name=?",
            (str(uid), subj, name)).fetchone()
        if row:
            # 归属双条件 + 刷 updated_time（评审 Minor-7：本模块纪律是 SQL 带 user_id）
            conn.execute(
                "UPDATE knowledge_points SET core_description=?, "
                "updated_time=to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS') "
                "WHERE id=? AND user_id=?",
                (body, row[0], str(uid)))
        else:
            conn.execute(
                "INSERT INTO knowledge_points (user_id, subject_name, point_name, "
                "core_description, mastery_score) VALUES (?,?,?,?,50)",
                (str(uid), subj, name, body))
        conn.commit()
