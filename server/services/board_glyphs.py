# -*- coding: utf-8 -*-
"""汉字笔画数据服务（Sitor 借鉴轮 Phase 0，2026-11-23）。

数据源：hanzi-writer-data@2.0.1（npm 包，9575 个 JSON，每字 {"strokes": ["M...",...]}，
900x900 viewBox 坐标系）；已落盘 server/data/glyphs/（.gitignore 排除）。

接口设计：宿主页面（teacher_board.html / learn_goals.html）在 renderStage 前 fetch
本端点取标题字符的笔画数据，通过 simDoc 注入为 window.__GLYPHS = {...}，舞台内
canvas_html 的 JS 消费该全局变量逐笔写标题（sandbox="allow-scripts" 无 same-origin，
iframe 内不可 fetch 同源，只能宿主注入）。

纪律：
- 单次请求最多 20 个不重复字符（标题 ≤20 字，防滥用）；
- 不存在的字符静默跳过（前端降级为普通文字显示）；
- 按字符惰性读盘 + 常驻缓存（文件只读不会变；避免全量扫描 9575 个文件的首请求卡顿）；
- 字符限单字符：天然排除路径分隔与穿越（多字符 key 在入口就被丢弃）。
"""
from __future__ import annotations

import json
from pathlib import Path

_GLYPH_DIR = Path(__file__).resolve().parent.parent / "data" / "glyphs"
_CACHE: dict[str, list[str]] = {}   # char -> strokes list（SVG path d 串）；未命中也记空防重读
_MAX_CHARS = 20


def _strokes_of(ch: str) -> list[str]:
    """单字笔画（惰性读盘+缓存）。非法字符/无文件 → []。"""
    if ch in _CACHE:
        return _CACHE[ch]
    out: list[str] = []
    # 单字符文件名才可读（堵 .. / \ 等一切穿越形态；Windows 保留字符直接拼路径也无效）
    if len(ch) == 1 and ch not in '\\/:*?"<>|\x00' and not ch.isspace():
        try:
            data = json.loads((_GLYPH_DIR / f"{ch}.json").read_text(encoding="utf-8"))
            s = data.get("strokes")
            if isinstance(s, list) and all(isinstance(x, str) for x in s):
                out = s
        except (OSError, ValueError, UnicodeDecodeError):
            out = []
    _CACHE[ch] = out
    # 评审 m-5：容量闸——miss 字符空间是全 Unicode，防被任意码位驱动无界增长
    # （真实笔画字符集仅 9575，正常业务永触不到；触到说明被滥用，清缓存重新开始）
    if len(_CACHE) > 20000:
        _CACHE.clear()
        _CACHE[ch] = out
    return out


def get_glyphs(text: str) -> dict[str, list[str]]:
    """取 text 中不重复字符的笔画数据。返回 {char: [svg_path_d, ...]}。
    不存在的字符不报错、静默跳过。最多 20 字。"""
    chars = list(dict.fromkeys(str(text or "")))[:_MAX_CHARS]  # 去重保序，截 20
    out = {}
    for ch in chars:
        s = _strokes_of(ch)
        if s:
            out[ch] = s
    return out
