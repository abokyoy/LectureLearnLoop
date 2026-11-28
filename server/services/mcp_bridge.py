# -*- coding: utf-8 -*-
"""小智云端 MCP 接入点桥（2026-11-04 P1）。

协议（以 xiaozhi-core 源码 server/src/mcp/index.js 实锤为准）：
本服务作 WebSocket **客户端**连 wss://api.xiaozhi.me/mcp/?token=…，
云端主动下发 JSON-RPC 请求（initialize / tools/list / tools/call / ping），
我们以接入点归属用户身份应答；信封 {jsonrpc:'2.0', id, result|error}。
断线重连间隔 15s（同源码 RETRY_MS=15000）。api.xiaozhi.me 是国内服务，直连，
不走 V2RAYN（websockets 库不读系统代理，天然直连）。

线程模型：daemon 线程内跑 asyncio（照 photo_drop.start_in_background 先例）；
tools/call 的 DB 操作走 asyncio.to_thread，绝不阻塞收消息循环。

本机单桥闸门（2026-11-09「双桥抢接入点致老师不应答」事故）：_spawn 只保证
本进程单桥，同机再起一个开发/回归实例（同读一套 system_config）就会双桥共用
同一个小智接入点，云端消息被两个内存态不同的进程随机拣走，agent 会话卡死、
学生说话无应答。故加文件锁 + 心跳：已有活桥（心跳新鲜且 pid 非本进程）占着
接入点时，后来的实例拒绝启动桥（服务本体照常运行，只是不碰云端）。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time

import websockets

import config
from logger_module import debug_logger as log
from services import lecture_board as LB

RETRY_S = 15
SERVER_INFO = {"name": "lecturelearnloop-teacher-board", "version": "1.0.0"}
_PROTOCOL_FALLBACK = "2024-11-05"

# 本机单桥闸门：锁文件 {pid, beat}；心跳周期 ≤15s，45s 无心跳视为持有者已死可接管
_LOCK_FILE = config.DATA_DIR / "xz_mcp_bridge.lock"
_LOCK_STALE_S = 45

# 设置页可配的系统键（system_config，沿用 credits_service.get/set_config_value 公共函数）
CFG_EP = "xz_mcp.endpoint"
CFG_USER = "xz_mcp.bound_user"
CFG_ON = "xz_mcp.enabled"  # '1'页面已连接 / '0'页面已断开；键不存在=沿用 .env

_lock = threading.Lock()
_thread = None
_gen = None                # 当前代线程的停止信号（每代独立，避免新旧线程共用事件串扰）
_state = {"connected": False, "uid": None, "user": "", "last_error": ""}


def _db_get(key: str) -> str:
    """读 system_config；DB 不可用/键未设返回空串（回退 .env）。"""
    try:
        import credits_service
        return (credits_service.get_config_value(key, "") or "").strip()
    except Exception:  # noqa: BLE001 配置读取不得拖垮桥主流程
        return ""


def _db_set(key: str, value: str, desc: str) -> None:
    import credits_service
    credits_service.set_config_value(key, value, desc)


def effective_config():
    """生效配置：设置页（system_config 显式 '1'/'0'）> .env。返回 (endpoint, username)。
    测试可 monkeypatch _db_get 隔离共享库里的真实配置。"""
    on = _db_get(CFG_ON)
    if on == "0":
        return "", ""
    if on == "1":
        return _db_get(CFG_EP), _db_get(CFG_USER)
    return (config.XZ_MCP_ENDPOINT or "").strip(), (config.XZ_MCP_USER or "").strip()


def mask_endpoint(ep: str) -> str:
    """token 是接入点密钥，展示一律打码：token=xxxx…→ token=****。"""
    return re.sub(r"(token=)[^&]+", r"\1****", ep or "")


def start_in_background() -> bool:
    """主服务启动时调用：生效配置里接入了才拉起桥。返回是否启动。"""
    ep, user = effective_config()
    return _spawn(ep, user)


def _lock_info() -> dict:
    try:
        with open(_LOCK_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        # 坏 JSON 不再按「无持有者」放行（评审 C2：Windows 截断窗口会短暂读到空）：
        # mtime 新鲜保守判「被他人持有」拒起，陈旧后自然被接管
        try:
            m = os.path.getmtime(_LOCK_FILE)
            if time.time() - m < _LOCK_STALE_S:
                return {"pid": -1, "beat": m}
        except OSError:
            pass
        return {}
    except OSError:
        return {}


def _lock_take() -> None:
    # 原子替换写（评审 C2）：open('w') 直写有截断窗口，读侧会短暂看到空文件误判无主
    try:
        tmp = str(_LOCK_FILE) + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "beat": time.time()}, f)
        os.replace(tmp, _LOCK_FILE)
    except OSError as e:
        log.log("xz_mcp", "bridge_lock_write", "error", {"hint": f"锁文件写失败：{e}"})


def _lock_beat() -> None:
    """持有者心跳：pid 仍是本进程则续写；锁不存在则重登记（被误删自愈，
    复审 Minor-1）；pid 是别人则让位（被合法接管后不得回踩）。"""
    info = _lock_info()
    if not info or info.get("pid") == os.getpid():
        _lock_take()


def _lock_release() -> None:
    if _lock_info().get("pid") == os.getpid():
        try:
            os.remove(_LOCK_FILE)
        except OSError:
            pass


def _pid_alive(pid: int) -> bool:
    """持有者进程是否还在（单桥闸门的「真活着」判定）。

    保守口径（宁可误拒不可双桥）：pid<=0 的坏锁占位、非 Windows、ctypes 不可用、
    OpenProcess 因权限被拒（ERROR_ACCESS_DENIED=5，说明确实存在）——全部算活着。
    只有能确定为「不存在/已退出」才回 False 放行接管。"""
    if pid <= 0:
        return True
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:  # PermissionError：进程属他人但确实存在
            return True
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # 句柄必须按指针宽度取回：默认 restype=int 在 64 位下会截断句柄，
        # 导致 GetExitCodeProcess 失败 → 误判「持有者已死」→ 双桥（评审 Major-1）
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE,
                                           ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        # PROCESS_QUERY_LIMITED_INFORMATION：跨会话查活只需这个最小权限
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return ctypes.get_last_error() == 5   # 拒绝访问 = 进程存在（属别人/别会话）
        code = wintypes.DWORD()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259      # STILL_ACTIVE
    except Exception:  # noqa: BLE001 判定不了就当活着，维持旧保守行为
        return True


def _held_by_other() -> bool:
    d = _lock_info()
    pid, beat = d.get("pid"), d.get("beat")
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if not pid or pid == os.getpid():
        return False
    try:
        fresh = time.time() - float(beat) < _LOCK_STALE_S
    except (TypeError, ValueError):
        return False
    if not fresh:
        return False
    # 心跳新鲜不等于桥还活着：restart 脚本 kill 旧进程后锁文件原封不动留在盘上，
    # 残留 beat 在 45s 窗口内把新进程拒之门外，且 _spawn 只在启动/连接时被调一次，
    # 不会重试——结果就是「服务一切正常，小智桥永久未连，云端老师调不到本地工具」
    # （2026-11-10 实弹事故）。故持有者 pid 已退出 → 锁失效，本进程接管。
    if not _pid_alive(pid):
        log.log("xz_mcp", "bridge_lock_stale", "warn",
                {"holder_pid": pid, "hint": "持有者进程已退出，残留锁作废，本进程接管桥"})
        return False
    return True


def _spawn(endpoint: str, username: str) -> bool:
    """停旧起新（热重启）：单桥设计，最后一次 connect 生效；
    本机已有别的活进程占着桥则拒绝（防双桥抢云端接入点）。"""
    global _thread, _gen
    if not endpoint:
        return False
    if _held_by_other():
        d = _lock_info()
        log.log("xz_mcp", "bridge_refused", "error",
                {"holder_pid": d.get("pid"),
                 "hint": "本机另一实例已连接小智接入点（双桥会随机分走云端消息"
                         "致会话卡死）；本进程不启动桥，请先停掉多余实例"})
        return False
    with _lock:
        if _gen is not None:
            _gen.set()
            if _thread is not None:
                _thread.join(timeout=3)
        ev = threading.Event()
        _gen = ev
        # 登记锁必须在换代之后（评审 C1）：旧线程退出时见 _gen 已非其 ev，
        # 必不会 release 误删新锁；若在 join 窗口内先写锁，旧线程恰好检查
        # `_gen is ev` 仍为真就会把新锁删掉，闸门瞬失
        _lock_take()
        _state.update(connected=False, user=username, last_error="")
        _thread = threading.Thread(target=_run_forever, args=(ev, endpoint, username),
                                   daemon=True, name="xz-mcp-bridge")
        _thread.start()
    return True


def stop() -> None:
    with _lock:
        if _gen is not None:
            _gen.set()


def connect(endpoint: str, username: str):
    """设置页「连接」：校验 → 持久化 → 热重启桥。返回 (ok, 文案)。"""
    ep = (endpoint or "").strip()
    if not ep.startswith(("wss://", "ws://")) or " " in ep:
        return False, "连接地址需以 wss:// 开头（小智 console 设备页的 MCP 接入点地址，整串粘贴）"
    if _held_by_other():  # 评审 W3：本机已有活桥时不得先写 enabled='1' 再启动失败留假象
        d = _lock_info()
        return False, (f"本机另一实例（pid={d.get('pid')}）已持有桥，双桥会卡死云端会话；"
                       "请先停掉多余的服务实例再连接")
    user = (username or "").strip()
    _db_set(CFG_EP, ep, "小智 MCP 接入点（设置页保存，含 token 勿外泄）")
    _db_set(CFG_USER, user, "小智桥绑定账号（黑板归属；桥不在线时页面显示上次值）")
    _db_set(CFG_ON, "1", "小智 MCP 接入开关：1=设置页已连接，0=已断开")
    ok = _spawn(ep, user)
    return ok, ("正在连接云端…" if ok else "桥启动失败")


def disconnect():
    """设置页「断开」：显式关闭（覆盖 .env）+ 停线程。返回 (ok, 文案)。"""
    _db_set(CFG_ON, "0", "小智 MCP 接入开关：1=设置页已连接，0=已断开")
    stop()
    _state.update(connected=False, uid=None)
    log.log("xz_mcp", "manual_disconnect", "info", {"user": _state.get("user")})
    return True, "已断开"


def status() -> dict:
    ep, user = effective_config()
    return {
        "configured": bool(ep),
        "connected": _state["connected"],
        "bound_user": user or _state.get("user") or "",
        "endpoint_masked": mask_endpoint(ep),
        "last_error": _state["last_error"],
    }


def _resolve_uid(username: str):
    """绑定用户名 → user_id；解析失败返回 None（桥保持重试，不空转）。"""
    if not username:
        return None
    try:
        return LB.resolve_uid_by_username(username)
    except Exception as e:  # noqa: BLE001 启动早期 DB 未必就绪
        log.log_error("xz_mcp", "resolve_uid", e)
        return None


def _run_forever(ev: threading.Event, endpoint: str, username: str) -> None:
    uid = _resolve_uid(username)
    if uid is None:
        log.log("xz_mcp", "uid_unresolved", "error",
                {"username": username, "hint": "稍后随重连循环再解析"})
    while not ev.is_set():
        _lock_beat()
        try:
            asyncio.run(_session(ev, endpoint, uid))
        except Exception as e:  # noqa: BLE001 任何断链异常都收敛为重连
            _state["last_error"] = str(e)[:200]
            log.log_error("xz_mcp", "session", e)
        # 会话异常秒退（如 token 失效/断网）时 uid 可能还没解析成功，循环内补一次
        if uid is None:
            uid = _resolve_uid(username)
            if uid is not None:
                log.log("xz_mcp", "uid_resolved", "success", {"uid": uid})
        if ev.wait(RETRY_S):
            break
    _state["connected"] = False
    if _gen is ev:
        # 只有当前代线程才释放锁：热重启时旧代线程退出若也 release，
        # 会误删新代刚续写的锁，本机闸门失守另实例可乘虚抢桥
        _lock_release()
    log.log("xz_mcp", "bridge_stopped", "info", {})


async def _beat_loop(ev: threading.Event) -> None:
    """独立心跳协程：_handle 长工具调用（如动图生成走 LLM）阻在 await 上时，
    recv 循环不推进也不会断心跳，持有者不会被误判死亡而遭接管（评审 W1）。"""
    while not ev.is_set():
        _lock_beat()
        await asyncio.sleep(10)


async def _session(ev: threading.Event, endpoint: str, uid: str | None) -> None:
    if uid is None:
        raise RuntimeError("绑定用户不存在，桥无法绑定黑板")
    async with websockets.connect(endpoint, max_size=2 ** 22,
                                  ping_interval=20, close_timeout=5) as ws:
        _state.update(connected=True, uid=uid, last_error="")
        log.log("xz_mcp", "connected", "success", {"uid": uid})
        LB.set_bridge_status(True, uid)
        beater = asyncio.create_task(_beat_loop(ev))
        try:
            # 用带超时的 recv 循环代替 async for：断开/热重启时 ≤5s 内退出，不挂死
            while not ev.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=5)
                except asyncio.TimeoutError:
                    continue
                except websockets.exceptions.ConnectionClosed:
                    break
                try:
                    await _handle(ws, raw, uid)
                except Exception as e:  # noqa: BLE001 单条消息出错不断链
                    log.log_error("xz_mcp", "handle", e)
        finally:
            beater.cancel()
            _state["connected"] = False
            LB.set_bridge_status(False, uid)
            log.log("xz_mcp", "disconnected", "info", {"uid": uid})


async def _reply(ws, msg_id, result) -> None:
    await ws.send(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result},
                             ensure_ascii=False))


async def _handle(ws, raw, uid: str) -> None:
    try:
        msg = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return
    if not isinstance(msg, dict):
        return
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}
    if msg_id is None:
        return  # 通知（如 notifications/initialized）无需应答
    if method == "initialize":
        await _reply(ws, msg_id, {
            "protocolVersion": params.get("protocolVersion") or _PROTOCOL_FALLBACK,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        })
    elif method == "tools/list":
        log.log("xz_mcp", "tools_list", "success", {"count": len(LB.TOOLS)})
        await _reply(ws, msg_id, {"tools": LB.TOOLS})
    elif method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        log.log("xz_mcp", "tools_call", "info", {"name": name, "uid": uid})
        if not LB.is_known_tool(name):
            # 真云实测：云端会把 play_music 等官方工具例行下发到本接入点。
            # 这不是我方故障：中性应答“不归我管”，避免 LLM 误判端点坏了
            await _reply(ws, msg_id, {"content": [{"type": "text", "text":
                f"这里是老师黑板端点，不提供 {name} 功能；这个请求没有出错，"
                "请交给设备自身的端点处理。"}]})
            return
        try:
            text = await asyncio.to_thread(LB.execute_tool, name, args, uid)
        except Exception as e:  # noqa: BLE001 工具失败回口语错误句（同源码做法）
            log.log_error("xz_mcp", f"tool:{name}", e)
            text = f"这个黑板工具这会儿出了点问题（{e}），一会儿再试试。"
        await _reply(ws, msg_id, {"content": [{"type": "text", "text": text}]})
    elif method == "ping":
        await _reply(ws, msg_id, {})
    else:
        # 未知方法：礼貌回空对象（源码同款兜底，避免云端判端点异常）
        await _reply(ws, msg_id, {})
