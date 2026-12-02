# -*- coding: utf-8 -*-
"""黑板 HTTP 蓝图（2026-11-04 小智云端讲师 P1）。

前端黑板页两条通道（决策：轮询而非 SSE——全站无 SSE 先例，rev 比较轮询最简且够实时）：
- GET  /api/board/state?since=<rev>：rev 未变时只回 {changed:false}，变了回全量条目；
- POST /api/board/clear：学生手动擦黑板（与云端 board_clear 工具同一条底层实现）。
用户隔离：一切读写按 g.user_id，与桥绑定 uid 相同才可见同一块板。

两段式版式轮（2026-11-05）新增：字幕上报、课件页归档、收课、导出与签名下载、
备课双入口（/prep 自写主题、/adopt 接备好的课来上）。全部返 {success,data} 双层契约，
失败走 error 字段（pmUtil/api.js 把它抛为异常消息）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import threading
import time
from pathlib import Path

from flask import Blueprint, current_app, g, jsonify, request, send_file

from auth import require_auth
import credits_service as cr
from config import VAULT_DIR
from logger_module import debug_logger as log
from services import board_export as BX
from services import board_explainer as BE
from services import board_glyphs as BG
from services import board_lesson as BL
from services import board_summary as BS
from services import lecture_board as LB
from services import lesson_assets as LA
from services import mcp_bridge as MB
from services import xz_device

board_bp = Blueprint("board", __name__)


@board_bp.route("/api/board/state", methods=["GET"])
@require_auth
def board_state():
    since = request.args.get("since", default=0, type=int) or 0
    return jsonify({"success": True, "data": LB.get_state(g.user_id, since)})


@board_bp.route("/api/board/clear", methods=["POST"])
@require_auth
def board_clear():
    """用户点「擦黑板」＝结课彻底清场 + 后台生成课堂总结（2026-12-01 用户裁定）。

    区别于老师讲课中途的 board_clear 工具（轻擦，保留字幕/舞台/课件键）：
    这里走 hard_clear——字幕流、原理图舞台、课件键、会话键全部翻篇，下一堂课
    从头开始；同时把本课已落库的完整对话交给后台线程提炼提纲+问题笔记。
    擦板即时生效绝不等总结；登记/提炼失败只留痕，不阻断清场。"""
    uid = str(g.user_id)
    # 标题/学科归属要在清场前读板内上下文（hard_clear 会清 lesson_txt/lesson_kp）
    try:
        ctx = LB.get_summary_context(uid)
    except Exception as e:  # noqa: BLE001 取上下文失败不能把擦板带坑
        log.log("board_summary", "clear_prep", "warning",
                {"uid": uid, "err": str(e)[:120]})
        ctx = {}
    snap = LB.hard_clear(uid)
    # 会话键以 hard_clear 原子摘走的为准（评审 Major-2）：并发双擦只有先摘到的人
    # 拿得到键，第二次擦键已空不会重复起总结/重复入库；对话库存在擦板后读更简
    lk = str(snap.pop("session_key_popped", "") or "")
    conversation: list = []
    if lk:
        try:
            conversation = BS.load_conversation(uid, lk)
        except Exception as e:  # noqa: BLE001
            log.log("board_summary", "load", "fail",
                    {"uid": uid, "lk": lk, "err": str(e)[:120]})
    if conversation:
        lesson_id = ctx.get("course_lesson_id")
        subject = BS.resolve_subject(uid, lesson_id, ctx.get("kp_id"))
        title = str(ctx.get("title") or "")
        try:
            BS.save_pending(uid, lk, lesson_id, subject, title)
            threading.Thread(target=BS.build_and_store,
                             args=(uid, lk, conversation, lesson_id, subject, title),
                             daemon=True, name="board-summary").start()
            snap["summary_key"] = lk   # 前端拿它轮询 /api/board/summary
        except Exception as e:  # noqa: BLE001 总结登记失败＝没总结，板照擦
            log.log("board_summary", "pending", "fail",
                    {"uid": uid, "lk": lk, "err": str(e)[:120]})
    return jsonify({"success": True, "data": snap})


@board_bp.route("/api/board/summary", methods=["GET"])
@require_auth
def board_summary_get():
    """查结课总结（擦板响应带 summary_key 时前端轮询，直到 status ≠ pending）。
    返回 {title, subject, outline_md, questions[], status, error_note}。"""
    lk = (request.args.get("lesson_key") or "").strip()
    if not lk:
        return jsonify({"success": False, "error": "缺少课键"})
    try:
        s = BS.get_summary(str(g.user_id), lk)
    except Exception as e:  # noqa: BLE001
        log.log("board_summary", "query", "fail", {"err": str(e)[:120]})
        return jsonify({"success": False, "error": "总结查询暂时不可用"})
    if s is None:
        return jsonify({"success": False, "error": "这堂课没有总结记录"})
    return jsonify({"success": True, "data": s})


# ---------------------------------------------------------------- 汉字笔画数据（Sitor 借鉴轮 Phase 0）
# 宿主页面 renderStage 前取标题字符笔画，经 simDoc 注入 window.__GLYPHS 供舞台逐笔
# 写标题（舞台 iframe sandbox 无 same-origin，自身不可 fetch，只能宿主取数注入）。

@board_bp.route("/api/board/glyphs", methods=["GET"])
@require_auth
def board_glyphs():
    text = request.args.get("text", default="", type=str) or ""
    return jsonify({"success": True,
                    "data": {"glyphs": BG.get_glyphs(text[:40])}})


# ---------------------------------------------------------------- 「AI老师讲」多入口指派（v0.2.8）
# 入口按钮（错题行/知识点卡/判分结果）先 POST 记指派再跳黑板页；黑板页 GET 到指派
# 后弹提示条并自动开课；老师首次 get_lesson_material 拿到注入指导语（一次性消费）。

_ASSIGN_LABEL_MAX = 24  # 提示条标题限长（题干压成一行后的字符数）
_ASSIGN_MD_RE = re.compile(r"[#*`$\n\r\t]+")


def _assign_label(stem: str) -> str:
    """题干→提示条短标题：剥 MD/LaTeX 记号后截断（与前端讲解错题标签同口径）。"""
    s = _ASSIGN_MD_RE.sub(" ", str(stem or "")).strip()
    return (s[:_ASSIGN_LABEL_MAX] + "…") if len(s) > _ASSIGN_LABEL_MAX else s



@board_bp.route("/api/board/assign", methods=["POST"])
@require_auth
def board_assign():
    """记指派：body {kind:'error', error_id} / {kind:'kp', kp_id} /
    {kind:'text', text}（课文框选原文，追问笔记树轮 2026-11-12） /
    {kind:'lesson', lesson_id}（整堂课时指派，目标导向课程轮）。
    error/kp/lesson 归属校验走素材唯一实现（错题 error_explain_pack / 知识点
    kp_teach_pack / 课时 LB.lesson_teach_pack），
    查无此料即拒，不在指派层另开 SQL；text 无归属问题（文本来自本人页面操作）。
    body 可选 course_key：入口已有微课键时直接携带（G1b 实验预生成映射地基），
    不传则按 kp/错题锚反查最新非忙微课，查不到不派。"""
    body = request.get_json(silent=True) or {}
    kind = str(body.get("kind") or "").strip().lower()
    if kind == "error":
        try:
            eid = int(body.get("error_id"))
        except (TypeError, ValueError, OverflowError):   # 1e999→inf 抛 OverflowError，入口口径齐（评审 Minor-3）
            return jsonify({"success": False, "error": "error_id 非法"})
        try:
            from routes_micro_course import error_explain_pack
            pack = error_explain_pack(str(g.user_id), eid)
        except Exception as e:  # noqa: BLE001 入口异常不能把页面带坑
            log.log_error("xz_board", "board_assign", f"uid={g.user_id} err={e}")
            return jsonify({"success": False, "error": "错题素材读取失败，稍后再试"})
        if not pack:
            return jsonify({"success": False, "error": "没找到这道错题（或它不属于你）"})
        a = LB.set_assign(g.user_id, "error", eid, _assign_label(pack.get("stem") or ""))
        # G2 课级统一资产（2026-11-19 用户裁定：起课全量自动生成）：规划+逐张
        # 生成全在后台链，失败静默留痕，讲课照常回落讲义卡链
        try:
            LA.open_for_assign(str(g.user_id), "error", eid, a["label"])
        except Exception as e:  # noqa: BLE001
            log.log_error("xz_board", "asset_open", f"uid={g.user_id} err={e}")
        return jsonify({"success": True, "data": {"kind": "error", "label": a["label"]}})
    if kind == "kp":
        try:
            kpid = int(body.get("kp_id"))
        except (TypeError, ValueError, OverflowError):
            return jsonify({"success": False, "error": "kp_id 非法"})
        try:
            from routes_micro_course import kp_teach_pack
            pack = kp_teach_pack(g.user_id, kpid)
        except Exception as e:  # noqa: BLE001
            log.log_error("xz_board", "board_assign", f"uid={g.user_id} err={e}")
            return jsonify({"success": False, "error": "知识点素材读取失败，稍后再试"})
        if not pack:
            return jsonify({"success": False, "error": "没找到这个知识点（或它不属于你）"})
        a = LB.set_assign(g.user_id, "kp", kpid, _assign_label(pack["name"]))
        try:   # G2：kp 指派走统一资产链（同 key 已有资产行在 plan_and_open 内复用不重开）
            LA.open_for_assign(str(g.user_id), "kp", kpid, a["label"])
        except Exception as e:  # noqa: BLE001
            log.log_error("xz_board", "asset_open", f"uid={g.user_id} err={e}")
        return jsonify({"success": True, "data": {"kind": "kp", "label": a["label"]}})
    if kind == "text":
        # 课文阅读「请老师讲课」：选中原文直接作题目（限 600 字防超长把指导语撑爆）；
        # id 存文本稳定哈希（md5 前 6 字节，跨进程/重启同源可去重；built-in hash 有随机盐不可用），
        # 供统一资产链（LA.open_for_assign）同源去重：同文再点复用已有资产行
        text = str(body.get("text") or "").strip()
        if not text:
            return jsonify({"success": False, "error": "text 不能为空"})
        text = text[:600]
        tid = int.from_bytes(hashlib.md5(text.encode("utf-8")).digest()[:6], "big") or 1
        a = LB.set_assign(g.user_id, "text", tid, _assign_label(text), raw_text=text)
        try:   # G2：框选文本也走统一资产链（旧实验缺失痛点一并解决：模型自行规划）
            LA.open_for_assign(str(g.user_id), "text", tid, a["label"], raw_text=text)
        except Exception as e:  # noqa: BLE001
            log.log_error("xz_board", "asset_open", f"uid={g.user_id} err={e}")
        return jsonify({"success": True, "data": {"kind": "text", "label": a["label"]}})
    if kind == "lesson":
        # 目标导向课程「让 AI 老师讲课」：指派整堂课时，课文素材不随指派存
        # （长文），老师取料时现走 lesson_teach_pack 注入指导语。
        # G2（2026-11-19 用户裁定）：课文课起课也全量自动准备视觉资产，
        # 实验内容由大模型针对课文重新设计（旧「故意不开舞台」决策退役）
        try:
            lid = int(body.get("lesson_id"))
        except (TypeError, ValueError, OverflowError):
            return jsonify({"success": False, "error": "lesson_id 非法"})
        try:
            pack = LB.lesson_teach_pack(str(g.user_id), lid)
        except Exception as e:  # noqa: BLE001 入口异常不能把页面带坑
            log.log_error("xz_board", "board_assign", f"uid={g.user_id} err={e}")
            return jsonify({"success": False, "error": "课文素材读取失败，稍后再试"})
        if not pack:
            return jsonify({"success": False, "error": "课文还没写成（或不存在/不属于你），先完成课文再请老师讲课"})
        a = LB.set_assign(g.user_id, "lesson", lid, _assign_label(pack["title"]))
        try:
            LA.open_for_assign(str(g.user_id), "lesson", lid, a["label"])
        except Exception as e:  # noqa: BLE001
            log.log_error("xz_board", "asset_open", f"uid={g.user_id} err={e}")
        return jsonify({"success": True, "data": {"kind": "lesson", "label": a["label"]}})
    return jsonify({"success": False, "error": "kind 只支持 error/kp/text/lesson"})


@board_bp.route("/api/board/assign", methods=["GET"])
@require_auth
def board_assign_get():
    """查当前指派（黑板页进页提示条/自动开课判断用，不消费）。"""
    a = LB.get_assign(g.user_id)
    data = {"kind": a["kind"], "id": a["id"], "label": a["label"]} if a else None
    return jsonify({"success": True, "data": {"assign": data}})


# ---------------------------------------------------------------- 课级统一资产（G2 2026-11-19）
# 面板/课文页共用清单读口（只回状态不回 content，生成期 3s 轻轮询数据源）；
# 投屏/重做/历史课文起工三个写口。content 读口复用既有用产物接口（投屏走
# state.anim，展示走各页 iframe），此处不重复大体积下发。

@board_bp.route("/api/lesson/assets", methods=["GET"])
@require_auth
def lesson_assets_list():
    """本课资产清单：?key=<asset_key> 或 ?lid=<course_lessons.id>（课文页用）。"""
    key = str(request.args.get("key") or "").strip()
    lid = request.args.get("lid", type=int)
    if not key and lid:
        key = f"lesson:{lid}"
    if not key:
        return jsonify({"success": False, "error": "缺少资产键"})
    try:  # 孤儿续产搭便车（2026-11-26 实弹）：重启掉线程的 planned/generating
        LA.resume_stale(str(g.user_id), key)   # 行由轮询顺手接手，失败不拦读
    except Exception:  # noqa: BLE001
        pass
    return jsonify({"success": True,
                    "data": {"asset_key": key, "items": LA.list_view(str(g.user_id), key)}})


@board_bp.route("/api/lesson/assets/detail", methods=["GET"])
@require_auth
def lesson_assets_detail():
    """课文页只读卡片：整行含 content（面板轻轮询走 list_view 不含 content，
    这里一次性给全，量小：一课≤3 张）；只回展示必需字段，material 不外泄。"""
    key = str(request.args.get("key") or "").strip()
    lid = request.args.get("lid", type=int)
    if not key and lid:
        key = f"lesson:{lid}"
    if not key:
        return jsonify({"success": False, "error": "缺少资产键"})
    try:  # 课文页轮询同口续产（与 list 共用一套闸，重复触发白返）
        LA.resume_stale(str(g.user_id), key)
    except Exception:  # noqa: BLE001
        pass
    items = [{"id": x["id"], "kind": x["kind"], "aidx": x["aidx"], "title": x["title"],
              "state": x["state"], "error": x["error"], "content": x["content"]}
             for x in LA.rows(str(g.user_id), key)]
    return jsonify({"success": True, "data": {"asset_key": key, "items": items}})


@board_bp.route("/api/lesson/assets/refresh", methods=["POST"])
@require_auth
def lesson_assets_refresh():
    """单张「重做」（只覆盖同一行资产，不新增）；deep=true 开思考深度重画。"""
    body = request.get_json(silent=True) or {}
    try:
        aid = int(body.get("id"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"success": False, "error": "id 非法"})
    r = LA.refresh_one(str(g.user_id), aid, deep=bool(body.get("deep")))
    if not r.get("started"):
        msg = {"missing": "没找到这项资产（或它不属于你）",
               "busy": "这项正在生成中，稍安勿躁"}.get(r.get("reason"), "暂时无法重做")
        return jsonify({"success": False, "error": msg})
    return jsonify({"success": True, "data": {"id": aid}})


@board_bp.route("/api/lesson/assets/open", methods=["POST"])
@require_auth
def lesson_assets_open():
    """历史课文页手动「生成本课资产」：已有行直接回清单，没有则起工。"""
    body = request.get_json(silent=True) or {}
    try:
        lid = int(body.get("lid"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"success": False, "error": "lid 非法"})
    r = LA.open_for_assign(str(g.user_id), "lesson", lid, "")
    # plan_and_open 的防抖走 reused 标志不带 reason——路由层归一成 reason 透给前端
    # 如实播报（2026-11-26：课文页「点了没反应」修复配套，前端据此区分开轮/提示）；
    # opening=后台规划在飞行未落地，前端继续「规划中」等行；reused/exists=行已在库直接出清单
    reused = r.get("reused")
    reason = r.get("reason") or ("opening" if reused == "opening" else
                                 "reused" if reused else "")
    return jsonify({"success": True,
                    "data": {"started": bool(r.get("started")), "reason": reason,
                             "items": LA.list_view(str(g.user_id), f"lesson:{lid}")}})


@board_bp.route("/api/board/anim/project", methods=["POST"])
@require_auth
def board_anim_project():
    """把一个 ready 原理图资产投屏进舞台（面板点卡片）；旧在飞产物由令牌自然丢弃。"""
    body = request.get_json(silent=True) or {}
    try:
        aid = int(body.get("asset_id"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"success": False, "error": "asset_id 非法"})
    r = LB.project_asset(str(g.user_id), aid)
    if not r.get("ok"):
        msg = {"invalid": "这张图还没准备好（只有生成完成的原理图能投屏）"}.get(
            r.get("reason"), "投屏失败")
        return jsonify({"success": False, "error": msg})
    # 评审 N-4：走 LB 公开出口 get_state（since_rev=0 必回全量快照，投屏后 rev≥1），
    # 不再在路由层拼 LB._lock/_board/_snapshot 三个内部件（避免快照剔离/建板前置条件漂移时静默失效）
    return jsonify({"success": True, "data": LB.get_state(str(g.user_id), 0)})


# ---------------------------------------------------------------- 小智 MCP 接入配置（2026-11-05 设置页）
# 单桥设计：最后一次「连接」生效，绑定黑板归属为点连接的用户；status 只回脱敏地址。

@board_bp.route("/api/board/mcp/status", methods=["GET"])
@require_auth
def mcp_status():
    return jsonify({"success": True, "data": MB.status()})


@board_bp.route("/api/board/mcp/connect", methods=["POST"])
@require_auth
def mcp_connect():
    body = request.get_json(silent=True) or {}
    ok, message = MB.connect(body.get("endpoint", ""), g.username)
    # pmUtil.postJSON 双层契约：失败文案走 error 字段（前端抛为异常消息）
    if not ok:
        return jsonify({"success": False, "error": message, "data": MB.status()})
    return jsonify({"success": True, "data": MB.status()})


@board_bp.route("/api/board/mcp/disconnect", methods=["POST"])
@require_auth
def mcp_disconnect():
    ok, message = MB.disconnect()
    return jsonify({"success": ok, "message": message, "data": MB.status()})


# ---------------------------------------------------------------- 小智设备账号级绑定（2026-11-05）
# 身份跟账号走：设置页生成虚拟小智/绑真 ESP32；EXE 领身份上课；失败文案走 error 字段（pmUtil 双层契约）。

@board_bp.route("/api/board/xzdevice/status", methods=["GET"])
@require_auth
def xzdevice_status():
    return jsonify({"success": True, "data": xz_device.status(g.user_id)})


@board_bp.route("/api/board/xzdevice/generate", methods=["POST"])
@require_auth
def xzdevice_generate():
    ok, message = xz_device.generate(g.user_id)
    data = xz_device.status(g.user_id)
    data["message"] = message
    if not ok:
        return jsonify({"success": False, "error": message, "data": data})
    return jsonify({"success": True, "data": data})


@board_bp.route("/api/board/xzdevice/bind_real", methods=["POST"])
@require_auth
def xzdevice_bind_real():
    body = request.get_json(silent=True) or {}
    ok, message = xz_device.bind_real(g.user_id, body.get("mac", ""))
    data = xz_device.status(g.user_id)
    data["message"] = message
    if not ok:
        return jsonify({"success": False, "error": message, "data": data})
    return jsonify({"success": True, "data": data})


@board_bp.route("/api/board/xzdevice/recheck", methods=["POST"])
@require_auth
def xzdevice_recheck():
    ok, message = xz_device.recheck(g.user_id)
    data = xz_device.status(g.user_id)
    data["message"] = message
    if not ok:
        return jsonify({"success": False, "error": message, "data": data})
    return jsonify({"success": True, "data": data})


@board_bp.route("/api/board/xzdevice/unbind", methods=["POST"])
@require_auth
def xzdevice_unbind():
    ok, message = xz_device.unbind(g.user_id)
    return jsonify({"success": ok, "message": message, "data": xz_device.status(g.user_id)})


@board_bp.route("/api/board/xzdevice/identity", methods=["GET"])
@require_auth
def xzdevice_identity():
    # EXE 领身份：仅 bound 回 mac/client_uuid；旧包兼容也走此契约
    return jsonify({"success": True, "data": xz_device.identity(g.user_id)})


@board_bp.route("/api/board/xzdevice/migrate", methods=["POST"])
@require_auth
def xzdevice_migrate():
    body = request.get_json(silent=True) or {}
    ok, message = xz_device.migrate(g.user_id, body.get("mac", ""), body.get("client_uuid", ""))
    if not ok:
        return jsonify({"success": False, "error": message, "data": xz_device.identity(g.user_id)})
    return jsonify({"success": True, "data": xz_device.identity(g.user_id)})


# ---------------------------------------------------------------- 课堂字幕与课件归档（两段式版式轮）
# 数据契约沿用全站双层 {success, data}/{success, error}；EXE 上报失败必须静默，绝不阻断讲课。

_IMG_MIME = {
    ".png": ("image/png", False),
    ".pdf": ("application/pdf", False),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", True),
}


def _asset_secret() -> bytes:
    s = current_app.secret_key
    return s.encode() if isinstance(s, str) else (s or b"")


def _asset_sign(uid: str, rel: str, exp: int) -> str:
    msg = f"{uid}|{rel}|{exp}"
    return hmac.new(_asset_secret(), msg.encode(), hashlib.sha256).hexdigest()


def _asset_path(uid: str, rel: str):
    """把 rel 解析到 vault/<uid>/课件/<lesson_key>/文件名；不合闸一律 None。

    硬闸三层：uid 字符闸 + 课件键格式闸（^[0-9a-f]{16}$）+ 后缀白名单，
    另验证解析后仍在该用户 vault 目录内（防 .. 与符号链穿越）。
    """
    if not BL.valid_uid(uid) or not rel:
        return None
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p not in ("", ".")]
    if len(parts) != 3 or parts[0] != "课件" or not BL.valid_key(parts[1]):
        return None
    name = parts[2]
    if name != Path(name).name or name.startswith("."):
        return None
    ext = Path(name).suffix.lower()
    if ext not in _IMG_MIME:
        return None
    root = (VAULT_DIR / str(uid)).resolve()
    p = (root / "课件" / parts[1] / name).resolve(strict=False)
    if root not in p.parents or not p.is_file():
        return None
    return p


@board_bp.route("/api/board/speech", methods=["POST"])
@require_auth
def board_speech():
    """EXE 虚拟小智上报一句口播（role=teacher 云端 tts sentence / student stt）。

    不做「必须处于上课中」硬拦：只有课中 EXE 才会上报，服务端拦不到也无害；
    黑板内存没初始化时 append_speech 会自行建板（与写卡同一入口）。
    """
    body = request.get_json(silent=True) or {}
    line = LB.append_speech(g.user_id, body.get("role"), body.get("text"))
    if line is None:
        return jsonify({"success": False, "error": "字幕无效：role 要 teacher/student，text 不能为空"})
    # 逐句落库（结课总结轮 2026-12-01）：内存字幕只活 400 条滚动，完整对话靠这里
    # 持久化；会话键取字幕行同行携带的 sk（与发号同锁原子，评审 Minor-4），pop 后
    # 存储行与回包都不留痕；best-effort，失败不打断上报（persist_line 内部已留痕）
    sk = line.pop("sk", "") or ""
    BS.persist_line(str(g.user_id), sk, line["id"], line["role"], line["text"])
    return jsonify({"success": True, "data": line})


@board_bp.route("/api/board/slide_image", methods=["POST"])
@require_auth
def board_slide_image():
    """前端把一页定稿板书（图 + 烧进去的讲稿）合成 PNG 上传 → 落 vault + micro_scenes。

    body: {lesson_key?, image_b64, caption?, title?, plot_json?, source_error_id?}
    前端逐张串行上传（页序 seq 由服务端 max+1，撞车重试）。单页 PNG 上限 2MB（服务层闸）。
    """
    body = request.get_json(silent=True) or {}
    lk = (body.get("lesson_key") or "").strip() or (LB.get_lesson_key(g.user_id) or "")
    if not BL.valid_key(lk):
        return jsonify({"success": False, "error": "课件键非法：要 16 位小写十六进制"})
    b64 = body.get("image_b64") or ""
    if isinstance(b64, str) and b64.startswith("data:"):
        b64 = b64.split(",", 1)[-1]
    try:
        raw = base64.b64decode(b64)
    except Exception:  # noqa: BLE001
        return jsonify({"success": False, "error": "图片不是合法 base64"})
    r = BL.append_slide(g.user_id, lk, body.get("plot_json"), body.get("caption") or "",
                        raw, body.get("title") or "", body.get("source_error_id"),
                        # 课文归属优先用上传页自带（outbox 条目在擦板前定格，评审
                        # Major-3：结课擦板清了 lesson_txt，擦后才入库的页不回丢）
                        course_lesson_id=(body.get("course_lesson_id")
                                          or LB.get_course_lesson_id(str(g.user_id))))
    if not r.get("success"):
        return jsonify({"success": False, "error": r.get("error") or "课件页入库失败"})
    return jsonify({"success": True, "data": {"lesson_key": lk, "seq": r["seq"],
                                             "image_rel": r["image_rel"],
                                             "pages": r["pages"],
                                             "deduped": bool(r.get("deduped"))}})


@board_bp.route("/api/board/outbox_drop", methods=["POST"])
@require_auth
def board_outbox_drop():
    """前端已把某页 PNG 传上来 → 回执删除 outbox 条目（否则下次轮询又重传一次）。

    只有 slide_image 入库成功才回执（上传失败保留在件箱，下一轮重试）。
    """
    body = request.get_json(silent=True) or {}
    oids = body.get("oids") or []
    if not isinstance(oids, list):
        return jsonify({"success": False, "error": "oids 要写成数组"})
    return jsonify({"success": True, "data": {"remaining": LB.drop_outbox(g.user_id, oids)}})


@board_bp.route("/api/board/archive", methods=["POST"])
@require_auth
def board_archive():
    """收课（下课/擦板且出件箱已排空）：最后一张挂着讲稿窗的图先闭窗，再补标题定档。"""
    body = request.get_json(silent=True) or {}
    lk = (body.get("lesson_key") or "").strip() or (LB.get_lesson_key(g.user_id) or "")
    if not BL.valid_key(lk):
        return jsonify({"success": False, "error": "本课还没画图，没有可收的课件"})
    LB.close_caption(g.user_id)
    r = BL.close_course(g.user_id, lk, body.get("title") or "")
    if not r.get("success"):
        return jsonify({"success": False, "error": r.get("error") or "收课失败"})
    return jsonify({"success": True, "data": {"lesson_key": lk, "title": r["title"],
                                             "pages": r["pages"]}})


@board_bp.route("/api/board/close_caption", methods=["POST"])
@require_auth
def board_close_caption():
    """下课第一步：只给还挂着讲稿窗的那张图闭窗定稿（进 outbox），不收课。

    前端顺序必须是 close_caption → 逐张出 PNG 上传 slide_image → archive 收课：
    archive 会立刻定档，而最后一页的 PNG 只有浏览器渲染得出来，不能等它。
    """
    return jsonify({"success": True, "data": LB.close_caption(g.user_id)})


@board_bp.route("/api/board/lesson", methods=["GET"])
@require_auth
def board_lesson():
    """本课课件页列表（黑板页「本课课件」抽屉）。不传 lesson_key 那么用当前板的课键。"""
    lk = (request.args.get("lesson_key") or "").strip() or (LB.get_lesson_key(g.user_id) or "")
    if not BL.valid_key(lk):
        return jsonify({"success": True, "data": {"lesson_key": None, "pages": 0, "slides": []}})
    course = BL.get_course(g.user_id, lk) or {}
    slides = []
    for s in BL.list_slides(g.user_id, lk):
        s.pop("image_path", None)          # 绝对路径不出服务，预览走签名 asset
        s.pop("plot_spec", None)           # 抽屉只展示图与讲稿，不回传绘图为份 spec
        s["has_image"] = bool(s.get("image_rel"))
        slides.append(s)
    return jsonify({"success": True, "data": {
        "lesson_key": lk, "title": course.get("title") or "", "status": course.get("status") or "",
        "export_rel": course.get("export_rel") or "", "pages": len(slides), "slides": slides}})


@board_bp.route("/api/board/lessons", methods=["GET"])
@require_auth
def board_lessons():
    """本账号的课件列表（备课入口与「已备好一节课」提示条数据源）。"""
    return jsonify({"success": True, "data": {"lessons": BL.list_lessons(g.user_id)}})


@board_bp.route("/api/board/lesson_courses", methods=["GET"])
@require_auth
def board_lesson_courses():
    """某堂目标导向课文的历史课件（画图硬纪律轮 2026-11-18，用户裁定：
    上完课生成的课件要回到课程页可见，用户才知道自己上过这节课）。"""
    lid = (request.args.get("lesson_id") or "").strip()
    if not lid.isdigit():
        return jsonify({"success": False, "error": "lesson_id 必须是数字"}), 400
    return jsonify({"success": True, "data": {
        "courses": BL.list_lesson_courses(str(g.user_id), lid)}})


@board_bp.route("/api/board/prep", methods=["POST"])
@require_auth
def board_prep():
    """黑板页「请老师备课」的自写主题分支（与语音工具 lesson_prepare 同一底层实现）。

    body: {topic, subject?}。只做建课行 + 派后台线程（LLM 全在线程里），秒回课键；
    黑板页靠 /api/board/lessons 轮询出「已备好一节课」提示条。命中已有知识点则走 kp 轨。
    """
    body = request.get_json(silent=True) or {}
    try:
        from routes_micro_course import prep_topic_course
        r = prep_topic_course(str(g.user_id), body.get("topic"), body.get("subject") or "")
    except Exception as e:  # noqa: BLE001 开工异常不能把黑板页带坑
        log.log_error("xz_board", "board_prep", f"uid={g.user_id} err={e}")
        return jsonify({"success": False, "error": "备课暂时开不了工，稍后再试"})
    if not r.get("success"):
        return jsonify({"success": False, "error": r.get("error") or "备课开工失败"})
    return jsonify({"success": True, "data": r})


@board_bp.route("/api/board/adopt", methods=["POST"])
@require_auth
def board_adopt():
    """接一节备好的课来上：把本课课件键指到该课，之后画的板书页存进同一门课。

    只接「已存在且不在生成中」的课：micro_scenes 的 UNIQUE(course_id, seq) 是板书页
    追加与大纲逐页插页共用的，生成中接单会撞页序。返回最新板 state（前端 paint 直接吃）。
    """
    body = request.get_json(silent=True) or {}
    lk = str(body.get("lesson_key") or "").strip().lower()
    if not BL.valid_key(lk):
        return jsonify({"success": False, "error": "课件键非法：要 16 位小写十六进制"})
    course = BL.get_course(g.user_id, lk)
    if not course:
        return jsonify({"success": False, "error": "没找到这份课件（或它不属于你）"})
    if course["status"] in ("generating", "regenerating"):
        return jsonify({"success": False, "error": "这节课还在生成中，备好后再来上"})
    return jsonify({"success": True, "data": LB.set_lesson_key(g.user_id, lk)})


@board_bp.route("/api/board/export", methods=["POST"])
@require_auth
def board_export():
    """导出本课课件为 PDF/PPTX（用已归档的 PNG 拼装），回签名下载 URL。"""
    body = request.get_json(silent=True) or {}
    lk = (body.get("lesson_key") or "").strip() or (LB.get_lesson_key(g.user_id) or "")
    if not BL.valid_key(lk):
        return jsonify({"success": False, "error": "本课还没有课件页可导出"})
    r = BX.export(g.user_id, lk, body.get("fmt") or "pdf", body.get("title") or "")
    if not r.get("success"):
        return jsonify({"success": False, "error": r.get("error") or "导出失败"})
    exp = int(time.time()) + 3600
    token = _asset_sign(g.user_id, r["rel"], exp)
    url = (f"/api/board/asset?u={g.user_id}&rel={r['rel']}"
           f"&exp={exp}&t={token}&dl=1")
    return jsonify({"success": True, "data": {"rel": r["rel"], "name": r["name"],
                                             "fmt": r["fmt"], "pages": r["pages"],
                                             "with_text": r.get("with_text"), "url": url}})


@board_bp.route("/api/board/asset/sign", methods=["GET"])
@require_auth
def board_asset_sign():
    """给某件课件产物（PNG/PDF/PPTX）签发 60 分钟访问 token（图片/下载链接带不了 Authorization）。"""
    rel = (request.args.get("rel") or "").strip()
    p = _asset_path(g.user_id, rel)
    if p is None:
        return jsonify({"success": False, "error": "路径非法（仅本用户 vault 课件目录）"})
    exp = int(time.time()) + 3600
    return jsonify({"success": True, "data": {"u": g.user_id, "rel": rel, "exp": exp,
                                             "t": _asset_sign(g.user_id, rel, exp)}})


@board_bp.route("/api/board/asset", methods=["GET"])
def board_asset():
    """签名 token 鉴权的课件产物下载（无 Authorization 头，供 <img> 与 <a download> 直用）。"""
    u = (request.args.get("u") or "").strip()
    rel = (request.args.get("rel") or "").strip()
    t = (request.args.get("t") or "").strip()
    try:
        exp = int(request.args.get("exp") or "0")
    except ValueError:
        exp = 0
    if not u or not rel or not t or exp <= 0:
        return jsonify({"error": "签名参数缺失"}), 400
    if exp < int(time.time()):
        return jsonify({"error": "签名已过期，请重新打开课件抽屉"}), 401
    if not hmac.compare_digest(_asset_sign(u, rel, exp), t):
        return jsonify({"error": "签名无效"}), 403
    p = _asset_path(u, rel)
    if p is None:
        return jsonify({"error": "文件不存在"}), 404
    mime, force_dl = _IMG_MIME[p.suffix.lower()]
    return send_file(str(p), mimetype=mime, as_attachment=force_dl or (request.args.get("dl") == "1"),
                     download_name=p.name, conditional=True)


# ---------------------------------------------------------------- 黑板「原理图」按需生成（Demo 轮 2026-11-09）
# 入口在黑板页「板·书」区顶部；方法论移植自开源项目 html-explainer（模型写自包含
# HTML 画面而非生成像素），实现与产物校验链见 services/board_explainer。
# POST 开工秒回作业（后台线程跑 LLM，同备课异步模式），GET 轮询终态。

@board_bp.route("/api/board/explain", methods=["POST"])
@require_auth
def board_explain():
    """点一下：把当前课堂信息交给大模型，产一页可交互的原理图 HTML。

    body 可选 {refresh: true}：跳过库复用、开思考模式深度重画（更慢、更耗积分，
    成本优化轮 2026-11-10 用户裁定规则 1）；缺省非 refresh 时同课已有库产物秒回。
    """
    body = request.get_json(silent=True) or {}
    refresh = bool(body.get("refresh"))
    try:
        r = BE.start(g.user_id, refresh=refresh)
    except Exception as e:  # noqa: BLE001 开工异常不能把黑板页带坑（同 board_prep 纪律）
        log.log_error("xz_board", "board_explain", f"uid={g.user_id} err={e}")
        return jsonify({"success": False, "error": "原理图暂时开不了工，稍后再试"})
    if not r.get("success"):
        return jsonify({"success": False, "error": r.get("error") or "开工位失败"})
    return jsonify({"success": True, "data": {"job": r["job"],
                                              "reused": r.get("reused") or False}})


@board_bp.route("/api/board/explain/latest", methods=["GET"])
@require_auth
def board_explain_latest():
    """查本课库中最新原理图产物（重启/换浏览器进页秒出旧图）；无则 data.job=None。"""
    j = BE.latest(g.user_id)
    return jsonify({"success": True, "data": {"job": j}})


@board_bp.route("/api/board/explain/versions", methods=["GET"])
@require_auth
def board_explain_versions():
    """本课历史版本档案（回看旧版入口，纯读库零外呼）：最新在前，含 thinking 标记。"""
    return jsonify({"success": True, "data": {"versions": BE.versions(g.user_id)}})


@board_bp.route("/api/board/explain/version/<int:seq>", methods=["GET"])
@require_auth
def board_explain_version(seq):
    """看指定旧版产物（零外呼零扣分）；无此版→错误。"""
    j = BE.view(g.user_id, int(seq))
    if j is None:
        return jsonify({"success": False, "error": "该版本不存在或已过期"}), 404
    return jsonify({"success": True, "data": {"job": j}})


@board_bp.route("/api/board/explain/promote", methods=["POST"])
@require_auth
def board_explain_promote():
    """旧版设为当前版：库内拷贝成新版本（不碰 LLM、零扣分零外呼）。body {seq}。"""
    body = request.get_json(silent=True) or {}
    seq = body.get("seq")
    # bool 是 int 子类（评审 Nit）：{"seq": true} 不得穿透成 promote 版 1
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        return jsonify({"success": False, "error": "缺少版本号 seq"})
    r = BE.promote(g.user_id, seq)
    if not r.get("success"):
        return jsonify({"success": False, "error": r.get("error") or "切换失败"})
    return jsonify({"success": True, "data": {"seq": r.get("seq"),
                                              "noop": bool(r.get("noop"))}})


@board_bp.route("/api/board/explain/<job_id>", methods=["GET"])
@require_auth
def board_explain_job(job_id):
    """查作业状态：generating / done（带 title+html+warning）/ failed（带 error）。"""
    j = BE.get_job(g.user_id, (job_id or "").strip())
    if j is None:
        return jsonify({"success": False, "error": "作业不存在或已过期"})
    return jsonify({"success": True, "data": {"job": j}})


# ---------------------------------------------------------------- 框选快问（Sitor 借鉴轮 Phase 2）
# 白板页框选局部（板书卡/字幕行/图卡/舞台）→ 前端结构化取料（文本 + 已水合原图
# dataUrl，非像素截图：舞台 iframe sandbox 拍不到，且原图比截图更清晰）→ 本路由。
# 有图走视觉链 call_llm_vision（用户视觉端点不扣分→系统 VL 扣分，同一计费链），
# 视觉失败自动降级纯文本；无图直接文本链。只答短话，不动黑板状态。

_QA_Q_MAX = 500            # 问题长度闸（超限截断，不拒）
_QA_TEXTS_MAX = 12         # 框选文本条数上限（防整屏粘贴灌大 prompt）
_QA_TEXT_MAX = 500         # 单条文本截断（前端只送 ≤300，此为后端防御闸：
                           # 12×500=6000 才触总量闸，直连调用方灌文本也被拦）
_QA_TEXT_TOTAL_MAX = 4000  # 文本总量闸
_QA_IMG_MAX = 3            # 图片张数上限
_QA_B64_MAX = 1_500_000    # 单张 base64 字符上限（约 1.1MB 原图，防超大图打爆请求）
_QA_MIME_OK = {"image/png", "image/jpeg", "image/webp"}
_QA_ANSWER_MAX = 400       # 回传答案截断（提示词限 180 字，此为保险闸）


def _qa_build_prompt(q: str, texts: list, stage: dict) -> str:
    """快问提示词：素材 + 问题 + 短答纪律。文本轨与视觉轨共用（视觉轨图在
    images 参数里另走多模态消息，文本素材仍进本串）。"""
    parts = ["你是学生身边的老师。学生在黑板上框选了正在讲的内容局部，"
             "快速提了一个问题。只根据下面提供的素材回答；素材里没有"
             "学生所问的内容时，诚实说「这块黑板上没讲到」并建议继续跟着"
             "课程听，不要编造。用口语化中文，不超过 180 字，不需要复述素材。\n"]
    if stage:
        st = str(stage.get("title") or "")[:60]
        sc = str(stage.get("caption") or "")[:80]
        if st or sc:
            parts.append(f"【舞台进行中】标题：{st or '（无）'}；当前步：{sc or '（无）'}\n")
    if texts:
        parts.append("【框选到的文字】\n" + "\n".join(texts) + "\n")
    else:
        parts.append("【框选到的文字】（无文字，可能只框到了图）\n")
    parts.append(f"【学生的问题】{q}\n回答：")
    return "".join(parts)


@board_bp.route("/api/board/quick_ask", methods=["POST"])
@require_auth
def board_quick_ask():
    """黑板框选快问：{q, texts, images, stage} → {answer}。同步短调用（timeout 60），
    不进黑板 rev 状态机、不写任何课级数据。"""
    body = request.get_json(silent=True) or {}
    q = str(body.get("q") or "").strip()[:_QA_Q_MAX]
    if not q:
        return jsonify({"success": False, "error": "问题不能为空"})
    raw_texts = body.get("texts") if isinstance(body.get("texts"), list) else []
    texts = []
    for t in raw_texts[:_QA_TEXTS_MAX]:
        s = re.sub(r"\s+", " ", str(t or "")).strip()[:_QA_TEXT_MAX]
        if s:
            texts.append(s)
    texts = texts[:_QA_TEXTS_MAX]
    total = sum(len(t) for t in texts)
    if total > _QA_TEXT_TOTAL_MAX:
        return jsonify({"success": False, "error": "框选内容太多，请缩小选区"})
    raw_imgs = body.get("images") if isinstance(body.get("images"), list) else []
    imgs = []
    for im in raw_imgs[:_QA_IMG_MAX]:   # 只收白名单 mime + 限长的合法 b64，垃圾项静默丢
        if not isinstance(im, dict):
            continue
        mime = str(im.get("mime") or "")
        b64 = str(im.get("b64") or "")
        if mime in _QA_MIME_OK and 0 < len(b64) <= _QA_B64_MAX:
            imgs.append({"mime": mime, "b64": b64})
    stage = body.get("stage") if isinstance(body.get("stage"), dict) else {}
    prompt = _qa_build_prompt(q, texts, stage)
    uid = str(g.user_id)
    scene = "黑板框选快问"
    answer = None
    used_vision = False
    if imgs:
        try:
            from llm_provider_factory import call_llm_vision  # 延迟导入避免启动环（同 _call_vision 约定）
            answer = call_llm_vision(uid, prompt, imgs, scene=scene)
            used_vision = True
        except cr.InsufficientCreditsError as e:
            # 积分不足是业务拦截，不降级（降级文本轨同样要扣分，不能绕闸）
            return jsonify({"success": False, "error": str(e),
                            "credits_insufficient": True,
                            "credit_balance": e.balance}), 402
        except Exception as e:  # noqa: BLE001 视觉失败降级纯文本轨（同考卷看图出题先例）
            log.log_error("xz_board", "quick_ask_vision_fallback", f"uid={uid} err={e}")
            answer = None
    if answer is None:
        try:
            from llm_provider_factory import call_llm_for_user
            answer = call_llm_for_user(uid, prompt, scene=scene, timeout=60,
                                       thinking="off")
        except cr.InsufficientCreditsError as e:
            return jsonify({"success": False, "error": str(e),
                            "credits_insufficient": True,
                            "credit_balance": e.balance}), 402
        except Exception as e:  # noqa: BLE001 不透传内部异常原文（同 bridge P3 纪律）
            log.log_error("xz_board", "quick_ask", f"uid={uid} err={e}")
            return jsonify({"success": False, "error": "暂时答不上来，稍后再试"})
    if not answer or str(answer).startswith("LLM调用失败"):
        log.log_error("xz_board", "quick_ask_llm_fail", f"uid={uid} ans={str(answer)[:120]}")
        return jsonify({"success": False, "error": "暂时答不上来，稍后再试"})
    answer = str(answer).strip()[:_QA_ANSWER_MAX]
    log.log("xz_board", "quick_ask", "success",
            {"uid": uid, "vision": used_vision, "n_texts": len(texts),
             "n_imgs": len(imgs), "ans_len": len(answer)})
    return jsonify({"success": True, "data": {"answer": answer,
                                              "used_vision": used_vision}})


# ---------------------------------------------------------------- 检查点作答判分（Sitor 借鉴轮 Phase 3）
# 题卡在宿主层渲染（快照里只有题/选项，无 answer），学生点选项走本路由；
# 判分权威全在服务端（LB.checkpoint_answer），前端拿到 correct+answer 后
# 高亮反馈并 postMessage mc-branch 让舞台画对应分支板书。

_CK_REASON_MSG = {          # reason → 学生可读拒因（不外泄内部结构）
    "notready": "舞台还没就绪，稍后再答",
    "range": "这道题已经不在台上了",
    "nock": "这一步没有检查点题目",
    "answered": "这道检查点已经答过了",
    "choice": "选项非法",
}


@board_bp.route("/api/board/checkpoint", methods=["POST"])
@require_auth
def board_checkpoint():
    """检查点作答：{step, choice} → {correct, answer}（答后才下发正确索引）。"""
    body = request.get_json(silent=True) or {}
    step, choice = body.get("step"), body.get("choice")
    if isinstance(step, bool) or not isinstance(step, int):
        return jsonify({"success": False, "error": "step 要是整数"})
    if isinstance(choice, bool) or not isinstance(choice, int):
        return jsonify({"success": False, "error": "choice 要是整数"})
    r = LB.checkpoint_answer(str(g.user_id), step, choice)
    if not r.get("ok"):
        return jsonify({"success": False,
                        "error": _CK_REASON_MSG.get(r.get("reason"), "作答失败")})
    return jsonify({"success": True,
                    "data": {"correct": r["correct"], "answer": r["answer"]}})
