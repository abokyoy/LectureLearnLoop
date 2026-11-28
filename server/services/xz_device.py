# -*- coding: utf-8 -*-
"""小智设备账号级绑定（2026-11-05 用户裁定：身份跟账号走，不跟电脑走）。

两条路径（与用户对齐）：
1. 生成虚拟小智：服务端凭空造一台"虚拟 ESP32"（随机种子派生 MAC），向小智云
   OTA 注册拿 6 位激活码，用户去 xiaozhi.me 控制台输码认领；轮询复查——注册
   响应从 activation.code 变为 websocket.url 即视为激活成功入档。
   ⚠ "凭空造机"能力源码出处：desktop/xz_voice.js `_otaBody()/register()`
   （APK XiaozhiDevice.java 同款做法，2026-11-05 真云实弹 L1-L8 ALL PASS：
   esp32s3 body、Activation-Version:1 头；云端只认 MAC 不验 Client-Id；
   MAC 必须冒号分隔格式否则云端 400）。本模块是该实证成果的服务端平移。
2. 绑定已有 ESP32：用户粘贴真设备 MAC，同一 OTA probe 验证——已激活
   （回 websocket）直接入档 bound；未激活则提示先完成设备侧激活。
   （此路径吸收小智音乐后台 devices.js 的"现成设备+认领"成熟实践，其
   v1.9.55 教训已记录：同一 MAC 多端在线会互相顶会话，EXE 侧做防乒乓熔断。）

存储：表 xz_user_device（user_id 主键，每账号至多一台；换绑须先解绑）。
EXE 通过 GET /api/board/xzdevice/identity 领身份，migrate 端点做存量一档迁移。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import uuid

import requests
from flask import current_app, has_app_context

from logger_module import debug_logger as log

OTA_URL = "https://api.tenclass.net/xiaozhi/ota/"
PROBE_TIMEOUT = 15  # 秒；小智云国内直连（真云实弹无需代理）

V_TYPE = ("virtual", "real")
V_STATE = ("pending_code", "bound")


def _now() -> str:
    return dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _conn():
    if has_app_context():
        return current_app.config["DB_CONN_FACTORY"]()
    from database import db_adapter
    import config
    return db_adapter.get_connection(str(config.DB_PATH))


# ---------------------------------------------------------------- MAC 工具

def norm_mac(raw: str) -> str:
    """任意写法 MAC → 'aa:bb:cc:dd:ee:ff' **小写**；非法返回空串。
    云端实测：必须冒号分隔，无冒号回 400（掉坑笔记 2026-11-05 实弹轮）。
    小写口径：本机已绑虚拟设备身份是 JS 派生的小写值（62:a9:76:…），
    云端对大小写敏感性未实证，存小写保证 OTA body 与历史绑定值字节一致；
    展示层自行 toUpperCase。"""
    hexs = re.sub(r"[^0-9a-fA-F]", "", raw or "")
    if len(hexs) != 12:
        return ""
    return ":".join(hexs[i:i + 2] for i in range(0, 12, 2)).lower()


def mac_from_seed(seed: str) -> str:
    """与 desktop/xz_voice.js macFromSeed 完全同款：md5(seed+'|xiaozhi-device-v1')，
    首字节 (b&0xFE)|0x02 置本地位。改一处必须两处同步（当前唯一调用方是本模块 generate）。"""
    d = hashlib.md5((seed + "|xiaozhi-device-v1").encode("utf-8")).digest()
    parts = []
    for i in range(6):
        b = d[i]
        if i == 0:
            b = (b & 0xFE) | 0x02
        parts.append("%02x" % b)
    return ":".join(parts)


# ---------------------------------------------------------------- OTA 探针

def build_ota_body(mac: str, client_uuid: str) -> dict:
    """照抄固件 board.cc GetJson（xz_voice.js _otaBody 实证版）。"""
    return {
        "version": 2,
        "language": "zh-CN",
        "flash_size": 16777216,
        "minimum_free_heap_size": "120000",
        "mac_address": mac,
        "uuid": client_uuid,
        "chip_model_name": "esp32s3",
        "chip_info": {"model": 1, "cores": 2, "revision": 0, "features": 0},
        "application": {
            "name": "xiaozhi-music-desktop", "version": "1.0.0",
            "compile_time": "2026-01-01T00:00:00Z", "idf_version": "v5.4",
            "elf_sha256": "",
        },
        "partition_table": [],
        "ota": {"label": "ota_0"},
        "board": {"type": "bread-compact-wifi", "mac": mac},
    }


def probe_ota(mac: str, client_uuid: str, post=None) -> dict:
    """向小智云注册一次，判定设备激活态。返回
    {ok, bound, code, ws_url, message, error}。post 仅供测试注入
    （签名同 requests.post：(url, json=..., headers=..., timeout=...)）。"""
    headers = {
        "Content-Type": "application/json",
        "Activation-Version": "1",
        "Device-Id": mac,
        "Client-Id": client_uuid,
        "Accept-Language": "zh-CN",
        "User-Agent": "xiaozhi-music-desktop/1.0.0",
    }
    r = {"ok": False, "bound": False, "code": "", "ws_url": "", "message": "", "error": ""}
    try:
        fn = post or requests.post
        resp = fn(OTA_URL, json=build_ota_body(mac, client_uuid),
                  headers=headers, timeout=PROBE_TIMEOUT)
        if resp.status_code >= 400:
            r["error"] = "小智云返回 HTTP %d" % resp.status_code
            return r
        o = resp.json()
        ws = o.get("websocket") or {}
        act = o.get("activation") or {}
        r["ws_url"] = str(ws.get("url") or "")
        r["code"] = str(act.get("code") or "")
        r["message"] = str(act.get("message") or "")
        r["ok"] = True
        r["bound"] = bool(r["ws_url"]) and not r["code"]
    except Exception as e:  # noqa: BLE001 网络/解析异常统一收敛为 error 文案
        r["error"] = "连接小智云失败：%s" % str(e)[:120]
        log.log_error("xz_device", "probe_ota", e)
    return r


# ---------------------------------------------------------------- 表读写

def get_row(user_id: str):
    with _conn() as conn:
        row = conn.execute(
            "SELECT dev_type, mac, client_uuid, state, last_code, updated_at "
            "FROM xz_user_device WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        return None
    return {"dev_type": row[0], "mac": row[1], "client_uuid": row[2],
            "state": row[3], "last_code": row[4], "updated_at": row[5]}


def _upsert(user_id: str, dev_type: str, mac: str, client_uuid: str,
            state: str, last_code: str) -> None:
    with _conn() as conn:
        conn.execute(
            """INSERT INTO xz_user_device (user_id, dev_type, mac, client_uuid, state, last_code, updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT (user_id) DO UPDATE SET
                 dev_type = EXCLUDED.dev_type, mac = EXCLUDED.mac,
                 client_uuid = EXCLUDED.client_uuid, state = EXCLUDED.state,
                 last_code = EXCLUDED.last_code, updated_at = EXCLUDED.updated_at""",
            (user_id, dev_type, mac, client_uuid, state, last_code, _now()),
        )


def _delete(user_id: str) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM xz_user_device WHERE user_id = ?", (user_id,))


def _mac_owner(mac: str, user_id: str):
    """CodeReview P2-3 防御纵深：查该 MAC 是否已在别的账号名下（无唯一约束，查询层拦截）。
    真 ESP32 同刻只能被一台认领，先绑者得；虚拟 MAC 随机不可猜，碰撞几乎不可能。"""
    with _conn() as conn:
        row = conn.execute(
            "SELECT user_id FROM xz_user_device WHERE mac = ? AND user_id != ?",
            (mac, user_id)).fetchone()
    return row[0] if row else None


def _view(row, mac_field: str = "mac") -> dict:
    """前端/EXE 统一视图。"""
    if row is None:
        return {"has_device": False, "bound": False, "dev_type": "",
                "mac": "", "state": "", "code": "", "message": ""}
    return {
        "has_device": True,
        "bound": row["state"] == "bound",
        "dev_type": row["dev_type"],
        "mac": row[mac_field],
        "state": row["state"],
        "code": row["last_code"] if row["state"] == "pending_code" else "",
        "message": "",
    }


# ---------------------------------------------------------------- 业务入口（返回 (ok, 文案|视图)）

def generate(user_id: str, post=None):
    """设置页「生成虚拟小智」：造机 → probe 拿 6 位码 → 存 pending_code。"""
    row = get_row(user_id)
    if row is not None:
        return False, "这个账号已经绑定过小智设备了，请先解绑再生成"
    seed = uuid.uuid4().hex
    mac = mac_from_seed(seed)
    cuuid = str(uuid.uuid4())
    p = probe_ota(mac, cuuid, post=post)
    if not p["ok"]:
        return False, p["error"] or "小智云注册失败，请稍后重试"
    if p["bound"]:  # 理论不可能（随机新 MAC 已激活=撞机），保守入档
        _upsert(user_id, "virtual", mac, cuuid, "bound", "")
        log.log("xz_device", "generate_instant_bound", "warning", {"user_id": user_id})
        return True, "设备已就绪（云端识别为已激活）"
    if not p["code"]:
        return False, "小智云没有返回激活码，请稍后重试"
    _upsert(user_id, "virtual", mac, cuuid, "pending_code", p["code"])
    log.log("xz_device", "generated", "success", {"user_id": user_id, "mac": mac})
    return True, p["code"]


def bind_real(user_id: str, mac_input: str, post=None):
    """设置页「绑定已有 ESP32」：验 MAC 格式 → probe → 已激活直接入档。
    CodeReview P2-5：与 generate 同口径——已有任何记录（含 pending）都要求先解绑，
    避免 API 直接调用时静默覆盖待认领设备。"""
    row = get_row(user_id)
    mac = norm_mac(mac_input)
    if not mac:
        # 格式先行校验：错误更具体，也不依赖当前行存在与否（api 测试先例口径）
        return False, "MAC 地址格式不对，应为 12 位十六进制（如 62:A9:76:83:9F:15，冒号可省略）"
    if row is not None:
        return False, "这个账号已经绑定过小智设备了，请先解绑"
    if _mac_owner(mac, user_id):
        return False, "这台设备已经绑定在别的账号下了；请先在原账号解绑，或到 xiaozhi.me 控制台解除绑定"
    cuuid = str(uuid.uuid4())
    p = probe_ota(mac, cuuid, post=post)
    if not p["ok"]:
        return False, p["error"] or "小智云验证失败，请稍后重试"
    if p["bound"]:
        _upsert(user_id, "real", mac, cuuid, "bound", "")
        log.log("xz_device", "bind_real_bound", "success", {"user_id": user_id, "mac": mac})
        return True, "认领成功：这台设备已在小智云激活，跟随本账号"
    # 未激活：真机自己会报码（屏幕/语音），我们拿到的码与设备上显示的不保证一致
    _upsert(user_id, "real", mac, cuuid, "pending_code", p["code"] or "")
    log.log("xz_device", "bind_real_pending", "info", {"user_id": user_id, "mac": mac})
    return True, "设备已登记，但它还没在小智云激活——请先在设备上完成激活（或 xiaozhi.me 认领），再点「刷新状态」"


def recheck(user_id: str, post=None):
    """设置页「刷新状态」/轮询：pending → probe，激活则转 bound。"""
    row = get_row(user_id)
    if row is None:
        return False, "还没有绑定小智设备"
    if row["state"] == "bound":
        return True, "设备已就绪"
    p = probe_ota(row["mac"], row["client_uuid"], post=post)
    if not p["ok"]:
        return False, p["error"] or "小智云暂时连不上"
    if p["bound"]:
        _upsert(user_id, row["dev_type"], row["mac"], row["client_uuid"], "bound", "")
        log.log("xz_device", "recheck_bound", "success",
                {"user_id": user_id, "dev_type": row["dev_type"]})
        return True, "认领成功，这台小智已跟随本账号"
    code = p["code"] or row["last_code"]
    if code and code != row["last_code"]:
        _upsert(user_id, row["dev_type"], row["mac"], row["client_uuid"], "pending_code", code)
    return False, "还在等待认领——请到 xiaozhi.me 控制台输入激活码"


def status(user_id: str) -> dict:
    """设置页展示视图（不主动 probe，probe 由 recheck 按钮/轮询触发）。"""
    return _view(get_row(user_id))


def identity(user_id: str) -> dict:
    """EXE 领身份：仅 bound 才给出 mac/client_uuid（其余形态只回状态）。"""
    row = get_row(user_id)
    v = _view(row)
    if row is not None and row["state"] == "bound":
        v["client_uuid"] = row["client_uuid"]
    return v


def migrate(user_id: str, mac_input: str, client_uuid: str):
    """EXE 存量迁移：本机已有且已认领过的虚拟身份上传账号（不 probe，
    避免无谓刷掉在途会话——迁移源本来就是 EXE 自己注册成功过的机器）。"""
    mac = norm_mac(mac_input)
    if not mac:
        return False, "MAC 地址格式不对"
    cuuid = (client_uuid or "").strip() or str(uuid.uuid4())
    if _mac_owner(mac, user_id):
        return False, "这台设备已经绑定在别的账号下了，无法迁入"
    row = get_row(user_id)
    if row is not None:
        if row["mac"] == mac:  # 幂等：重复上传同一台
            return True, "该设备已在账号下"
        return False, "这个账号已经绑定过小智设备了"
    _upsert(user_id, "virtual", mac, cuuid, "bound", "")
    log.log("xz_device", "migrated", "success", {"user_id": user_id, "mac": mac})
    return True, "本机已有小智已迁入账号，以后所有电脑都用这一台"


def unbind(user_id: str):
    row = get_row(user_id)
    if row is None:
        return True, "本来就没有绑定"
    _delete(user_id)
    log.log("xz_device", "unbound", "info", {"user_id": user_id, "mac": row["mac"]})
    return True, "已解绑"
