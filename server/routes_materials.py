# -*- coding: utf-8 -*-
"""资料库 API 蓝图（2026-11-17 资料库×目标驱动学习增强 M1）。

设计权威源：docs/superpowers/specs/2026-11-17-material-goal-learning-design.md §6
- 响应统一 {success, data|error}（_ok/_err 现例），全部端点 @require_auth；
- 所有 SQL 一律 user_id 双条件隔离（service 层收口，蓝图不拼 SQL）；
- 上传 multipart（同 /api/vault/import 现例），即传即返 pending 行，前端轮询状态。
"""
from __future__ import annotations

from flask import Blueprint, g, request

from auth import require_auth
from logger_module import debug_logger as log
from routes_knowledge import _ok, _err
from services import material_service as ms

materials_bp = Blueprint("materials", __name__)


@materials_bp.route("/api/materials", methods=["GET"])
@require_auth
def list_materials():
    return _ok({"materials": ms.list_materials(g.user_id)})


@materials_bp.route("/api/materials", methods=["POST"])
@require_auth
def upload_material():
    f = request.files.get("file")
    if f is None:
        return _err("缺少 file 字段", 400)
    # source=conv_temp：对话临时附件（M2 新建目标对话框 📎 上传通道，白名单外一律当 upload）
    source = (request.form.get("source") or "upload").strip()
    if source not in ms.SOURCES:
        source = "upload"
    try:
        m, existed = ms.save_upload(str(g.user_id), f.filename, f.read(), source=source)
    except ValueError as e:
        return _err(str(e), 400)
    except Exception as e:  # noqa: BLE001
        log.log_error("material", "upload", e, {"uid": str(g.user_id)})
        return _err(f"资料入库失败: {e}", 500)
    log.log_success("material", "upload", {"uid": str(g.user_id), "mid": m["id"],
                                           "dedup": existed})
    return _ok({"material": m, "dedup": existed})


@materials_bp.route("/api/materials/<int:mid>", methods=["GET"])
@require_auth
def material_detail(mid):
    m = ms.get_material(mid, g.user_id, with_text=True)
    if not m:
        return _err("资料不存在", 404)
    m["ref_count"] = ms.reference_count(mid, g.user_id)
    return _ok({"material": m})


@materials_bp.route("/api/materials/<int:mid>", methods=["PUT"])
@require_auth
def rename_material(mid):
    body = request.get_json(silent=True) or {}
    try:
        if not ms.update_title(mid, str(g.user_id), body.get("title", "")):
            return _err("资料不存在", 404)
    except ValueError as e:
        return _err(str(e), 400)
    return _ok({"material": ms.get_material(mid, g.user_id)})


@materials_bp.route("/api/materials/<int:mid>", methods=["DELETE"])
@require_auth
def delete_material(mid):
    try:
        if not ms.delete(mid, g.user_id):
            return _err("资料不存在", 404)
    except ValueError as e:
        return _err(str(e), 409)
    log.log_success("material", "delete", {"uid": str(g.user_id), "mid": mid})
    return _ok()


@materials_bp.route("/api/materials/<int:mid>/retry", methods=["POST"])
@require_auth
def retry_material(mid):
    try:
        m = ms.retry(mid, str(g.user_id))
    except ValueError as e:
        return _err(str(e), 409)
    if not m:
        return _err("资料不存在", 404)
    return _ok({"material": m})
