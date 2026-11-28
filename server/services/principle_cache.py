# -*- coding: utf-8 -*-
"""原理图产物落库与复用（成本优化轮 2026-11-10，用户裁定规则 2：同知识点永远复用）。

架构收敛：不建新表——复用 micro_courses/micro_scenes（先例 board_lesson 归档课）：
- micro_courses：source_type='principle'、course_key=md5(f"{uid}|principle|{kind}|{ref}")[:16]
  （天然满足 ^[0-9a-f]{16}$ 闸；现有课程列表查询只过 live/kp/error/prep，本轨行天然隐身）
- micro_scenes ：scene_type='principle'、seq=max+1 即版本号（UNIQUE(course_id,seq)，
  旧版留档可回看）、content_json=产物全量 + mode（off/on 生成时思考模式）。

复用键 = 指派来源 src（kind+id）或课堂键（lesson kind+lesson_key）：同 src 已有 done 行
→ 直接回显，零外呼零扣分；只有「重新生成」（refresh）才写新版本行。

用户隔离：一切 SQL 带 user_id 双条件（routes_micro_course / board_lesson 同纪律）。
seq 撞车重试、尺寸闸等纪律逐条照抄 board_lesson.append_slide。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re

from database.db_adapter import IntegrityError
from logger_module import debug_logger as log

_LESSON_KEY_RE = re.compile(r"^[0-9a-f]{16}$")
_CONTENT_MAX = 400_000        # content_json 字符上限（原理图 HTML 实测 ~15k，留 20 倍余量挡脏写）
_TITLE_MAX = 60


def _db():
    from routes_knowledge import get_kms
    return get_kms().db_manager.get_connection()


def _key(uid: str, kind: str, ref: str) -> str:
    """伪课程键：同 (uid, kind, ref) 恒等映射，满足 16 位小写十六进制闸。"""
    return hashlib.md5(f"{uid}|principle|{kind}|{ref}".encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _get_course(uid: str, key: str) -> dict | None:
    with _db() as conn:
        row = conn.execute(
            "SELECT id FROM micro_courses WHERE course_key = ? AND user_id = ?",
            (key, uid)).fetchone()
    return {"id": row[0]} if row else None


def _ensure_course(uid: str, key: str, kind: str, ref: str, title: str) -> dict | None:
    """幂等建档（status=ready，绝不进 generating——产物是完成即归档的增量写）。"""
    exist = _get_course(uid, key)
    if exist:
        return exist
    ref_json = json.dumps({"origin": "principle", "kind": kind, "ref": str(ref)},
                          ensure_ascii=False)
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO micro_courses (course_key, user_id, subject_name, title, "
                "source_type, source_ref, status) "
                "VALUES (?, ?, ?, ?, 'principle', ?, 'ready')",
                (key, uid, "原理图", (title or "")[:_TITLE_MAX], ref_json))
    except IntegrityError:
        # 并发首存撞 course_key UNIQUE：回读即可
        return _get_course(uid, key)
    return _get_course(uid, key)


def put(uid: str, kind: str, ref, payload: dict, mode: str = "") -> dict:
    """产物完成即归档：新版本行（seq=max+1，旧版留档）。payload 为产物全量 dict
    （interactive 型 {title,narration,html,warning} / 舞台型 {title,canvas_html,steps}）。
    返回 {success, seq?} —— 落库失败不阻断主流程，只回 success=False。"""
    uid, kind, ref = str(uid), str(kind), str(ref or "")
    if not (kind and ref) or not isinstance(payload, dict):
        return {"success": False, "error": "缓存键或产物非法"}
    content = dict(payload)
    content["mode"] = mode or "off"
    try:
        cj = json.dumps(content, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as e:
        return {"success": False, "error": f"产物无法序列化: {e}"}
    if len(cj) > _CONTENT_MAX:
        return {"success": False, "error": f"产物超限（{len(cj)} > {_CONTENT_MAX} 字符）"}
    key = _key(uid, kind, ref)
    course = _ensure_course(uid, key, kind, ref, str(payload.get("title") or ""))
    if not course:
        return {"success": False, "error": "建档失败"}
    title = str(payload.get("title") or "")[:_TITLE_MAX]
    for _attempt in range(3):
        with _db() as conn:
            n = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM micro_scenes "
                             "WHERE course_id = ?", (course["id"],)).fetchone()[0]
        seq = int(n or 0) + 1
        try:
            with _db() as conn:
                conn.execute(
                    "INSERT INTO micro_scenes (course_id, seq, scene_type, title, "
                    "content_json, status) VALUES (?, ?, 'principle', ?, ?, 'done')",
                    (course["id"], seq, title, cj))
            log.log("xz_board", "principle_cache_put", "success",
                    {"uid": uid, "kind": kind, "ref": ref[:40], "seq": seq,
                     "mode": content["mode"], "len": len(cj)})
            return {"success": True, "seq": seq}
        except IntegrityError:
            continue    # 并发写撞 UNIQUE(course_id,seq)：重算 seq 再试
    return {"success": False, "error": "版本序号撞车，写入失败"}


def latest(uid: str, kind: str, ref) -> dict | None:
    """查同键最新 done 产物：{seq, title, content}；无则 None（调用方决定是否生成）。"""
    hit = _query_scene(uid, kind, ref, seq=None)
    return hit


def _query_scene(uid: str, kind: str, ref, seq) -> dict | None:
    """取单版产物：seq=None 取最新 done 行，否则指定版。一切 SQL 带 user_id。"""
    uid, kind, ref = str(uid), str(kind), str(ref or "")
    if not (kind and ref):
        return None
    course = _get_course(uid, _key(uid, kind, ref))
    if not course:
        return None
    col = "AND ms.seq = ? " if seq is not None else ""
    args = (course["id"], uid, int(seq)) if seq is not None else (course["id"], uid)
    with _db() as conn:
        row = conn.execute(
            "SELECT ms.seq, ms.title, ms.content_json FROM micro_scenes ms "
            "JOIN micro_courses mc ON mc.id = ms.course_id "
            "WHERE ms.course_id = ? AND mc.user_id = ? AND ms.scene_type = 'principle' "
            "AND ms.status = 'done' " + col +
            "ORDER BY ms.seq DESC LIMIT 1", args).fetchone()
    if not row:
        return None
    try:
        content = json.loads(row[2] or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(content, dict):
        return None
    return {"seq": int(row[0]), "title": row[1] or "", "content": content}


def versions(uid: str, kind: str, ref) -> list:
    """版本档案列表（回看旧版用，用户裁定 2026-11 下期轮）：
    [{seq, title, mode, created_time}] 最新在前；纯读库，零外呼零扣分。"""
    uid, kind, ref = str(uid), str(kind), str(ref or "")
    if not (kind and ref):
        return []
    course = _get_course(uid, _key(uid, kind, ref))
    if not course:
        return []
    with _db() as conn:
        rows = conn.execute(
            "SELECT ms.seq, ms.title, ms.created_time, ms.content_json "
            "FROM micro_scenes ms JOIN micro_courses mc ON mc.id = ms.course_id "
            "WHERE ms.course_id = ? AND mc.user_id = ? AND ms.scene_type = 'principle' "
            "AND ms.status = 'done' ORDER BY ms.seq DESC", (course["id"], uid)).fetchall()
    out = []
    for r in rows:
        try:
            mode = json.loads(r[3] or "{}").get("mode") or "off"
        except (ValueError, TypeError):
            mode = "off"
        out.append({"seq": int(r[0]), "title": r[1] or "",
                    "mode": mode, "created_time": r[2] or ""})
    return out


def get(uid: str, kind: str, ref, seq) -> dict | None:
    """指定版本产物：{seq, title, content}；无则 None。"""
    return _query_scene(uid, kind, ref, seq)


def void(uid: str, kind: str, ref, seq) -> dict:
    """作废指定版本（2026-11-10 坏产物永久回放事故）：status done → voided。

    背景：闸门上线前入库的坏舞台（首帧 null.classList 崩）被「同知识点永远复用」
    当真产物反复回放，指派永远修不好。置虚后 latest/versions/get 全部筛掉（它们
    只认 status='done'），下次指派干净重生成并写新版本行；旧行保留留证不物理删。
    返回 {success, seq?, error?}；不存在或非 done 视为 noop 成功。"""
    uid, kind, ref = str(uid), str(kind), str(ref or "")
    if not (kind and ref):
        return {"success": False, "error": "缓存键为空"}
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        return {"success": False, "error": "版本号非法"}
    course = _get_course(uid, _key(uid, kind, ref))
    if not course:
        return {"success": False, "error": "该来源没有归档产物"}
    with _db() as conn:
        # user_id 双条件（同 _query_scene/versions 纵深防御口径，评审 Nit-4）：
        # course_id 虽已由 _get_course 限定归属，写侧仍不依赖只读侧的结论
        n = conn.execute(
            "UPDATE micro_scenes SET status = 'voided', updated_time = ? "
            "WHERE course_id = ? AND seq = ? AND scene_type = 'principle' "
            "AND status = 'done' AND course_id IN "
            "(SELECT id FROM micro_courses WHERE id = ? AND user_id = ?)",
            (_now(), course["id"], seq, course["id"], uid)).rowcount
    log.log("xz_board", "principle_cache_void", "success", {"uid": uid, "kind": kind,
            "ref": ref[:40], "seq": seq, "rows": int(n or 0)})
    return {"success": True, "seq": seq, "noop": not int(n or 0)}


def promote(uid: str, kind: str, ref, seq) -> dict:
    """旧版设为当前版：库内整版拷贝成新 seq（不碰 LLM、零扣分零外呼）。
    已是最新版则 noop 直接成功，不刷重复版本。返回 {success, seq?, error?}。"""
    hit = get(uid, kind, ref, seq)
    if not hit:
        return {"success": False, "error": "版本不存在"}
    cur = latest(uid, kind, ref)
    if cur and cur["seq"] == hit["seq"]:
        return {"success": True, "seq": hit["seq"], "noop": True}
    payload = {k: v for k, v in hit["content"].items() if k != "mode"}
    r = put(str(uid), str(kind), str(ref or ""), payload,
            mode=str(hit["content"].get("mode") or "off"))
    return r
